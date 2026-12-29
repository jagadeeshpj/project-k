"""Regression tests for additive quant features, pre-admission gate skip, and regime smoothing."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import json
from time import time

import pytest

from backend.core import Store
from backend.engine import Engine, EngineConfig, save_engine
from backend.external_evidence import cloud_bundle
from backend.investor_gate import (
    PASS_TTL_SECONDS,
    preadmission_gate_check,
    record_verdict,
    require_investor_gate,
)
from backend.lifecycle import IST, SessionSettings, active_session, authorize
from backend.news_store import SCHEMA as NEWS_SCHEMA
from backend.quant_features import (
    compute_rvol_cum_tod,
    compute_volume_features,
    estimate_intraday_cum_curve,
    load_5m_slot_history,
    load_closed_holidays,
    load_session_calendar,
    smooth_regime_series,
)


def _ts(d: date, hh: int, mm: int) -> int:
    return int(datetime(d.year, d.month, d.day, hh, mm, tzinfo=IST).timestamp())


def _full_session_bars(d: date, *, target_slot=(10, 15), target_vol=100.0, other_vol=5000.0, bars_count=75) -> list[dict]:
    """Generate regular 5m bars starting 09:15 IST (75 bars = full NSE/BSE session)."""
    start = _ts(d, 9, 15)
    out = []
    for i in range(bars_count):
        ts = start + i * 300
        dt = datetime.fromtimestamp(ts, IST)
        vol = target_vol if (dt.hour, dt.minute) == target_slot else other_vol
        out.append({"time": ts, "volume": vol})
    return out


def _prior_weekdays(before: date, count: int) -> list[date]:
    days = []
    cur = before - timedelta(days=1)
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    return days


def test_rvol_tod_exact_20_sessions_and_no_same_day_leak():
    today = date(2026, 12, 28)
    history = []
    for idx, d in enumerate(_prior_weekdays(today, 25), start=1):
        vol = 100.0 if idx <= 20 else 9999.0
        history.extend(_full_session_bars(d, target_slot=(10, 15), target_vol=vol, other_vol=5000.0))
    history.extend(_full_session_bars(today, target_slot=(10, 15), target_vol=88888.0, other_vol=88888.0))
    history.extend(_full_session_bars(today + timedelta(days=1), target_slot=(10, 15), target_vol=77777.0, other_vol=77777.0))

    complete = [
        {"time": _ts(today, 9, 45) + i * 300, "volume": 50.0} for i in range(6)
    ] + [{"time": _ts(today, 10, 15), "volume": 250.0}]

    res = compute_volume_features(complete, history)
    assert res["rvol_tod_sessions"] == 20
    assert res["rvol_tod_skipped_sessions"] == 0
    assert res["rvol_tod_status"] == "OK"
    assert res["rvol_tod"] == 2.5
    assert res["rvol_tod_median"] == 2.5
    assert res["volume_acceleration"] == 5.0


def test_rvol_tod_missing_below_10_sessions_and_accel_window():
    today = date(2026, 12, 28)
    history = []
    for d in _prior_weekdays(today, 9):
        history.extend(_full_session_bars(d, target_slot=(10, 15), target_vol=100.0))
    complete = [
        {"time": _ts(today, 9, 45) + i * 300, "volume": 100.0} for i in range(6)
    ] + [{"time": _ts(today, 10, 15), "volume": 180.0}]

    res = compute_volume_features(complete, history)
    assert res["rvol_tod_sessions"] == 9
    assert res["rvol_tod"] == "MISSING"
    assert res["rvol_tod_median"] == "MISSING"
    assert res["rvol_tod_status"] == "INSUFFICIENT_SESSIONS"
    assert res["volume_acceleration"] == 1.8

    short = compute_volume_features(complete[-6:], history)
    assert short["volume_acceleration"] is None


def test_rvol_tod_skips_calendar_holidays_shortened_and_zero_fills_missing_bar():
    today = date(2026, 12, 28)
    days = _prior_weekdays(today, 22)
    holiday_day = days[0]
    short_day = days[1]
    full_days = days[2:]  # 20 full prior sessions

    history = []
    # Explicit closed holiday with huge volume -> skipped
    history.extend(_full_session_bars(holiday_day, target_slot=(10, 15), target_vol=99999.0))
    # Calendar-declared shortened session (e.g. Muhurat) -> skipped
    history.extend(_full_session_bars(short_day, target_slot=(10, 15), target_vol=88888.0, bars_count=12))
    # 19 full sessions with volume=100 at 10:15 IST, plus 1 full session missing ONLY the 10:15 bar
    # Missing bar in a known full session MUST be treated as 0.0 (mean = 19*100/20 = 95.0, median = 100.0)!
    for idx, d in enumerate(full_days):
        bars = _full_session_bars(d, target_slot=(10, 15), target_vol=100.0)
        if idx == 0:
            bars = [b for b in bars if (datetime.fromtimestamp(b["time"], IST).hour, datetime.fromtimestamp(b["time"], IST).minute) != (10, 15)]
        history.extend(bars)
        history.append({"time": _ts(d, 15, 30), "volume": 77777.0})  # post-close ignored

    complete = [
        {"time": _ts(today, 9, 45) + i * 300, "volume": 100.0} for i in range(6)
    ] + [{"time": _ts(today, 10, 15), "volume": 190.0}]

    res = compute_volume_features(complete, history, holidays={holiday_day}, shortened_sessions={short_day})
    assert res["rvol_tod_sessions"] == 20
    assert res["rvol_tod_skipped_sessions"] == 2
    assert res["rvol_tod"] == round(190.0 / 95.0, 3)  # 2.0 exact because missing bar zero-filled
    assert res["rvol_tod_median"] == round(190.0 / 100.0, 3)  # 1.9 exact


def test_rvol_tod_median_and_capping():
    today = date(2026, 12, 28)
    history = []
    # 19 sessions at volume=100, 1 extreme spike at volume=10000 -> mean=595, median=100
    for idx, d in enumerate(_prior_weekdays(today, 20)):
        vol = 10000.0 if idx == 0 else 100.0
        history.extend(_full_session_bars(d, target_slot=(10, 15), target_vol=vol))
    complete = [{"time": _ts(today, 10, 15), "volume": 1500.0}]
    res = compute_volume_features(complete, history, ratio_cap=10.0)
    assert res["rvol_tod"] == round(1500.0 / 595.0, 3)
    assert res["rvol_tod_median"] == 15.0
    assert res["rvol_tod_median_capped"] == 10.0
    assert res["rvol_tod_capped"] == res["rvol_tod"]


def test_load_session_calendar_detects_closed_and_shortened(tmp_path):
    store = Store(tmp_path / "cal.sqlite")
    cal = [
        {"date": "2026-12-25", "closed_exchanges": ["NSE", "BSE"], "open_exchanges": []},
        {
            "date": "2026-11-08",
            "holiday_type": "SPECIAL_TIMING",
            "closed_exchanges": [],
            "open_exchanges": [{"exchange": "NSE", "start_time": _ts(date(2026, 11, 8), 18, 15) * 1000, "end_time": _ts(date(2026, 11, 8), 19, 25) * 1000}],
        },
        {
            "date": "2026-02-01",
            "holiday_type": "SPECIAL_TIMING",
            "closed_exchanges": [],
            "open_exchanges": [{"exchange": "NSE", "start_time": _ts(date(2026, 2, 1), 9, 15) * 1000, "end_time": _ts(date(2026, 2, 1), 15, 30) * 1000}],
        },
        {"date": "2026-10-02", "closed_exchanges": ["BSE"], "open_exchanges": []},
    ]
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO research_cache(key,expires,body) VALUES(?,?,?)",
            ("upstox-cash-calendar:2026", int(time()) + 3600, json.dumps(cal)),
        )
    nse_closed, nse_short = load_session_calendar(store, {2026}, "NSE")
    bse_closed, bse_short = load_session_calendar(store, {2026}, "BSE")
    assert nse_closed == {date(2026, 12, 25)}
    assert nse_short == {date(2026, 11, 8)}  # 70-min Muhurat flagged; 375-min Budget Day NOT flagged
    assert bse_closed == {date(2026, 12, 25), date(2026, 10, 2)}
    assert bse_short == set()
    assert load_closed_holidays(store, {2026}, "NSE") == {date(2026, 12, 25)}


def test_rvol_cum_tod_curve_and_adv_floor():
    today = date(2026, 12, 28)
    sym_days = {"SYM1": {}}
    for d in _prior_weekdays(today, 5):
        sym_days["SYM1"][d] = _full_session_bars(d, target_slot=(9, 15), target_vol=1000.0, other_vol=100.0)
    curve = estimate_intraday_cum_curve(sym_days, min_sessions_per_symbol=5)
    assert len(curve) == 75
    assert 0.0 < curve[(9, 15)]["median"] < curve[(12, 0)]["median"] < curve[(15, 25)]["median"] == 1.0

    day_bars = [{"time": _ts(today, 9, 15), "volume": 20000.0}]
    ok = compute_rvol_cum_tod(day_bars, adv20_shares=100_000.0, cum_curve=curve, min_adv_shares=50_000.0)
    assert ok["rvol_cum_tod_status"] == "OK"
    assert ok["rvol_cum_tod"] == round(20000.0 / (100_000.0 * curve[(9, 15)]["median"]), 3)

    low = compute_rvol_cum_tod(day_bars, adv20_shares=10_000.0, cum_curve=curve, min_adv_shares=50_000.0)
    assert low["rvol_cum_tod"] == "MISSING"
    assert low["rvol_cum_tod_status"] == "LOW_ADV"


def test_load_5m_slot_history_read_only(tmp_path):
    store = Store(tmp_path / "hist.sqlite")
    # Empty table returns [] cleanly without writes
    assert load_5m_slot_history(store, "NSE_EQ|INE000000001") == []

    # Missing table also returns [] cleanly without raising
    class EmptyStore:
        def connect(self):
            import sqlite3
            return sqlite3.connect(":memory:")
    assert load_5m_slot_history(EmptyStore(), "NSE_EQ|INE000000001") == []

    with store.connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS candle_cache_bars(
                instrument_key TEXT, interval TEXT, time INTEGER, trade_date TEXT,
                open REAL, high REAL, low REAL, close REAL, volume REAL
            )"""
        )
        base = date(2026, 12, 10)
        for i in range(15):
            d = base + timedelta(days=i)
            conn.execute(
                "INSERT INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
                ("NSE_EQ|INE001", "5m", _ts(d, 10, 15), d.isoformat(), 10, 11, 9, 10.5, 100 + i),
            )
        # Other interval ignored
        conn.execute(
            "INSERT INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
            ("NSE_EQ|INE001", "1d", _ts(base, 10, 15), base.isoformat(), 10, 11, 9, 10.5, 9999),
        )
    rows = load_5m_slot_history(store, "NSE_EQ|INE001", before_date="2026-12-20", limit_days=5)
    assert len(rows) == 5
    assert all(r["trade_date"] < "2026-12-20" for r in rows)
    assert [r["trade_date"] for r in rows] == sorted(r["trade_date"] for r in rows)


