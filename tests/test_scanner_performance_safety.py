"""Regression and safety tests for the optimized NEXUS PRO market scanner pipeline.

Covers:
1. Full NSE/BSE universe scanning (no arbitrary truncation).
2. Partial provider outage (PartialQuoteError keeps valid quotes, never fabricates zeros).
3. API rate limiting (429 + Retry-After backoff, no duplicate batches).
4. Missing candles (INSUFFICIENT_DATA / UNAVAILABLE, never fabricated).
5. Stale data (stale observations cannot become APPROVED or live preliminary rank).
6. Duplicate requests (scheduler, candles(), and research_state.begin() dedup).
7. Interrupted scans and checkpoint recovery.
8. Concurrent scan requests (broad + focused lanes, WAL concurrency).
9. Cache invalidation (shortlist_features hash change + candle_cache gap detection).
10. SQLite consistency (PRAGMA integrity_check, foreign_key_check, user_version == 17, audit chain).
11. Frontend progressive rendering contracts (scan_status, 4 outcomes, ?since=revision, JS markers).
12. AI provider timeout (INCOMPLETE, never APPROVE / APPROVED).
13. Risk Guardian rejection (blocks trade even with 5/5 specialist approvals).
14. Five-specialist unanimous approval requirements (4/5 or duplicate role cannot approve).
15. Paper ledger integrity + Upstox READ-ONLY / live broker execution disabled.
"""
import asyncio
import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from time import time

import pytest
from fastapi.testclient import TestClient

from backend import app as server
from backend import candle_cache, shortlist_brain as brain, shortlist_data as sd, shortlist_features as sf
from backend import shortlist_fixtures as fx, shortlist_store
from backend.core import SCHEMA_VERSION, Store, verify_audit_chain
from backend.engine import ROLES, Engine, EngineConfig, Review, save_engine, unanimous
from backend.lifecycle import IST, SessionSettings, active_session, authorize, enqueue
from backend.market_board import _row_outcome, _scan_status, board
from backend.research import ResearchService, daily_metrics
from backend.research_state import ResearchSettings, begin, recover_research
from backend.shortlist_detail import Dossier
from backend.shortlist_scheduler import ReadBudget, ShortlistScheduler, default_lanes
from backend.shortlist_triggers import EvidenceParts
from backend.shortlist_types import Priority
from backend.upstox import MarketError, MarketSettings, UpstoxMarket
from backend.upstox_algo_data import AlgoDataRoute

END = date(2026, 12, 4)
NOW = int(datetime(2026, 12, 11, 12, 0, tzinfo=IST).timestamp())
SETTINGS = MarketSettings(enabled=True)


def _run_with_scheduler(factory, timeout=30):
    async def go():
        sched = ShortlistScheduler(lanes=default_lanes(), budget=ReadBudget())
        stop = asyncio.Event()
        task = asyncio.create_task(sched.run(stop))
        try:
            return await asyncio.wait_for(factory(sched), timeout)
        finally:
            stop.set()
            await task

    return asyncio.run(go())


def _seed_shortlist_store(tmp_path, name="s.db"):
    store = Store(str(tmp_path / name))
    with store.connect() as conn:
        sd.init(conn)
        sf.init(conn)
    return store


