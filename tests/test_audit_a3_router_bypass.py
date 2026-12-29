"""Task A3: verify Engine.review() never bypasses the router to send raw evidence to cloud providers."""
import asyncio
import json
from time import time

import httpx2
import pytest

from backend.ai_providers import ProviderConfig, Providers
from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.core import Store
from backend.engine import ROLES, Engine, EngineConfig, save_engine
from backend.lifecycle import SessionSettings, authorize
from backend.research_state import ResearchSettings, begin

NOW = int(time())
RAW_SECRETS = (
    "SECRET_BAR_MARKER",
    "SECRET_NEWS_TITLE",
    "SECRET_NEWS_SUMMARY",
    "secret-article-path",
    "SECRET_HEADLINE_TITLE",
    "SECRET_HEADLINE_SUMMARY",
    "secret-headline-slug",
    "SECRET_FIN_TABLE",
    "reported_financials",
    '"bars"',
)


def _raw_evidence():
    return {
        "symbol": "INFY",
        "evidence": {
            "market": {
                "source": "Upstox intraday",
                "bars": [
                    {"time": NOW - 600, "open": 100, "high": 102, "low": 99, "close": 101,
                     "volume": 5000, "note": "SECRET_BAR_MARKER"},
                ],
                "indicators": {
                    "return_pct": 1.2,
                    "bar_volatility_pct": 0.4,
                    "relative_volume": 1.8,
                    "completed_bars": 8,
                },
            },
            "news": {
                "source": "Upstox instrument news",
                "articles": [{
                    "title": "SECRET_NEWS_TITLE",
                    "summary": "SECRET_NEWS_SUMMARY",
                    "ref": "https://www.livemint.com/markets/secret-article-path",
                    "published_at": "2026-12-27T08:00:00Z",
                    "kind": "headline",
                    "tags": ["markets"],
                }],
                "headlines": {
                    "untrusted": True,
                    "items": [{
                        "title": "SECRET_HEADLINE_TITLE",
                        "summary": "SECRET_HEADLINE_SUMMARY",
                        "link": "https://www.livemint.com/markets/secret-headline-slug",
                        "published_at": NOW - 1800,
                        "item_class": "headline",
                        "category": "markets",
                    }],
                },
            },
            "fundamental": {
                "source": "Upstox reported values",
                "ratios": [{"name": "P/E", "company_value": 24.5}],
                "reported_financials": {
                    "frequency": "yearly",
                    "rows": [{"period": "Mar 2026", "revenue": 99999, "note": "SECRET_FIN_TABLE"}],
                },
                "earnings": {
                    "data_state": "FRESH",
                    "reporting_period_end": "2026-09-30",
                    "age_days": 45,
                },
            },
        },
    }


def _assert_no_raw_leaks(text: str):
    for marker in RAW_SECRETS:
        assert marker not in text, f"Raw evidence marker leaked to cloud: {marker}"


def _enable_cloud(store: Store, provider: str = "groq", model: str = "openai/gpt-oss-120b"):
    store.set_setting("ai_provider:" + provider, ProviderConfig(
        enabled=True, free_tier_confirmed=True, daily_tokens=50000, daily_requests=200,
    ).model_dump_json())
    store.set_setting("ai_router", RouterSettings(profiles=[
        ModelProfile(provider=provider, model=model, tier="free", complex=True, json_mode=True),
    ]).model_dump_json())
    save_engine(store, EngineConfig(
        allow_cloud_market_evidence=True,
        allow_cloud_research_review=True,
        research_cloud_backup=True,
    ))


@pytest.mark.parametrize("provider", ["openai", "groq", "gemini", "anthropic", "openrouter"])
def test_no_router_fails_closed_for_cloud_providers_without_session_or_research(tmp_path, provider):
    store = Store(tmp_path / f"{provider}.db")
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True))
    called = []

    class SpyProviders:
        async def complete(self, *args, **kwargs):
            called.append((args, kwargs))
            return json.dumps({"decision": "APPROVE", "evidence": ["market"], "rationale": "x", "limitations": "y", "objections": []})

    engine = Engine(None, SpyProviders(), router=None)
    result, _, error = asyncio.run(engine.review(store, "Momentum", provider, _raw_evidence(), 5))
    assert result is None
    assert error == "Router required for cloud inference"
    assert called == []


def test_no_router_fails_closed_for_cloud_provider_even_with_session_id(tmp_path):
    store = Store(tmp_path / "with_session.db")
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True))
    session = authorize(store, SessionSettings(), int(time()) + 3600)
    called = []

    class SpyProviders:
        async def complete(self, *args, **kwargs):
            called.append((args, kwargs))
            return json.dumps({"decision": "APPROVE", "evidence": ["market"], "rationale": "x", "limitations": "y", "objections": []})

    engine = Engine(None, SpyProviders(), router=None)
    result, _, error = asyncio.run(engine.review(store, "News", "groq", _raw_evidence(), 5, session_id=session))
    assert result is None
    assert error == "Router required for cloud inference"
    assert called == []


