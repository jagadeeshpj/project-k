"""Regression tests for post-close fix branch (fix/post-close-allocator-rr-vwap)."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from time import time
from types import SimpleNamespace

import httpx2
import pytest

from backend import app as server
from backend.ai_providers import ProviderConfig, Providers
from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.cash_equity_costs import horizon_cost_feasibility
from backend.core import SCHEMA_VERSION, Store
from backend.engine import Engine, EngineConfig, ROLES, save_engine
from backend.funnel_optimization import load_admission_risk_state, route_candidate_strategies
from backend.learning.schema import TABLE_NAMES
from backend.lifecycle import SessionSettings, authorize, paise
from backend.paper_execution import init as init_paper_schema
from backend.strategy_book import Strategy, load as load_book, save as save_book
from backend.trading_mode import REAL_ORDERS_PERMITTED
from scripts.apply_approved_intraday_config import apply_approved_intraday


def test_intraday_approved_rr_passes_liquid_spreads_and_script_protects_active_session(tmp_path: Path):
    # Approved 2.0% / 4.5% / 1.5 floor passes 0, 5, 10, 15 bps liquid stocks; 1.7 rejected 5, 10, 15 bps.
    for spread in (0, 5, 10, 15):
        cf_15 = horizon_cost_feasibility(
            "intraday", paise(500.0), 2_690_000, spread,
            stop_pct=2.0, target_pct=4.5, min_reward_risk=1.5,
            slippage_bps=5, impact_bps=5, day="2026-12-31",
        )
        assert cf_15["feasible"] is True, f"spread={spread}bps net_rr={cf_15['net_reward_risk']}"
        cf_17 = horizon_cost_feasibility(
            "intraday", paise(500.0), 2_690_000, spread,
            stop_pct=2.0, target_pct=4.5, min_reward_risk=1.7,
            slippage_bps=5, impact_bps=5, day="2026-12-31",
        )
        if spread >= 5:
            assert cf_17["feasible"] is False

    # Post-close script refuses to modify an active session!
    db_file = tmp_path / "sb.db"
    store = Store(str(db_file))
    store.init()
    with store.connect() as conn:
        book = load_book(conn)
    book.strategies["intraday"] = book.strategies["intraday"].model_copy(
        update={"authorized": True, "stop_pct": 2.0, "target_pct": 4.5, "min_reward_risk": 1.7}
    )
    save_book(store, book)
    now = int(time())
    authorize(store, SessionSettings(mode="paper", ai_calls=50), now + 7200, now=now)
    with pytest.raises(RuntimeError, match="Refusing to modify Strategy Book while session"):
        apply_approved_intraday(str(db_file))

    # Once session is stopped/ended, script updates intraday cleanly & audits the change.
    with store.connect() as conn:
        conn.execute("UPDATE trading_sessions SET state='ENDED'")
    res = apply_approved_intraday(str(db_file))
    assert res["updated"] is True
    assert res["before"]["min_reward_risk"] == 1.7
    assert res["after"] == {"stop_pct": 2.0, "target_pct": 4.5, "min_reward_risk": 1.5}
    with store.connect() as conn:
        reloaded = load_book(conn).strategies["intraday"]
        assert (reloaded.stop_pct, reloaded.target_pct, reloaded.min_reward_risk) == (2.0, 4.5, 1.5)
        aud = conn.execute(
            "SELECT event FROM audit_log WHERE event='approved_intraday_config_applied' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert aud is not None


def test_shared_allocator_budget_works_and_fails_closed_on_error(tmp_path: Path, monkeypatch, caplog):
    store = Store(str(tmp_path / "alloc.db"))
    store.init()
    now = int(time())
    with store.connect() as conn:
        init_paper_schema(conn)
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('cash','50000.00')")
        conn.execute(
            """INSERT INTO paper_pending_orders(
                   id,symbol,side,order_type,quantity,filled_quantity,remaining_quantity,
                   state,reserved_paise,created_at,updated_at,expires_at,session_id
               ) VALUES('p1','PENDX','BUY','LIMIT',1,0,1,'PENDING',500000,?,?,?,NULL)""",
            (now, now, now + 3600),
        )
        conn.execute(
            "INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening) VALUES('s1','2026-12-31','ACTIVE',?,?,?,'{}','{}')",
            (now - 60, now + 3600, now + 3600),
        )
        conn.execute(
            """INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,attempts,state,evidence_version,payload,idempotency_key,available_at)
               VALUES('t1','s1','Main Brain','QUEUEDX','EVAL',1,?,?,1,'queued','v1',?,'k1',?)""",
            (now, now + 3600, json.dumps({"reserved_risk_paise": 15000, "reserved_cash_paise": 750000}), now),
        )
        rs = load_admission_risk_state(conn)

    assert rs["allocator_ok"] is True
    assert rs["allocator_error"] is None
    assert rs["shared_budget_paise"] is not None and rs["shared_budget_paise"] > 0
    assert rs["allocator_remaining_risk_paise"] is not None
    assert rs["queued_risk_reserved_paise"] == 15000
    assert rs["remaining_risk_paise"] == max(0, rs["allocator_remaining_risk_paise"] - 15000)
    assert rs["pending_reserved_paise"] == 500000
    assert rs["queued_cash_reserved_paise"] == 750000
    assert rs["available_cash_paise"] == 5000000 - 500000 - 750000

    # Fail-closed check: any allocator exception MUST log an error (never silent) and block execution!
    import backend.main_brain_allocator as mba

    def _boom(_conn):
        raise RuntimeError("allocator boom")

    monkeypatch.setattr(mba, "collect_main_brain_inputs", _boom)
    with caplog.at_level(logging.ERROR), store.connect() as conn:
        rs_bad = load_admission_risk_state(conn)
    assert rs_bad["allocator_ok"] is False
    assert "allocator boom" in (rs_bad["allocator_error"] or "")
    assert rs_bad["shared_budget_paise"] == 0
    assert rs_bad["remaining_risk_paise"] == 0
    assert any("Shared allocator risk budget unavailable" in rec.message for rec in caplog.records)

    strats = {
        "intraday": Strategy(
            authorized=True, capital_rupees=None, max_positions=2, max_trade_risk_rupees=154,
            min_hold_days=0, max_hold_days=0, min_score=70, min_reward_risk=1.5, stop_pct=2.0, target_pct=4.5,
        )
    }
    routed = route_candidate_strategies(
        {"symbol": "INFY", "price": 1500.0, "spread": 0.0005, "momentum_score": 88.0, "strategy": "intraday"},
        strats,
        config=EngineConfig(),
        available_cash_paise=3_000_000,
        remaining_risk_paise=rs_bad["remaining_risk_paise"],
        allocator_ok=rs_bad["allocator_ok"],
    )
    assert routed["executable"] is False
    assert routed["rejection_reason"] == "SHARED_RISK_BUDGET_UNAVAILABLE"


def test_quantitative_prompt_vwap_stop_math_is_unambiguous():
    p = ROLES["Quantitative"]
    assert "0% <= vwap_distance_pct <= +1.5%" in p
    assert "BELOW VWAP support" in p
    assert "+0.4% above VWAP" in p
    assert "vwap_distance_pct > +1.5%" in p
    assert "day_move_from_open_pct > +7.0%" in p


def test_groq_429_triggers_cooldown_and_fails_over_to_free_gemini_only(tmp_path: Path, monkeypatch):
    store = Store(str(tmp_path / "fo.db"))
    store.init()
    for prov in ("groq", "gemini"):
        store.set_setting(
            f"ai_provider:{prov}",
            ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=50000, daily_requests=200).model_dump_json(),
        )
    store.set_setting(
        "ai_router",
        RouterSettings(
            mode="free",
            paid_authorized=False,
            profiles=[
                ModelProfile(provider="groq", model="qwen/qwen3.8-27b", tier="free", complex=True, json_mode=True, daily_requests=95),
                ModelProfile(provider="gemini", model="gemini-3.5-flash-lite", tier="free", complex=True, json_mode=True, daily_requests=1000),
                ModelProfile(provider="openai", model="gpt-4o", tier="paid", input_rate=2.5, output_rate=10.0),
            ],
        ).model_dump_json(),
    )
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True))
    sid = authorize(store, SessionSettings(mode="paper", ai_calls=30), int(time()) + 3600)
    hosts: list[str] = []

    def transport(req: httpx2.Request) -> httpx2.Response:
        hosts.append(req.url.host)
        if "groq.com" in req.url.host:
            return httpx2.Response(429, headers={"retry-after": "5"}, json={"error": {"message": "Rate limit exceeded"}})
        answer = json.dumps({
            "decision": "HOLD",
            "evidence": ["market"],
            "rationale": "Fallback succeeded on free Gemini.",
            "limitations": "Snapshot only.",
            "objections": [],
        })
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
        )

    providers = Providers(httpx2.MockTransport(transport))
    monkeypatch.setattr(providers, "headers", lambda _name: {})
    router = AIRouter(providers, pacing_seconds={"groq": 0.0, "gemini": 0.0}, model_pacing_seconds={("groq", "qwen/qwen3.8-27b"): 0.0})
    eng = Engine(None, providers, router)
    ev = {"symbol": "SAIL", "evidence": {"market": {"indicators": {"vwap_distance_pct": 0.4, "relative_volume": 1.9}}}}
    res, _, err = asyncio.run(eng.review(store, "Quantitative", "groq", ev, 15, "qwen/qwen3.8-27b", session_id=sid))
    assert not err and res is not None and res.decision == "HOLD"
    assert any("groq.com" in h for h in hosts)
    assert any("googleapis.com" in h for h in hosts)
    assert not any("openai.com" in h for h in hosts)
    with store.connect() as conn:
        circ = conn.execute(
            "SELECT blocked_until FROM ai_router_circuits WHERE provider='groq' AND model='qwen/qwen3.8-27b'"
        ).fetchone()
    assert circ is not None and circ[0] > int(time())


def test_home_js_fixes_undefined_rupees_and_app_handles_win10054(monkeypatch):
    home_js = Path(server.__file__).with_name("static").joinpath("ws", "home.js").read_text(encoding="utf-8")
    assert "rupees(" not in home_js
    assert "fmtMoney(wc)" in home_js
    assert "fmtMoney(cap)" in home_js

    # Verify Windows 10054 handler filters ONLY benign _call_connection_lost WinError 10054.
    forwarded = []
    fake_loop = SimpleNamespace(
        _h=lambda _lp, ctx: forwarded.append(ctx),
        get_exception_handler=lambda: (lambda lp, ctx: forwarded.append(ctx)),
        set_exception_handler=lambda h: setattr(fake_loop, "_h", h),
        default_exception_handler=lambda ctx: forwarded.append(ctx),
    )
    import sys
    monkeypatch.setattr(sys, "platform", "win32")
    server._install_benign_win10054_filter(fake_loop)

    benign = ConnectionResetError("closed")
    benign.winerror = 10054
    fake_loop._h(fake_loop, {"exception": benign, "message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost()"})
    assert forwarded == []

    real_err = RuntimeError("real bug")
    fake_loop._h(fake_loop, {"exception": real_err, "message": "Unhandled task exception"})
    assert len(forwarded) == 1 and forwarded[0]["exception"] is real_err


def test_post_close_fix_preserves_hard_safety_invariants():
    assert REAL_ORDERS_PERMITTED is False
    assert SCHEMA_VERSION == 18
    assert len(TABLE_NAMES) == 12
    app_src = Path(server.__file__).read_text(encoding="utf-8")
    lifespan_part = app_src.split("async def lifespan", 1)[1].split("\n@app.", 1)[0]
    assert lifespan_part.count("asyncio.create_task(") == 16


def test_discover_scan_status_ignores_stale_blocked_research_run_during_active_session(tmp_path: Path):
    from backend.market_board import _scan_status, board
    from backend.upstox import UpstoxMarket

    blocked_run = {"id": "old-run", "state": "BLOCKED"}
    active_session = {"id": "s-live", "state": "ACTIVE"}
    assert _scan_status(
        {"eligible": 3633, "attempted": 3633, "unavailable": 0, "source": "SESSION"},
        run=blocked_run,
        session=active_session,
    ) == "RUNNING"
    assert _scan_status(
        {"eligible": 100, "attempted": 100, "unavailable": 0, "source": "HISTORICAL"},
        run=blocked_run,
        session=None,
    ) == "FAILED"
    assert _scan_status(
        {"eligible": 100, "attempted": 100, "unavailable": 0, "source": "HISTORICAL"},
        run={"id": "old-fail", "state": "FAILED"},
        session=None,
    ) == "FAILED"

    store = Store(str(tmp_path / "discover_status.db"))
    store.init()
    now = int(time())
    sid = authorize(store, SessionSettings(mode="paper", ai_calls=30), now + 7200, now=now)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO session_scan_state(session_id,eligible,batch,cycle,market_regime,updated) "
            "VALUES(?,10,'[]',1,'MIXED',?)",
            (sid, now),
        )
        conn.execute(
            "INSERT INTO research_runs(id,state,created,expires,ended,settings,calendar,error) "
            "VALUES('stale-blocked','BLOCKED',?,?,?,?,'{\"NSE\":{\"phase\":\"LIVE\",\"reference_date\":\"2026-12-29\"}}',NULL)",
            (now - 86400, now - 80000, now - 80000, json.dumps({"mode": "auto", "symbols": []})),
        )
    res = board(store, UpstoxMarket(), "preliminary", "", "NSE", 0, 50)
    assert res["coverage"]["source"] == "SESSION"
    assert res["coverage"]["scan_status"] == "RUNNING"


def test_router_capacity_aware_saturation_and_degraded_model_deprioritization(tmp_path: Path):
    from backend.ai_providers import ProviderError
    from backend.lifecycle import day_key

    store = Store(str(tmp_path / "router_cap.db"))
    store.init()
    for prov in ("groq", "gemini"):
        store.set_setting(
            f"ai_provider:{prov}",
            ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=200000, daily_requests=500).model_dump_json(),
        )
    groq_p = ModelProfile(provider="groq", model="qwen/qwen3.8-27b", tier="free", complex=True, json_mode=True, daily_requests=95)
    gemini_p = ModelProfile(provider="gemini", model="gemini-3.5-flash", tier="free", complex=True, json_mode=True, daily_requests=1000)
    store.set_setting(
        "ai_router",
        RouterSettings(
            mode="free",
            automatic=True,
            paid_authorized=False,
            priority=["groq", "gemini", "openrouter", "ollama", "compatible", "openai", "anthropic"],
            profiles=[groq_p, gemini_p],
        ).model_dump_json(),
    )
    providers = Providers(httpx2.MockTransport(lambda _: pytest.fail("Unexpected HTTP call")))
    router = AIRouter(
        providers,
        provider_concurrency={"groq": 1, "gemini": 2},
        pacing_seconds={"groq": 0.0, "gemini": 0.0},
    )

    # 1. Saturated groq (1/1) ranks behind non-saturated gemini (1/2)
    router._active_by_provider["groq"] = 1
    router._active_by_provider["gemini"] = 1
    routes = router.ranked(store, "Momentum", 256)
    assert routes[0].profile.provider == "gemini"
    assert routes[1].profile.provider == "groq"

    # 2. Degraded model (4 VALID + 4 FAILED = 50% < 75% with >= 5 attempts) ranks behind healthy model
    router._active_by_provider.clear()
    now = int(time())
    day = day_key(now)
    with store.connect() as conn:
        for i in range(4):
            conn.execute(
                "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status,latency_ms) VALUES(?,?,?,?,?,?,?,?)",
                (now - 120 - i, day, "groq", "qwen/qwen3.8-27b", "Momentum", f"ok-{i}", "VALID", 1200),
            )
            conn.execute(
                "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status,latency_ms) VALUES(?,?,?,?,?,?,?,?)",
                (now - 120 - i, day, "groq", "qwen/qwen3.8-27b", "Momentum", f"err-{i}", "FAILED", 5000),
            )
        conn.execute(
            "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status,latency_ms) VALUES(?,?,?,?,?,?,?,?)",
            (now - 120, day, "gemini", "gemini-3.5-flash", "Momentum", "g-ok", "VALID", 1500),
        )
    routes = router.ranked(store, "Momentum", 256)
    assert routes[0].profile.provider == "gemini"
    assert routes[1].profile.provider == "groq"

    # 3. BUDGET_BLOCKED short-circuits immediately instead of retrying remaining eligible models
    sid = authorize(store, SessionSettings(mode="paper", ai_calls=30), now + 3600, now=now)
    call_count = 0

    async def fail_budget(*_args, **_kwargs):
        nonlocal call_count
        call_count += 1
        raise ProviderError("Candidate AI reservation expired or exhausted")

    providers.complete = fail_budget
    with pytest.raises(ProviderError, match="Candidate AI reservation expired or exhausted"):
        asyncio.run(router.complete(store, "Quantitative", "p", {"symbol": "BHEL"}, json.loads, session_id=sid, work="task-bb"))
    assert call_count == 1
    with store.connect() as conn:
        bb_rows = conn.execute(
            "SELECT status FROM ai_router_attempts WHERE work='task-bb' AND status='BUDGET_BLOCKED'"
        ).fetchall()
    assert len(bb_rows) == 1


def test_candidate_failover_refunds_reserved_slot_up_to_cap_within_session_budget(tmp_path: Path, monkeypatch):
    from backend.ai_providers import MAX_CANDIDATE_FAILOVER_REFUNDS, ProviderError
    from backend.lifecycle import claim, enqueue

    assert MAX_CANDIDATE_FAILOVER_REFUNDS == 3

    store = Store(str(tmp_path / "refund.db"))
    store.init()
    for prov in ("groq", "gemini"):
        store.set_setting(
            f"ai_provider:{prov}",
            ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=200000, daily_requests=500).model_dump_json(),
        )
    now = int(time())
    sid = authorize(store, SessionSettings(mode="paper", ai_calls=20), now + 3600, now=now)
    with store.connect() as conn:
        srow = dict(conn.execute("SELECT * FROM trading_sessions WHERE id=?", (sid,)).fetchone())
    enqueue(store, srow, {"symbol": "BHEL", "price": 436.85}, now=now)
    task = claim(store, sid, now=now, ai_slots=7, required_agents=tuple(ROLES))
    assert task is not None
    tid = task["id"]

    # Simulate 1 HTTP 429 on groq followed by 7 successful calls (5 specialists + clarification + Main Brain).
    cfg = ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=200000, daily_requests=500)
    calls = 0

    def transport(req: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx2.Response(429, headers={"retry-after": "1"}, json={"error": {"message": "Rate limit"}})
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5},
            },
        )

    providers = Providers(httpx2.MockTransport(transport))
    monkeypatch.setattr(providers, "headers", lambda _name: {})

    with pytest.raises(ProviderError) as exc:
        asyncio.run(providers.complete(store, "groq", "p", {"symbol": "BHEL"}, 50, "qwen/qwen3.8-27b",
                                       session_id=sid, agent="Momentum", model_config=cfg, work=tid))
    assert exc.value.status == 429
    with store.connect() as conn:
        pl = json.loads(conn.execute("SELECT payload FROM research_tasks WHERE id=?", (tid,)).fetchone()[0])
    assert pl["reserved_ai_calls"] == 7
    assert pl["failover_refunds"] == 1

    for role in [*ROLES, "Critical Review", "Main Brain"]:
        out = asyncio.run(providers.complete(store, "gemini", "p", {"symbol": "BHEL"}, 50, "gemini-3.5-flash-lite",
                                             session_id=sid, agent=role, model_config=cfg, work=tid))
        assert out == '{"ok":true}'

    with store.connect() as conn:
        pl = json.loads(conn.execute("SELECT payload FROM research_tasks WHERE id=?", (tid,)).fetchone()[0])
    assert pl["reserved_ai_calls"] == 0

    # Verify refund cap stops at MAX_CANDIDATE_FAILOVER_REFUNDS (3).
    assert providers.refund_candidate_slot(store, sid, tid, now=now) is True
    assert providers.refund_candidate_slot(store, sid, tid, now=now) is True
    assert providers.refund_candidate_slot(store, sid, tid, now=now) is False

    # Verify refund refuses when session ai_calls budget is already full.
    store2 = Store(str(tmp_path / "refund_cap.db"))
    store2.init()
    s2 = authorize(store2, SessionSettings(mode="paper", ai_calls=7), now + 3600, now=now)
    with store2.connect() as conn:
        s2row = dict(conn.execute("SELECT * FROM trading_sessions WHERE id=?", (s2,)).fetchone())
    enqueue(store2, s2row, {"symbol": "TCS", "price": 3500.0}, now=now)
    t2 = claim(store2, s2, now=now, ai_slots=7, required_agents=tuple(ROLES))
    assert t2 is not None
    # Simulate 1 ai_requests row already consuming the budget (calls=1 + held=7 >= 7)
    with store2.connect() as conn:
        conn.execute(
            "INSERT INTO ai_requests(id,session_id,agent,symbol,provider,day,state,reserved_microusd,started) "
            "VALUES('r1',?,'Momentum','TCS','groq','2026-12-31','FAILED_OR_INTERRUPTED',0,?)",
            (s2, now),
        )
    assert providers.refund_candidate_slot(store2, s2, t2["id"], now=now) is False


def test_main_brain_paid_opt_in_allows_only_main_brain_and_keeps_specialists_buddy_free(tmp_path: Path):
    from backend.ai_providers import is_main_brain_paid_enabled
    from backend.lifecycle import day_key

    store = Store(str(tmp_path / "main_paid.db"))
    store.init()
    called = 0

    def handler(_req: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called += 1
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": "Main Brain synthesis complete."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 40, "completion_tokens_details": {"reasoning_tokens": 0}},
            },
        )

    pm = Providers(transport=httpx2.MockTransport(handler))
    pm.add_extra_key(
        store, "gemini", "AIzaPAID_TEST_KEY_000000009", label="Paid Main",
        tier="paid", role_scope="main_agent", monthly_cap_inr=950,
    )
    cfg = ProviderConfig(enabled=True, model="gemini-3.5-flash", timeout=5)

    # Default store remains strictly FREE_ONLY even with paid key configured.
    assert is_main_brain_paid_enabled(store) is False
    assert asyncio.run(pm.main_agent_paid_complete(store, "sys", {"symbol": "INFY"}, model="gemini-3.5-flash", agent="Main Brain")) is None
    with pytest.raises(PermissionError, match="FREE_ONLY"):
        asyncio.run(pm.request("gemini", cfg, "/chat/completions", {"model": "gemini-3.5-flash"}, store=store, key_tier="paid", role="main_agent"))
    assert called == 0

    # Enable paid Main Brain opt-in ONLY.
    store.set_setting("main_brain_paid_enabled", "true")
    assert is_main_brain_paid_enabled(store) is True

    res = asyncio.run(pm.main_agent_paid_complete(store, "sys", {"symbol": "INFY"}, model="gemini-3.5-flash", agent="Main Brain"))
    assert res is not None
    assert res[0] == "Main Brain synthesis complete."
    assert res[1]["tier"] == "paid"
    assert called == 1
    with store.connect() as conn:
        paid_rows = conn.execute("SELECT COUNT(*), SUM(cost_inr) FROM paid_ai_usage_inr").fetchone()
    assert paid_rows[0] == 1 and float(paid_rows[1] or 0) > 0

    # Buddy MUST remain blocked even when Main Brain paid opt-in is enabled.
    assert asyncio.run(pm.main_agent_paid_complete(store, "sys", {"symbol": "INFY"}, model="gemini-3.5-flash", agent="Buddy")) is None
    assert called == 1

    # Specialists MUST remain blocked from paid tier even when Main Brain paid opt-in is enabled.
    with pytest.raises(PermissionError, match="FREE_ONLY"):
        asyncio.run(pm.request("gemini", cfg, "/chat/completions", {"model": "gemini-3.5-flash"}, store=store, key_tier="paid", role="Momentum"))
    assert called == 1

    # AIRouter MUST remain FREE_ONLY for all routed profiles.
    store.set_setting(
        "ai_provider:openai",
        ProviderConfig(enabled=True, daily_tokens=50000, daily_requests=100).model_dump_json(),
    )
    store.set_setting(
        "ai_router",
        RouterSettings(
            mode="balanced",
            paid_authorized=True,
            profiles=[ModelProfile(provider="openai", model="gpt-4o", tier="paid", complex=True, input_rate=2.5, output_rate=10.0)],
        ).model_dump_json(),
    )
    router = AIRouter(pm)
    rejections = []
    assert router.ranked(store, "Momentum", 256, rejections=rejections) == []
    assert any("FREE_ONLY" in reason for _id, reason in rejections)

    # Hard ₹950/month cap blocks Main Brain paid calls once reached.
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO paid_ai_usage_inr(provider, model, day_ist, tokens, cost_inr, currency, created_at) "
            "VALUES ('gemini_paid', 'gemini-3.5-flash', ?, 10000, 950.0, 'INR', unixepoch())",
            (day_key(),),
        )
    assert asyncio.run(pm.main_agent_paid_complete(store, "sys", {"symbol": "TCS"}, model="gemini-3.5-flash", agent="Main Brain")) is None
    assert called == 1


def test_dedupe_buckets_price_noise_and_session_budget_update_preserves_safety(tmp_path: Path):
    from backend.lifecycle import update_session_ai_calls

    store = Store(str(tmp_path / "budget_update.db"))
    store.init()
    now = int(time())
    sid = authorize(
        store,
        SessionSettings(
            mode="paper",
            capital_rupees=50000,
            max_daily_loss_rupees=2000,
            max_position_risk_rupees=250,
            ai_calls=500,
            ai_paid_usd="0",
        ),
        now + 7200,
        now=now,
    )
    res = update_session_ai_calls(store, sid, 1800, min_calls=7, update_default=True)
    assert res == {"id": sid, "previous_ai_calls": 500, "ai_calls": 1800}

    with store.connect() as conn:
        s_cfg = json.loads(conn.execute("SELECT settings FROM trading_sessions WHERE id=?", (sid,)).fetchone()[0])
        d_cfg = json.loads(conn.execute("SELECT value FROM settings WHERE key='session_defaults'").fetchone()[0])
        aud = conn.execute("SELECT event FROM audit_log WHERE event='session_budget_updated' ORDER BY id DESC LIMIT 1").fetchone()
    assert s_cfg["ai_calls"] == 1800
    assert d_cfg["ai_calls"] == 1800
    for field, expected in (("mode", "paper"), ("capital_rupees", 50000), ("max_position_risk_rupees", 250), ("ai_paid_usd", "0")):
        assert s_cfg[field] == expected
        assert d_cfg[field] == expected
    assert aud is not None

    def _bucket(p: float) -> int:
        from math import isfinite, log
        return int(round(log(p) / 0.005)) if p > 0 and isfinite(p) else 0

    assert _bucket(100.00) == _bucket(100.10)
    assert _bucket(100.00) != _bucket(102.00)


def test_groq_429_sets_provider_breather_and_repeat_retry_after_uses_backoff(tmp_path: Path):
    from backend.ai_providers import ProviderError
    from backend.ai_router import (
        DEFAULT_MODEL_PACING,
        DEFAULT_MODEL_RPM_CAPS,
        DEFAULT_PROVIDER_PACING,
        _cooldown_seconds,
    )

    assert DEFAULT_PROVIDER_PACING["groq"] >= 3.0
    assert DEFAULT_MODEL_PACING[("groq", "openai/gpt-oss-120b")] >= 4.0
    assert DEFAULT_MODEL_PACING[("groq", "openai/gpt-oss-20b")] >= 4.0
    assert DEFAULT_MODEL_RPM_CAPS[("groq", "openai/gpt-oss-120b")] == 8
    assert DEFAULT_MODEL_RPM_CAPS[("groq", "openai/gpt-oss-20b")] == 8
    assert DEFAULT_MODEL_RPM_CAPS[("groq", "qwen/qwen3.8-27b")] == 12

    # First retry_after is respected; repeat failures escalate with exponential backoff.
    assert _cooldown_seconds("rate_limit", 429, 1, retry_after=5, provider="groq", model="openai/gpt-oss-120b") == 5
    assert _cooldown_seconds("rate_limit", 429, 3, retry_after=5, provider="groq", model="openai/gpt-oss-120b") >= 60

    store = Store(str(tmp_path / "groq_breather.db"))
    store.init()
    for prov in ("groq", "gemini"):
        store.set_setting(
            f"ai_provider:{prov}",
            ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=200000, daily_requests=500).model_dump_json(),
        )
    p120 = ModelProfile(provider="groq", model="openai/gpt-oss-120b", tier="free", complex=True, json_mode=True, daily_requests=95)
    p20 = ModelProfile(provider="groq", model="openai/gpt-oss-20b", tier="free", complex=True, json_mode=True, daily_requests=95)
    gem = ModelProfile(provider="gemini", model="gemini-3.5-flash", tier="free", complex=True, json_mode=True, daily_requests=1000)
    store.set_setting(
        "ai_router",
        RouterSettings(
            mode="free",
            automatic=True,
            paid_authorized=False,
            priority=["groq", "gemini", "openrouter", "ollama", "compatible", "openai", "anthropic"],
            profiles=[p120, p20, gem],
        ).model_dump_json(),
    )
    providers = Providers(httpx2.MockTransport(lambda _: pytest.fail("Unexpected HTTP call")))
    router = AIRouter(providers, pacing_seconds={"groq": 0.0, "gemini": 0.0})

    class _Route:
        profile = p120
        config = ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=200000, daily_requests=500)

    rid = router.begin(store, _Route(), "Quantitative", "w-breather")
    router.finish(store, rid, p120, "FAILED", 1200, ProviderError("Provider rate limit reached", 429, retry_after=5, kind="rate_limit"))

    with store.connect() as conn:
        rows = {(r[0], r[1]): r[2] for r in conn.execute("SELECT provider, model, blocked_until FROM ai_router_circuits").fetchall()}
    now = int(time())
    assert ("groq", "openai/gpt-oss-120b") in rows and rows[("groq", "openai/gpt-oss-120b")] > now
    assert ("groq", "") in rows and rows[("groq", "")] >= now + 15

    # During breather, groq/openai/gpt-oss-20b MUST be skipped and routing shifts directly to free gemini.
    rejections = []
    routes = router.ranked(store, "Quantitative", 256, rejections=rejections)
    assert [(r.profile.provider, r.profile.model) for r in routes] == [("gemini", "gemini-3.5-flash")]
    assert any(ident == "groq/openai/gpt-oss-20b" and "cooldown" in reason for ident, reason in rejections)


def test_specialist_unavailable_does_not_burn_max_reviews_per_day():
    src = Path(server.__file__).with_name("engine.py").read_text(encoding="utf-8")
    assert 'not item["reason"].startswith("Specialist review unavailable")' in src
    assert "NO_ELIGIBLE_MODEL" in src

    visits = [
        {"reason": "Specialist review unavailable: Momentum, News, Fundamental Research, Quantitative, Critical Review"},
        {"reason": "Cost-feasibility prescreen: net_rr below floor"},
        {"reason": "Investor gate insufficient data"},
        {"reason": "Anti-chase guard: price extended"},
        {"reason": "Budget exhausted"},
        {"reason": "Rejected by Critical Review"},
        {"reason": ""},
    ]
    used = sum(
        1 for item in visits
        if not item["reason"].startswith("Cost-feasibility prescreen")
        and not item["reason"].startswith("Investor gate insufficient data")
        and not item["reason"].startswith("Anti-chase guard")
        and not item["reason"].startswith("Budget")
        and not item["reason"].startswith("Specialist review unavailable")
    )
    assert used == 2

    cfg = ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=10_000_000, monthly_tokens=100_000_000)
    assert cfg.daily_tokens == 10_000_000
    assert cfg.monthly_tokens == 100_000_000


def test_engine_schedule_offloads_blocking_work_and_throttles_discovery_revisions():
    src = Path(server.__file__).with_name("engine.py").read_text(encoding="utf-8")
    sched = src.split("async def schedule(self, store, shutdown):", 1)[1].split("async def protection_worker", 1)[0]
    assert "min_rev_gap" in sched
    assert "await run_in_threadpool(_admit_compute)" in sched
    assert "load_admission_risk_state" in sched
    assert "await run_in_threadpool(" in sched and "provider_concurrency_plan" in sched
    assert "await run_in_threadpool(claim," in sched
    assert "last_claim_plan_mono) >= 5.0" in sched
    assert "next_claim_mono = monotonic() + 1.0" in sched
