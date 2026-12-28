"""Stabilization tests for release/rc1 (Steps 1-5):
- ORIENTHOT validated REST fallback marks (WS missing, REST ok/fail/stale/invalid, WS reconnect, stop protection)
- Startup state machine safety gates (FEED_WAIT->READY, missing marker, bad reconcile, stale feed, Emergency Stop)
- Shortlist queue supersede, queue_health dispatch block reason, backlog classifier, and safe revalidation
- Truthful 5-specialist status taxonomy (SUCCESS, NEUTRAL_PASS, SKIPPED, TIMEOUT, PROVIDER_ERROR, INSUFFICIENT_DATA)
- Upstox auth-type-aware token expiry status and held-position pinning in critical stream slots
"""
from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend.core import Store, execute, snapshot
from backend.engine import Engine, EngineConfig, ROLES, Review
from backend.graceful_lifecycle import (
    StartupStateMachine,
    handle_open_session_on_startup,
)
from backend.lifecycle import IST
from backend.shortlist_config import ShortlistSettings
from backend.shortlist_research import (
    ResearchDispatcher,
    classify_queue_backlog,
    queue_health,
    revalidate_for_requeue,
)
from backend.upstox import MarketSettings, UpstoxMarket


def _make_store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "stab.db")
    return s


def _make_market(tmp_path: Path) -> UpstoxMarket:
    # Dummy secret store that never touches Windows DPAPI or real tokens.
    secret_path = tmp_path / "no_token.bin"
    tok_store = SimpleNamespace(
        path=secret_path,
        load=lambda: None,
        save=lambda _v: None,
        delete=lambda: None,
    )
    m = UpstoxMarket(token_store=tok_store, fetch=lambda *_a, **_kw: b"{}")
    m.connection = "CONNECTED"
    m.enabled = True
    m.segments = {"NSE_EQ": "NORMAL_OPEN", "BSE_EQ": "NORMAL_OPEN"}
    return m


def _seed_position(store: Store, symbol: str, qty: int, avg_price: float) -> None:
    cost_paise = round(qty * avg_price * 100)
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO positions(symbol, quantity, average_price, updated_at, cost_paise) VALUES(?,?,?,?,?)",
            (symbol, qty, avg_price, "2026-12-28T05:22:15+00:00", cost_paise),
        )


# ---------------------------------------------------------------------------
# 1. ORIENTHOT market-mark recovery & validated REST fallback
# ---------------------------------------------------------------------------

