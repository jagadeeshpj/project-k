"""Read-only CLI to backfill completed 5m/1d bars into candle_cache_bars for a trading day."""

from __future__ import annotations

import argparse
from datetime import date, datetime, time as dt_time
import json
import sqlite3
import sys
import time

from backend.core import Store
from backend.lifecycle import IST, day_key
from backend.upstox import MarketError, UpstoxMarket, load_settings


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def collect_symbols_for_day(
    conn: sqlite3.Connection,
    target_date: date,
    limit: int,
    *,
    universe: str = "referenced",
) -> list[str]:
    """Collect deduplicated symbols for backfill.

    universe='referenced': symbols referenced on target_date across opportunities, decisions, and orders.
    universe='stale-nse': active NSE symbols in discovery_catalog lacking a 1d bar on target_date in candle_cache_bars.
    """
    iso_day = target_date.isoformat()
    if universe == "stale-nse":
        if not _table_exists(conn, "discovery_catalog"):
            return []
        fresh_keys: set[str] = set()
        if _table_exists(conn, "candle_cache_bars"):
            fresh_keys = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT instrument_key FROM candle_cache_bars WHERE interval='1d' AND trade_date>=?",
                    (iso_day,),
                ).fetchall()
            }
        cols = _column_names(conn, "discovery_catalog")
        order_sql = "ORDER BY symbol"
        if "turnover" in cols:
            order_sql = "ORDER BY COALESCE(turnover, 0) DESC, symbol"
        seen_stale: dict[str, None] = {}
        for key, sym in conn.execute(
            f"SELECT instrument_key, symbol FROM discovery_catalog WHERE exchange='NSE' AND active=1 {order_sql}"
        ).fetchall():
            if not sym or key in fresh_keys:
                continue
            clean = str(sym).strip()
            if clean and clean not in seen_stale:
                seen_stale[clean] = None
                if len(seen_stale) >= max(0, int(limit)):
                    break
        return list(seen_stale.keys())

    start_ts = int(datetime.combine(target_date, dt_time.min, tzinfo=IST).timestamp())
    end_ts = start_ts + 86400
    seen: dict[str, None] = {}

    def add(sym: str | None) -> None:
        if sym and isinstance(sym, str):
            clean = sym.strip()
            if clean and clean not in seen:
                seen[clean] = None

    if _table_exists(conn, "opportunity_records"):
        for (sym,) in conn.execute(
            "SELECT symbol FROM opportunity_records WHERE discovered >= ? AND discovered < ? ORDER BY discovered",
            (start_ts, end_ts),
        ).fetchall():
            add(sym)

    if _table_exists(conn, "decisions"):
        for sym, created_at in conn.execute(
            "SELECT symbol, created_at FROM decisions ORDER BY id"
        ).fetchall():
            if not created_at:
                continue
            raw = str(created_at)
            if raw.startswith(iso_day):
                add(sym)
                continue
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is not None and dt.astimezone(IST).date() == target_date:
                    add(sym)
            except ValueError:
                pass

    if _table_exists(conn, "orders"):
        cols = _column_names(conn, "orders")
        if "trading_day" in cols:
            for (sym,) in conn.execute(
                "SELECT symbol FROM orders WHERE trading_day=? ORDER BY id",
                (iso_day,),
            ).fetchall():
                add(sym)
        else:
            for sym, created_at in conn.execute(
                "SELECT symbol, created_at FROM orders ORDER BY id"
            ).fetchall():
                if created_at and str(created_at).startswith(iso_day):
                    add(sym)

    return list(seen.keys())[: max(0, int(limit))]


