"""Pure conversion from Upstox raw-tap tuples into canonical Tick records.

Runs strictly inside the recorder thread — NEVER on the WebSocket feed path.
"""
from __future__ import annotations

from typing import Any

from backend.market_schema.models import (
    DepthLevel,
    SCHEMA_VERSION,
    Tick,
    epoch_ms_to_utc_ns,
    to_paise,
)


def _venue_from_segment(segment: str | None, instrument_key: str) -> str:
    seg = segment or (instrument_key.partition("|")[0] if instrument_key else "")
    prefix = seg.split("_", 1)[0].upper()
    if prefix in {"NSE", "BSE", "MCX", "NFO", "BFO", "CDS"}:
        return prefix
    return prefix or "UNKNOWN"


def _convert_depth(raw_depth: Any) -> tuple[DepthLevel, ...]:
    if not raw_depth:
        return ()
    levels: list[DepthLevel] = []
    for idx, entry in enumerate(raw_depth[:5], start=1):
        try:
            bid_p, bid_q, ask_p, ask_q = entry
        except (TypeError, ValueError):
            continue
        bp = to_paise(bid_p)
        ap = to_paise(ask_p)
        if bp is None and ap is None:
            continue
        levels.append(DepthLevel(
            level=idx,
            bid_paise=bp if bp is not None else 0,
            bid_qty=int(bid_q) if bid_q is not None else 0,
            ask_paise=ap if ap is not None else 0,
            ask_qty=int(ask_q) if ask_q is not None else 0,
        ))
    return tuple(levels)


def raw_tuple_to_tick(raw: tuple[Any, ...], *, seq: int, source: str = "upstox") -> Tick:
    """Convert a raw-tap tuple produced by ``UpstoxMarket.accept_frame`` into a canonical ``Tick``.

    Expected tuple layout (length 11):
        (instrument_key, symbol, segment, ltp, cp, ltt_ms, volume, depth_tuple,
         recv_wall_ns, recv_mono_ns, raw_pre_flag)
    """
    (
        instrument_key,
        symbol,
        segment,
        ltp,
        cp,
        ltt_ms,
        volume,
        raw_depth,
        recv_wall_ns,
        recv_mono_ns,
        raw_pre_flag,
    ) = raw

    key_str = str(instrument_key or "")
    sym_str = str(symbol or "")
    depth = _convert_depth(raw_depth)
    top = depth[0] if depth else None
    try:
        vol_int = int(volume) if volume is not None and not isinstance(volume, bool) else None
    except (TypeError, ValueError, OverflowError):
        vol_int = None

    return Tick(
        schema_version=SCHEMA_VERSION,
        source=source,
        venue=_venue_from_segment(segment, key_str),
        symbol=sym_str,
        instrument_key=key_str,
        seq=int(seq),
        exchange_ts_ns=epoch_ms_to_utc_ns(ltt_ms),
        recv_wall_ns=int(recv_wall_ns),
        recv_mono_ns=int(recv_mono_ns),
        ltp_paise=to_paise(ltp),
        prev_close_paise=to_paise(cp),
        volume=vol_int,
        bid_paise=top.bid_paise if top else None,
        bid_qty=top.bid_qty if top else None,
        ask_paise=top.ask_paise if top else None,
        ask_qty=top.ask_qty if top else None,
        depth=depth,
        dq_flags=0,
        raw_pre_flag=None if raw_pre_flag is None else str(raw_pre_flag),
    )
