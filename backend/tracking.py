"""Persistent tracked instruments (additive table, created on the first write only)."""
import re
import sqlite3
from datetime import datetime, timezone

SCHEMA = """CREATE TABLE IF NOT EXISTS tracked_instruments (
    symbol TEXT PRIMARY KEY, reason TEXT NOT NULL CHECK(length(trim(reason))>0),
    source TEXT NOT NULL DEFAULT 'radar', added_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'TRACKING')"""
SYMBOL = re.compile(r"(?:BSE:)?[A-Z0-9][A-Z0-9.&_-]{0,48}")  # same shape as lifecycle.UNIVERSE_SYMBOL


def ensure(conn: sqlite3.Connection) -> None:
    conn.execute(SCHEMA)


def list_tracked(conn):
    try:  # GET never creates the table; a missing one means nothing is tracked yet
        return [dict(r) for r in conn.execute("SELECT * FROM tracked_instruments ORDER BY added_at DESC, symbol")]
    except sqlite3.OperationalError:
        return []


def track(conn, symbol: str, reason: str, source: str = "radar") -> dict:
    symbol, reason = symbol.strip().upper(), reason.strip()
    if not SYMBOL.fullmatch(symbol):
        raise ValueError("Enter a valid exchange symbol")
    if not reason:
        raise ValueError("A reason is required to track a stock")
    ensure(conn)
    conn.execute("""INSERT INTO tracked_instruments(symbol,reason,source,added_at) VALUES (?,?,?,?)
                    ON CONFLICT(symbol) DO UPDATE SET reason=excluded.reason,status='TRACKING'""",
                 (symbol, reason, source, datetime.now(timezone.utc).isoformat(timespec="seconds")))
    return dict(conn.execute("SELECT * FROM tracked_instruments WHERE symbol=?", (symbol,)).fetchone())


def untrack(conn, symbol: str) -> bool:
    try:
        return conn.execute("DELETE FROM tracked_instruments WHERE symbol=?", (symbol.strip().upper(),)).rowcount > 0
    except sqlite3.OperationalError:
        return False
