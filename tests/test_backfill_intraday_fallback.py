"""Tests for intraday-endpoint fallback and EOD 1d OHLCV synthesis in backfill_trading_day_bars."""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path

import pytest

from backend import core
from backend.lifecycle import IST
from backend.upstox import MarketSettings, store_settings
from scripts import backfill_trading_day_bars


def _dt(d: date, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, second, tzinfo=IST)


def _ts(d: date, hour: int, minute: int) -> int:
    return int(_dt(d, hour, minute).timestamp())


def _seed_symbol_for_day(db_path: Path, symbol: str, trade_day: date) -> core.Store:
    store = core.Store(str(db_path))
    store_settings(store, MarketSettings(enabled=True))
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO orders(symbol, side, quantity, price, fee, status, created_at, trading_day) VALUES (?,?,?,?,?,?,?,?)",
            (symbol, "BUY", 1, 100.0, 0.5, "FILLED", f"{trade_day.isoformat()}T05:00:00+00:00", trade_day.isoformat()),
        )
    return store


class _FallbackFakeMarket:
    def __init__(self, *, historical_by_iv=None, intraday_5m=None):
        self._historical_by_iv = historical_by_iv or {}
        self._intraday_5m = intraday_5m or []
        self.calls: list[tuple[str, str, date | None, date | None]] = []

    def status(self, settings):
        return {"token_status": "VALID"}

    def symbol_key(self, settings, symbol):
        return f"NSE_EQ|{symbol}"

    def candles(self, settings, symbol, interval, start, end):
        self.calls.append((symbol, interval, start, end))
        if start is None and end is None and interval == "5m":
            return list(self._intraday_5m)
        return list(self._historical_by_iv.get(interval, []))


def test_post_close_fallback_synthesizes_1d_and_is_idempotent(tmp_path: Path):
    db = tmp_path / "test.db"
    today = date(2026, 12, 29)
    store = _seed_symbol_for_day(db, "RELIANCE", today)

    # Unsorted on purpose to ensure synthesis sorts by timestamp for open/close.
    bars_intraday = [
        {"time": _ts(today, 15, 25), "open": 103.0, "high": 104.5, "low": 102.0, "close": 104.0, "volume": 300},
        {"time": _ts(today, 9, 15), "open": 100.0, "high": 102.0, "low": 99.5, "close": 101.0, "volume": 100},
        {"time": _ts(today, 12, 0), "open": 101.0, "high": 106.0, "low": 98.0, "close": 103.0, "volume": 200},
    ]
    market = _FallbackFakeMarket(historical_by_iv={"5m": [], "1d": []}, intraday_5m=bars_intraday)
    now_post_close = _dt(today, 15, 35)

    # Pass ("1d", "5m") to also verify "5m" runs before "1d" and avoids duplicate intraday fetch.
    first = backfill_trading_day_bars.run_backfill(
        db_path=str(db),
        target_date=today,
        limit=10,
        intervals=("1d", "5m"),
        market=market,
        now_fn=lambda: now_post_close,
    )

    assert first["symbols_attempted"] == 1
    assert first["bars_inserted"] == 4
    assert first["by_interval"] == {"1d": 1, "5m": 3}
    assert first["fallback_5m_symbols"] == 1
    assert first["synthesized_1d_bars"] == 1
    assert first["errors"] == []

    # Exactly one intraday 5m call (reused cached_5m for 1d synthesis), and 5m ran before 1d.
    assert market.calls == [
        ("RELIANCE", "5m", today, today),
        ("RELIANCE", "5m", None, None),
        ("RELIANCE", "1d", today, today),
    ]

    with store.connect() as conn:
        rows_5m = conn.execute(
            "SELECT time, open, high, low, close, volume FROM candle_cache_bars "
            "WHERE instrument_key='NSE_EQ|RELIANCE' AND interval='5m' ORDER BY time"
        ).fetchall()
        rows_1d = conn.execute(
            "SELECT time, trade_date, open, high, low, close, volume FROM candle_cache_bars "
            "WHERE instrument_key='NSE_EQ|RELIANCE' AND interval='1d'"
        ).fetchall()

    assert len(rows_5m) == 3
    assert len(rows_1d) == 1
    expected_midnight_ts = int(datetime.combine(today, dt_time.min, tzinfo=IST).timestamp())
    bar_1d = rows_1d[0]
    assert bar_1d["time"] == expected_midnight_ts
    assert bar_1d["trade_date"] == today.isoformat()
    assert bar_1d["open"] == pytest.approx(100.0)
    assert bar_1d["high"] == pytest.approx(106.0)
    assert bar_1d["low"] == pytest.approx(98.0)
    assert bar_1d["close"] == pytest.approx(104.0)
    assert bar_1d["volume"] == 600

    # Second run is idempotent (INSERT OR IGNORE adds 0 rows).
    second = backfill_trading_day_bars.run_backfill(
        db_path=str(db),
        target_date=today,
        limit=10,
        intervals=("5m", "1d"),
        market=market,
        now_fn=lambda: now_post_close,
    )
    assert second["bars_inserted"] == 0
    assert second["by_interval"] == {"5m": 0, "1d": 0}