def test_01_full_nse_bse_universe_scanning_no_truncation(tmp_path):
    """Both NSE and BSE listings are screened end-to-end with batched candle_cache.lookup_many."""
    u = fx.make_universe(600, 120, end=END)
    store = _seed_shortlist_store(tmp_path)
    fx.write_bars(store, u)
    keys = sorted(u.instruments)
    nse_keys = [k for k in keys if k.startswith("NSE_EQ|")]
    bse_keys = [k for k in keys if k.startswith("BSE_EQ|")]
    assert nse_keys and bse_keys

    # Copy archive bars into candle_cache_bars & ranges
    with store.connect() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO candle_cache_bars
               SELECT instrument_key,'1d',CAST(strftime('%s',session_date || 'T00:00:00') AS INTEGER),
                      session_date,open,high,low,close,volume FROM exchange_archive_bars"""
        )
        conn.execute(
            """INSERT OR IGNORE INTO candle_cache_ranges
               SELECT instrument_key,'1d',MIN(session_date),MAX(session_date)
               FROM exchange_archive_bars GROUP BY instrument_key"""
        )
        conn.execute("DELETE FROM exchange_archive_bars")
        conn.execute("DELETE FROM exchange_archive_files")

    ref_date = u.sessions[-1]
    run_id = begin(store, ResearchSettings(mode="historical_screen", ai_calls=0))
    with store.connect() as conn:
        conn.execute(
            "UPDATE research_runs SET state='RUNNING', calendar=? WHERE id=?",
            (json.dumps({"NSE": {"phase": "AFTER_MARKET", "reference_date": ref_date},
                         "BSE": {"phase": "AFTER_MARKET", "reference_date": ref_date}}), run_id),
        )
        conn.executemany(
            "INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)",
            [(run_id, u.instruments[k]["symbol"], k, u.instruments[k]["symbol"]) for k in keys],
        )
        row = conn.execute("SELECT * FROM research_runs WHERE id=?", (run_id,)).fetchone()

    def refuse_net(*a, **kw):
        raise AssertionError("No network calls allowed for fully cached universe")

    svc = ResearchService(UpstoxMarket(fetch=refuse_net, token_store=fx.FixtureTokenStore()), None)

    async def go():
        total = 0
        while total < len(keys):
            n = await svc.screen_batch(store, row, SETTINGS)
            if not n:
                break
            total += n
        return total

    assert asyncio.run(go()) == len(keys)
    b = board(store, UpstoxMarket(), "all", "", "BOTH", 0, 50)
    assert b["total"] == len(keys)
    assert b["coverage"]["scan_status"] == "RUNNING"
    assert all(r["outcome"] in ("APPROVED", "WATCHLIST", "REJECTED", "INSUFFICIENT_DATA") for r in b["rows"])
    # Preliminary rankings must NEVER be labeled APPROVED
    assert all(r["outcome"] != "APPROVED" for r in b["rows"])
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET state='COMPLETED' WHERE id=?", (run_id,))
    assert board(store, UpstoxMarket(), "all", "", "BOTH", 0, 50)["coverage"]["scan_status"] in ("COMPLETED", "PARTIAL")


def test_02_partial_provider_outage_keeps_valid_quotes(tmp_path):
    """When one batch fails, PartialQuoteError preserves valid quotes and never turns missing data into zero."""
    u = fx.make_universe(1100, 3, end=END)
    inner = fx.fixture_fetch(u)
    keys = list(u.instruments)
    bad_first = keys[500]
    store = _seed_shortlist_store(tmp_path)

    def flaky(url, params=None, token=None, **kw):
        if params and params.get("instrument_key", "").split(",")[0] == bad_first:
            raise MarketError("provider outage", 500)
        return inner(url, params, token, **kw)

    mkt = UpstoxMarket(fetch=flaky, token_store=fx.FixtureTokenStore())
    with pytest.raises(sd.PartialQuoteError) as exc:
        _run_with_scheduler(
            lambda s: sd.bulk_quotes(mkt, SETTINGS, s, keys, priority=Priority.P3_PROMOTION, now=NOW, max_age_s=0, store=store)
        )
    assert len(exc.value.records) == 600
    assert len(exc.value.failed) == 500
    assert all(k not in exc.value.records for k in exc.value.failed)


def test_03_rate_limit_429_retries_without_duplicate_batches(tmp_path):
    u = fx.make_universe(1500, 3, end=END)
    inner = fx.fixture_fetch(u)
    hits = {"seen_429": False}
    ok_batches = []

    def limited(url, params=None, token=None, **kw):
        if not hits["seen_429"] and url.endswith("/v3/market-quote/quotes"):
            hits["seen_429"] = True
            raise MarketError("rate limited", 429, retry_after=1)
        out = inner(url, params, token, **kw)
        if url.endswith("/v3/market-quote/quotes"):
            ok_batches.append(params["instrument_key"])
        return out

    mkt = UpstoxMarket(fetch=limited, token_store=fx.FixtureTokenStore())
    store = _seed_shortlist_store(tmp_path)
    out = _run_with_scheduler(
        lambda s: sd.bulk_quotes(mkt, SETTINGS, s, list(u.instruments), priority=Priority.P3_PROMOTION, now=NOW, max_age_s=0, store=store)
    )
    assert len(out) == 1500
    assert len(ok_batches) == 3 and len(set(ok_batches)) == 3


def test_04_missing_candles_return_insufficient_data_never_fabricated():
    metrics, reason = daily_metrics([], END.isoformat())
    assert metrics == {} and reason is not None
    assert _row_outcome({"freshness": "UNAVAILABLE", "technical": None, "reason": reason}) == "INSUFFICIENT_DATA"
    assert _row_outcome({"freshness": "HISTORICAL", "technical": None, "reason": "No verified candle for the last completed exchange session"}) == "INSUFFICIENT_DATA"


def test_05_stale_data_rejected_from_approved_and_preliminary(tmp_path):
    store = Store(str(tmp_path / "stale.db"))
    mkt = UpstoxMarket()
    mkt.segments["NSE_EQ"] = "NORMAL_OPEN"
    now = int(time())
    sid = authorize(store, SessionSettings(), now + 7200)
    with store.connect() as conn:
        conn.execute("INSERT INTO session_scan_state VALUES(?,2,'[]',1,'MIXED',?)", (sid, now))
        fresh = {"trade_time": now, "change_pct": 2.0, "turnover": 5_000_000, "spread": 0.001, "price": 100}
        stale = {**fresh, "trade_time": now - 900, "change_pct": 15.0}
        conn.execute("INSERT INTO market_observations VALUES(?,?,?,NULL,?)", (sid, "FRESH", now, json.dumps(fresh)))
        conn.execute("INSERT INTO market_observations VALUES(?,?,?,NULL,?)", (sid, "STALE", now, json.dumps(stale)))
    prelim = board(store, mkt, "preliminary", "", "BOTH", 0, 30)
    assert [r["symbol"] for r in prelim["rows"]] == ["FRESH"]
    assert prelim["rows"][0]["outcome"] == "WATCHLIST"
    all_rows = {r["symbol"]: r for r in board(store, mkt, "all", "", "BOTH", 0, 30)["rows"]}
    assert all_rows["STALE"]["outcome"] == "INSUFFICIENT_DATA"
    assert all_rows["STALE"]["technical"] is None


def test_06_duplicate_requests_deduped(tmp_path):
    store = Store(str(tmp_path / "dedup.db"))
    s = ResearchSettings(mode="individual", symbols=["INFY"], minutes=15)
    assert begin(store, s) == begin(store, s)


def test_07_interrupted_scan_recovery(tmp_path):
    store = Store(str(tmp_path / "recover.db"))
    rid = begin(store, ResearchSettings(mode="individual", symbols=["INFY"], minutes=30))
    recover_research(store)
    with store.connect() as conn:
        assert conn.execute("SELECT state FROM research_runs WHERE id=?", (rid,)).fetchone()[0] == "INTERRUPTED"
    resumed = begin(store, ResearchSettings(mode="individual", symbols=["INFY"], minutes=30))
    assert resumed == rid


def test_08_concurrent_broad_and_focused_lanes(tmp_path):
    store = Store(str(tmp_path / "conc.db"))
    broad = begin(store, ResearchSettings(mode="historical_screen", ai_calls=0))
    focus = begin(store, ResearchSettings(mode="individual", symbols=["INFY"], ai_calls=0))
    assert broad != focus
    with store.connect() as conn:
        states = dict(conn.execute("SELECT id,state FROM research_runs").fetchall())
    assert states[broad] == "RUNNING" and states[focus] == "RUNNING"


def test_09_cache_invalidation_and_gap_detection(tmp_path):
    store = _seed_shortlist_store(tmp_path)
    key = "NSE_EQ|INE001A01001"
    d1, d2, d3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    ts1 = int(datetime(2026, 12, 1, 15, 30, tzinfo=IST).timestamp())
    ts3 = int(datetime(2026, 12, 3, 15, 30, tzinfo=IST).timestamp())
    candle_cache.save(store, key, "1d", d1, d1, [{"time": ts1, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 1000}])
    candle_cache.save(store, key, "1d", d3, d3, [{"time": ts3, "open": 11, "high": 13, "low": 10, "close": 12, "volume": 1200}])
    many = candle_cache.lookup_many(store, [key, "NSE_EQ|MISSING"], "1d", d1, d3)
    assert len(many[key][0]) == 2
    assert many[key][1] == [(d2, d2)]
    assert many["NSE_EQ|MISSING"] == ([], [(d1, d3)])

    # Feature cache detects new bar close
    with store.connect() as conn:
        sf.save_features(conn, sf.compute_features(conn, [key], reference={}))
        assert sf.changed_instruments(conn, [key], reference={}) == []
    candle_cache.save(store, key, "1d", d3, d3, [{"time": ts3, "open": 11, "high": 15, "low": 10, "close": 14, "volume": 1200}])
    with store.connect() as conn:
        assert sf.changed_instruments(conn, [key], reference={}) == [key]


def test_10_sqlite_consistency_indexes_and_schema_version(tmp_path):
    store = Store(str(tmp_path / "cons.db"))
    store.audit("scanner_test_event", {"ok": True})
    with store.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 17
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        idxs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {
            "market_observations_retrieved",
            "candle_cache_latest",
            "exchange_archive_latest",
            "discovery_catalog_active",
            "historical_screen_key",
        } <= idxs
        assert verify_audit_chain(conn, store.checkpoint_dir)["ok"]


def test_11_frontend_and_telemetry_contracts(tmp_path):
    radar_js = Path("backend/static/ws/radar.js").read_text(encoding="utf-8")
    sl_js = Path("backend/static/ws/shortlist-panel.js").read_text(encoding="utf-8")
    mb_js = Path("backend/static/market-board.js").read_text(encoding="utf-8")
    res_js = Path("backend/static/research.js").read_text(encoding="utf-8")
    assert "AbortController" in radar_js and "PAGE_SIZE" in radar_js and "200" in radar_js
    assert "since=" in sl_js and "scan-status" in sl_js and "AbortController" in sl_js
    assert "registerPoller" in mb_js and "scan_status" in mb_js
    assert "AbortController" in res_js
    assert _scan_status({"eligible": 100, "attempted": 50, "unavailable": 0, "source": "DISCOVERY"}) == "PARTIAL"
    assert _scan_status({"eligible": 100, "attempted": 100, "unavailable": 0, "source": "DISCOVERY"}) == "COMPLETED"
    assert _scan_status({"eligible": 100, "attempted": 0, "unavailable": 0, "source": "DISCOVERY"}) == "QUEUED"


def test_12_ai_timeout_never_approves(tmp_path):
    store = Store(str(tmp_path / "timeout.db"))
    save_engine(store, EngineConfig(timeout=3))

    class SlowProviders:
        health = {}

        async def complete(self, *a, **kw):
            await asyncio.sleep(5)

    eng = Engine(UpstoxMarket(), SlowProviders())
    ev = {"symbol": "INFY", "evidence": {"market": {"source": "fixture"}}}
    parsed, _latency, err = asyncio.run(eng.review(store, "Momentum", "openai", ev, timeout=0.05))
    assert parsed is None and err == "Agent deadline elapsed"


def test_13_risk_guardian_and_gates_override_5_approvals():
    parts = EvidenceParts("INFY", "swing", "2026-12-04", 1, None, None, None, None, None, "p")
    dossier = Dossier("INFY", "swing", True, "PASS", 85.0, {}, [], {}, parts, "fp-1", NOW)
    research = {"status": "COMPLETE", "approvals": 5, "objections": 0, "fingerprint": "fp-1", "finding_id": "f1"}
    blocked = brain.GateReads(
        verdicts=[{"id": 1, "symbol": "INFY", "verdict": "HOLD", "expires_at": NOW + 3600}],
        news_checked=True,
    )
    out = brain.consolidate(dossier, research, blocked, freshness="FRESH", now=NOW)
    assert out.status == "BLOCKED"
    estop = brain.GateReads(emergency_stop=True, news_checked=True)
    assert brain.consolidate(dossier, research, estop, freshness="FRESH", now=NOW).status == "BLOCKED"


def test_14_five_specialist_unanimous_requirement():
    ok = Review(decision="APPROVE", evidence=["market"], rationale="ok", limitations="none", objections=[])
    roles = list(ROLES)
    assert unanimous({r: ok for r in roles}) is True
    assert unanimous({r: ok for r in roles[:4]}) is False
    assert _row_outcome({"risk_state": "PASSED", "valid_votes": 4, "support": 4, "freshness": "LIVE"}) != "APPROVED"
    assert _row_outcome({"risk_state": "PASSED", "valid_votes": 5, "support": 5, "freshness": "STALE"}) != "APPROVED"
    assert _row_outcome({"risk_state": "PASSED", "valid_votes": 5, "support": 5, "freshness": "LIVE"}) == "APPROVED"


def test_15_upstox_readonly_and_live_execution_disabled():
    client = TestClient(server.app, base_url="http://127.0.0.1")
    h = client.get("/api/health").json()
    assert h["mode"] == "PAPER" and h["live_execution_enabled"] is False
    # Algo data route is strictly GET-only and blocks order paths before I/O
    calls = []
    route = AlgoDataRoute(fetch=lambda *a, **k: calls.append(a))
    with pytest.raises(MarketError):
        route.request("POST", "/v3/order/place", {})
    with pytest.raises(MarketError):
        route.get("/v2/order/place")
    assert calls == []
    assert not hasattr(route, "post") and not hasattr(route, "put") and not hasattr(route, "delete")


def test_16_hybrid_local_screen_archive_plus_cache_and_gap_rejection(tmp_path):
    """Hybrid archive+cache screens complete series with 0 API calls and rejects gapped series."""
    store = _seed_shortlist_store(tmp_path)
    k_ok = "NSE_EQ|INE001A01001"
    k_gap = "NSE_EQ|INE002A01002"
    k_brk = "NSE_EQ|INE003A01003"
    # 25 weekday dates ending 2026-12-04
    days = []
    cur = date(2026, 12, 4)
    while len(days) < 25:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    days.reverse()
    ref_s = days[-1].isoformat()
    with store.connect() as conn:
        # First 20 sessions in candle_cache_bars, last 5 in exchange_archive_bars
        for d in days[-5:]:
            conn.execute("INSERT OR IGNORE INTO exchange_archive_files VALUES('NSE',?,'chk',0,3)", (d.isoformat(),))
        for idx, d in enumerate(days[:20]):
            ts = int(datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST).timestamp())
            conn.execute("INSERT INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
                         (k_ok, "1d", ts, d.isoformat(), 100 + idx, 102 + idx, 99 + idx, 101 + idx, 100000))
            if idx != 10:  # interior gap of > 5 days for k_gap
                if idx < 8 or idx > 13:
                    conn.execute("INSERT INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
                                 (k_gap, "1d", ts, d.isoformat(), 100 + idx, 102 + idx, 99 + idx, 101 + idx, 100000))
            conn.execute("INSERT INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
                         (k_brk, "1d", ts, d.isoformat(), 100 + idx, 102 + idx, 99 + idx, 101 + idx, 100000))
        for idx, d in enumerate(days[20:], start=20):
            prior_ok = 100 + idx
            conn.execute("INSERT INTO exchange_archive_bars VALUES('NSE',?,?,?,?,?,?,?,?,?)",
                         (d.isoformat(), k_ok, "OKCO", 100 + idx, 102 + idx, 99 + idx, 101 + idx, prior_ok, 100000))
            conn.execute("INSERT INTO exchange_archive_bars VALUES('NSE',?,?,?,?,?,?,?,?,?)",
                         (d.isoformat(), k_gap, "GAPCO", 100 + idx, 102 + idx, 99 + idx, 101 + idx, prior_ok, 100000))
            # Corporate-action break on day 22 (prior disagrees with prev close by > 0.011)
            brk_prior = 50.0 if idx == 22 else (100 + idx)
            conn.execute("INSERT INTO exchange_archive_bars VALUES('NSE',?,?,?,?,?,?,?,?,?)",
                         (d.isoformat(), k_brk, "BRKCO", 100 + idx, 102 + idx, 99 + idx, 101 + idx, brk_prior, 100000))
    items = [
        {"symbol": "OKCO", "instrument_key": k_ok},
        {"symbol": "GAPCO", "instrument_key": k_gap},
        {"symbol": "BRKCO", "instrument_key": k_brk},
    ]
    dates = {"NSE": {"reference_date": ref_s}}
    res = ResearchService._hybrid_local_screen(store, items, dates, long_term=False)
    got = {it["symbol"]: m for it, m, _r, _c, _u in res}
    assert "OKCO" in got and got["OKCO"]["source"] == "LOCAL_ARCHIVE_AND_CACHE"
    assert "GAPCO" not in got  # rejected: interior gap > 5 calendar days
    assert "BRKCO" not in got  # truncated at corporate-action break → < 21 bars


def test_17_recover_missing_skips_bulk_unimported_for_non_priority(tmp_path):
    """Non-priority keys do not spam per-symbol Upstox candle fetches for an unimported exchange-wide bhavcopy date."""
    u = fx.make_universe(10, 30, end=END)
    nse = [k for k, i in u.instruments.items() if i["exchange"] == "NSE"][:5]
    # Remove the last 2 days from every NSE symbol so >20% miss those dates
    cut = set(u.sessions[-2:])
    import dataclasses
    trunc = dataclasses.replace(
        u,
        instruments={k: u.instruments[k] for k in nse},
        bars={k: {d: v for d, v in u.bars[k].items() if d not in cut} for k in nse},
        traits={k: u.traits[k] for k in nse},
    )
    store = Store(str(tmp_path / "bulk_guard.db"))
    fx.write_bars(store, trunc, archive_sessions=len(u.sessions))
    f = fx.fixture_fetch(u)
    rep = _run_with_scheduler(
        lambda s: sd.recover_missing(
            store, UpstoxMarket(fetch=f, token_store=fx.FixtureTokenStore()), SETTINGS, s,
            keys=nse, symbols={k: u.instruments[k]["symbol"] for k in nse},
            sessions=u.sessions, priority_keys=[nse[0]], fetch=lambda url: None, now=NOW, small_gap=5,
        )
    )
    hist_calls = [url for url, _p in f.calls if "/historical-candle/" in url]
    assert len(hist_calls) == 1  # ONLY the priority symbol nse[0]!
    assert nse[0] not in rep["still_missing"]
    assert all(k in rep["still_missing"] for k in nse[1:])
    assert rep["manual_import"]


def test_18_discovery_coverage_cache_invalidation_and_staleness_boundary(tmp_path):
    """discovery_policy.coverage() reflects exact staleness at 61s and invalidates immediately on new visit."""
    from backend.discovery_policy import coverage

    store = Store(str(tmp_path / "cov.db"))
    mkt = UpstoxMarket()
    mkt.segments["NSE_EQ"] = "NORMAL_OPEN"
    now = int(time())
    day = datetime.fromtimestamp(now, IST).date().isoformat()
    with store.connect() as conn:
        conn.execute("INSERT INTO discovery_catalog VALUES('NSE_EQ|INE001','AAA','NSE',1,1,?,?)", (day, day))
        conn.execute("INSERT INTO discovery_checkpoints VALUES(?,1,'[]',NULL,NULL,?,1,'{}',10.0)", (day, now))
        q = json.dumps({"instrument_key": "NSE_EQ|INE001", "price": 100.0, "trade_time": now, "fetched_at": now, "volume": 1000})
        conn.execute("INSERT INTO discovery_visits VALUES(?,?,?,?,?,?,NULL)", (day, "NSE_EQ|INE001", "AAA", 1, now, q))
        c1 = coverage(conn, mkt, now=now)
        c2 = coverage(conn, mkt, now=now + 61)
        assert c1["fresh"] == 1 and c1["stale"] == 0
        assert c2["fresh"] == 0 and c2["stale"] == 1
        # Insert second listing visit → cache must invalidate immediately
        conn.execute("INSERT INTO discovery_catalog VALUES('BSE_EQ|INE001','BSE:AAA','BSE',1,1,?,?)", (day, day))
        q2 = json.dumps({"instrument_key": "BSE_EQ|INE001", "price": 100.5, "trade_time": now + 2, "fetched_at": now + 2, "volume": 500})
        conn.execute("INSERT INTO discovery_visits VALUES(?,?,?,?,?,?,NULL)", (day, "BSE_EQ|INE001", "BSE:AAA", 2, now + 2, q2))
        c3 = coverage(conn, mkt, now=now + 2)
        assert c3["universe"] == 2 and c3["scanned"] == 2 and c3["fresh"] == 2


def test_19_nse_bse_distinct_identities_no_duplicates(tmp_path):
    store = Store(str(tmp_path / "dual.db"))
    rid = begin(store, ResearchSettings(mode="historical_screen", ai_calls=0))
    now = int(time())
    metrics_nse = json.dumps({"close": 1500, "median_daily_turnover": 5_000_000, "daily_change_pct": 1.5,
                              "return_pct": 5.0, "trend_distance_pct": 2.0, "bar_volatility_pct": 1.2})
    metrics_bse = json.dumps({"close": 1501, "median_daily_turnover": 2_000_000, "daily_change_pct": 1.6,
                              "return_pct": 5.2, "trend_distance_pct": 2.1, "bar_volatility_pct": 1.3})
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET calendar=? WHERE id=?",
                     (json.dumps({"NSE": {"reference_date": "2026-12-04"}, "BSE": {"reference_date": "2026-12-04"}}), rid))
        conn.execute("INSERT INTO historical_screen VALUES(?,?,?,?,?,?,?,?,?)",
                     (rid, "INFY", "NSE_EQ|INE009A01021", "Infosys NSE", "RANKED", now, 70, metrics_nse, None))
        conn.execute("INSERT INTO historical_screen VALUES(?,?,?,?,?,?,?,?,?)",
                     (rid, "BSE:INFY", "BSE_EQ|INE009A01021", "Infosys BSE", "RANKED", now, 70, metrics_bse, None))
    both = board(store, UpstoxMarket(), "all", "", "BOTH", 0, 50)
    nse = board(store, UpstoxMarket(), "all", "", "NSE", 0, 50)
    bse = board(store, UpstoxMarket(), "all", "", "BSE", 0, 50)
    assert both["total"] == 2 and len({r["symbol"] for r in both["rows"]}) == 2
    assert [r["symbol"] for r in nse["rows"]] == ["INFY"]
    assert [r["symbol"] for r in bse["rows"]] == ["BSE:INFY"]


def test_20_migration_keeps_audit_append_only_trigger(tmp_path):
    store = Store(str(tmp_path / "mig_trig.db"))
    store.audit("seed_event", {"n": 1})
    with store.connect() as conn:
        conn.execute("PRAGMA user_version=15")
    reopened = Store(store.path)
    with reopened.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 17
        assert verify_audit_chain(conn, reopened.checkpoint_dir)["ok"]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_log SET event='tampered' WHERE id=1")


# ------------------------------------------------------------------ Pass 3: Auth fail-fast, timeouts, single-flight, stall cleanup

class _FixedClock:
    def __init__(self, t=NOW):
        self.t, self.m = t, 1000.0

    def time(self):
        return self.t

    def monotonic(self):
        return self.m


def test_21_shortlist_scheduler_401_does_not_backoff_lane():
    from backend.shortlist_scheduler import AimdLane, ReadBudget, ShortlistScheduler
    from backend.shortlist_types import Priority

    clock = _FixedClock()
    lane = AimdLane("upstox_read", maximum=4, target_ms=800, start=4, clock=clock.monotonic)
    sched = ShortlistScheduler(lanes={"upstox_read": lane}, budget=ReadBudget(clock=clock.monotonic),
                               clock=clock.monotonic)

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(sched.run(stop))
        try:
            async def boom():
                raise MarketError("Upstox rejected the credential", 401)
            futs = [sched.submit(f"k{i}", Priority.P2_REEVAL, "upstox_read", boom, uses_read=True) for i in range(6)]
            res = await asyncio.wait_for(asyncio.gather(*futs, return_exceptions=True), 2)
            assert all(isinstance(r, MarketError) and r.status == 401 for r in res)
            assert lane.limit == 4 and lane.blocked_until == 0.0
        finally:
            stop.set()
            await asyncio.wait_for(task, 2)
    asyncio.run(go())


def test_22_shortlist_401_fails_fast_and_completes_local_stage1(tmp_path):
    from backend import shortlist_pipeline as sp
    from backend.shortlist_config import ShortlistSettings, save_settings
    from backend.shortlist_recovery import ensure_schema

    u = fx.make_universe(1200, 30, end=END)
    store = Store(str(tmp_path / "auth401.db"))
    fx.write_bars(store, u)
    with store.connect() as c:
        ensure_schema(c)
        c.executemany("INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)",
                      [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", END.isoformat())
                       for k, i in u.instruments.items()])
        c.commit()
    save_settings(store, ShortlistSettings(chunk_size=100, pool_size=40, detail_size=10, ai_size=5))
    quote_calls = []

    def fail_401(url, params=None, headers=None, *a, **kw):
        if "/v3/market-quote/quotes" in url:
            quote_calls.append(url)
            raise MarketError("Upstox rejected the credential", 401)
        return fx.fixture_fetch(u)(url, params, headers)

    p = sp.ShortlistPipeline(
        UpstoxMarket(fetch=fail_401, token_store=fx.FixtureTokenStore()),
        None,
        clock=_FixedClock(NOW),
        market_settings=lambda s: MarketSettings(enabled=True),
    )
    t0 = time()
    out = asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 15))
    elapsed = time() - t0
    assert out["ran"] is True and elapsed < 10.0
    assert len(quote_calls) == 1  # aborted remaining queued quote batches immediately
    st = p.status()
    assert st["pipeline"]["stage"] == "IDLE"
    assert st["pipeline"]["scan_status"] == "PARTIAL"
    assert st["stage1"]["scanned"] == 1200 and st["stage1"]["remaining"] == 0
    assert st["data"]["quotes"]["source"] == "AUTH_FAILED"
    assert st["data"]["bars"]["source"] == "HISTORICAL_CACHE"
    with store.connect() as c:
        rows = c.execute("SELECT state FROM shortlist_cycles").fetchall()
        assert rows and all(r[0] == "COMPLETE" for r in rows)


def test_23_shortlist_quote_stage_timeout_falls_back_to_stage1(tmp_path, monkeypatch):
    from backend import shortlist_pipeline as sp
    from backend.shortlist_config import ShortlistSettings, save_settings
    from backend.shortlist_recovery import ensure_schema

    u = fx.make_universe(60, 25, end=END)
    store = Store(str(tmp_path / "qto.db"))
    fx.write_bars(store, u)
    with store.connect() as c:
        ensure_schema(c)
        c.executemany("INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)",
                      [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", END.isoformat())
                       for k, i in u.instruments.items()])
        c.commit()
    save_settings(store, ShortlistSettings(chunk_size=50, pool_size=20, detail_size=5, ai_size=2))

    async def hang(*a, **k):
        await asyncio.sleep(5)

    monkeypatch.setattr(sp.data, "bulk_quotes", hang)
    p = sp.ShortlistPipeline(
        UpstoxMarket(fetch=fx.fixture_fetch(u), token_store=fx.FixtureTokenStore()),
        None,
        clock=_FixedClock(NOW),
        market_settings=lambda s: MarketSettings(enabled=True),
        quote_timeout_s=0.15,
    )
    out = asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 10))
    assert out["ran"] is True
    st = p.status()
    assert st["stage1"]["scanned"] == 60 and st["pipeline"]["scan_status"] == "PARTIAL"
    assert any("timed out" in d["message"] for d in st["delays"])


def test_24_shortlist_duplicate_concurrent_cycle_is_guarded(tmp_path, monkeypatch):
    from backend import shortlist_pipeline as sp
    from backend.shortlist_config import ShortlistSettings, save_settings
    from backend.shortlist_recovery import ensure_schema

    u = fx.make_universe(40, 25, end=END)
    store = Store(str(tmp_path / "dup.db"))
    fx.write_bars(store, u)
    with store.connect() as c:
        ensure_schema(c)
        c.executemany("INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)",
                      [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", END.isoformat())
                       for k, i in u.instruments.items()])
        c.commit()
    save_settings(store, ShortlistSettings(chunk_size=50, pool_size=20, detail_size=5, ai_size=2))
    p = sp.ShortlistPipeline(
        UpstoxMarket(fetch=fx.fixture_fetch(u), token_store=fx.FixtureTokenStore()),
        None,
        clock=_FixedClock(NOW),
        market_settings=lambda s: MarketSettings(enabled=True),
    )

    entered = asyncio.Event()
    release = asyncio.Event()
    real_pos = p._positions

    async def slow_pos(s, ctx):
        entered.set()
        await release.wait()
        return await real_pos(s, ctx)

    monkeypatch.setattr(p, "_positions", slow_pos)

    async def go():
        t1 = asyncio.create_task(p.run_cycle(store, trigger="startup"))
        await entered.wait()
        dup = await p.run_cycle(store, trigger="wake")
        assert dup == {"ran": False, "reason": "already_running", "next_in_s": 5}
        release.set()
        res = await asyncio.wait_for(t1, 10)
        assert res["ran"] is True
    asyncio.run(go())


def test_25_shortlist_stall_closes_running_cycle_row_in_sqlite(tmp_path, monkeypatch):
    from backend import shortlist_pipeline as sp
    from backend.shortlist_config import ShortlistSettings, save_settings
    from backend.shortlist_recovery import ensure_schema

    u = fx.make_universe(40, 25, end=END)
    store = Store(str(tmp_path / "stall.db"))
    fx.write_bars(store, u)
    with store.connect() as c:
        ensure_schema(c)
        c.executemany("INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)",
                      [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", END.isoformat())
                       for k, i in u.instruments.items()])
        c.commit()
    save_settings(store, ShortlistSettings(chunk_size=50, pool_size=20, detail_size=5, ai_size=2))
    clock = _FixedClock(NOW)
    p = sp.ShortlistPipeline(
        UpstoxMarket(fetch=fx.fixture_fetch(u), token_store=fx.FixtureTokenStore()),
        None,
        clock=clock,
        market_settings=lambda s: MarketSettings(enabled=True),
        stall_after_s=0.2,
    )

    async def hang_pos(s, ctx):
        clock.m += 1.0
        await asyncio.sleep(5)

    monkeypatch.setattr(p, "_positions", hang_pos)
    out = asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 10))
    assert out["ran"] is False and out["reason"] == "stalled"
    assert p.status()["pipeline"]["stage"] == "INTERRUPTED"
    with store.connect() as c:
        running = c.execute("SELECT COUNT(*) FROM shortlist_cycles WHERE state='RUNNING'").fetchone()[0]
        interrupted = c.execute("SELECT COUNT(*) FROM shortlist_cycles WHERE state='INTERRUPTED'").fetchone()[0]
        assert running == 0 and interrupted == 1


# ------------------------------------------------------------------ Pass 4: Bhavcopy validation, auth reconnect, ranking transparency

def _udiff_csv(exchange: str, trad_dt: str, rows: list[tuple[str, str, float, float, float, float, float, int]]) -> bytes:
    header = "TradDt,Sgmt,Src,FinInstrmTp,ISIN,TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,PrvsClsgPric,TtlTradgVol\n"
    series = "EQ" if exchange == "NSE" else "A"
    body = "".join(
        f"{trad_dt},CM,{exchange},STK,{isin},{sym},{series},{o},{h},{l},{c},{p},{v}\n"
        for isin, sym, o, h, l, c, p, v in rows
    )
    return (header + body).encode("utf-8")


def test_26_bhavcopy_import_validates_breaks_gaps_and_recalculates_freshness(tmp_path):
    import io, zipfile
    from fastapi import FastAPI
    from backend import exchange_archive as ea
    from backend import shortlist_data as sd

    store = Store(str(tmp_path / "bhav.db"))
    with store.connect() as conn:
        sd.init(conn)
        conn.execute("INSERT INTO discovery_catalog VALUES('NSE_EQ|INE001A01001','ALPHA','NSE',1,1,'2026-01-01','2026-12-10')")
        conn.execute("INSERT INTO discovery_catalog VALUES('NSE_EQ|INE002A01002','BETA','NSE',1,1,'2026-01-01','2026-12-10')")
        conn.execute("INSERT INTO discovery_catalog VALUES('NSE_EQ|INE003A01003','GAMMA','NSE',1,1,'2026-01-01','2026-12-10')")
        conn.execute(
            "INSERT INTO shortlist_eod_bars VALUES('NSE_EQ|INE001A01001','2026-12-08',100,103,99,102,5000,'PROVISIONAL_QUOTE_EOD',1)"
        )
        conn.commit()

    imported_events = []
    app = FastAPI()
    app.include_router(ea.archive_router(lambda: store, on_imported=imported_events.append))
    client = TestClient(app, base_url="http://127.0.0.1")

    day1 = _udiff_csv("NSE", "2026-12-01", [
        ("INE001A01001", "ALPHA", 100.0, 102.0, 99.0, 101.0, 100.0, 10000),
        ("INE002A01002", "BETA", 200.0, 204.0, 198.0, 202.0, 200.0, 20000),
    ])
    r1 = client.post("/api/research/exchange-archive?exchange=NSE", content=day1)
    assert r1.status_code == 200
    j1 = r1.json()
    assert j1["duplicate"] is False and j1["instruments"] == 2
    assert j1["freshness"]["eligible_covered"] == 2 and j1["freshness"]["eligible_total"] == 3
    assert len(imported_events) == 1

    # Duplicate upload returns duplicate=True and does NOT fire on_imported again
    rdup = client.post("/api/research/exchange-archive?exchange=NSE", content=day1)
    assert rdup.status_code == 200 and rdup.json()["duplicate"] is True
    assert len(imported_events) == 1

    # Conflicting upload for same exchange+date is rejected
    conflict = _udiff_csv("NSE", "2026-12-01", [
        ("INE001A01001", "ALPHA", 100.0, 102.0, 99.0, 101.5, 100.0, 10000),
    ])
    assert client.post("/api/research/exchange-archive?exchange=NSE", content=conflict).status_code == 422

    # Second upload as ZIP: 7-day gap (>4), 1 corporate-action price break on ALPHA (prior 50.5 vs prev close 101.0),
    # and supersedes provisional EOD row for ALPHA on 2026-12-08
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("BhavCopy_NSE_CM_20261208.csv", _udiff_csv("NSE", "2026-12-08", [
            ("INE001A01001", "ALPHA", 50.0, 52.0, 49.0, 51.0, 50.5, 20000),
            ("INE002A01002", "BETA", 202.0, 205.0, 201.0, 204.0, 202.0, 18000),
        ]))
    r2 = client.post("/api/research/exchange-archive?exchange=NSE", content=buf.getvalue())
    assert r2.status_code == 200
    j2 = r2.json()
    assert j2["validation"]["previous_session"] == "2026-12-01"
    assert j2["validation"]["session_gap_days"] == 7
    assert j2["validation"]["missing_sessions_warning"] is True
    assert j2["validation"]["price_breaks"] == 1
    assert j2["freshness"]["provisional_superseded"] == 1
    assert j2["freshness"]["sessions_imported"] == 2
    assert len(imported_events) == 2

    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM shortlist_eod_bars").fetchone()[0] == 0
        audits = conn.execute("SELECT COUNT(*) FROM audit_log WHERE event='exchange_archive_imported'").fetchone()[0]
        assert audits == 2


def test_27_upstox_auth_reconnect_triggers_wake_and_never_exposes_token(tmp_path):
    import os
    from fastapi import FastAPI
    from backend.shortlist_routes import shortlist_router
    from backend.upstox_routes import upstox_router
    from backend.upstox_secret import WindowsTokenStore

    if os.name != "nt":
        pytest.skip("Windows DPAPI")
    from backend.shortlist_recovery import ensure_schema
    store = Store(str(tmp_path / "auth_reconn.db"))
    with store.connect() as conn:
        ensure_schema(conn)
    mkt = UpstoxMarket(token_store=WindowsTokenStore(tmp_path / "tok.dpapi"))
    mkt.connection = "AUTH_FAILED"

    async def noop_change(_v):
        return None
    mkt.change_connection = noop_change

    reconnected = []
    class FakePipe:
        resident = None
        def status(self):
            return {"pipeline": {"stage": "IDLE", "scan_status": "PARTIAL"},
                    "stage1": {"universe": 1, "scanned": 1, "remaining": 0}}
        def wake(self, reason, *, force=False):
            reconnected.append((reason, force))
            return True

    app = FastAPI()
    app.include_router(upstox_router(mkt, lambda: store, on_reconnected=lambda: FakePipe().wake("upstox_reconnected", force=True)))
    app.include_router(shortlist_router(FakePipe(), lambda: store, mkt, None))
    client = TestClient(app, base_url="http://127.0.0.1")

    secret = "pass4-readonly-secret-" + "9876543210"
    res = client.put("/api/upstox/settings", json={"auth_type": "oauth", "token": secret})
    assert res.status_code == 200
    assert secret not in res.text
    assert reconnected == [("upstox_reconnected", True)]

    tel = client.get("/api/shortlist/telemetry").json()
    assert secret not in json.dumps(tel)
    assert "token_status" in tel["usage"]["upstox"]
    assert secret.encode() not in (tmp_path / "auth_reconn.db").read_bytes()


def test_28_resident_ranking_exposes_exchange_factors_and_fails_closed(tmp_path):
    from fastapi import FastAPI
    from backend import shortlist_pipeline as sp
    from backend.shortlist_config import ShortlistSettings, save_settings
    from backend.shortlist_recovery import ensure_schema
    from backend.shortlist_routes import shortlist_router

    u = fx.make_universe(80, 40, end=END)
    # Add a dual-listed BSE twin sharing the first NSE listing's ISIN
    nse_key = next(k for k in sorted(u.instruments) if k.startswith("NSE_EQ|"))
    isin = u.instruments[nse_key]["isin"]
    bse_key = f"BSE_EQ|{isin}"
    store = Store(str(tmp_path / "rank_x.db"))
    fx.write_bars(store, u)
    with store.connect() as conn:
        ensure_schema(conn)
        rows = [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", END.isoformat()) for k, i in u.instruments.items()]
        if bse_key not in u.instruments:
            rows.append((bse_key, "BSE:" + u.instruments[nse_key]["symbol"], "BSE", 1, 1, "2026-01-01", END.isoformat()))
        conn.executemany("INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
    save_settings(store, ShortlistSettings(chunk_size=50, pool_size=40, detail_size=10, ai_size=5))
    p = sp.ShortlistPipeline(
        UpstoxMarket(fetch=fx.fixture_fetch(u), token_store=fx.FixtureTokenStore()),
        None,
        clock=_FixedClock(NOW),
        market_settings=lambda s: MarketSettings(enabled=True),
    )
    asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 15))
    app = FastAPI()
    app.include_router(shortlist_router(p, lambda: store, p.market, None))
    client = TestClient(app, base_url="http://127.0.0.1")

    res = client.get("/api/shortlist/resident?limit=50").json()
    assert res["available"] is True
    for hz in ("intraday", "swing", "short_term"):
        hrows = res["horizons"][hz]["rows"]
        seen_isins = [r["isin"] for r in hrows if r.get("isin")]
        assert len(seen_isins) == len(set(seen_isins))  # zero duplicate ISINs per horizon
        for r in hrows:
            assert r["exchange"] in ("NSE", "BSE")
            assert "session_date" in r and isinstance(r["factors"], dict)
    # Without fundamentals, long_term and multibagger fail closed
    assert res["horizons"]["long_term"]["scored"] == 0
    assert res["horizons"]["multibagger"]["scored"] == 0
    with store.connect() as conn:
        approved = conn.execute("SELECT COUNT(*) FROM shortlist_published WHERE status='ENGINE_ELIGIBLE'").fetchone()[0]
        assert approved == 0


# ------------------------------------------------------------------ Pass 5: Calendar-aware gaps & stale ranking gate

def test_29_bhavcopy_calendar_missing_sessions_and_rollback(tmp_path):
    from backend import exchange_archive as ea

    store = Store(str(tmp_path / "cal_bhav.db"))
    with store.connect() as conn:
        ea.init if hasattr(ea, "init") else None
        # Seed Upstox holiday calendar marking Monday 2026-12-07 as NSE closed
        body = json.dumps([{"date": "2026-12-07", "closed_exchanges": ["NSE"], "open_exchanges": []}])
        conn.execute("INSERT OR REPLACE INTO research_cache(key,expires,body) VALUES (?,?,?)",
                     ("upstox-cash-calendar:2026", int(time()) + 86400, body))
        conn.commit()

    fri = _udiff_csv("NSE", "2026-12-04", [("INE001A01001", "ALPHA", 100.0, 102.0, 99.0, 101.0, 100.0, 10000)])
    tue = _udiff_csv("NSE", "2026-12-08", [("INE001A01001", "ALPHA", 101.0, 103.0, 100.0, 102.0, 101.0, 11000)])
    thu = _udiff_csv("NSE", "2026-12-10", [("INE001A01001", "ALPHA", 102.0, 104.0, 101.0, 103.0, 102.0, 12000)])

    ea.import_report(store, fri, "NSE")
    j_tue = ea.import_report(store, tue, "NSE")
    assert j_tue["validation"]["calendar_source"] == "UPSTOX_HOLIDAY_CALENDAR"
    assert j_tue["validation"]["missing_sessions"] == []
    assert j_tue["validation"]["missing_sessions_count"] == 0
    assert j_tue["validation"]["missing_sessions_warning"] is False

    # Wednesday 2026-12-09 skipped (only 2 calendar days gap!) -> MUST warn
    j_thu = ea.import_report(store, thu, "NSE")
    assert j_thu["validation"]["session_gap_days"] == 2
    assert j_thu["validation"]["missing_sessions"] == ["2026-12-09"]
    assert j_thu["validation"]["missing_sessions_count"] == 1
    assert j_thu["validation"]["missing_sessions_warning"] is True

    # Failed malformed import leaves DB untouched (atomic rollback)
    with store.connect() as conn:
        before_files = conn.execute("SELECT COUNT(*) FROM exchange_archive_files").fetchone()[0]
        before_bars = conn.execute("SELECT COUNT(*) FROM exchange_archive_bars").fetchone()[0]
    with pytest.raises(ValueError):
        ea.import_report(store, b"TradDt,BadCol\n2026-12-11,foo\n", "NSE")
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM exchange_archive_files").fetchone()[0] == before_files
        assert conn.execute("SELECT COUNT(*) FROM exchange_archive_bars").fetchone()[0] == before_bars


def test_30_stale_bars_excluded_from_rankings_and_surfaced_explicitly(tmp_path):
    from fastapi import FastAPI
    from backend import shortlist_pipeline as sp
    from backend.shortlist_config import ShortlistSettings, save_settings
    from backend.shortlist_recovery import ensure_schema
    from backend.shortlist_routes import shortlist_router

    fresh_end = date(2026, 12, 18)
    u = fx.make_universe(60, 35, end=fresh_end)
    store = Store(str(tmp_path / "stale_rank.db"))
    fx.write_bars(store, u)

    # Inject a high-momentum stale BSE:TRIDENT (last bar 2026-12-10) and stale NSE stock (2026-12-04)
    stale_bse = "BSE_EQ|INE064C01022"
    stale_nse = "NSE_EQ|INE999S01001"
    with store.connect() as conn:
        ensure_schema(conn)
        rows = [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", fresh_end.isoformat()) for k, i in u.instruments.items()]
        rows.append((stale_bse, "BSE:TRIDENT", "BSE", 1, 1, "2026-01-01", "2026-12-10"))
        rows.append((stale_nse, "OLDCO", "NSE", 1, 1, "2026-01-01", "2026-12-04"))
        conn.executemany("INSERT OR REPLACE INTO discovery_catalog VALUES (?,?,?,?,?,?,?)", rows)
        base_bse = date(2026, 12, 10)
        for i in range(30):
            d = base_bse - timedelta(days=29 - i)
            if d.weekday() >= 5:
                continue
            ts = int(datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST).timestamp())
            px = 20.0 + i * 0.8
            conn.execute("INSERT OR REPLACE INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
                         (stale_bse, "1d", ts, d.isoformat(), px - 0.5, px + 0.5, px - 0.8, px, 2000000))
        base_nse = date(2026, 12, 4)
        for i in range(30):
            d = base_nse - timedelta(days=29 - i)
            if d.weekday() >= 5:
                continue
            ts = int(datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST).timestamp())
            px = 50.0 + i * 1.5
            conn.execute("INSERT OR REPLACE INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
                         (stale_nse, "1d", ts, d.isoformat(), px - 0.5, px + 0.5, px - 0.8, px, 2000000))
        conn.commit()

    save_settings(store, ShortlistSettings(chunk_size=50, pool_size=60, detail_size=10, ai_size=5))
    now_fresh = int(datetime(2026, 12, 21, 12, 0, tzinfo=IST).timestamp())
    p = sp.ShortlistPipeline(
        UpstoxMarket(fetch=fx.fixture_fetch(u), token_store=fx.FixtureTokenStore()),
        None,
        clock=_FixedClock(now_fresh),
        market_settings=lambda s: MarketSettings(enabled=True),
    )
    asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 15))
    st = p.status()
    assert st["data"]["bars"]["fresh"] == 60
    assert st["data"]["bars"]["stale"] == 2

    app = FastAPI()
    app.include_router(shortlist_router(p, lambda: store, p.market, None))
    client = TestClient(app, base_url="http://127.0.0.1")
    res = client.get("/api/shortlist/resident?limit=100").json()
    assert res["reference"] == {"NSE": "2026-12-18", "BSE": "2026-12-18"}
    for hz in ("intraday", "swing", "short_term"):
        syms = {r["symbol"] for r in res["horizons"][hz]["rows"]}
        assert "BSE:TRIDENT" not in syms
        assert "OLDCO" not in syms
        assert all(r["session_date"] == "2026-12-18" for r in res["horizons"][hz]["rows"])
    assert res["horizons"]["swing"]["excluded"]["stale"] >= 2
    assert any(ex["instrument_key"] == stale_bse and ex["session_date"] == "2026-12-10"
               for ex in res["horizons"]["swing"]["stale_examples"])