def _ensure_candle_cache_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS candle_cache_bars (
               instrument_key TEXT NOT NULL,
               interval TEXT NOT NULL,
               time INTEGER NOT NULL,
               trade_date TEXT NOT NULL,
               open REAL NOT NULL,
               high REAL NOT NULL,
               low REAL NOT NULL,
               close REAL NOT NULL,
               volume INTEGER NOT NULL,
               PRIMARY KEY(instrument_key, interval, time)
           )"""
    )


def _insert_bars_ignore(
    conn: sqlite3.Connection,
    instrument_key: str,
    interval: str,
    rows: list[dict],
) -> int:
    """Insert bars into candle_cache_bars using INSERT OR IGNORE (never overwrites existing rows)."""
    if not rows:
        return 0
    _ensure_candle_cache_table(conn)
    inserted = 0
    for bar in rows:
        cur = conn.execute(
            """INSERT OR IGNORE INTO candle_cache_bars(
                   instrument_key, interval, time, trade_date, open, high, low, close, volume
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                instrument_key,
                interval,
                int(bar["time"]),
                day_key(int(bar["time"])),
                float(bar["open"]),
                float(bar["high"]),
                float(bar["low"]),
                float(bar["close"]),
                int(bar["volume"]),
            ),
        )
        inserted += max(0, cur.rowcount or 0)
    return inserted


def synthesize_daily_bar_from_5m(target_date: date, bars_5m: list[dict]) -> dict | None:
    """Synthesize a single 1d OHLCV bar for target_date from 5m bars."""
    iso_day = target_date.isoformat()
    day_bars = [b for b in bars_5m if day_key(int(b["time"])) == iso_day]
    if not day_bars:
        return None
    sorted_bars = sorted(day_bars, key=lambda b: int(b["time"]))
    return {
        "time": int(datetime.combine(target_date, dt_time.min, tzinfo=IST).timestamp()),
        "open": float(sorted_bars[0]["open"]),
        "high": max(float(b["high"]) for b in sorted_bars),
        "low": min(float(b["low"]) for b in sorted_bars),
        "close": float(sorted_bars[-1]["close"]),
        "volume": sum(int(b["volume"]) for b in sorted_bars),
    }


def _load_cached_5m_bars(conn: sqlite3.Connection, instrument_key: str, iso_day: str) -> list[dict]:
    if not _table_exists(conn, "candle_cache_bars"):
        return []
    rows = conn.execute(
        """SELECT time, open, high, low, close, volume
             FROM candle_cache_bars
            WHERE instrument_key=? AND interval='5m' AND trade_date=?
            ORDER BY time""",
        (instrument_key, iso_day),
    ).fetchall()
    return [
        {
            "time": int(r[0]),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": int(r[5]),
        }
        for r in rows
    ]


def _filter_completed_day_bars(rows: list[dict], iso_day: str, now_ts: int, bar_seconds: int = 300) -> list[dict]:
    return [
        b
        for b in rows
        if day_key(int(b["time"])) == iso_day and int(b["time"]) + bar_seconds <= now_ts
    ]