def test_during_market_hours_excludes_in_progress_5m_and_skips_1d_synthesis(tmp_path: Path):
    db = tmp_path / "test.db"
    today = date(2026, 12, 29)
    store = _seed_symbol_for_day(db, "TCS", today)

    # At 10:12:30 IST:
    # - 10:05 bar ends at 10:10 <= 10:12:30 (completed -> KEEP)
    # - 10:10 bar ends at 10:15 > 10:12:30 (in progress -> EXCLUDE)
    now_intraday = _dt(today, 10, 12, 30)
    bars_intraday = [
        {"time": _ts(today, 10, 0), "open": 200.0, "high": 202.0, "low": 199.0, "close": 201.0, "volume": 100},
        {"time": _ts(today, 10, 5), "open": 201.0, "high": 203.0, "low": 200.0, "close": 202.0, "volume": 150},
        {"time": _ts(today, 10, 10), "open": 202.0, "high": 210.0, "low": 190.0, "close": 209.0, "volume": 999},
    ]
    market = _FallbackFakeMarket(historical_by_iv={"5m": [], "1d": []}, intraday_5m=bars_intraday)

    summary = backfill_trading_day_bars.run_backfill(
        db_path=str(db),
        target_date=today,
        limit=10,
        intervals=("5m", "1d"),
        market=market,
        now_fn=lambda: now_intraday,
    )

    assert summary["bars_inserted"] == 2
    assert summary["by_interval"] == {"5m": 2, "1d": 0}
    assert summary["fallback_5m_symbols"] == 1
    assert summary["synthesized_1d_bars"] == 0

    with store.connect() as conn:
        times_5m = [
            r[0]
            for r in conn.execute(
                "SELECT time FROM candle_cache_bars WHERE instrument_key='NSE_EQ|TCS' AND interval='5m' ORDER BY time"
            ).fetchall()
        ]
        count_1d = conn.execute(
            "SELECT COUNT(*) FROM candle_cache_bars WHERE instrument_key='NSE_EQ|TCS' AND interval='1d'"
        ).fetchone()[0]

    assert times_5m == [_ts(today, 10, 0), _ts(today, 10, 5)]
    assert count_1d == 0


def test_past_date_never_calls_intraday_fallback(tmp_path: Path):
    db = tmp_path / "test.db"
    today = date(2026, 12, 29)
    past = today - timedelta(days=3)
    store = _seed_symbol_for_day(db, "INFY", past)

    stale_today_bars = [
        {"time": _ts(today, 9, 15), "open": 500.0, "high": 505.0, "low": 495.0, "close": 502.0, "volume": 400},
    ]
    market = _FallbackFakeMarket(historical_by_iv={"5m": [], "1d": []}, intraday_5m=stale_today_bars)

    summary = backfill_trading_day_bars.run_backfill(
        db_path=str(db),
        target_date=past,
        limit=10,
        intervals=("5m", "1d"),
        market=market,
        now_fn=lambda: _dt(today, 16, 0),
    )

    assert summary["bars_inserted"] == 0
    assert summary["fallback_5m_symbols"] == 0
    assert summary["synthesized_1d_bars"] == 0
    assert all(start is not None and end is not None for _, _, start, end in market.calls)
    assert market.calls == [
        ("INFY", "5m", past, past),
        ("INFY", "1d", past, past),
    ]

    with store.connect() as conn:
        bar_count = conn.execute("SELECT COUNT(*) FROM candle_cache_bars").fetchone()[0]
    assert bar_count == 0


