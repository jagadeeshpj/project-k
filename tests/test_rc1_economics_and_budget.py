"""Evidence & regression tests for RC1 economics, AI budget allocation, and research queue operation (Sections A, B, C)."""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend import strategy_book
from backend.cash_equity_costs import equity_charges, horizon_cost_feasibility
from backend.core import Store
from backend.engine import CriticalReview, Engine, EngineConfig, Review
from backend.graceful_lifecycle import DrainController
from backend.lifecycle import IST, paise
from backend.shortlist_config import ShortlistSettings
from backend.shortlist_research import (
    ResearchDispatcher,
    budget_block_reason,
    queue_health,
    revalidate_for_requeue,
)
from backend.upstox import UpstoxMarket


def _make_market(tmp_path: Path) -> UpstoxMarket:
    tok_store = SimpleNamespace(path=tmp_path / "no_tok", load=lambda: None, save=lambda _v: None, delete=lambda: None)
    m = UpstoxMarket(token_store=tok_store, fetch=lambda *_a, **_kw: b"{}")
    m.connection = "CONNECTED"
    m.enabled = True
    m.segments = {"NSE_EQ": "NORMAL_OPEN", "BSE_EQ": "NORMAL_OPEN"}
    return m


def _seed_usage(conn, day_str: str, n: int, now: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO research_runs(id,state,created,expires,settings) VALUES('r-prev','COMPLETE',?,?,?)",
        (now - 600, now + 3600, "{}"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO shortlist_research_runs(research_id,day,created_at) VALUES('r-prev',?,?)",
        (day_str, now - 600),
    )
    conn.executemany(
        """INSERT INTO research_ai_requests(id,session_id,agent,symbol,provider,day,state,input_tokens,output_tokens,reserved_microusd,estimated_microusd,started)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(f"prev-{i}", "r-prev", "Momentum", "TEST", "gemini", day_str, "DONE", 150, 60, 0, 0, now - 600 + i) for i in range(n)],
    )


def test_intraday_economics_and_independent_swing_fallback(tmp_path, monkeypatch):
    # A2/A3: Exact reproduction of intraday 2%/4% R:R & buy/sell-side charge rules
    cf0 = horizon_cost_feasibility(
        "intraday", paise(500.0), 7500 * 100, 0,
        stop_pct=2.0, target_pct=4.0, min_reward_risk=1.5,
        slippage_bps=5, impact_bps=5, day="2026-12-28",
    )
    assert round(cf0["net_reward_risk"], 3) == 1.427
    assert cf0["feasible"] is False

    cf10 = horizon_cost_feasibility(
        "intraday", paise(500.0), 7500 * 100, 10,
        stop_pct=2.0, target_pct=4.0, min_reward_risk=1.5,
        slippage_bps=5, impact_bps=5, day="2026-12-28",
    )
    assert round(cf10["net_reward_risk"], 3) == 1.332
    assert cf10["feasible"] is False

    # Intraday charges: STT sell-only, stamp buy-only, DP zero
    b_id = equity_charges(14 * 50050, day=date(2026, 12, 28), product="intraday", side="BUY")
    s_id = equity_charges(14 * 51948, day=date(2026, 12, 28), product="intraday", side="SELL")
    assert b_id.stt == 0 and b_id.stamp > 0 and b_id.dp == 0
    assert s_id.stt > 0 and s_id.stamp == 0 and s_id.dp == 0

    # Delivery charges: STT both sides, stamp buy-only, DP sell-only (₹20 = 2000 paise)
    b_del = equity_charges(4 * 50050, day=date(2026, 12, 28), product="delivery", side="BUY")
    s_del = equity_charges(4 * 54945, day=date(2026, 12, 28), product="delivery", side="SELL", dp_due=True)
    assert b_del.stt > 0 and b_del.stamp > 0 and b_del.dp == 0
    assert s_del.stt > 0 and s_del.stamp == 0 and s_del.dp == 2000

    # Independent swing evaluation: rejected intraday (2%/4% @ ₹7,500) must NOT kill authorized feasible swing (5%/15% @ ₹7,500)
    store = Store(tmp_path / "indep.db")
    with store.connect() as conn:
        book = strategy_book.load(conn)
    book.strategies["intraday"] = strategy_book.Strategy(
        authorized=True, capital_rupees=7500, max_positions=3, max_trade_risk_rupees=50,
        min_hold_days=0, max_hold_days=0, min_score=0, min_reward_risk=1.5, stop_pct=2.0, target_pct=4.0,
    )
    book.strategies["swing"] = strategy_book.Strategy(
        authorized=True, capital_rupees=7500, max_positions=2, max_trade_risk_rupees=50,
        min_hold_days=1, max_hold_days=30, min_score=0, min_reward_risk=1.5, stop_pct=5.0, target_pct=15.0,
    )
    strategy_book.save(store, book)

    market = _make_market(tmp_path)
    prov = SimpleNamespace(key_count=lambda *_a, **_kw: 0)
    eng = Engine(market, prov, MagicMock(), discovery=None)

    async def fake_evidence(_store, _row, **_kw):
        return {
            "symbol": "SWINGCO",
            "issuer": "INE333A01011",
            "evidence": {
                "market": {"indicators": {"completed_bars": 20}},
                "fundamental": {"revenue": 500},
                "ownership": {"promoter_pct": 60},
            },
            "issues": {},
            "blocked": False,
        }

    called_roles = []

    async def fake_review(_store, role, _prov, _ev, _timeout, _model, _sid, cid):
        called_roles.append(role)
        eng._review_assignments[(cid, role)] = {"provider": "gemini", "model": "gemini-3.5-flash-lite", "attempts": 1}
        if role == "Critical Review":
            return (CriticalReview(decision="APPROVE", evidence=["market"], rationale="Checked", limitations="None", objections=[], objections_checked=["risk"], unresolved_risks=[]), 700, None)
        return (Review(decision="APPROVE", evidence=["market"], rationale="Good setup", limitations="None", objections=[]), 700, None)

    monkeypatch.setattr(eng, "evidence", fake_evidence)
    monkeypatch.setattr(eng, "review", fake_review)
    with store.connect() as conn:
        conn.execute("INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening) VALUES('s1','2026-12-28','ACTIVE',unixepoch()-60,unixepoch()+3600,unixepoch()+3600,'{}','{}')")
        conn.execute("INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,attempts,state,evidence_version,payload,idempotency_key,available_at) VALUES('cid-sw','s1','Main Brain','SWINGCO','EVALUATE',1,unixepoch(),unixepoch()+3600,1,'LEASED','v1','{}','ksw',unixepoch())")
        conn.execute("INSERT INTO opportunity_records(id,session_id,symbol,discovered,expires,reference_paise,strategy,state,evidence_links) VALUES('cid-sw','s1','SWINGCO',unixepoch(),unixepoch()+3600,50000,'intraday','DISCOVERED','[]')")

    cfg = EngineConfig(cost_feasibility_prescreen=True, allow_no_news_neutral_pass=True)
    res = asyncio.run(eng.evaluate_candidate(store, cfg, {"symbol": "SWINGCO", "price": 500.0, "spread": 0.001, "momentum_score": 88.0, "strategy": "intraday"}, "cid-sw", allow_entry=False, session_id=None))
    # Specialists WERE invoked because swing passed feasibility independently!
    assert len(called_roles) >= 4
    assert all(r["status"] != "SKIPPED" for r in res["reports"])


def test_budget_reason_codes_and_reserve_protection(tmp_path):
    # Direct helper classification
    assert budget_block_reason(daily_cap=150, used_today=150, outstanding_jobs=0, reserves_total=45) == "CAP_REACHED"
    assert budget_block_reason(daily_cap=150, used_today=145, outstanding_jobs=0, reserves_total=45) == "BUDGET_INSUFFICIENT"
    assert budget_block_reason(daily_cap=150, used_today=96, outstanding_jobs=0, reserves_total=45) == "BUDGET_RESERVED"
    assert budget_block_reason(daily_cap=150, used_today=90, outstanding_jobs=0, reserves_total=45) is None

    # Live dispatcher enforcement: ordinary job stays QUEUED under BUDGET_RESERVED; risk: job CAN still dispatch!
    store = Store(tmp_path / "bgt.db")
    now = 1_800_000_000
    day_str = datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d")
    started_syms = []

    def fake_begin(_store, settings):
        rid = f"run-{settings.symbols[0]}"
        started_syms.append(settings.symbols[0])
        with _store.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO research_runs(id,state,created,expires,settings) VALUES(?,'RUNNING',?,?,?)",
                (rid, now, now + 3600, "{}"),
            )
        return rid

    disp = ResearchDispatcher(store, begin=fake_begin)
    with store.connect() as conn:
        _seed_usage(conn, day_str, 96, now)
        id_ord = disp.enqueue(conn, SimpleNamespace(symbol="ORDCO", horizon="intraday", fingerprint="fp-o"), trigger_key=None, now=now)
        settings = ShortlistSettings(ai_daily_calls=150, outstanding_ai_jobs=3, market_ai_per_cycle=10)
        qh = queue_health(conn, settings=settings, now=now)
        assert qh["dispatch_blocked_reason"] == "BUDGET_RESERVED"
        assert qh["budget_free_raw"] == 54
        assert qh["budget_free_for_ordinary"] == 9

    assert disp.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False, settings=settings, now=now) == []
    with store.connect() as conn:
        st_ord = conn.execute("SELECT state FROM shortlist_research WHERE id=?", (id_ord,)).fetchone()[0]
    assert st_ord == "QUEUED"  # Never marked DONE / never consumes reserves!

    # Priority risk: job IS permitted to draw from protected reserve!
    with store.connect() as conn:
        disp.enqueue(conn, SimpleNamespace(symbol="RISKCO", horizon="intraday", fingerprint="fp-r"), trigger_key="risk:alert1", now=now)
    started = disp.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False, settings=settings, now=now)
    assert started == ["run-RISKCO"]
    assert "ORDCO" not in started_syms


def test_end_to_end_queue_stale_revalidation_expiry_and_restart_recovery(tmp_path, monkeypatch):
    store = Store(tmp_path / "e2e_q.db")
    now = 1_800_000_000
    settings = ShortlistSettings(ai_daily_calls=200, outstanding_ai_jobs=3, market_ai_per_cycle=10)
    begun = []

    def fake_begin(_store, r_settings):
        sym = r_settings.symbols[0]
        rid = f"job-{sym}"
        begun.append(rid)
        with _store.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO research_runs(id,state,created,expires,settings) VALUES(?,'RUNNING',?,?,?)",
                (rid, now + 5, now + 3600, "{}"),
            )
        return rid

    disp = ResearchDispatcher(store, begin=fake_begin)

    # C4: EXPIRED_UNRUN job can NEVER be dispatched or produce a BUY proposal
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO shortlist_research(symbol,horizon,fingerprint,state,queued_at,expires_at) VALUES('OLDCO','intraday','fp-old','QUEUED',?,?)",
            (now - 3600, now - 10),
        )
    assert disp.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False, settings=settings, now=now) == []
    with store.connect() as conn:
        assert conn.execute("SELECT state FROM shortlist_research WHERE symbol='OLDCO'").fetchone()[0] == "EXPIRED_UNRUN"
        ok, reason = revalidate_for_requeue(
            conn, {"symbol": "OLDCO", "horizon": "intraday", "queued_at": now - 3600, "action": "BUY"},
            now=now, quote={"source": "LIVE", "trade_time": now - 5},
            gate_verdict={"verdict": "PASS", "expires_at": now + 600},
            authorized_horizons={"intraday"},
        )
        assert (ok, reason) == (False, "stale_buy_replay_prohibited")

    # C1 + C2: Fresh candidate queued -> dispatched -> 5 specialists + Main Brain synthesis -> collected
    with store.connect() as conn:
        disp.enqueue(conn, SimpleNamespace(symbol="FRESHCO", horizon="intraday", fingerprint="fp-f1"), trigger_key=None, now=now)
    started = disp.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False, settings=settings, now=now + 5)
    assert started == ["job-FRESHCO"]

    # Run Engine 5-specialist + Main Brain synthesis
    market = _make_market(tmp_path)
    prov = SimpleNamespace(
        key_count=lambda *_a, **_kw: 1,
        main_agent_paid_complete=lambda *_a, **_kw: asyncio.sleep(0, result=("Synthesized 5-specialist view for FRESHCO.", {"provider": "gemini", "model": "gemini-3.5-flash", "cost_inr": 0.0, "latency_ms": 210})),
    )
    eng = Engine(market, prov, MagicMock(), discovery=None)

    async def fake_ev(_store, _row, **_kw):
        return {
            "symbol": "FRESHCO", "issuer": "INE444A01011",
            "evidence": {"market": {"indicators": {"completed_bars": 20}}, "news": {"articles": []}, "fundamental": {"rev": 100}, "ownership": {"pct": 55}},
            "issues": {}, "blocked": False,
        }

    async def fake_rev(_store, role, _prov, _ev, _timeout, _model, _sid, cid):
        eng._review_assignments[(cid, role)] = {"provider": "gemini", "model": "gemini-3.5-flash-lite", "attempts": 1}
        if role == "Critical Review":
            return (CriticalReview(decision="APPROVE", evidence=["market"], rationale="OK", limitations="None", objections=[], objections_checked=["cost"], unresolved_risks=[]), 300, None)
        return (Review(decision="APPROVE", evidence=["market"], rationale="OK", limitations="None", objections=[]), 250, None)

    monkeypatch.setattr(eng, "evidence", fake_ev)
    monkeypatch.setattr(eng, "review", fake_rev)
    with store.connect() as conn:
        conn.execute("INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening) VALUES('s-e2e','2026-12-28','ACTIVE',unixepoch()-60,unixepoch()+3600,unixepoch()+3600,'{}','{}')")
        conn.execute("INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,attempts,state,evidence_version,payload,idempotency_key,available_at) VALUES('cid-e2e','s-e2e','Main Brain','FRESHCO','EVALUATE',1,unixepoch(),unixepoch()+3600,1,'LEASED','v1','{}','ke2e',unixepoch())")
        conn.execute("INSERT INTO opportunity_records(id,session_id,symbol,discovered,expires,reference_paise,strategy,state,evidence_links) VALUES('cid-e2e','s-e2e','FRESHCO',unixepoch(),unixepoch()+3600,50000,'intraday','DISCOVERED','[]')")

    res = asyncio.run(eng.evaluate_candidate(store, EngineConfig(cost_feasibility_prescreen=False, allow_no_news_neutral_pass=False), {"symbol": "FRESHCO", "price": 500.0, "momentum_score": 88.0, "strategy": "intraday"}, "cid-e2e", allow_entry=False, session_id=None))
    # Under FREE_ONLY, paid Main Brain mock is blocked and deterministic fallback synthesis is recorded cleanly.
    assert "FRESHCO" in res["main_brain_synthesis"] or res["main_brain_synthesis"].startswith("Consensus action ")
    assert len(res["reports"]) == 5

    # Simulate worker completion -> collect()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO historical_screen(run_id,symbol,instrument_key,name,state) VALUES('job-FRESHCO','FRESHCO','NSE_EQ|INE444A01011','Fresh Co','DONE')"
        )
        conn.execute(
            "INSERT INTO historical_findings(run_id,symbol,state,started,completed,summary,evidence,reports) VALUES('job-FRESHCO','FRESHCO','COMPLETE',?,?,'OK',?,?)",
            (now + 5, now + 20, json.dumps({"market": {"quote": 500.0}}), json.dumps([{"agent": r["agent"], "state": "APPROVE", "objections": []} for r in res["reports"]])),
        )
    collected = disp.collect(now=now + 20)
    assert len(collected) == 1 and collected[0]["symbol"] == "FRESHCO" and collected[0]["approvals"] == 5

    # C5: Restart recovery without duplicates
    with store.connect() as conn:
        disp.enqueue(conn, SimpleNamespace(symbol="RESTARTCO", horizon="intraday", fingerprint="fp-r1"), trigger_key=None, now=now + 25)
    assert disp.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False, settings=settings, now=now + 26) == ["job-RESTARTCO"]
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET state='INTERRUPTED' WHERE id='job-RESTARTCO'")
    dc = DrainController(deadline_s=30)
    dc.begin_drain(store, now=now + 30)
    dc.finish_drain(store, now=now + 31)
    resumed = disp.resume_interrupted(emergency_stop=False, window="market", cycle_dispatched=0, settings=settings, now=now + 40)
    assert resumed == ["job-RESTARTCO"]
    with store.connect() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM shortlist_research WHERE symbol='RESTARTCO' AND fingerprint='fp-r1'").fetchone()[0]
    assert cnt == 1


def test_monitor_mode_does_not_trigger_false_cap_reached(tmp_path):
    from time import monotonic, time

    store = Store(tmp_path / "mon_cap.db")
    now = int(time())
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening)
               VALUES('s-mon','2026-12-28','ACTIVE',?,?,?,?,'{}')""",
            (now - 60, now + 3600, now + 3600, json.dumps({"mode": "monitor", "ai_calls": 0})),
        )
    market = _make_market(tmp_path)
    market.lock = __import__("threading").RLock()
    market.instruments = {}
    market.quote_snapshot = lambda: ({}, 0)
    eng = Engine(market, SimpleNamespace(key_count=lambda *_a, **_kw: 0), MagicMock(), discovery=None)
    eng.scheduler_heartbeat = monotonic()

    # Monitor session (ai_calls_limit=0) must NOT report false CAP_REACHED
    eng.admission = {"used": 174, "limit": 250, "ai_calls_limit": 0, "complete_reviews_remaining": 0, "queued": 0}
    snap_mon = eng.status(store)
    assert snap_mon["cap_reached"] is False
    assert snap_mon["state"] == "RUNNING"

    # Paper session with positive ai_calls_limit and 0 remaining reviews MUST still report CAP_REACHED
    eng.admission = {"used": 174, "limit": 250, "ai_calls_limit": 50, "complete_reviews_remaining": 0, "queued": 0}
    snap_exhausted = eng.status(store)
    assert snap_exhausted["cap_reached"] is True
    assert snap_exhausted["state"] == "CAP_REACHED"

    # Review limit hit (used >= limit) MUST report CAP_REACHED even if ai_calls_limit == 0
    eng.admission = {"used": 250, "limit": 250, "ai_calls_limit": 0, "complete_reviews_remaining": 0, "queued": 0}
    snap_limit = eng.status(store)
    assert snap_limit["cap_reached"] is True
    assert snap_limit["state"] == "CAP_REACHED"


def test_system_lifecycle_pacing_disabled_not_cap_reached(tmp_path, monkeypatch):
    import backend.app as app_mod
    from starlette.requests import Request

    orig_store = app_mod.store
    iso_store = Store(tmp_path / "lc_iso.db")
    monkeypatch.setattr(app_mod, "store", iso_store)
    req = Request({
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("127.0.0.1", 8001),
        "path": "/api/system/lifecycle",
        "headers": [(b"host", b"127.0.0.1:8001")],
        "client": ("127.0.0.1", 12345),
    })
    res = app_mod.system_lifecycle(req)
    assert res["pacing"]["state"] == "DISABLED"
    assert res["pacing"]["allowed"] is True
    monkeypatch.setattr(app_mod, "store", orig_store)

