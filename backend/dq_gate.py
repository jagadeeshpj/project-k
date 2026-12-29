"""Data-quality gate (rules R1-R9) for canonical Tick records.

Runs strictly inside the background recorder thread — NEVER on the WebSocket feed path.
Flags anomalies in the dq_flags bitmask without mutating live quotes or hiding raw records.
"""
from __future__ import annotations

import threading
from dataclasses import replace

from backend.market_schema.models import (
    DQ_R1_INVALID_PRICE,
    DQ_R2_INVALID_VOLUME,
    DQ_R3_OUT_OF_ORDER,
    DQ_R4_DUPLICATE,
    DQ_R5_STALE_FEED,
    DQ_R6_CROSSED_BOOK,
    DQ_R7_PRICE_JUMP,
    DQ_R8_BAD_TIMESTAMP,
    DQ_R9_MISSING_INSTRUMENT,
    Tick,
)

# Default thresholds (marked HYPOTHESIS until calibrated on 10+ trading days of live M1b data)
DEFAULT_STALE_AFTER_NS = 15_000_000_000  # 15 seconds
DEFAULT_FUTURE_SKEW_NS = 5_000_000_000   # 5 seconds
DEFAULT_MAX_JUMP_PCT = 0.20              # 20% single-tick jump

_CODE_ORDER = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9")
_BIT_TO_CODE = {
    DQ_R1_INVALID_PRICE: "R1",
    DQ_R2_INVALID_VOLUME: "R2",
    DQ_R3_OUT_OF_ORDER: "R3",
    DQ_R4_DUPLICATE: "R4",
    DQ_R5_STALE_FEED: "R5",
    DQ_R6_CROSSED_BOOK: "R6",
    DQ_R7_PRICE_JUMP: "R7",
    DQ_R8_BAD_TIMESTAMP: "R8",
    DQ_R9_MISSING_INSTRUMENT: "R9",
}


class DQGate:
    """Stateful per-instrument DQ evaluator covering R1-R9."""

    def __init__(
        self,
        *,
        stale_after_ns: int = DEFAULT_STALE_AFTER_NS,
        future_skew_ns: int = DEFAULT_FUTURE_SKEW_NS,
        max_jump_pct: float = DEFAULT_MAX_JUMP_PCT,
    ) -> None:
        self.stale_after_ns = int(stale_after_ns)
        self.future_skew_ns = int(future_skew_ns)
        self.max_jump_pct = float(max_jump_pct)
        self._lock = threading.Lock()
        self._last_ts: dict[str, int] = {}
        self._last_ltp: dict[str, int] = {}
        self._last_tuple: dict[str, tuple[int | None, int | None, int | None, int | None, int | None]] = {}
        self._counts: dict[str, int] = {code: 0 for code in _CODE_ORDER}
        self._evaluated = 0
        self._flagged_ticks = 0

    def evaluate(self, tick: Tick) -> Tick:
        """Evaluate R1-R9 on a canonical Tick and return a copy with dq_flags populated."""
        mask = tick.dq_flags
        pre = tick.raw_pre_flag

        # R9: Missing instrument identity
        if not tick.venue or tick.venue == "UNKNOWN" or not tick.symbol or not tick.instrument_key:
            mask |= DQ_R9_MISSING_INSTRUMENT

        # R1: Invalid price
        if pre == "R1_INVALID_PRICE" or tick.ltp_paise is None or tick.ltp_paise <= 0:
            mask |= DQ_R1_INVALID_PRICE

        # R2: Invalid volume
        if tick.volume is not None and tick.volume < 0:
            mask |= DQ_R2_INVALID_VOLUME

        # R8: Bad or future timestamp
        if (
            pre == "R8_BAD_TIMESTAMP"
            or tick.exchange_ts_ns is None
            or tick.exchange_ts_ns <= 0
            or (tick.exchange_ts_ns - tick.recv_wall_ns) > self.future_skew_ns
        ):
            mask |= DQ_R8_BAD_TIMESTAMP

        # R5: Stale feed
        if tick.exchange_ts_ns is not None and tick.exchange_ts_ns > 0:
            if (tick.recv_wall_ns - tick.exchange_ts_ns) > self.stale_after_ns:
                mask |= DQ_R5_STALE_FEED

        # R6: Crossed book
        if (
            tick.bid_paise is not None
            and tick.ask_paise is not None
            and tick.bid_paise > 0
            and tick.ask_paise > 0
            and tick.bid_paise > tick.ask_paise
        ):
            mask |= DQ_R6_CROSSED_BOOK

        key = tick.instrument_key or tick.symbol
        sig = (tick.exchange_ts_ns, tick.ltp_paise, tick.volume, tick.bid_paise, tick.ask_paise)

        with self._lock:
            # R3: Out of order
            if pre == "R3_OUT_OF_ORDER":
                mask |= DQ_R3_OUT_OF_ORDER
            elif key and tick.exchange_ts_ns is not None and tick.exchange_ts_ns > 0:
                prev_ts = self._last_ts.get(key)
                if prev_ts is not None and tick.exchange_ts_ns < prev_ts:
                    mask |= DQ_R3_OUT_OF_ORDER

            # R4: Duplicate
            if pre == "R4_DUPLICATE":
                mask |= DQ_R4_DUPLICATE
            elif key and self._last_tuple.get(key) == sig:
                mask |= DQ_R4_DUPLICATE

            # R7: Price jump vs last valid LTP
            if key and tick.ltp_paise is not None and tick.ltp_paise > 0:
                prev_ltp = self._last_ltp.get(key)
                if prev_ltp is not None and prev_ltp > 0:
                    if abs(tick.ltp_paise - prev_ltp) / prev_ltp > self.max_jump_pct:
                        mask |= DQ_R7_PRICE_JUMP

            # Update reference state only from sane ticks (so bad ticks don't poison baseline)
            if key:
                if not (mask & DQ_R8_BAD_TIMESTAMP) and not (mask & DQ_R3_OUT_OF_ORDER):
                    if tick.exchange_ts_ns is not None and tick.exchange_ts_ns > 0:
                        self._last_ts[key] = tick.exchange_ts_ns
                if not (mask & DQ_R1_INVALID_PRICE) and tick.ltp_paise is not None and tick.ltp_paise > 0:
                    self._last_ltp[key] = tick.ltp_paise
                if not (mask & (DQ_R1_INVALID_PRICE | DQ_R2_INVALID_VOLUME | DQ_R3_OUT_OF_ORDER | DQ_R8_BAD_TIMESTAMP)):
                    self._last_tuple[key] = sig

            self._evaluated += 1
            if mask:
                self._flagged_ticks += 1
                for bit, code in _BIT_TO_CODE.items():
                    if mask & bit:
                        self._counts[code] += 1

        if mask == tick.dq_flags:
            return tick
        return replace(tick, dq_flags=mask)

    def counts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def stats(self) -> dict:
        with self._lock:
            return {
                "evaluated": self._evaluated,
                "flagged_ticks": self._flagged_ticks,
                "dq_flag_counts": dict(self._counts),
                "thresholds_status": "HYPOTHESIS",
                "stale_after_s": self.stale_after_ns / 1_000_000_000,
                "future_skew_s": self.future_skew_ns / 1_000_000_000,
                "max_jump_pct": self.max_jump_pct,
            }
