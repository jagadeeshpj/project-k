"""Persist observed prices and elapsed time along a candidate's execution path."""

from math import isfinite
from time import time

from backend.lifecycle import paise

SCHEMA = """
CREATE TABLE IF NOT EXISTS opportunity_price_trace (
    opportunity_id TEXT NOT NULL REFERENCES opportunity_records(id), stage TEXT NOT NULL,
    recorded_at REAL NOT NULL, market_at REAL, price_paise INTEGER, bid_paise INTEGER, ask_paise INTEGER, source TEXT,
    PRIMARY KEY(opportunity_id,stage)
);
"""


def record_stage(conn, identifier, stage, quote=None, *, recorded_at=None):
    quote = quote or {}

    def valid_price(field):
        value = quote.get(field)
        return paise(value) if isinstance(value, (int, float)) and isfinite(value) and value > 0 else None

    conn.execute("""INSERT OR IGNORE INTO opportunity_price_trace
        SELECT id,?,?,?,?,?,?,? FROM opportunity_records WHERE id=?""",
                 (stage, time() if recorded_at is None else recorded_at, quote.get("trade_time"), valid_price("price"),
                  valid_price("bid"), valid_price("ask"), quote.get("source"), identifier))


def managed_candidate(conn, symbol):
    row = conn.execute("""SELECT r.id FROM execution_intents i JOIN orders o ON o.id=i.order_id
        JOIN paper_entry_policies p ON p.order_id=o.id JOIN managed_positions m ON m.symbol=o.symbol
        LEFT JOIN paper_rotations t ON t.entry_order=o.id
        JOIN opportunity_records r ON r.id=COALESCE(t.candidate,i.id) WHERE o.symbol=? ORDER BY o.id DESC LIMIT 1""", (symbol,)).fetchone()
    return row[0] if row else None


def timeline(conn, identifier):
    stages = [dict(row) for row in conn.execute("""SELECT stage,recorded_at,market_at,price_paise,bid_paise,ask_paise,source
        FROM opportunity_price_trace WHERE opportunity_id=? ORDER BY recorded_at,rowid""", (identifier,))]
    previous = None
    for item in stages:
        item["elapsed_ms"] = round((item["recorded_at"] - previous["recorded_at"]) * 1000) if previous else None
        item["observed_price_change_paise"] = (item["price_paise"] - previous["price_paise"]
                                                if previous and item["price_paise"] is not None and previous["price_paise"] is not None
                                                else None)
        item["spread_paise"] = item["ask_paise"] - item["bid_paise"] if item["ask_paise"] is not None and item["bid_paise"] is not None else None
        previous = item
    return stages