def test_rest_fallback_marks_lifecycle_and_validation(tmp_path):
    store = _make_store(tmp_path)
    market = _make_market(tmp_path)
    now = 1_800_000_000.0

    # Seed open paper position ORIENTHOT x 4 @ 180.18
    _seed_position(store, "ORIENTHOT", 4, 180.18)

    # 1a. Missing WS and REST -> fail-closed mark=None
    pm_miss = market.position_marks(["ORIENTHOT"], now=now)
    assert pm_miss["ORIENTHOT"]["valid"] is False
    assert pm_miss["ORIENTHOT"]["price"] is None
    assert pm_miss["ORIENTHOT"]["quote_source"] == "NONE"
    snap_miss = snapshot(store, {}, position_marks=pm_miss)
    assert snap_miss["positions"][0]["mark"] is None
    assert snap_miss["market_value"] is None
    assert snap_miss["equity"] is None

    # 1b. Invalid/stale REST quotes rejected
    bad_rows = {
        "ORIENTHOT": (
            {"price": -10.0, "trade_time": now - 5, "fetched_at": now - 1, "volume": 100},
            None,
        ),
        "STALE_T": (
            {"price": 100.0, "trade_time": now - 600, "fetched_at": now - 1, "volume": 100},
            None,
        ),
        "STALE_F": (
            {"price": 100.0, "trade_time": now - 5, "fetched_at": now - 120, "volume": 100},
            None,
        ),
        "NAN_P": (
            {"price": float("nan"), "trade_time": now - 5, "fetched_at": now - 1, "volume": 100},
            None,
        ),
        "ZERO_V": (
            {"price": 100.0, "trade_time": now - 5, "fetched_at": now - 1, "volume": 0},
            None,
        ),
    }
    res = market.record_rest_quotes(bad_rows, now=now)
    assert res["ORIENTHOT"]["reject_reason"] == "invalid_price"
    assert res["STALE_T"]["reject_reason"] == "stale_trade_time"
    assert res["STALE_F"]["reject_reason"] == "stale_fetch_time"
    assert res["NAN_P"]["reject_reason"] == "invalid_price"
    assert res["ZERO_V"]["reject_reason"] == "zero_volume"
    assert market.position_marks(["ORIENTHOT"], now=now)["ORIENTHOT"]["valid"] is False

    # 1c. Valid REST quote (trade 90s old, fetched 2s ago) -> REST_FALLBACK valid!
    good = market.record_rest_quotes(
        {"ORIENTHOT": ({"price": 178.5, "trade_time": now - 90, "fetched_at": now - 2, "volume": 5000, "change_pct": 1.25}, None)},
        now=now,
    )
    assert good["ORIENTHOT"]["stored"] is True
    pm_fb = market.position_marks(["ORIENTHOT"], now=now)
    assert pm_fb["ORIENTHOT"]["valid"] is True
    assert pm_fb["ORIENTHOT"]["quote_source"] == "REST_FALLBACK"
    assert pm_fb["ORIENTHOT"]["fallback"] is True
    assert pm_fb["ORIENTHOT"]["price"] == 178.5
    assert pm_fb["ORIENTHOT"]["freshness_s"] == 90.0

    snap_fb = snapshot(store, {}, position_marks=pm_fb)
    pos = snap_fb["positions"][0]
    assert pos["mark"] == 178.5
    assert pos["mark_source"] == "REST_FALLBACK"
    assert pos["mark_fallback"] is True
    assert snap_fb["market_value"] == round(4 * 178.5, 2)
    assert snap_fb["equity"] is not None

    # 1d. WS reconnect with fresh LIVE tick supersedes REST_FALLBACK
    market.quotes["ORIENTHOT"] = {
        "price": 179.25, "trade_time": now - 2, "received_at": now - 1,
        "segment": "NSE_EQ", "volume": 6000, "change_pct": 1.67,
    }
    pm_ws = market.position_marks(["ORIENTHOT"], now=now)
    assert pm_ws["ORIENTHOT"]["valid"] is True
    assert pm_ws["ORIENTHOT"]["quote_source"] == "WS_LIVE"
    assert pm_ws["ORIENTHOT"]["fallback"] is False
    assert pm_ws["ORIENTHOT"]["price"] == 179.25

    # 1e. REST quote ages past 90s fetch window & WS goes stale -> fail-closed again
    pm_aged = market.position_marks(["ORIENTHOT"], now=now + 120)
    assert pm_aged["ORIENTHOT"]["valid"] is False
    assert pm_aged["ORIENTHOT"]["price"] is None


