"""Canonical JSON serialization & optional lazy PyArrow schema definitions."""
from __future__ import annotations

import json
from typing import Any

from backend.market_schema.models import Bar, DepthLevel, MarketRecord, SCHEMA_VERSION, Tick


class SchemaVersionError(ValueError):
    """Raised when a serialized record carries an unsupported schema_version."""


def _depth_to_list(depth: tuple[DepthLevel, ...]) -> list[list[int]]:
    return [[d.level, d.bid_paise, d.bid_qty, d.ask_paise, d.ask_qty] for d in depth]


def _depth_from_list(raw: Any) -> tuple[DepthLevel, ...]:
    if not raw:
        return ()
    out = []
    for item in raw:
        if isinstance(item, dict):
            out.append(DepthLevel(
                level=int(item["level"]),
                bid_paise=int(item["bid_paise"]),
                bid_qty=int(item["bid_qty"]),
                ask_paise=int(item["ask_paise"]),
                ask_qty=int(item["ask_qty"]),
            ))
        else:
            lvl, bp, bq, ap, aq = item
            out.append(DepthLevel(level=int(lvl), bid_paise=int(bp), bid_qty=int(bq),
                                  ask_paise=int(ap), ask_qty=int(aq)))
    return tuple(out)


def record_to_dict(record: MarketRecord) -> dict[str, Any]:
    """Convert a canonical Tick, DepthLevel, or Bar to a canonical JSON-safe dict."""
    if isinstance(record, Tick):
        return {
            "record_type": "tick",
            "schema_version": record.schema_version,
            "source": record.source,
            "venue": record.venue,
            "symbol": record.symbol,
            "instrument_key": record.instrument_key,
            "seq": record.seq,
            "exchange_ts_ns": record.exchange_ts_ns,
            "recv_wall_ns": record.recv_wall_ns,
            "recv_mono_ns": record.recv_mono_ns,
            "ltp_paise": record.ltp_paise,
            "prev_close_paise": record.prev_close_paise,
            "volume": record.volume,
            "bid_paise": record.bid_paise,
            "bid_qty": record.bid_qty,
            "ask_paise": record.ask_paise,
            "ask_qty": record.ask_qty,
            "depth": _depth_to_list(record.depth),
            "dq_flags": record.dq_flags,
            "raw_pre_flag": record.raw_pre_flag,
        }
    if isinstance(record, Bar):
        return {
            "record_type": "bar",
            "schema_version": record.schema_version,
            "source": record.source,
            "venue": record.venue,
            "symbol": record.symbol,
            "instrument_key": record.instrument_key,
            "interval": record.interval,
            "bar_start_ns": record.bar_start_ns,
            "bar_end_ns": record.bar_end_ns,
            "open_paise": record.open_paise,
            "high_paise": record.high_paise,
            "low_paise": record.low_paise,
            "close_paise": record.close_paise,
            "volume": record.volume,
            "trades": record.trades,
            "vwap_paise": record.vwap_paise,
            "is_closed": record.is_closed,
            "dq_flags": record.dq_flags,
        }
    if isinstance(record, DepthLevel):
        return {
            "record_type": "depth",
            "schema_version": SCHEMA_VERSION,
            "level": record.level,
            "bid_paise": record.bid_paise,
            "bid_qty": record.bid_qty,
            "ask_paise": record.ask_paise,
            "ask_qty": record.ask_qty,
        }
    raise TypeError(f"Unsupported market record type: {type(record).__name__}")


