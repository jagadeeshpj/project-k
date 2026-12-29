"""Unit tests for cumulative TOD RVOL, ADV20 lookup, priority chain, and standalone quarterly fallback."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
import pytest

from backend import engine as engine_module
from backend.ai_providers import Providers
from backend.candle_cache import SCHEMA as CANDLE_CACHE_SCHEMA
from backend.core import Store
from backend.engine import CriticalReview, Engine
from backend.external_evidence import cloud_bundle
from backend.investor_gate import evaluate_gate
from backend.lifecycle import IST
from backend.quant_features import intraday_cum_volume_fraction, load_adv20_daily
from backend.upstox import UpstoxMarket


def _ts_ist(d: date, hh: int, mm: int) -> int:
    return int(datetime(d.year, d.month, d.day, hh, mm, tzinfo=IST).timestamp())


def _prior_weekdays(before: date, count: int) -> list[date]:
    days: list[date] = []
    cur = before - timedelta(days=1)
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    return days


def _ensure_candle_cache(store: Store) -> None:
    with store.connect() as conn:
        conn.executescript(CANDLE_CACHE_SCHEMA)


def _seed_daily_adv(store: Store, key: str, before: date, volume: int, count: int = 20) -> None:
    _ensure_candle_cache(store)
    days = _prior_weekdays(before, count)
    with store.connect() as conn:
        conn.executemany(
            """
            INSERT INTO candle_cache_bars(instrument_key, interval, time, trade_date, open, high, low, close, volume)
            VALUES(?, '1d', ?, ?, 100.0, 102.0, 99.0, 101.0, ?)
            """,
            [(key, _ts_ist(d, 9, 15), d.isoformat(), int(volume)) for d in days],
        )


def _seed_5m_history(store: Store, key: str, before: date, slot_vol: int, sessions: int = 12) -> None:
    _ensure_candle_cache(store)
    rows = []
    for d in _prior_weekdays(before, sessions):
        start = _ts_ist(d, 9, 15)
        for i in range(75):
            ts = start + i * 300
            rows.append((key, "5m", ts, d.isoformat(), 100.0, 101.0, 99.0, 100.5, int(slot_vol)))
    with store.connect() as conn:
        conn.executemany(
            """
            INSERT INTO candle_cache_bars(instrument_key, interval, time, trade_date, open, high, low, close, volume)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def _make_intraday_bars_ending_1100(day: date, *, prev_bar_vol: int, last_bar_vol: int, count: int = 8) -> list[dict]:
    """Completed 5m bars ending at 11:00 IST (last bar starts at 10:55 IST)."""
    last_start = _ts_ist(day, 10, 55)
    bars = []
    for i in range(count - 1, 0, -1):
        bars.append({"time": last_start - i * 300, "open": 100.0, "high": 101.0, "low": 99.5, "close": 100.5, "volume": prev_bar_vol})
    bars.append({"time": last_start, "open": 100.5, "high": 101.5, "low": 100.0, "close": 101.0, "volume": last_bar_vol})
    return bars


def _quarterly_income_payload(period_label: str = "Sep 2026", revenue: float = 500.0, op_profit: float = 120.0, net_profit: float = 80.0) -> dict:
    return {
        "units_in": "crore",
        "income_statement": [
            {"category": "revenue", "history": [{"period": period_label, "value": revenue}]},
            {"category": "operating_profit", "history": [{"period": period_label, "value": op_profit}]},
            {"category": "net_profit", "history": [{"period": period_label, "value": net_profit}]},
        ],
    }


def _make_engine_with_stub_feed(monkeypatch, *, key: str, bars: list[dict], now_epoch: int, get_handler):
    monkeypatch.setattr(engine_module, "time", lambda: now_epoch)
    feed = UpstoxMarket()
    monkeypatch.setattr(feed, "symbol_key", lambda *_: key)
    monkeypatch.setattr(feed, "candles", lambda *args, **kwargs: bars)
    monkeypatch.setattr(feed, "get", get_handler)
    return Engine(feed, Providers())


