"""Real-money ledger, physically separate from the paper tables (no FKs either way).

Read-only for now: nothing here or anywhere else writes real_* while REAL trading is locked.
All money is integer paise.
"""
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS real_orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT, broker_order_id TEXT, plan_id TEXT,
  symbol TEXT NOT NULL, side TEXT NOT NULL CHECK (side IN ('BUY','SELL')), quantity INTEGER NOT NULL CHECK (quantity > 0),
  price_paise INTEGER NOT NULL, fee_paise INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
  request_id TEXT UNIQUE, detail TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_real_orders_broker ON real_orders(broker_order_id);
CREATE TABLE IF NOT EXISTS real_positions (
  symbol TEXT PRIMARY KEY, quantity INTEGER NOT NULL, average_price_paise INTEGER NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS real_fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT, real_order_id INTEGER NOT NULL REFERENCES real_orders(id),
  broker_order_id TEXT, broker_trade_id TEXT, quantity INTEGER NOT NULL CHECK (quantity > 0),
  price_paise INTEGER NOT NULL, fee_paise INTEGER NOT NULL DEFAULT 0, filled_at TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS real_cash_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, amount_paise INTEGER NOT NULL,
  real_order_id INTEGER REFERENCES real_orders(id), plan_id TEXT, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
)
"""
TABLES = ("real_orders", "real_positions", "real_fills", "real_cash_events")


def summary(conn: sqlite3.Connection) -> dict:
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
    return {"counts": counts, "cash_paise": conn.execute("SELECT COALESCE(SUM(amount_paise),0) FROM real_cash_events").fetchone()[0],
            "open_positions": counts["real_positions"]}


def orders(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM real_orders ORDER BY id")]


def cash_paise(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COALESCE(SUM(amount_paise),0) FROM real_cash_events").fetchone()[0]


def positions(conn: sqlite3.Connection) -> dict[str, dict]:
    return {r["symbol"]: dict(r) for r in conn.execute("SELECT symbol,quantity,average_price_paise FROM real_positions WHERE quantity>0")}


def fills(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("""SELECT o.symbol,o.side,f.quantity,f.price_paise,f.fee_paise,f.filled_at
                                            FROM real_fills f JOIN real_orders o ON o.id=f.real_order_id ORDER BY f.id""")]


def instrument_keys(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Market instrument keys per symbol from the order detail JSON (instrument_key, or exchange + isin)."""
    keys: dict[str, list[str]] = {}
    for symbol, detail in conn.execute("SELECT symbol,detail FROM real_orders ORDER BY id DESC"):
        try:
            d = json.loads(detail or "{}")
        except ValueError:
            continue
        key = d.get("instrument_key") or (f"{d['exchange']}_EQ|{d['isin']}" if d.get("exchange") and d.get("isin") else None)
        if key and key not in keys.setdefault(symbol, []):
            keys[symbol].append(key)
    return keys


def day_stats(conn: sqlite3.Connection, day: str) -> dict:
    """day is an IST 'YYYY-MM-DD'; daily P&L lives in backend.daily_loss. Filtered in SQL on the IST day's UTC bounds
    (an unparseable timestamp counts as today: fail closed)."""
    from datetime import datetime, timedelta

    from backend.lifecycle import IST

    start = datetime.fromisoformat(day).replace(tzinfo=IST).timestamp()
    end = (datetime.fromisoformat(day) + timedelta(days=1)).replace(tzinfo=IST).timestamp()
    return {"orders": conn.execute("""SELECT COUNT(*) FROM real_orders WHERE unixepoch(created_at) IS NULL
                                   OR (unixepoch(created_at) >= ? AND unixepoch(created_at) < ?)""",
                                   (int(start), int(end))).fetchone()[0]}