def record_from_dict(data: dict[str, Any], *, expected_version: int = SCHEMA_VERSION) -> MarketRecord:
    """Reconstruct a canonical record from dict, enforcing schema_version."""
    version = data.get("schema_version")
    if version != expected_version:
        raise SchemaVersionError(f"Unsupported schema_version={version!r}; expected {expected_version}")
    rtype = data.get("record_type")
    if rtype == "tick":
        return Tick(
            schema_version=int(version),
            source=str(data["source"]),
            venue=str(data["venue"]),
            symbol=str(data["symbol"]),
            instrument_key=str(data["instrument_key"]),
            seq=int(data["seq"]),
            exchange_ts_ns=None if data.get("exchange_ts_ns") is None else int(data["exchange_ts_ns"]),
            recv_wall_ns=int(data["recv_wall_ns"]),
            recv_mono_ns=int(data["recv_mono_ns"]),
            ltp_paise=None if data.get("ltp_paise") is None else int(data["ltp_paise"]),
            prev_close_paise=None if data.get("prev_close_paise") is None else int(data["prev_close_paise"]),
            volume=None if data.get("volume") is None else int(data["volume"]),
            bid_paise=None if data.get("bid_paise") is None else int(data["bid_paise"]),
            bid_qty=None if data.get("bid_qty") is None else int(data["bid_qty"]),
            ask_paise=None if data.get("ask_paise") is None else int(data["ask_paise"]),
            ask_qty=None if data.get("ask_qty") is None else int(data["ask_qty"]),
            depth=_depth_from_list(data.get("depth")),
            dq_flags=int(data.get("dq_flags") or 0),
            raw_pre_flag=data.get("raw_pre_flag"),
        )
    if rtype == "bar":
        return Bar(
            schema_version=int(version),
            source=str(data["source"]),
            venue=str(data["venue"]),
            symbol=str(data["symbol"]),
            instrument_key=str(data["instrument_key"]),
            interval=str(data["interval"]),
            bar_start_ns=int(data["bar_start_ns"]),
            bar_end_ns=int(data["bar_end_ns"]),
            open_paise=int(data["open_paise"]),
            high_paise=int(data["high_paise"]),
            low_paise=int(data["low_paise"]),
            close_paise=int(data["close_paise"]),
            volume=int(data["volume"]),
            trades=None if data.get("trades") is None else int(data["trades"]),
            vwap_paise=None if data.get("vwap_paise") is None else int(data["vwap_paise"]),
            is_closed=bool(data.get("is_closed", True)),
            dq_flags=int(data.get("dq_flags") or 0),
        )
    if rtype == "depth":
        return DepthLevel(
            level=int(data["level"]),
            bid_paise=int(data["bid_paise"]),
            bid_qty=int(data["bid_qty"]),
            ask_paise=int(data["ask_paise"]),
            ask_qty=int(data["ask_qty"]),
        )
    raise ValueError(f"Unknown record_type={rtype!r}")


def to_json_line(record: MarketRecord) -> str:
    """Serialize a canonical record to a deterministic, compact, sorted-key JSON line (no trailing LF)."""
    return json.dumps(record_to_dict(record), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def from_json_line(line: str | bytes, *, expected_version: int = SCHEMA_VERSION) -> MarketRecord:
    """Deserialize a canonical JSON line, enforcing schema_version."""
    return record_from_dict(json.loads(line), expected_version=expected_version)


def tick_arrow_schema():
    """Return the PyArrow schema for Tick records (lazy import — pyarrow optional)."""
    import pyarrow as pa  # noqa: PLC0415

    return pa.schema([
        ("record_type", pa.string()),
        ("schema_version", pa.int16()),
        ("source", pa.string()),
        ("venue", pa.string()),
        ("symbol", pa.string()),
        ("instrument_key", pa.string()),
        ("seq", pa.int64()),
        ("exchange_ts_ns", pa.int64()),
        ("recv_wall_ns", pa.int64()),
        ("recv_mono_ns", pa.int64()),
        ("ltp_paise", pa.int64()),
        ("prev_close_paise", pa.int64()),
        ("volume", pa.int64()),
        ("bid_paise", pa.int64()),
        ("bid_qty", pa.int64()),
        ("ask_paise", pa.int64()),
        ("ask_qty", pa.int64()),
        ("depth_json", pa.string()),
        ("dq_flags", pa.int32()),
        ("raw_pre_flag", pa.string()),
    ])
