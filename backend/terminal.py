"""Settings and deterministic chart fixtures for the local paper terminal."""

import json
import random
import shutil
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from backend.core import INSTRUMENTS, Store, momentum_score, utcnow

ASSETS = {
    "INFY": ("Infosys", "Information technology"),
    "ICICIBANK": ("ICICI Bank", "Financials"),
    "RELIANCE": ("Reliance Industries", "Energy"),
    "HDFCBANK": ("HDFC Bank", "Financials"),
    "TCS": ("Tata Consultancy Services", "Information technology"),
}
INTERVALS = {"1m": 1, "5m": 5, "15m": 15, "30m": 30}


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    theme: Literal["dark", "light"] = Field("dark", description="Terminal and chart palette")
    density: Literal["compact", "standard", "comfortable"] = Field("standard", description="Table row spacing")
    symbol: str = Field("", pattern=r"^(?:$|(?:BSE:)?[A-Z0-9][A-Z0-9.&_-]{0,48})$", description="Default instrument")
    interval: Literal["1m", "5m", "15m", "30m"] = Field("5m", description="Default chart interval")
    chart_type: Literal["candles", "bars", "line", "area"] = Field("candles", description="Default chart style")
    volume: bool = Field(True, description="Show the chart volume series")
    sma: bool = Field(False, description="Show the 20-bar simple moving average")
    auto_scan: bool = Field(False, description="Run periodic simulation reviews in the background")
    scan_seconds: int = Field(30, ge=10, le=300, description="Seconds between background reviews")
    minimum_score: int = Field(70, ge=0, le=100, description="Minimum opportunity score for review")
    shortlist: int = Field(2, ge=1, le=5, description="Maximum instruments reviewed per scan")


def preferences(store: Store) -> Preferences:
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='terminal_preferences'").fetchone()
    return Preferences.model_validate_json(row[0]) if row else Preferences()


def save_preferences(store: Store, value: Preferences) -> Preferences:
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM settings WHERE key='terminal_preferences'").fetchone()
        before = json.loads(row[0]) if row else Preferences().model_dump()
        after = value.model_dump()
        changed = {key: {"from": before[key], "to": new} for key, new in after.items() if before[key] != new}
        if changed:
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('terminal_preferences',?)", (value.model_dump_json(),))
            store.audit("configuration_applied", {"version": 1, "changes": changed, "before": before}, conn)
    return value


def preference_history(store: Store) -> list[dict]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT id,detail,created_at FROM audit_log WHERE event='configuration_applied' ORDER BY id DESC LIMIT 20"
        )
        return [{"id": row["id"], "created_at": row["created_at"], **json.loads(row["detail"])} for row in rows]


def scanner_rows():
    return sorted(
        [
            {"symbol": symbol, "name": ASSETS[symbol][0], "sector": ASSETS[symbol][1], **quote,
             "momentum_score": momentum_score(quote)}
            for symbol, quote in INSTRUMENTS.items()
        ],
        key=lambda row: (row["momentum_score"], row["change_pct"]),
        reverse=True,
    )


def candles(symbol: str, interval: str) -> list[dict]:
    """Aggregate a single seeded illustrative session; never use it as broker evidence."""
    step = INTERVALS[interval]
    start = int(datetime(2026, 12, 4, 3, 45, tzinfo=timezone.utc).timestamp())
    quote = INSTRUMENTS[symbol]
    close = quote["price"]
    opening = close / (1 + quote["change_pct"] / 100)
    rng = random.Random(symbol)
    offsets = [0.]
    for _ in range(374):
        offsets.append(offsets[-1] + rng.gauss(0, close * .00075))
    raw = []
    previous = opening
    for index, noise in enumerate(offsets):
        progress = index / (len(offsets) - 1)
        current = opening + (close - opening) * progress + noise - offsets[-1] * progress
        wick = rng.uniform(.00008, .00055) * close
        raw.append({"time": start + index * 60, "open": previous, "high": max(previous, current) + wick,
                    "low": min(previous, current) - wick, "close": current, "volume": rng.randint(500, 7500)})
        previous = current
    result = []
    for index in range(0, len(raw), step):
        group = raw[index:index + step]
        result.append({
            "time": group[0]["time"],
            "open": round(group[0]["open"], 2),
            "high": round(max(item["high"] for item in group), 2),
            "low": round(min(item["low"] for item in group), 2),
            "close": round(group[-1]["close"], 2),
            "volume": sum(item["volume"] for item in group),
        })
    return result


def disk_status(store: Store) -> dict:
    path = Path(store.path).resolve()
    with store.connect() as conn:
        conn.execute("SELECT 1 FROM settings LIMIT 1").fetchone()
    usage = shutil.disk_usage(path.parent)
    return {"database": "Connected", "database_bytes": path.stat().st_size,
            "disk_free_bytes": usage.free, "checked_at": utcnow()}