@pytest.mark.parametrize("provider,endpoint", [
    ("compatible", ""),
    ("compatible", "https://api.example.com/v1"),
    ("ollama", "https://remote-ollama.example.com/v1"),
])
def test_no_router_fails_closed_for_non_loopback_compatible_or_ollama(tmp_path, provider, endpoint):
    store = Store(tmp_path / "nonlocal.db")
    if endpoint:
        store.set_setting(f"ai_provider:{provider}", ProviderConfig(enabled=True, endpoint=endpoint).model_dump_json())
    called = []

    class SpyProviders:
        async def complete(self, *args, **kwargs):
            called.append((args, kwargs))
            return "{}"

    engine = Engine(None, SpyProviders(), router=None)
    result, _, error = asyncio.run(engine.review(store, "Momentum", provider, _raw_evidence(), 5))
    assert result is None
    assert error == "Router required for cloud inference"
    assert called == []


def test_no_router_allows_loopback_local_ollama_for_offline_tests(tmp_path):
    store = Store(tmp_path / "local.db")
    called = []

    class LocalProviders:
        async def complete(self, *args, **kwargs):
            called.append(True)
            return json.dumps({
                "decision": "HOLD", "evidence": ["market"],
                "rationale": "Local offline check.", "limitations": "Test.", "objections": [],
            })

    engine = Engine(None, LocalProviders(), router=None)
    result, _, error = asyncio.run(engine.review(store, "Momentum", "ollama", _raw_evidence(), 5))
    assert error is None and result is not None and result.decision == "HOLD"
    assert called == [True]


def test_real_router_without_session_or_research_fails_closed_before_cloud(tmp_path, monkeypatch):
    store = Store(tmp_path / "router_noscope.db")
    _enable_cloud(store)
    upstream_hits = []

    def upstream(request):
        upstream_hits.append(request)
        pytest.fail("Cloud provider must not be called without active session or research window")

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    engine = Engine(None, providers, AIRouter(providers, pacing_seconds={"groq": 0.0}))
    result, _, error = asyncio.run(engine.review(store, "Momentum", "groq", _raw_evidence(), 5))
    assert result is None
    assert error and "window" in error.lower()
    assert upstream_hits == []


@pytest.mark.parametrize("role", list(ROLES))
def test_router_receives_only_projected_external_bundle_when_no_session_or_research(tmp_path, role):
    store = Store(tmp_path / f"spy_{role.replace(' ', '_')}.db")
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True))
    captured = {}

    class SpyRouter:
        assignments = {}

        async def complete(self, _store, agent, prompt, bundle, validate, **kwargs):
            captured["agent"] = agent
            captured["external"] = kwargs["external"]
            captured["local_only"] = kwargs["local_only"]
            captured["external_validator"] = kwargs["external_validator"]
            key = {"News": "news", "Fundamental Research": "fundamental"}.get(agent, "market")
            body = {"decision": "HOLD", "evidence": [key], "rationale": "r", "limitations": "l", "objections": []}
            return validate(json.dumps(body)), {}

    class ForbiddenProviders:
        async def complete(self, *args, **kwargs):
            pytest.fail("Direct self.providers.complete bypass must not execute")

    engine = Engine(None, ForbiddenProviders(), router=SpyRouter())
    result, _, error = asyncio.run(engine.review(store, role, "groq", _raw_evidence(), 5))
    assert error is None and result is not None and result.decision == "HOLD"
    assert captured["agent"] == role
    assert captured["external"] is not None
    _assert_no_raw_leaks(json.dumps(captured["external"]))


@pytest.mark.parametrize("scope_kind", ["session", "research"])
@pytest.mark.parametrize("role", list(ROLES))
def test_cloud_transport_never_receives_raw_evidence_on_active_paths(tmp_path, monkeypatch, scope_kind, role):
    # openai/gpt-oss-120b is excluded for Critical Review due to schema reliability.
    store = Store(tmp_path / f"{scope_kind}_{role.replace(' ', '_')}.db")
    _enable_cloud(store, model="qwen/qwen3.8-27b")
    scope = ({"session_id": authorize(store, SessionSettings(), int(time()) + 3600)}
             if scope_kind == "session"
             else {"research_id": begin(store, ResearchSettings(mode="individual", symbols=["INFY"], ai_calls=10))})
    seen_payloads = []

    def upstream(request):
        body = json.loads(request.content)
        payload_text = body["messages"][1]["content"]
        seen_payloads.append(payload_text)
        _assert_no_raw_leaks(payload_text)
        key = {"News": "news", "Fundamental Research": "fundamental"}.get(role, "market")
        answer = json.dumps({
            "decision": "HOLD", "evidence": [key],
            "rationale": "Projected only.", "limitations": "Limited.", "objections": [],
        })
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 20},
        })

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    engine = Engine(None, providers, AIRouter(providers, pacing_seconds={"groq": 0.0}))
    result, _, error = asyncio.run(engine.review(store, role, "groq", _raw_evidence(), 10, "qwen/qwen3.8-27b", **scope))
    assert error is None and result is not None and result.decision == "HOLD"
    assert len(seen_payloads) == 1