def test_intraday_cum_volume_fraction_curve_and_clamps():
    d = date(2026, 12, 28)
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 8, 50, tzinfo=IST)) == 0.03
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST)) == 0.03
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 10, 0, tzinfo=IST)) == pytest.approx(0.24)
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 11, 0, tzinfo=IST)) == pytest.approx(0.36)
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 11, 30, tzinfo=IST)) == pytest.approx(0.42)
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 14, 30, tzinfo=IST)) == pytest.approx(0.72)
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST)) == 1.0
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 16, 0, tzinfo=IST)) == 1.0
    # UTC 05:30 == IST 11:00
    assert intraday_cum_volume_fraction(datetime(d.year, d.month, d.day, 5, 30, tzinfo=UTC)) == pytest.approx(0.36)


def test_load_adv20_daily_filters_zero_volume_and_future_dates(tmp_path):
    store = Store(tmp_path / "adv.db")
    _ensure_candle_cache(store)
    key = "NSE_EQ|INE000000001"
    today = date(2026, 12, 28)
    days = _prior_weekdays(today, 25)
    rows = []
    # 20 valid most-recent days with volume=1_000_000
    for d in days[:20]:
        rows.append((key, "1d", _ts_ist(d, 9, 15), d.isoformat(), 1_000_000))
    # Older days with huge volume (must be excluded by LIMIT 20)
    for d in days[20:]:
        rows.append((key, "1d", _ts_ist(d, 9, 15), d.isoformat(), 9_000_000))
    # Same-day & zero-volume rows (must be excluded)
    rows.append((key, "1d", _ts_ist(today, 9, 15), today.isoformat(), 50_000_000))
    rows.append((key, "1d", _ts_ist(today + timedelta(days=1), 9, 15), (today + timedelta(days=1)).isoformat(), 80_000_000))
    rows.append((key, "1d", _ts_ist(days[0], 10, 0), days[0].isoformat(), 0))
    with store.connect() as conn:
        conn.executemany(
            """
            INSERT INTO candle_cache_bars(instrument_key, interval, time, trade_date, open, high, low, close, volume)
            VALUES(?, ?, ?, ?, 100.0, 102.0, 99.0, 101.0, ?)
            """,
            rows,
        )
    assert load_adv20_daily(store, key, before_date=today) == pytest.approx(1_000_000.0)

    # Fewer than min_days -> None
    sparse_key = "NSE_EQ|INE000000002"
    _seed_daily_adv(store, sparse_key, today, 500_000, count=4)
    assert load_adv20_daily(store, sparse_key, before_date=today, min_days=5) is None


def test_olaelec_and_emamiltd_rvol_cum_tod(tmp_path, monkeypatch):
    today = date(2026, 12, 28)
    now_epoch = _ts_ist(today, 11, 1)

    # OLAELEC: 150.5M cum vol, 135.9M ADV20 at 11:00 IST -> ~3.08x (NOT 0.115x)
    store_ola = Store(tmp_path / "ola.db")
    key_ola = "NSE_EQ|INE0LXG01040"
    _seed_daily_adv(store_ola, key_ola, today, 135_900_000, count=20)
    # prev_bar_vol=1_000_000, last_bar_vol=115_000 => bar_rvol = 0.115
    bars_ola = _make_intraday_bars_ending_1100(today, prev_bar_vol=1_000_000, last_bar_vol=115_000)
    eng_ola = _make_engine_with_stub_feed(monkeypatch, key=key_ola, bars=bars_ola, now_epoch=now_epoch, get_handler=lambda *a, **kw: {})
    res_ola = asyncio.run(eng_ola.evidence(store_ola, {"symbol": "OLAELEC", "price": 101.0, "volume": 150_500_000}))
    ind_ola = res_ola["evidence"]["market"]["indicators"]
    assert ind_ola["bar_rvol"] == pytest.approx(0.115)
    assert ind_ola["rvol_tod"] == "MISSING"
    assert ind_ola["today_cum_volume"] == pytest.approx(150_500_000.0)
    assert ind_ola["adv20_daily"] == pytest.approx(135_900_000.0)
    assert ind_ola["rvol_cum_tod"] == pytest.approx(3.076, abs=0.01)
    assert ind_ola["relative_volume"] == pytest.approx(3.076, abs=0.01)

    # EMAMILTD: 8.24M cum vol, 385k ADV20 at 11:00 IST -> > 20x (NOT 0.348x)
    store_em = Store(tmp_path / "emami.db")
    key_em = "NSE_EQ|INE548C01032"
    _seed_daily_adv(store_em, key_em, today, 385_000, count=20)
    bars_em = _make_intraday_bars_ending_1100(today, prev_bar_vol=100_000, last_bar_vol=34_800)
    eng_em = _make_engine_with_stub_feed(monkeypatch, key=key_em, bars=bars_em, now_epoch=now_epoch, get_handler=lambda *a, **kw: {})
    res_em = asyncio.run(eng_em.evidence(store_em, {"symbol": "EMAMILTD", "price": 101.0, "volume": 8_240_000}))
    ind_em = res_em["evidence"]["market"]["indicators"]
    assert ind_em["bar_rvol"] == pytest.approx(0.348)
    assert ind_em["rvol_cum_tod"] > 20.0
    assert ind_em["relative_volume"] == ind_em["rvol_cum_tod"]


