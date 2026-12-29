"""Batch 1 verification tests for engine synthesis/prescreen persistence, AI router 429/rate-limit handling, and SessionPacer hydration."""

from __future__ import annotations

import json
import logging
from time import time

from backend.ai_providers import ProviderConfig, ProviderError, Providers, _extract_ratelimit_headers
from backend.ai_router import (
    AIRouter,
    DEFAULT_MODEL_PACING,
    DEFAULT_MODEL_RPM_CAPS,
    DEFAULT_PROFILES,
    ModelProfile,
    ROLE_MODEL_EXCLUSIONS,
    RouterSettings,
    _cooldown_seconds,
    circuits,
)
from backend.budget_pacing import SessionPacer
from backend.cash_equity_costs import horizon_cost_feasibility
from backend.core import Store
from backend.engine import EngineConfig, _ensure_decision_synthesis_column, candidate_details
from backend.lifecycle import remember


def test_default_profiles_disable_openrouter_particle():
    matches = [p for p in DEFAULT_PROFILES if p.provider == "openrouter" and p.model == "particle-ai/particle-1:free"]
    assert len(matches) == 1
    assert matches[0].enabled is False


def test_engine_config_flags_batch1():
    cfg = EngineConfig()
    assert cfg.rate_limit_buckets_enabled is True
    assert cfg.budget_pacing_enabled is False


def test_decisions_synthesis_column_and_persistence(tmp_path):
    store = Store(tmp_path / "synth.sqlite")
    synthesis_prose = "Momentum and fundamentals align, but wait for confirmation above VWAP."
    with store.connect() as conn:
        _ensure_decision_synthesis_column(conn)
        # Idempotent second call
        _ensure_decision_synthesis_column(conn)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(decisions)")}
        assert "synthesis" in cols
        conn.execute(
            "INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening) VALUES(?,?,?,?,?,?,?,?)",
            ("sess-1", "2026-12-28", "ACTIVE", 1, 9999999999, 9999999999, "{}", "{}"),
        )
        did = conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at,synthesis) VALUES (?,?,?,?,?,?)",
            ("INFY", 82.0, "HOLD", "[]", "2026-12-28T10:00:00Z", synthesis_prose),
        ).lastrowid
        row = conn.execute("SELECT synthesis FROM decisions WHERE id=?", (did,)).fetchone()
        assert row[0] == synthesis_prose
        remember(conn, "sess-1", did, "INFY", "Main Brain", f"HOLD after 4 valid responses | {synthesis_prose}", "HOLD", "v1")
        mem = conn.execute("SELECT summary FROM agent_memory WHERE decision_id=? AND agent='Main Brain'", (did,)).fetchone()
        assert synthesis_prose in mem[0]