def test_filters_out_wrong_date_bars_from_intraday_and_historical(tmp_path: Path):
    db = tmp_path / "test.db"
    today = date(2026, 12, 29)
    yesterday = today - timedelta(days=1)
    store = _seed_symbol_for_day(db, "HDFCBANK", today)

    intraday_mixed = [
        {"time": _ts(yesterday, 15, 25), "open": 1000.0, "high": 1010.0, "low": 990.0, "close": 1005.0, "volume": 500},
        {"time": _ts(today, 9, 15), "open": 1010.0, "high": 1015.0, "low": 1005.0, "close": 1012.0, "volume": 120},
        {"time": _ts(today, 9, 20), "open": 1012.0, "high": 1020.0, "low": 1010.0, "close": 1018.0, "volume": 180},
    ]
    # Also return a stale previous-day 1d bar from historical to verify it is filtered out.
    stale_1d = [
        {"time": _ts(yesterday, 0, 0), "open": 990.0, "high": 1010.0, "low": 985.0, "close": 1005.0, "volume": 9000},
    ]
    market = _FallbackFakeMarket(historical_by_iv={"5m": [], "1d": stale_1d}, intraday_5m=intraday_mixed)

    summary = backfill_trading_day_bars.run_backfill(
        db_path=str(db),
        target_date=today,
        limit=10,
        intervals=("5m", "1d"),
        market=market,
        now_fn=lambda: _dt(today, 15, 45),
    )

    assert summary["bars_inserted"] == 3
    assert summary["by_interval"] == {"5m": 2, "1d": 1}
    assert summary["fallback_5m_symbols"] == 1
    assert summary["synthesized_1d_bars"] == 1

    with store.connect() as conn:
        dates = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT trade_date FROM candle_cache_bars WHERE instrument_key='NSE_EQ|HDFCBANK'"
            ).fetchall()
        ]
        bar_1d = conn.execute(
            "SELECT open, high, low, close, volume FROM candle_cache_bars "
            "WHERE instrument_key='NSE_EQ|HDFCBANK' AND interval='1d'"
        ).fetchone()

    assert dates == [today.isoformat()]
    assert bar_1d["open"] == pytest.approx(1010.0)
    assert bar_1d["high"] == pytest.approx(1020.0)
    assert bar_1d["low"] == pytest.approx(1005.0)
    assert bar_1d["close"] == pytest.approx(1018.0)
    assert bar_1d["volume"] == 300


def test_1d_only_synthesizes_from_cached_5m_db_rows_without_api_call(tmp_path: Path):
    db = tmp_path / "test.db"
    today = date(2026, 12, 29)
    store = _seed_symbol_for_day(db, "SBIN", today)
    with store.connect() as conn:
        backfill_trading_day_bars._insert_bars_ignore(
            conn,
            "NSE_EQ|SBIN",
            "5m",
            [
                {"time": _ts(today, 9, 15), "open": 800.0, "high": 805.0, "low": 798.0, "close": 804.0, "volume": 100},
                {"time": _ts(today, 15, 25), "open": 804.0, "high": 812.0, "low": 803.0, "close": 810.0, "volume": 250},
            ],
        )

    market = _FallbackFakeMarket(historical_by_iv={"1d": []}, intraday_5m=[])
    summary = backfill_trading_day_bars.run_backfill(
        db_path=str(db),
        target_date=today,
        limit=10,
        intervals=("1d",),
        market=market,
        now_fn=lambda: _dt(today, 15, 40),
    )

    assert summary["bars_inserted"] == 1
    assert summary["synthesized_1d_bars"] == 1
    assert market.calls == [("SBIN", "1d", today, today)]

    with store.connect() as conn:
        bar_1d = conn.execute(
            "SELECT open, high, low, close, volume FROM candle_cache_bars "
            "WHERE instrument_key='NSE_EQ|SBIN' AND interval='1d'"
        ).fetchone()
    assert (bar_1d["open"], bar_1d["high"], bar_1d["low"], bar_1d["close"], bar_1d["volume"]) == (
        800.0,
        812.0,
        798.0,
        810.0,
        350,
    )
