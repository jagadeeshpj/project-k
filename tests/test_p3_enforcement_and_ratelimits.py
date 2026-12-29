import asyncio
import json
from time import time

import httpx2
import pytest
from fastapi.testclient import TestClient

from backend import app as server
from backend.ai_providers import ProviderConfig, Providers, load_rate_limits, persist_rate_limit
from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.core import Store
from backend.engine import Engine, EngineConfig, save_engine
from backend.lifecycle import SessionSettings, authorize


def _setup(tmp_path, profiles):
    store = Store(tmp_path / "p3.db")
    for p in profiles:
        store.set_setting("ai_provider:" + p.provider, ProviderConfig(
            enabled=True, free_tier_confirmed=True, daily_tokens=50000, daily_requests=200,
        ).model_dump_json())
    store.set_setting("ai_router", RouterSettings(profiles=profiles).model_dump_json())
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True))
    session = authorize(store, SessionSettings(), int(time()) + 7200)
    return store, session


@pytest.mark.parametrize("fixture_id,symbol,cr_payload", [
    # #49 SJVN: consistency-only APPROVE with empty objections_checked
    (49, "SJVN", {
        "decision": "APPROVE", "evidence": ["market"],
        "rationale": "The supplied market, fundamental, and ownership data are internally consistent and complete.",
        "limitations": "Snapshot only", "objections": [],
        "objections_checked": [], "unresolved_risks": [],
    }),
    # #43 SJVN: 'neutral approval' APPROVE with empty objections_checked
    (43, "SJVN", {
        "decision": "APPROVE", "evidence": ["market"],
        "rationale": "The provided data are internally consistent, supporting a neutral approval.",
        "limitations": "Snapshot only", "objections": [],
    }),
    # #34 TRUALT: APPROVE with non-empty unresolved_risks
    (34, "TRUALT", {
        "decision": "APPROVE", "evidence": ["market"],
        "rationale": "Solid fundamentals and positive return.",
        "limitations": "Snapshot only", "objections": [],
        "objections_checked": ["stale data check"], "unresolved_risks": ["high relative volatility unmitigated"],
    }),
])
def test_critical_review_enforcement_blocks_weak_approvals(tmp_path, monkeypatch, fixture_id, symbol, cr_payload):
    # openai/gpt-oss-120b is excluded for Critical Review due to schema reliability.
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="qwen/qwen3.8-27b", tier="free", complex=True, json_mode=True),
    ])

    def upstream(_req):
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": json.dumps(cr_payload)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 30},
        })

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    engine = Engine(None, providers, AIRouter(providers, pacing_seconds={"groq": 0.0}))
    raw = {"symbol": symbol, "evidence": {"market": {"indicators": {"relative_volume": 2.0}}}}
    result, _, error = asyncio.run(engine.review(
        store, "Critical Review", "groq", raw, 15, "qwen/qwen3.8-27b", session_id=session
    ))
    assert result is None and error is not None, f"Fixture #{fixture_id} {symbol} should have been rejected!"


def test_critical_review_approve_passes_with_checked_objections_and_no_risks(tmp_path, monkeypatch):
    # openai/gpt-oss-120b is excluded for Critical Review due to schema reliability.
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="qwen/qwen3.8-27b", tier="free", complex=True, json_mode=True),
    ])
    good = {
        "decision": "APPROVE", "evidence": ["market"],
        "rationale": "All checked risks are clear.",
        "limitations": "Snapshot only", "objections": [],
        "objections_checked": ["stale data check", "pledge check"],
        "unresolved_risks": [],
    }
    providers = Providers(httpx2.MockTransport(lambda _req: httpx2.Response(200, json={
        "choices": [{"message": {"content": json.dumps(good)}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 30},
    })))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    engine = Engine(None, providers, AIRouter(providers, pacing_seconds={"groq": 0.0}))
    result, _, error = asyncio.run(engine.review(
        store, "Critical Review", "groq", {"symbol": "INFY", "evidence": {"market": {"indicators": {"relative_volume": 1.5}}}},
        15, "qwen/qwen3.8-27b", session_id=session,
    ))
    assert not error and result is not None and result.decision == "APPROVE"
    assert len(result.objections_checked) == 2


def test_rate_limits_persist_ignore_expired_and_live_overrides(tmp_path):
    store = Store(tmp_path / "rl_persist.db")
    now = time()
    # Active remaining=0 -> persisted and blocks model
    persist_rate_limit(store, "groq", "openai/gpt-oss-120b", {
        "limit_requests": 100, "remaining_requests": 0, "reset_requests_at": now + 3600,
        "limit_tokens": 8000, "remaining_tokens": 7000, "reset_tokens_at": now + 1, "observed_at": now,
    })
    # Expired remaining=0 -> loaded with remaining_requests=None (ignored!)
    persist_rate_limit(store, "groq", "openai/gpt-oss-20b", {
        "limit_requests": 100, "remaining_requests": 0, "reset_requests_at": now - 10,
        "limit_tokens": 8000, "remaining_tokens": 8000, "reset_tokens_at": now - 10, "observed_at": now - 100,
    })

    # Simulate restart with fresh Store handle & empty in-memory Providers
    restarted = Store(store.path)
    loaded = load_rate_limits(restarted, now=now)
    assert loaded[("groq", "openai/gpt-oss-120b")]["remaining_requests"] == 0
    assert loaded[("groq", "openai/gpt-oss-20b")]["remaining_requests"] is None

    # Live header overrides persisted remaining=0
    restarted.set_setting("ai_provider:groq", ProviderConfig(
        enabled=True, free_tier_confirmed=True, daily_tokens=50000, daily_requests=200,
    ).model_dump_json())
    restarted.set_setting("ai_router", RouterSettings(profiles=[
        ModelProfile(provider="groq", model="openai/gpt-oss-120b", tier="free", complex=True),
    ]).model_dump_json())

    class LiveOverride:
        rate_limits = {("groq", "openai/gpt-oss-120b"): {
            "remaining_requests": 95, "reset_requests_at": now + 86000, "observed_at": now + 5,
        }}
        def usage(self, _s, _n):
            return {"daily_tokens": 0, "monthly_tokens": 0, "estimated_monthly_usd": 0.0}

    # openai/gpt-oss-120b is excluded for Critical Review but remains eligible for Fundamental Research.
    routes = AIRouter(LiveOverride()).ranked(restarted, "Fundamental Research", 1024)
    assert [r.profile.model for r in routes] == ["openai/gpt-oss-120b"]


def test_metrics_reports_remaining_reviews_and_wasted_calls(tmp_path, monkeypatch):
    store = Store(tmp_path / "m_p3.db")
    monkeypatch.setattr(server, "store", store)
    store.set_setting("ai_router", RouterSettings(profiles=[
        ModelProfile(provider="groq", model="m120", tier="free", complex=True, daily_requests=95),
        ModelProfile(provider="groq", model="m20", tier="free", complex=False, daily_requests=95),
    ]).model_dump_json())
    data = TestClient(server.app, base_url="http://127.0.0.1").get("/api/metrics/research").json()
    assert "complete_reviews_remaining_today" in data
    assert data["complete_reviews_remaining_today"] == min(95 // 2, 190 // 5)  # 38
    assert "wasted_calls_today" in data
