"""Canonical frozen dataclasses, DQ bitmasks, and exact integer converters.

All prices are integer paise (1 INR = 100 paise).
All timestamps are integer nanoseconds (UTC epoch ns, or monotonic ns).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Literal, Union

SCHEMA_VERSION = 1

# Data-quality bitmask flags (R1-R9). Evaluated strictly off the feed hot path.
DQ_R1_INVALID_PRICE = 1 << 0
DQ_R2_INVALID_VOLUME = 1 << 1
DQ_R3_OUT_OF_ORDER = 1 << 2
DQ_R4_DUPLICATE = 1 << 3
DQ_R5_STALE_FEED = 1 << 4
DQ_R6_CROSSED_BOOK = 1 << 5
DQ_R7_PRICE_JUMP = 1 << 6
DQ_R8_BAD_TIMESTAMP = 1 << 7
DQ_R9_MISSING_INSTRUMENT = 1 << 8

DQ_CODE_BITS: dict[str, int] = {
    "R1": DQ_R1_INVALID_PRICE,
    "R2": DQ_R2_INVALID_VOLUME,
    "R3": DQ_R3_OUT_OF_ORDER,
    "R4": DQ_R4_DUPLICATE,
    "R5": DQ_R5_STALE_FEED,
    "R6": DQ_R6_CROSSED_BOOK,
    "R7": DQ_R7_PRICE_JUMP,
    "R8": DQ_R8_BAD_TIMESTAMP,
    "R9": DQ_R9_MISSING_INSTRUMENT,
}

DQ_FLAG_NAMES: dict[int, str] = {
    DQ_R1_INVALID_PRICE: "R1_INVALID_PRICE",
    DQ_R2_INVALID_VOLUME: "R2_INVALID_VOLUME",
    DQ_R3_OUT_OF_ORDER: "R3_OUT_OF_ORDER",
    DQ_R4_DUPLICATE: "R4_DUPLICATE",
    DQ_R5_STALE_FEED: "R5_STALE_FEED",
    DQ_R6_CROSSED_BOOK: "R6_CROSSED_BOOK",
    DQ_R7_PRICE_JUMP: "R7_PRICE_JUMP",
    DQ_R8_BAD_TIMESTAMP: "R8_BAD_TIMESTAMP",
    DQ_R9_MISSING_INSTRUMENT: "R9_MISSING_INSTRUMENT",
}

_PAISE_SCALE = Decimal("100")
_NS_PER_MS = 1_000_000
_NS_PER_S = 1_000_000_000


def dq_flag_names(mask: int) -> tuple[str, ...]:
    """Return ordered human-readable DQ flag names set in bitmask."""
    return tuple(name for bit, name in DQ_FLAG_NAMES.items() if mask & bit)


def to_paise(value: int | float | str | Decimal | None) -> int | None:
    """Convert an INR price to exact integer paise via Decimal ROUND_HALF_UP.

    Returns None for None, booleans, non-finite floats, or unparseable values.
    Prevents binary float traps like ``19.99 * 100 == 1998.9999999999998``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value * 100
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            return None
    elif isinstance(value, Decimal):
        if not value.is_finite():
            return None
        d = value
    elif isinstance(value, str):
        try:
            d = Decimal(value.strip())
        except InvalidOperation:
            return None
        if not d.is_finite():
            return None
    else:
        return None
    return int((d * _PAISE_SCALE).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def is_valid_paise(value: int | None) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def epoch_ms_to_utc_ns(ms: int | float | None) -> int | None:
    """Convert millisecond UTC epoch timestamp to integer nanoseconds."""
    if ms is None or isinstance(ms, bool):
        return None
    if isinstance(ms, float) and not math.isfinite(ms):
        return None
    try:
        d = Decimal(str(ms))
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0:
        return None
    return int((d * Decimal(_NS_PER_MS)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def epoch_s_to_utc_ns(seconds: int | float | None) -> int | None:
    """Convert second UTC epoch timestamp to integer nanoseconds."""
    if seconds is None or isinstance(seconds, bool):
        return None
    if isinstance(seconds, float) and not math.isfinite(seconds):
        return None
    try:
        d = Decimal(str(seconds))
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0:
        return None
    return int((d * Decimal(_NS_PER_S)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True, slots=True)
class DepthLevel:
    level: int
    bid_paise: int
    bid_qty: int
    ask_paise: int
    ask_qty: int


@dataclass(frozen=True, slots=True)
class Tick:
    schema_version: int
    source: str
    venue: str
    symbol: str
    instrument_key: str
    seq: int
    exchange_ts_ns: int | None
    recv_wall_ns: int
    recv_mono_ns: int
    ltp_paise: int | None
    prev_close_paise: int | None = None
    volume: int | None = None
    bid_paise: int | None = None
    bid_qty: int | None = None
    ask_paise: int | None = None
    ask_qty: int | None = None
    depth: tuple[DepthLevel, ...] = ()
    dq_flags: int = 0
    raw_pre_flag: str | None = None


@dataclass(frozen=True, slots=True)
class Bar:
    schema_version: int
    source: str
    venue: str
    symbol: str
    instrument_key: str
    interval: str
    bar_start_ns: int
    bar_end_ns: int
    open_paise: int
    high_paise: int
    low_paise: int
    close_paise: int
    volume: int
    trades: int | None = None
    vwap_paise: int | None = None
    is_closed: bool = True
    dq_flags: int = 0


@dataclass(frozen=True, slots=True)
class Instrument:
    venue: str
    symbol: str
    series: str
    instrument_key: str
    effective_from: str  # ISO-8601 date YYYY-MM-DD
    effective_to: str | None = None
    isin: str | None = None
    name: str | None = None
    tick_size_paise: int = 5
    lot_size: int = 1
    segment: str | None = None
    exchange_token: str | None = None
    active: bool = True

    @property
    def instrument_id(self) -> str:
        return f"{self.venue}:{self.symbol}:{self.series}"


@dataclass(frozen=True, slots=True)
class CorporateAction:
    venue: str
    symbol: str
    series: str
    action_type: Literal["SPLIT", "BONUS", "DIVIDEND", "RIGHTS", "MERGER", "DEMERGER", "OTHER"]
    ex_date: str  # ISO-8601 date YYYY-MM-DD
    record_date: str | None = None
    ratio_num: int | None = None
    ratio_den: int | None = None
    cash_paise: int | None = None
    source: str | None = None
    notes: str | None = None
    isin: str | None = None


MarketRecord = Union[Tick, DepthLevel, Bar]