def test_rvol_priority_rvol_tod_then_cum_tod_then_bar_rvol(tmp_path, monkeypatch):
    today = date(2026, 12, 28)
    now_epoch = _ts_ist(today, 11, 1)

    # 1) >= 10 sessions -> rvol_tod wins over rvol_cum_tod and bar_rvol
    store1 = Store(tmp_path / "p1.db")
    key1 = "NSE_EQ|INE111111111"
    _seed_daily_adv(store1, key1, today, 1_000_000, count=20)
    _seed_5m_history(store1, key1, today, slot_vol=50_000, sessions=12)
    bars1 = _make_intraday_bars_ending_1100(today, prev_bar_vol=100_000, last_bar_vol=125_000)
    eng1 = _make_engine_with_stub_feed(monkeypatch, key=key1, bars=bars1, now_epoch=now_epoch, get_handler=lambda *a, **kw: {})
    ind1 = asyncio.run(eng1.evidence(store1, {"symbol": "TEST1", "price": 101.0, "volume": 2_000_000}))["evidence"]["market"]["indicators"]
    assert ind1["rvol_tod"] == pytest.approx(2.5)
    assert ind1["rvol_cum_tod"] is not None
    assert ind1["bar_rvol"] == pytest.approx(1.25)
    assert ind1["relative_volume"] == ind1["rvol_tod"]

    # 2) No adv20_daily and < 10 sessions -> falls back to bar_rvol
    store2 = Store(tmp_path / "p2.db")
    key2 = "NSE_EQ|INE222222222"
    bars2 = _make_intraday_bars_ending_1100(today, prev_bar_vol=100_000, last_bar_vol=40_000)
    eng2 = _make_engine_with_stub_feed(monkeypatch, key=key2, bars=bars2, now_epoch=now_epoch, get_handler=lambda *a, **kw: {})
    ind2 = asyncio.run(eng2.evidence(store2, {"symbol": "TEST2", "price": 101.0, "volume": 1_000_000}))["evidence"]["market"]["indicators"]
    assert ind2["rvol_tod"] == "MISSING"
    assert ind2["adv20_daily"] is None
    assert ind2["rvol_cum_tod"] is None
    assert ind2["bar_rvol"] == pytest.approx(0.4)
    assert ind2["relative_volume"] == pytest.approx(0.4)


def test_cloud_bundle_exposes_new_rvol_fields():
    raw = {
        "symbol": "OLAELEC",
        "evidence": {
            "market": {
                "indicators": {
                    "return_pct": 1.2,
                    "bar_volatility_pct": 0.4,
                    "relative_volume": 3.076,
                    "completed_bars": 21,
                    "today_cum_volume": 150_500_000.0,
                    "adv20_daily": 135_900_000.0,
                    "rvol_cum_tod": 3.076,
                    "bar_rvol": 0.115,
                    "rvol_tod": "MISSING",
                    "rvol_tod_sessions": 0,
                }
            }
        },
    }
    projected = cloud_bundle(raw)
    market = projected["evidence"]["market"]
    assert market["today_cum_volume"] == 150_500_000.0
    assert market["adv20_daily"] == 135_900_000.0
    assert market["rvol_cum_tod"] == 3.076
    assert market["bar_rvol"] == 0.115
    assert market["relative_volume"] == 3.076