def test_candidate_details_persists_prescreen_metrics(tmp_path):
    store = Store(tmp_path / "prescreen.sqlite")
    cost_feas = horizon_cost_feasibility(
        "intraday",
        price_paise=150000,
        budget_paise=1000000,
        spread_bps=12,
        stop_pct=1.0,
        target_pct=2.0,
        min_reward_risk=1.5,
    )
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening) VALUES(?,?,?,?,?,?,?,?)",
            ("sess-1", "2026-12-28", "ACTIVE", 1, 9999999999, 9999999999, "{}", "{}"),
        )
        conn.execute(
            """INSERT INTO research_tasks(
                id,session_id,agent,symbol,type,priority,created,expires,state,
                evidence_version,payload,idempotency_key,available_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("cand-1", "sess-1", "Main Brain", "INFY", "research", 1, 1, 9999999999, "running", "v1", "{}", "idem-1", 1),
        )
        candidate_details(
            conn,
            "cand-1",
            cost_feasibility=cost_feas,
            net_rr=round(float(cost_feas["net_reward_risk"]), 4),
            spread_bps=int(cost_feas["spread_bps"]),
            modeled_charges=round(float(cost_feas["round_trip_cost_paise"]) / 100.0, 2),
        )
        raw = conn.execute("SELECT payload FROM research_tasks WHERE id='cand-1'").fetchone()[0]
    details = json.loads(raw)
    assert "net_rr" in details and details["net_rr"] == round(float(cost_feas["net_reward_risk"]), 4)
    assert "spread_bps" in details and details["spread_bps"] == 12
    assert "modeled_charges" in details and details["modeled_charges"] == round(float(cost_feas["round_trip_cost_paise"]) / 100.0, 2)


def test_http_429_warns_below_daily_quota_and_sets_short_cooldown(tmp_path, caplog):
    store = Store(tmp_path / "router429.sqlite")
    gem_profile = ModelProfile(provider="gemini", model="gemini-2.5-flash", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=1000)
    groq_profile = ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=100)
    router = AIRouter(Providers())

    with store.connect() as conn:
        gem_row = conn.execute(
            "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status) VALUES(unixepoch(),'2026-12-28','gemini','gemini-2.5-flash','Momentum','w1','STARTED')"
        ).lastrowid
        groq_row = conn.execute(
            "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status) VALUES(unixepoch(),'2026-12-28','groq','qwen/qwen3.8-27b','Momentum','w2','STARTED')"
        ).lastrowid

    with caplog.at_level(logging.WARNING, logger="backend.ai_router"):
        router.finish(store, gem_row, gem_profile, "FAILED", 120, ProviderError("Provider rate limit reached", 429, kind="rate_limit"))
        router.finish(store, groq_row, groq_profile, "FAILED", 95, ProviderError("Provider rate limit reached", 429, kind="rate_limit"))

    warnings = [rec.message for rec in caplog.records if "Upstream HTTP 429" in rec.message]
    assert any("gemini" in msg and "daily_requests=1000" in msg for msg in warnings)
    assert any("groq" in msg and "qwen/qwen3.8-27b" in msg for msg in warnings)

    with store.connect() as conn:
        cs = circuits(conn)
    now = int(time())
    assert cs[("gemini", "gemini-2.5-flash")]["blocked_until"] > now
    assert cs[("groq", "qwen/qwen3.8-27b")]["blocked_until"] > now
    # Specific short cooldown for groq/qwen/qwen3.8-27b stays below general 429 ceiling
    assert _cooldown_seconds("rate_limit", 429, 6, provider="groq", model="qwen/qwen3.8-27b") <= 182


def test_ratelimit_remaining_zero_suppresses_route(tmp_path):
    store = Store(tmp_path / "rlzero.sqlite")
    profile = ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=100)
    store.set_setting("ai_router", RouterSettings(profiles=[profile]).model_dump_json())
    store.set_setting("ai_provider:groq", ProviderConfig(enabled=True, free_tier_confirmed=True).model_dump_json())

    providers = Providers()
    snap = _extract_ratelimit_headers({"x-ratelimit-remaining-requests": "0"})
    assert snap is not None and snap["remaining_requests"] == 0 and snap["reset_requests_at"] is not None
    providers.rate_limits[("groq", "qwen/qwen3.8-27b")] = snap

    router = AIRouter(providers)
    rejections = []
    routes = router.ranked(store, "Momentum", 500, rejections=rejections)
    assert routes == []
    assert any(ident == "groq/qwen/qwen3.8-27b" and "rate-limit" in reason for ident, reason in rejections)


def test_session_pacer_hydrates_from_sqlite_across_instances(tmp_path):
    store = Store(tmp_path / "pacer.sqlite")
    ts = 1798437600  # fixed timestamp in IST daytime
    pacer1 = SessionPacer(store, held_reserve_pct=20, afternoon_reserve_pct=25)
    rec = pacer1.record(15, total_budget_calls=100, is_held_position=False, now=ts)
    assert rec["used_calls"] == 15

    # Fresh instance simulating process restart must hydrate used_calls from pacing_state
    pacer2 = SessionPacer(store, held_reserve_pct=20, afternoon_reserve_pct=25)
    dec = pacer2.evaluate(100, calls_needed=5, is_held_position=False, now=ts)
    assert dec.used_calls == 15
    assert dec.remaining_calls == 85


def test_engine_pacer_records_paper_only_and_hydrates_on_restart(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from backend.engine import Engine
    from backend.lifecycle import SessionSettings

    monkeypatch.setenv("NEXUS_LLM_ENABLED", "true")
    store = Store(tmp_path / "engine_pacer.sqlite")

    paper_settings = SessionSettings(mode="paper", ai_calls=100).model_dump_json()
    monitor_settings = SessionSettings(mode="monitor", ai_calls=100).model_dump_json()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening) VALUES(?,?,?,?,?,?,?,?)",
            ("sess-paper", "2026-12-28", "ACTIVE", 1, 9999999999, 9999999999, paper_settings, "{}"),
        )

    class _StubRouter:
        def __init__(self):
            self.assignments = {}

        async def complete(self, store, role, prompt, bundle, validate, **kwargs):
            raw = json.dumps({
                "decision": "APPROVE",
                "evidence": ["market"],
                "rationale": "Strong verified intraday momentum.",
                "limitations": "Short window.",
                "objections": [],
            })
            return validate(raw), {"provider": "groq", "model": "stub"}

    evidence = {"symbol": "INFY", "evidence": {"market": {"price": 1500.0}}}
    engine = Engine(market=SimpleNamespace(), providers=Providers(), router=_StubRouter())
    engine.pacer = SessionPacer(store, held_reserve_pct=20, afternoon_reserve_pct=25)

    # 1. budget_pacing_enabled=False in paper mode must NOT record calls
    store.set_setting("autonomous_engine", EngineConfig(budget_pacing_enabled=False, allow_cloud_market_evidence=True).model_dump_json())
    parsed, _, err = asyncio.run(engine.review(store, "Momentum", "groq", evidence, 5, session_id="sess-paper", work="w-off"))
    assert err is None and parsed is not None
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pacing_state").fetchone()[0] == 0

    # 2. budget_pacing_enabled=True in monitor mode must NOT record calls
    with store.connect() as conn:
        conn.execute("UPDATE trading_sessions SET settings=? WHERE id='sess-paper'", (monitor_settings,))
    store.set_setting("autonomous_engine", EngineConfig(budget_pacing_enabled=True, allow_cloud_market_evidence=True).model_dump_json())
    parsed, _, err = asyncio.run(engine.review(store, "Momentum", "groq", evidence, 5, session_id="sess-paper", work="w-mon"))
    assert err is None and parsed is not None
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pacing_state").fetchone()[0] == 0

    # 3. budget_pacing_enabled=True in paper mode MUST record calls
    with store.connect() as conn:
        conn.execute("UPDATE trading_sessions SET settings=? WHERE id='sess-paper'", (paper_settings,))
    parsed, _, err = asyncio.run(engine.review(store, "Momentum", "groq", evidence, 5, session_id="sess-paper", work="w-on-1"))
    assert err is None and parsed is not None
    parsed, _, err = asyncio.run(engine.review(store, "Momentum", "groq", evidence, 5, session_id="sess-paper", work="w-on-2"))
    assert err is None and parsed is not None

    # 4. Brand-new SessionPacer(store) after restart hydrates exact used_calls from SQLite
    restarted_pacer = SessionPacer(store, held_reserve_pct=20, afternoon_reserve_pct=25)
    dec = restarted_pacer.evaluate(100, calls_needed=5, is_held_position=False)
    assert dec.used_calls == 2
    assert dec.remaining_calls == 98


def test_critical_review_excludes_groq_gpt_oss_120b_even_when_preferred(tmp_path):
    assert ROLE_MODEL_EXCLUSIONS["critical review"] == {("groq", "openai/gpt-oss-120b")}
    store = Store(tmp_path / "role_excl.sqlite")
    profiles = [
        ModelProfile(provider="groq", model="openai/gpt-oss-120b", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=100),
        ModelProfile(provider="gemini", model="gemini-2.5-flash", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=100),
    ]
    store.set_setting(
        "ai_router",
        RouterSettings(
            profiles=profiles,
            preferences={"Critical Review": "groq/openai/gpt-oss-120b"},
        ).model_dump_json(),
    )
    store.set_setting("ai_provider:groq", ProviderConfig(enabled=True, free_tier_confirmed=True).model_dump_json())
    store.set_setting("ai_provider:gemini", ProviderConfig(enabled=True, free_tier_confirmed=True).model_dump_json())

    router = AIRouter(Providers())

    for role in ("Critical Review", "critical_review"):
        rejections = []
        routes = router.ranked(store, role, 500, preferred="groq/openai/gpt-oss-120b", rejections=rejections)
        assert [(r.profile.provider, r.profile.model) for r in routes] == [("gemini", "gemini-2.5-flash")]
        assert any(
            ident == "groq/openai/gpt-oss-120b" and "schema reliability" in reason
            for ident, reason in rejections
        )

    # Fundamental Research remains eligible for groq/openai/gpt-oss-120b.
    fund_routes = router.ranked(store, "Fundamental Research", 500)
    assert ("groq", "openai/gpt-oss-120b") in [(r.profile.provider, r.profile.model) for r in fund_routes]


def test_qwen38_per_model_pacing_isolated_and_rpm_cap_enforced(tmp_path):
    import asyncio
    from time import monotonic

    assert DEFAULT_MODEL_PACING[("groq", "qwen/qwen3.8-27b")] >= 2.0
    assert DEFAULT_MODEL_RPM_CAPS[("groq", "qwen/qwen3.8-27b")] == 20
    assert 20 <= _cooldown_seconds("rate_limit", 429, 1, provider="groq", model="qwen/qwen3.8-27b") <= 22
    assert _cooldown_seconds("rate_limit", 429, 6, provider="groq", model="qwen/qwen3.8-27b") <= 182

    # 1. Per-model pacing is isolated from unrelated Groq models.
    router = AIRouter(
        Providers(),
        pacing_seconds={"groq": 0.0},
        model_pacing_seconds={("groq", "qwen/qwen3.8-27b"): 0.25},
        model_rpm_caps={("groq", "qwen/qwen3.8-27b"): 2},
    )

    async def _run_pacing():
        t0 = monotonic()
        done = {}

        async def _call(tag, model):
            await router._pace("groq", model)
            done[tag] = monotonic() - t0

        await asyncio.gather(
            _call("q1", "qwen/qwen3.8-27b"),
            _call("q2", "qwen/qwen3.8-27b"),
            _call("other", "openai/gpt-oss-20b"),
        )
        return done

    timings = asyncio.run(_run_pacing())
    assert timings["q2"] - timings["q1"] >= 0.20
    assert timings["other"] < 0.15

    # 2. Local 60s RPM cap suppresses burst dispatches in ranked() and begin().
    store = Store(tmp_path / "rpm_cap.sqlite")
    qwen = ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=100)
    other = ModelProfile(provider="groq", model="openai/gpt-oss-20b", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=100)
    store.set_setting("ai_router", RouterSettings(profiles=[qwen, other]).model_dump_json())
    store.set_setting("ai_provider:groq", ProviderConfig(enabled=True, free_tier_confirmed=True).model_dump_json())

    now = int(time())
    with store.connect() as conn:
        # One stale attempt (>60s old) must not count toward RPM cap; one recent counts as 1/2.
        conn.execute(
            "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status) VALUES(?,?,?,?,?,?,?)",
            (now - 120, "2026-12-28", "groq", "qwen/qwen3.8-27b", "Critical Review", "w-old", "VALID"),
        )
        conn.execute(
            "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status) VALUES(?,?,?,?,?,?,?)",
            (now - 10, "2026-12-28", "groq", "qwen/qwen3.8-27b", "Critical Review", "w-1", "VALID"),
        )

    routes = router.ranked(store, "Critical Review", 500)
    qwen_route = next(r for r in routes if r.profile.model == "qwen/qwen3.8-27b")
    assert router.begin(store, qwen_route, "Critical Review", "w-2") is not None

    # Now at 2/2 recent attempts within 60s -> blocked in both ranked() and begin().
    rejections = []
    routes_after = router.ranked(store, "Critical Review", 500, rejections=rejections)
    assert [(r.profile.provider, r.profile.model) for r in routes_after] == [("groq", "openai/gpt-oss-20b")]
    assert any(
        ident == "groq/qwen/qwen3.8-27b" and "RPM cap" in reason
        for ident, reason in rejections
    )
    assert router.begin(store, qwen_route, "Critical Review", "w-3") is None
