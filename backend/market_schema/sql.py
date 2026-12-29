"""Additive SQLite Schema v18 DDL for effective-dated instruments and corporate actions."""
from __future__ import annotations

SCHEMA_V18 = """
CREATE TABLE IF NOT EXISTS market_instruments (
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    series TEXT NOT NULL DEFAULT 'EQ',
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    instrument_key TEXT NOT NULL,
    isin TEXT,
    name TEXT,
    tick_size_paise INTEGER NOT NULL DEFAULT 5 CHECK (tick_size_paise > 0),
    lot_size INTEGER NOT NULL DEFAULT 1 CHECK (lot_size > 0),
    segment TEXT,
    exchange_token TEXT,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    schema_version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (venue, symbol, series, effective_from)
);
CREATE INDEX IF NOT EXISTS idx_market_instruments_key
    ON market_instruments(instrument_key, effective_from DESC);
CREATE INDEX IF NOT EXISTS idx_market_instruments_isin
    ON market_instruments(isin, venue) WHERE isin IS NOT NULL;

CREATE TABLE IF NOT EXISTS corporate_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    series TEXT NOT NULL DEFAULT 'EQ',
    isin TEXT,
    action_type TEXT NOT NULL CHECK (action_type IN ('SPLIT', 'BONUS', 'DIVIDEND', 'RIGHTS', 'MERGER', 'DEMERGER', 'OTHER')),
    ex_date TEXT NOT NULL,
    record_date TEXT,
    ratio_num INTEGER,
    ratio_den INTEGER,
    cash_paise INTEGER,
    source TEXT,
    notes TEXT,
    schema_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE (venue, symbol, series, action_type, ex_date)
);
CREATE INDEX IF NOT EXISTS idx_corporate_actions_sym_date
    ON corporate_actions(venue, symbol, ex_date DESC);
"""