def test_standalone_quarterly_fallback_and_investor_gate(tmp_path, monkeypatch):
    store = Store(tmp_path / "fallback.db")
    today = date(2026, 12, 28)
    now_epoch = _ts_ist(today, 11, 1)
    key = "NSE_EQ|INE333333333"
    bars = _make_intraday_bars_ending_1100(today, prev_bar_vol=10_000, last_bar_vol=15_000)
    calls = []

    def fake_get(_config, path, params=None):
        calls.append((path, params))
        if path.endswith("/income-statement") and (params or {}).get("time_period") == "quarterly":
            if params.get("type") == "consolidated":
                return {"units_in": "crore", "income_statement": []}
            if params.get("type") == "standalone":
                return _quarterly_income_payload("Sep 2026", revenue=800.0, op_profit=160.0, net_profit=110.0)
        if path.endswith("/key-ratios"):
            return [{"name": "P/E", "company_value": "20.5"}]
        return {}

    eng = _make_engine_with_stub_feed(monkeypatch, key=key, bars=bars, now_epoch=now_epoch, get_handler=fake_get)
    result = asyncio.run(eng.evidence(store, {"symbol": "SOLO", "price": 101.0}))
    earnings = result["investor_analysis"]["earnings"]
    assert earnings["statement_type"] == "standalone"
    assert earnings["data_state"] == "FRESH"
    assert earnings["reporting_period_end"] == "2026-09-30"
    assert earnings["latest"]["revenue_cr"] == 800.0
    assert "earnings" not in result["issues"]
    assert any(
        (p or {}).get("type") == "standalone" and (p or {}).get("time_period") == "quarterly" and (p or {}).get("fs") == "true"
        for _, p in calls
    )
    # Cached under the standalone key
    with store.connect() as conn:
        cached_row = conn.execute(
            "SELECT 1 FROM research_cache WHERE key=?",
            ("financial:INE333333333:income-statement:quarterly:standalone",),
        ).fetchone()
    assert cached_row is not None

    # Investor Gate passes when standalone earnings are fresh and Critical Review approves cleanly
    review = CriticalReview(
        decision="APPROVE",
        evidence=["market", "fundamental"],
        rationale="Fresh standalone quarterly earnings with clean margins.",
        limitations="Standalone used because consolidated quarterly unavailable.",
        objections=[],
        objections_checked=["Checked standalone fallback freshness and profitability."],
        unresolved_risks=[],
        flag_reviews=[],
    )
    gate = evaluate_gate(
        {**result["investor_analysis"], "earnings_view": earnings},
        review,
        {"market", "fundamental"},
        stale_after_days=135,
    )
    assert gate["verdict"] == "PASS"
    assert gate["data_state"] == "FRESH"


def test_consolidated_non_empty_does_not_call_standalone(tmp_path, monkeypatch):
    store = Store(tmp_path / "consol.db")
    today = date(2026, 12, 28)
    now_epoch = _ts_ist(today, 11, 1)
    key = "NSE_EQ|INE444444444"
    bars = _make_intraday_bars_ending_1100(today, prev_bar_vol=10_000, last_bar_vol=15_000)
    calls = []

    def fake_get(_config, path, params=None):
        calls.append((path, params))
        if path.endswith("/income-statement") and (params or {}).get("time_period") == "quarterly":
            if params.get("type") == "consolidated":
                return _quarterly_income_payload("Sep 2026", revenue=1200.0, op_profit=240.0, net_profit=150.0)
        return {}

    eng = _make_engine_with_stub_feed(monkeypatch, key=key, bars=bars, now_epoch=now_epoch, get_handler=fake_get)
    result = asyncio.run(eng.evidence(store, {"symbol": "CONSOL", "price": 101.0}))
    earnings = result["investor_analysis"]["earnings"]
    assert earnings["statement_type"] == "consolidated"
    assert earnings["data_state"] == "FRESH"
    assert not any((p or {}).get("type") == "standalone" for _, p in calls)