def run_backfill(
    *,
    db_path: str,
    target_date: date,
    limit: int = 200,
    intervals: tuple[str, ...] = ("5m", "1d"),
    universe: str = "referenced",
    market: UpstoxMarket | None = None,
    sleep_fn=time.sleep,
    now_fn=None,
) -> dict:
    """Run read-only Upstox historical backfill into candle_cache_bars (INSERT OR IGNORE only)."""
    store = Store(db_path)
    settings = load_settings(store)
    mkt = market or UpstoxMarket()
    status = mkt.status(settings)
    token_status = status.get("token_status", "UNKNOWN")

    now_dt = now_fn() if now_fn else datetime.now(IST)
    if now_dt.tzinfo is not None:
        now_dt = now_dt.astimezone(IST)
    today_ist = now_dt.date()
    now_ts = int(now_dt.timestamp())
    target_iso = target_date.isoformat()
    ordered_intervals = sorted(intervals, key=lambda x: 0 if x == "5m" else (1 if x == "1d" else 2))

    summary: dict = {
        "date": target_iso,
        "symbols_attempted": 0,
        "bars_inserted": 0,
        "by_interval": {iv: 0 for iv in intervals},
        "errors": [],
        "token_status": token_status,
        "fallback_5m_symbols": 0,
        "synthesized_1d_bars": 0,
    }

    if token_status in {"EXPIRED", "AUTH_FAILED"}:
        summary["errors"].append({"stage": "auth", "message": f"Upstox token status is {token_status}"})
        return summary

    if not settings.enabled:
        summary["errors"].append({"stage": "auth", "message": "Upstox is disconnected in settings"})
        return summary

    with store.connect() as conn:
        symbols = collect_symbols_for_day(conn, target_date, limit, universe=universe)

    for symbol in symbols:
        summary["symbols_attempted"] += 1
        try:
            key = mkt.symbol_key(settings, symbol)
        except MarketError as exc:
            summary["errors"].append({"symbol": symbol, "status": exc.status, "message": str(exc)})
            if exc.status in (401, 403):
                summary["token_status"] = "AUTH_FAILED"
                break
            continue

        cached_5m: list[dict] | None = None
        for iv in ordered_intervals:
            try:
                rows = mkt.candles(settings, symbol, iv, target_date, target_date)
                rows = [b for b in rows if day_key(int(b["time"])) == target_iso]

                if iv == "5m":
                    if not rows and target_date == today_ist:
                        intraday_rows = mkt.candles(settings, symbol, "5m", None, None)
                        completed_rows = _filter_completed_day_bars(intraday_rows, target_iso, now_ts, 300)
                        if completed_rows:
                            rows = completed_rows
                            cached_5m = rows
                            summary["fallback_5m_symbols"] += 1
                    elif rows:
                        completed_hist = _filter_completed_day_bars(rows, target_iso, now_ts, 300)
                        if completed_hist:
                            cached_5m = completed_hist

                elif iv == "1d":
                    if not rows and target_date == today_ist and now_dt.time() >= dt_time(15, 30):
                        bars_5m = cached_5m
                        if not bars_5m:
                            with store.connect() as conn:
                                bars_5m = _filter_completed_day_bars(
                                    _load_cached_5m_bars(conn, key, target_iso),
                                    target_iso,
                                    now_ts,
                                    300,
                                )
                        if not bars_5m:
                            intraday_rows = mkt.candles(settings, symbol, "5m", None, None)
                            bars_5m = _filter_completed_day_bars(intraday_rows, target_iso, now_ts, 300)
                        synth = synthesize_daily_bar_from_5m(target_date, bars_5m)
                        if synth is not None:
                            rows = [synth]
                            summary["synthesized_1d_bars"] += 1

                with store.connect() as conn:
                    added = _insert_bars_ignore(conn, key, iv, rows)
                summary["bars_inserted"] += added
                summary["by_interval"][iv] = summary["by_interval"].get(iv, 0) + added
            except MarketError as exc:
                summary["errors"].append({"symbol": symbol, "interval": iv, "status": exc.status, "message": str(exc)})
                if exc.status in (401, 403):
                    summary["token_status"] = "AUTH_FAILED"
                    return summary
                if exc.status == 429:
                    wait_s = min(max(1, int(exc.retry_after or 5)), 60)
                    sleep_fn(wait_s)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append({"symbol": symbol, "interval": iv, "message": str(exc)})

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill completed Upstox 5m/1d bars into candle_cache_bars.")
    parser.add_argument("--date", required=True, help="Trading day in YYYY-MM-DD format")
    parser.add_argument("--db", default="data/nexus.db", help="SQLite database path")
    parser.add_argument("--limit", type=int, default=200, help="Maximum number of symbols to backfill")
    parser.add_argument("--intervals", default="5m,1d", help="Comma-separated intervals (default: 5m,1d)")
    parser.add_argument("--universe", choices=("referenced", "stale-nse"), default="referenced", help="Symbol selection mode")
    args = parser.parse_args(argv)

    target_date = date.fromisoformat(args.date)
    intervals = tuple(part.strip() for part in args.intervals.split(",") if part.strip())
    result = run_backfill(
        db_path=args.db,
        target_date=target_date,
        limit=args.limit,
        intervals=intervals,
        universe=args.universe,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