def test_cloud_bundle_exposes_additive_volume_features():
    base = {
        "symbol": "TESTCO",
        "evidence": {
            "market": {
                "indicators": {
                    "return_pct": 1.5,
                    "bar_volatility_pct": 0.4,
                    "relative_volume": 0.63,
                    "completed_bars": 20,
                    "rvol_tod": 1.85,
                    "rvol_tod_sessions": 18,
                    "volume_acceleration": 2.1,
                }
            }
        },
    }
    projected = cloud_bundle(base)
    m = projected["evidence"]["market"]
    assert m["relative_volume"] == 0.63
    assert m["rvol_tod"] == 1.85
    assert m["rvol_tod_sessions"] == 18
    assert m["volume_acceleration"] == 2.1

    base["evidence"]["market"]["indicators"]["rvol_tod"] = "MISSING"
    projected2 = cloud_bundle(base)
    assert projected2["evidence"]["market"]["rvol_tod"] == "MISSING"


def test_preadmission_gate_check_skips_stale_and_insufficient_and_invalidates(tmp_path):
    store = Store(tmp_path / "gate.sqlite")
    with store.connect() as conn:
        conn.executescript(NEWS_SCHEMA)

    today = date(2026, 12, 28)
    now_ts = _ts(today, 10, 0)
    cache: dict = {}

    # 1. Unseen symbol is never skipped
    assert preadmission_gate_check(store, "NEWCO", "INE999A01011", cache=cache, today=today) is None

    # 2. Cached STALE quarterly income statement -> skipped without writing investor_gate_verdicts
    stale_q = {
        "units_in": "crore",
        "income_statement": [
            {"category": "revenue", "history": [{"period": "Jun 2026", "value": 100.0}, {"period": "Mar 2026", "value": 95.0}]},
            {"category": "operating_profit", "history": [{"period": "Jun 2026", "value": 15.0}, {"period": "Mar 2026", "value": 14.0}]},
            {"category": "net_profit", "history": [{"period": "Jun 2026", "value": 10.0}, {"period": "Mar 2026", "value": 9.0}]},
        ],
    }
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO research_cache(key,expires,body) VALUES(?,?,?)",
            ("financial:INE111A01011:income-statement:quarterly", now_ts + 3600, json.dumps(stale_q)),
        )
        # Jun 2026 is > 135 days old as of Dec 28, 2026
        verdict_before = conn.execute("SELECT COUNT(*) FROM investor_gate_verdicts").fetchone()[0]
    assert preadmission_gate_check(store, "STALECO", "INE111A01011", cache=cache, today=today) == "INVESTOR_GATE_STALE"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM investor_gate_verdicts").fetchone()[0] == verdict_before

    # 3. Same-day INSUFFICIENT_DATA verdict -> skipped
    with store.connect() as conn:
        record_verdict(
            conn,
            symbol="MISSCO",
            issuer="INE222A01011",
            result={"verdict": "INSUFFICIENT_DATA", "data_state": "MISSING", "reasons": ["missing"], "flags": []},
            original_reviews={},
            forced=None,
            threshold_days=135,
            now=now_ts,
        )
    assert preadmission_gate_check(store, "MISSCO", "INE222A01011", cache=cache, today=today) == "INVESTOR_GATE_INSUFFICIENT_DATA"

    # 4. Day rollover re-checks verdict with no quarterly cache -> lets through
    assert preadmission_gate_check(store, "MISSCO", "INE222A01011", cache=cache, today=today + timedelta(days=1)) is None

    # 5. New filing/news event after verdict invalidates cache and lets symbol through
    with store.connect() as conn:
        record_verdict(
            conn,
            symbol="EVENTCO",
            issuer="INE333A01011",
            result={"verdict": "HOLD", "data_state": "STALE", "reporting_period_end": "2026-06-30", "reasons": ["stale"], "flags": []},
            original_reviews={},
            forced=None,
            threshold_days=135,
            now=now_ts,
        )
    assert preadmission_gate_check(store, "EVENTCO", "INE333A01011", cache=cache, today=today) == "INVESTOR_GATE_STALE"
    with store.connect() as conn:
        story_id = conn.execute(
            "INSERT INTO news_stories(story_key,title,first_seen,last_seen,category,stance,stance_basis,risk_topic,best_class) VALUES(?,?,?,?,?,?,?,?,?)",
            ("k1", "EVENTCO files Q2 results", now_ts + 60, now_ts + 60, "results", "positive", "rule", None, "exchange_filing"),
        ).lastrowid
        conn.execute("INSERT INTO news_story_issuers VALUES(?,?,?)", (story_id, "EVENTCO", "INE333A01011"))
    assert preadmission_gate_check(store, "EVENTCO", "INE333A01011", cache=cache, today=today) is None

    # 6. Execution-time require_investor_gate remains strictly fail-closed on expired PASS
    with store.connect() as conn:
        record_verdict(
            conn,
            symbol="EXPCO",
            issuer="INE444A01011",
            result={"verdict": "PASS", "data_state": "FRESH", "reporting_period_end": "2026-09-30", "reasons": [], "flags": []},
            original_reviews={},
            forced=None,
            threshold_days=135,
            now=now_ts,
        )
        with pytest.raises(ValueError, match="expired"):
            require_investor_gate(conn, "EXPCO", "BUY", protective=False, autonomous=False, now=now_ts + PASS_TTL_SECONDS + 1, issuer="INE444A01011")