def test_engine_protect_rest_fallback_triggers_stop_exit(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    market = _make_market(tmp_path)
    market.catalog = {"ORIENTHOT": {"instrument_key": "NSE_EQ|INE750A01020", "autonomous_eligible": True}}
    _seed_position(store, "ORIENTHOT", 4, 180.0)
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO managed_positions(symbol,stop,target) VALUES('ORIENTHOT',176.5,187.0)")

    now = time()
    # WS has NO live tick for ORIENTHOT; REST returns quote breaching stop with valid executable bid
    rest_quote = {
        "price": 175.0,
        "trade_time": now - 10,
        "fetched_at": now,
        "volume": 10000,
        "bid": 174.9,
        "ask": 175.1,
        "bid_levels": [(174.9, 100)],
        "instrument_key": "NSE_EQ|INE750A01020",
        "change_pct": -2.5,
    }
    import backend.engine as eng_mod
    monkeypatch.setattr(eng_mod, "collect", lambda *_a, **_kw: (int(now), {"ORIENTHOT": (rest_quote, None)}))
    monkeypatch.setattr(eng_mod, "load_settings", lambda _s: MarketSettings(enabled=True))

    eng = Engine(market, MagicMock(), MagicMock(), discovery=object())
    eng._last_held_rest_poll = 0.0
    eng.protect(store)

    # REST fallback should have executed stop exit
    with store.connect() as conn:
        rem = conn.execute("SELECT quantity FROM positions WHERE symbol='ORIENTHOT'").fetchone()
    assert rem is None or rem[0] == 0
    assert market.rest_quotes.get("ORIENTHOT", {}).get("price") == 175.0


# ---------------------------------------------------------------------------
# 2. Startup state machine & admission safety gates
# ---------------------------------------------------------------------------

def test_startup_state_machine_gates_and_emergency_stop_cooloff_reset(tmp_path):
    sm = StartupStateMachine(cooloff_s=180, health_timeout_s=300)
    t0 = 1_800_000_000

    # Unresolved reconciliation -> RECONCILING, then BLOCKED after timeout
    assert sm.advance(reconcile_ok=False, feeds_ok=True, now=t0) == "RECONCILING"
    assert sm.entries_allowed() is False
    assert sm.advance(reconcile_ok=False, feeds_ok=True, now=t0 + 301) == "BLOCKED"
    assert sm.entries_allowed() is False

    # Fresh machine: FEED_WAIT -> READY after cooloff; stale feed resets cooloff
    sm2 = StartupStateMachine(cooloff_s=180, health_timeout_s=300)
    assert sm2.advance(reconcile_ok=True, feeds_ok=True, now=t0) == "FEED_WAIT"
    assert sm2.entries_allowed() is False
    assert sm2.advance(reconcile_ok=True, feeds_ok=True, now=t0 + 100) == "FEED_WAIT"
    # Stale feed drops feed_ok_at
    assert sm2.advance(reconcile_ok=True, feeds_ok=False, now=t0 + 120) == "FEED_WAIT"
    assert sm2.feed_ok_at is None
    # Feed returns; Emergency Stop MUST block AND reset feed_ok_at
    assert sm2.advance(reconcile_ok=True, feeds_ok=True, now=t0 + 130) == "FEED_WAIT"
    assert sm2.advance(reconcile_ok=True, feeds_ok=True, emergency_stop=True, now=t0 + 200) == "BLOCKED"
    assert sm2.feed_ok_at is None
    assert sm2.entries_allowed() is False
    # Clearing Emergency Stop STILL enforces full 180s cool-off
    assert sm2.advance(reconcile_ok=True, feeds_ok=True, emergency_stop=False, now=t0 + 210) == "FEED_WAIT"
    assert sm2.advance(reconcile_ok=True, feeds_ok=True, emergency_stop=False, now=t0 + 389) == "FEED_WAIT"
    assert sm2.advance(reconcile_ok=True, feeds_ok=True, emergency_stop=False, now=t0 + 390) == "READY"
    assert sm2.entries_allowed() is True

    # Missing restart marker -> open session marked INTERRUPTED (crash path unchanged)
    store = _make_store(tmp_path)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) VALUES(?,?,?,?,?,?,?,?)",
            ("s-crash", "2026-12-28", "ACTIVE", t0 - 600, t0 + 3600, t0 + 3600, "{}", "{}"),
        )
    res = handle_open_session_on_startup(store, now=t0)
    assert res["action"] == "INTERRUPTED"
    assert res["valid_marker"] is False
    with store.connect() as conn:
        st = conn.execute("SELECT state FROM trading_sessions WHERE id='s-crash'").fetchone()[0]
    assert st == "INTERRUPTED"


