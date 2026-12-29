"""Shared additive append-only point-in-time (PIT) snapshot store.

Does not bump SCHEMA_VERSION and never modifies existing UI read tables.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any

SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS pit_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        symbol TEXT NOT NULL,
        horizon TEXT,
        session_id TEXT,
        decision_id INTEGER,
        observed_at INTEGER NOT NULL,
        session_date TEXT,
        payload_hash TEXT,
        dedupe_key TEXT,
        payload TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pit_kind_sym_ts ON pit_snapshots(kind, symbol, observed_at)",
    "CREATE INDEX IF NOT EXISTS idx_pit_decision ON pit_snapshots(decision_id)",
)


def normalize_symbol(symbol: str | None) -> str:
    """Normalize an equity symbol by uppercasing and stripping leading NSE:/BSE: prefixes."""
    if not isinstance(symbol, str):
        return ""
    out = symbol.strip().upper()
    if out.startswith("NSE:"):
        return out[4:].strip()
    if out.startswith("BSE:"):
        return out[4:].strip()
    return out


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create pit_snapshots table and indexes without issuing an implicit COMMIT."""
    for stmt in SCHEMA_STATEMENTS:
        conn.execute(stmt)


def _canonical_payload(payload: dict[str, Any] | str) -> str:
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def record_snapshot(
    conn: sqlite3.Connection,
    kind: str,
    symbol: str,
    payload: dict[str, Any] | str,
    *,
    horizon: str | None = None,
    session_id: str | None = None,
    decision_id: int | None = None,
    observed_at: int | None = None,
    session_date: str | None = None,
    dedupe_key: str | None = None,
) -> int | None:
    """Append a PIT snapshot row, skipping unchanged duplicates when dedupe_key matches the latest hash.

    Returns the inserted row id, or None if skipped as an unchanged duplicate.
    """
    ensure_schema(conn)
    norm_symbol = normalize_symbol(symbol)
    body = _canonical_payload(payload)
    payload_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    ts = int(time.time()) if observed_at is None else int(observed_at)

    if dedupe_key is not None:
        row = conn.execute(
            """SELECT payload_hash FROM pit_snapshots
               WHERE kind=? AND symbol=? AND horizon IS ? AND dedupe_key=?
               ORDER BY id DESC LIMIT 1""",
            (kind, norm_symbol, horizon, dedupe_key),
        ).fetchone()
        if row is not None and row[0] == payload_hash:
            return None

    cur = conn.execute(
        """INSERT INTO pit_snapshots(
               kind, symbol, horizon, session_id, decision_id,
               observed_at, session_date, payload_hash, dedupe_key, payload
           ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (kind, norm_symbol, horizon, session_id, decision_id, ts, session_date, payload_hash, dedupe_key, body),
    )
    return cur.lastrowid