def test_broad_decline_floor_unchanged_and_instrumented(tmp_path):
    store = Store(tmp_path / "bd.sqlite")
    now = int(time())
    save_engine(store, EngineConfig(running=True, mode="paper", minimum_score=70, shortlist=3, cooldown=300, max_reviews_per_day=10))
    authorize(store, SessionSettings(mode="paper", duration="60", capital_rupees=10000, max_daily_loss_rupees=500), now + 3600, now=now)

    class StubMarket:
        connection = "CONNECTED"
        lock = __import__("threading").Lock()
        catalog = {}
        instruments = {}
        def quote_snapshot(self):
            return {}, None
        def scanner(self):
            return [
                {"symbol": "MID78", "source": "LIVE", "momentum_score": 78.0, "market_regime": "BROAD_DECLINE", "price": 100.0, "spread": 0.001},
                {"symbol": "HI88", "source": "LIVE", "momentum_score": 88.0, "market_regime": "BROAD_DECLINE", "price": 100.0, "spread": 0.001},
                {"symbol": "LO65", "source": "LIVE", "momentum_score": 65.0, "market_regime": "BROAD_DECLINE", "price": 100.0, "spread": 0.001},
            ]
        def prioritize(self, syms):
            pass

    engine = Engine(StubMarket(), providers=None, discovery=None)

    async def run_once():
        shutdown = asyncio.Event()
        task = asyncio.create_task(engine.schedule(store, shutdown))
        await asyncio.sleep(0.25)
        shutdown.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run_once())
    adm = engine.admission
    assert adm is not None
    # MID78 (78) and LO65 (65) both dropped with SCORE_BELOW_THRESHOLD; only MID78 counts toward broad_decline_floor_dropped.
    reasons = {c["symbol"]: c["reason"] for c in adm["dropped_candidates"]}
    assert reasons["MID78"] == "SCORE_BELOW_THRESHOLD"
    assert reasons["LO65"] == "SCORE_BELOW_THRESHOLD"
    assert adm["broad_decline_floor_dropped"] == 1
    assert adm["broad_decline_floor_candidates"][0]["symbol"] == "MID78"
    assert adm["last_enqueued"] == 1


def test_smooth_regime_series_reduces_flips():
    # Oscillate around the 0.35 boundary between 0.33 and 0.37 every 60 seconds.
    obs = []
    for i in range(40):
        ts = 1_700_000_000 + i * 60
        adv = 33 if i % 2 == 0 else 37
        obs.append((ts, 100, adv))
    smoothed = smooth_regime_series(obs, window_seconds=900, decline_enter=0.35, decline_exit=0.42)
    raw_flips = sum(
        a["raw_regime"] != b["raw_regime"]
        for a, b in zip(smoothed, smoothed[1:])
        if a["raw_regime"] and b["raw_regime"]
    )
    smooth_flips = sum(
        a["smoothed_regime"] != b["smoothed_regime"]
        for a, b in zip(smoothed, smoothed[1:])
        if a["smoothed_regime"] and b["smoothed_regime"]
    )
    assert raw_flips > 10
    assert smooth_flips < raw_flips
    assert smooth_flips == 0