# ---------------------------------------------------------------------------
# 3. Shortlist queue supersede, queue_health, classifier, and revalidation
# ---------------------------------------------------------------------------

def test_shortlist_supersede_health_classifier_and_revalidation(tmp_path):
    store = _make_store(tmp_path)
    disp = ResearchDispatcher(store)
    now = 1_800_000_000

    # Enqueue two different fingerprints for same (symbol, horizon) -> older MUST be DROPPED as superseded
    d1 = SimpleNamespace(symbol="ACUTAAS", horizon="swing", fingerprint="fp-1")
    d2 = SimpleNamespace(symbol="ACUTAAS", horizon="swing", fingerprint="fp-2")
    with store.connect() as conn:
        id1 = disp.enqueue(conn, d1, trigger_key=None, now=now - 100)
        id2 = disp.enqueue(conn, d2, trigger_key=None, now=now - 10)
        assert id1 != id2
        r1 = conn.execute("SELECT state, outcome FROM shortlist_research WHERE id=?", (id1,)).fetchone()
        r2 = conn.execute("SELECT state FROM shortlist_research WHERE id=?", (id2,)).fetchone()
        assert r1["state"] == "DROPPED"
        assert "superseded_by_newer_evidence" in r1["outcome"]
        assert r2["state"] == "QUEUED"

        # Add an EXPIRED_UNRUN row and an exchange-mismatched BSE row
        conn.execute(
            "INSERT INTO shortlist_research(symbol,horizon,fingerprint,state,queued_at,expires_at) VALUES(?,?,?,?,?,?)",
            ("TRUALT", "intraday", "fp-exp", "EXPIRED_UNRUN", now - 5000, now - 3200),
        )
        conn.execute(
            "INSERT INTO shortlist_research(symbol,horizon,fingerprint,state,queued_at,expires_at) VALUES(?,?,?,?,?,?)",
            ("BSE:SONACOMS", "intraday", "fp-bse", "EXPIRED_UNRUN", now - 4000, now - 2200),
        )
        # Ensure research_ai_requests exists with 96 calls used today
        from datetime import datetime
        day_str = datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d")
        conn.execute("INSERT OR IGNORE INTO research_runs(id,state,created,expires,settings) VALUES('r-used','RUNNING',?,?,?)", (now - 500, now + 3600, "{}"))
        conn.execute("INSERT OR IGNORE INTO shortlist_research_runs(research_id,day,created_at) VALUES('r-used',?,?)", (day_str, now - 500))
        conn.executemany(
            """INSERT INTO research_ai_requests(id,session_id,agent,symbol,provider,day,state,input_tokens,output_tokens,reserved_microusd,estimated_microusd,started)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(f"req-{i}", "r-used", "Momentum", "TEST", "gemini", day_str, "DONE", 10, 10, 0, 0, now - 500 + i) for i in range(96)],
        )

        # queue_health detects DAILY_BUDGET_BELOW_JOB_MIN (150 - 96 - 45 = 9 < 10)
        settings = ShortlistSettings(ai_daily_calls=150)
        qh = queue_health(conn, settings=settings, now=now, active_workers=0)
        assert qh["queued"] == 1
        assert qh["expired_unrun"] == 2
        assert qh["ai_used_today"] == 96
        assert qh["budget_free_for_ordinary"] == 9
        assert qh["dispatch_blocked_reason"] == "DAILY_BUDGET_BELOW_JOB_MIN"

        # Backlog classification
        classified = classify_queue_backlog(conn, now=now, active_exchange="NSE", authorized_horizons={"intraday", "swing"})
        by_sym = {c["symbol"]: c for c in classified}
        assert by_sym["TRUALT"]["classification"] == "expired"
        assert by_sym["BSE:SONACOMS"]["classification"] == "blocked"
        assert by_sym["ACUTAAS"]["classification"] == "recoverable"

        # Revalidation rejects stale BUY replay, stale quote, expired gate, unauthorized horizon, duplicate
        ok, reason = revalidate_for_requeue(
            conn, {"symbol": "FRESHCO", "horizon": "intraday", "queued_at": now - 60, "action": "BUY"},
            now=now, quote={"source": "LIVE", "trade_time": now - 5},
            gate_verdict={"verdict": "PASS", "expires_at": now + 600},
            authorized_horizons={"intraday"},
        )
        assert (ok, reason) == (False, "stale_buy_replay_prohibited")

        ok2, reason2 = revalidate_for_requeue(
            conn, {"symbol": "FRESHCO", "horizon": "intraday", "queued_at": now - 60},
            now=now, quote={"source": "STALE", "trade_time": now - 5},
            gate_verdict={"verdict": "PASS", "expires_at": now + 600},
            authorized_horizons={"intraday"},
        )
        assert (ok2, reason2) == (False, "stale_or_missing_quote")

        ok3, reason3 = revalidate_for_requeue(
            conn, {"symbol": "FRESHCO", "horizon": "intraday", "queued_at": now - 60},
            now=now, quote={"source": "LIVE", "trade_time": now - 5},
            gate_verdict={"verdict": "PASS", "expires_at": now - 1},
            authorized_horizons={"intraday"},
        )
        assert (ok3, reason3) == (False, "investor_gate_expired")

        ok4, reason4 = revalidate_for_requeue(
            conn, {"symbol": "FRESHCO", "horizon": "intraday", "queued_at": now - 60},
            now=now, quote={"source": "LIVE", "trade_time": now - 5},
            gate_verdict={"verdict": "PASS", "expires_at": now + 600},
            authorized_horizons={"intraday"},
        )
        assert (ok4, reason4) == (True, "ok")


# ---------------------------------------------------------------------------
# 4. Truthful 5-specialist status taxonomy & prescreen skip rationales
# ---------------------------------------------------------------------------

def test_cost_feasibility_prescreen_emits_skipped_status_not_missing_candles(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    market = _make_market(tmp_path)
    market.quotes["TESTCO"] = {
        "price": 500.0, "trade_time": time(), "received_at": time(),
        "segment": "NSE_EQ", "volume": 50000, "change_pct": 1.0,
    }
    prov = SimpleNamespace(key_count=lambda *_a, **_kw: 0)
    eng = Engine(market, prov, MagicMock(), discovery=None)

    async def fake_evidence(_store, _row, **_kw):
        return {
            "symbol": "TESTCO",
            "issuer": "INE000A01011",
            "evidence": {
                "market": {"indicators": {"completed_bars": 20}},
                "fundamental": {"revenue": 100},
                "ownership": {"promoter_pct": 55},
            },
            "issues": {},
            "blocked": False,
        }

    monkeypatch.setattr(eng, "evidence", fake_evidence)
    cfg = EngineConfig(cost_feasibility_prescreen=True)
    row = {"symbol": "TESTCO", "price": 500.0, "momentum_score": 88.0, "strategy": "intraday"}
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) VALUES('s1','2026-12-28','ACTIVE',unixepoch()-60,unixepoch()+3600,unixepoch()+3600,'{}','{}')"
        )
        conn.execute(
            "INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,attempts,state,evidence_version,payload,idempotency_key,available_at) VALUES('cid-1','s1','Main Brain','TESTCO','EVALUATE',1,unixepoch(),unixepoch()+3600,1,'LEASED','v1','{}','k1',unixepoch())"
        )
        conn.execute(
            "INSERT INTO opportunity_records(id,session_id,symbol,discovered,expires,reference_paise,strategy,state,evidence_links) VALUES('cid-1','s1','TESTCO',unixepoch(),unixepoch()+3600,50000,'intraday','DISCOVERED','[]')"
        )
    # Seed authorized intraday strategy with 2%/4%/1.5 so cost_feasibility_prescreen triggers (net R:R ~1.427 < 1.5)
    from backend import strategy_book
    with store.connect() as conn:
        book = strategy_book.load(conn)
    book.strategies["intraday"] = strategy_book.Strategy(
        authorized=True, capital_rupees=7500, max_positions=3,
        max_trade_risk_rupees=50, min_hold_days=0, max_hold_days=0,
        min_score=0, min_reward_risk=1.5, stop_pct=2.0, target_pct=4.0,
    )
    strategy_book.save(store, book)

    res = asyncio.run(eng.evaluate_candidate(store, cfg, row, "cid-1", allow_entry=False, session_id=None))
    assert res["action"] == "HOLD"
    for rep in res["reports"]:
        assert rep["status"] == "SKIPPED"
        assert rep["symbol"] == "TESTCO"
        assert "cost-feasibility prescreen" in rep["rationale"].lower()
        assert "missing completed market candles" not in rep["rationale"].lower()
        assert rep["provider"] is None
        assert rep["model"] is None


# ---------------------------------------------------------------------------
# 5. Upstox auth-type-aware token status & held-position pinning
# ---------------------------------------------------------------------------

def test_upstox_oauth_token_status_and_held_position_pinning(tmp_path):
    market = _make_market(tmp_path)
    now = time()

    # Daily OAuth with 13.8h remaining -> VALID (not false EXPIRING_SOON)
    market.token_metadata = lambda: {"exp": int(now + 49595), "iat": int(now - 3600)}
    st_valid = market.status(MarketSettings(auth_type="oauth", enabled=True))
    assert st_valid["token_status"] == "VALID"

    # Daily OAuth with 1h remaining -> EXPIRING_SOON
    market.token_metadata = lambda: {"exp": int(now + 3600), "iat": int(now - 80000)}
    st_soon = market.status(MarketSettings(auth_type="oauth", enabled=True))
    assert st_soon["token_status"] == "EXPIRING_SOON"

    # Daily OAuth expired -> EXPIRED
    market.token_metadata = lambda: {"exp": int(now - 10), "iat": int(now - 90000)}
    st_exp = market.status(MarketSettings(auth_type="oauth", enabled=True))
    assert st_exp["token_status"] == "EXPIRED"

    # Analytics (long-lived) token with 5 days remaining -> EXPIRING_SOON
    market.token_metadata = lambda: {"exp": int(now + 5 * 86400), "iat": int(now - 86400)}
    st_ext = market.status(MarketSettings(auth_type="analytics", enabled=True))
    assert st_ext["token_status"] == "EXPIRING_SOON"

    # Held positions stay pinned in critical stream slots even when absent from discovery_priority
    cat = {
        f"SYM{i}": {"instrument_key": f"NSE_EQ|INE{i:06d}0101", "segment": "NSE_EQ"}
        for i in range(60)
    }
    cat["ORIENTHOT"] = {"instrument_key": "NSE_EQ|INE750A01020", "segment": "NSE_EQ"}
    cat["QPOWER"] = {"instrument_key": "NSE_EQ|INE0SII01026", "segment": "NSE_EQ"}
    market.instrument_catalog = lambda _s: dict(cat)
    market.catalog = dict(cat)
    market.prioritize(["ORIENTHOT", "QPOWER"])
    market.set_discovery_priorities({}, tuple(f"SYM{i}" for i in range(60)))
    keys = market.keys(MarketSettings(auth_type="oauth", enabled=True, universe_limit=20, rotate_subscriptions=True))
    assert "ORIENTHOT" in keys
    assert "QPOWER" in keys
    assert "access_token" not in json.dumps(st_valid).lower()


def test_five_specialists_status_taxonomy_and_neutral_pass_isolation(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    market = _make_market(tmp_path)
    prov = SimpleNamespace(key_count=lambda *_a, **_kw: 0)
    eng = Engine(market, prov, MagicMock(), discovery=None)

    async def fake_evidence(_store, _row, **_kw):
        return {
            "symbol": "ALPHACO",
            "issuer": "INE111A01011",
            "evidence": {
                "market": {"indicators": {"completed_bars": 20}},
                "fundamental": {"revenue": 100},
                "ownership": {"promoter_pct": 55},
            },
            "issues": {},
            "blocked": False,
        }

    async def fake_review(_store, role, _prov, _ev, _timeout, _model, _sid, cid):
        if role == "Momentum":
            eng._review_assignments[(cid, role)] = {"provider": "gemini", "model": "gemini-3.5-flash-lite", "attempts": 1}
            return (Review(decision="APPROVE", evidence=["market"], rationale="Strong momentum", limitations="None", objections=[]), 1200, None)
        if role == "Fundamental Research":
            eng._review_assignments[(cid, role)] = {"provider": "gemini", "model": "gemini-3.5-flash", "attempts": 1}
            return (Review(decision="APPROVE", evidence=["fundamental"], rationale="Healthy growth", limitations="None", objections=[]), 2100, None)
        if role == "Quantitative":
            eng._review_assignments[(cid, role)] = {"provider": "groq", "model": "qwen/qwen3.8-27b", "attempts": 1}
            return (None, 5000, "Request timed out")
        if role == "Critical Review":
            eng._review_assignments[(cid, role)] = {"provider": "groq", "model": "qwen/qwen3.8-27b", "attempts": 1}
            return (None, 900, "Provider 503 error")
        return (None, 0, "unexpected")

    monkeypatch.setattr(eng, "evidence", fake_evidence)
    monkeypatch.setattr(eng, "review", fake_review)
    # Seed a stale News assignment to prove NEUTRAL_PASS never inherits it
    eng._review_assignments[("cid-tax", "News")] = {"provider": "gemini", "model": "stale-model", "attempts": 1}
    cfg = EngineConfig(cost_feasibility_prescreen=False, allow_no_news_neutral_pass=True)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) VALUES('s2','2026-12-28','ACTIVE',unixepoch()-60,unixepoch()+3600,unixepoch()+3600,'{}','{}')"
        )
        conn.execute(
            "INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,attempts,state,evidence_version,payload,idempotency_key,available_at) VALUES('cid-tax','s2','Main Brain','ALPHACO','EVALUATE',1,unixepoch(),unixepoch()+3600,1,'LEASED','v1','{}','k2',unixepoch())"
        )
        conn.execute(
            "INSERT INTO opportunity_records(id,session_id,symbol,discovered,expires,reference_paise,strategy,state,evidence_links) VALUES('cid-tax','s2','ALPHACO',unixepoch(),unixepoch()+3600,50000,'intraday','DISCOVERED','[]')"
        )

    res = asyncio.run(eng.evaluate_candidate(store, cfg, {"symbol": "ALPHACO", "price": 500.0, "momentum_score": 85.0, "strategy": "intraday"}, "cid-tax", allow_entry=False, session_id=None))
    by_agent = {r["agent"]: r for r in res["reports"]}
    assert by_agent["Momentum"]["status"] == "SUCCESS"
    assert by_agent["Momentum"]["provider"] == "gemini"
    assert by_agent["Momentum"]["evidence_refs"] == ["market"]
    assert by_agent["Momentum"]["latency_ms"] == 1200
    assert by_agent["Fundamental Research"]["status"] == "SUCCESS"
    assert by_agent["Quantitative"]["status"] == "TIMEOUT"
    assert by_agent["Critical Review"]["status"] == "PROVIDER_ERROR"
    assert by_agent["News"]["status"] == "NEUTRAL_PASS"
    assert by_agent["News"]["provider"] is None
    assert by_agent["News"]["model"] is None


def test_main_brain_synthesis_and_independent_risk_guardian(tmp_path, monkeypatch):
    """Verify Main Brain receives real 5-specialist outputs (not placeholders) and RiskEngine independently blocks breaching orders."""
    from backend.core import RiskEngine
    from backend.engine import CriticalReview

    store = _make_store(tmp_path)
    market = _make_market(tmp_path)
    captured = {}

    async def fake_paid(_store, prompt, payload, **_kw):
        captured["prompt"] = prompt
        captured["payload"] = payload
        return ("All five specialists approved SYNTHCO with bounded risk.", {"provider": "gemini", "model": "gemini-3.5-flash", "cost_inr": 0.05, "latency_ms": 450})

    prov = SimpleNamespace(
        key_count=lambda *_a, **_kw: 1,
        main_agent_paid_complete=fake_paid,
    )
    eng = Engine(market, prov, MagicMock(), discovery=None)

    async def fake_evidence(_store, _row, **_kw):
        return {
            "symbol": "SYNTHCO",
            "issuer": "INE222A01011",
            "evidence": {
                "market": {"indicators": {"completed_bars": 20}},
                "news": {"articles": [{"title": "Order win"}]},
                "fundamental": {"revenue": 500},
                "ownership": {"promoter_pct": 60},
            },
            "issues": {},
            "blocked": False,
        }

    async def fake_review(_store, role, _prov, _ev, _timeout, _model, _sid, cid):
        eng._review_assignments[(cid, role)] = {"provider": "gemini", "model": "gemini-3.5-flash-lite", "attempts": 1}
        if role == "Critical Review":
            return (CriticalReview(decision="APPROVE", evidence=["market"], rationale=f"{role} verified real evidence", limitations="None", objections=[], objections_checked=["liquidity"], unresolved_risks=[]), 800, None)
        return (Review(decision="APPROVE", evidence=["market"], rationale=f"{role} verified real evidence", limitations="None", objections=[]), 800, None)

    monkeypatch.setattr(eng, "evidence", fake_evidence)
    monkeypatch.setattr(eng, "review", fake_review)
    cfg = EngineConfig(cost_feasibility_prescreen=False, allow_no_news_neutral_pass=False)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) VALUES('s3','2026-12-28','ACTIVE',unixepoch()-60,unixepoch()+3600,unixepoch()+3600,'{}','{}')"
        )
        conn.execute(
            "INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,attempts,state,evidence_version,payload,idempotency_key,available_at) VALUES('cid-mb','s3','Main Brain','SYNTHCO','EVALUATE',1,unixepoch(),unixepoch()+3600,1,'LEASED','v1','{}','k3',unixepoch())"
        )
        conn.execute(
            "INSERT INTO opportunity_records(id,session_id,symbol,discovered,expires,reference_paise,strategy,state,evidence_links) VALUES('cid-mb','s3','SYNTHCO',unixepoch(),unixepoch()+3600,50000,'intraday','DISCOVERED','[]')"
        )

    res = asyncio.run(eng.evaluate_candidate(store, cfg, {"symbol": "SYNTHCO", "price": 500.0, "momentum_score": 90.0, "strategy": "intraday"}, "cid-mb", allow_entry=False, session_id=None))
    assert "main_brain_synthesis" in res
    assert len(captured["payload"]["specialists"]) == 5
    for sp in captured["payload"]["specialists"]:
        # News may be downgraded to HOLD by apply_news_policy when mock article lacks verified corroboration metadata.
        assert sp["verdict"] == ("HOLD" if sp["agent"] == "News" else "BUY")
        assert sp["rationale"]
    for rep in res["reports"]:
        assert rep["status"] == "SUCCESS"
        assert rep["symbol"] == "SYNTHCO"

    # Risk Guardian independently rejects a BUY exceeding ₹2,500 cap even after 5/5 approvals
    risk = RiskEngine()
    with store.connect() as conn:
        ok, reason = risk.validate(conn, "SYNTHCO", "BUY", 10, 500.0)
    assert ok is False
    assert "2,500" in reason


