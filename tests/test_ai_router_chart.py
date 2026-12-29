import asyncio
from datetime import date
import json
import os
from time import time

import httpx2
import pytest
from fastapi.testclient import TestClient

from backend import app as server, upstox
from backend.ai_providers import ProviderConfig, ProviderError, Providers, config_for
from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.core import Store
from backend.engine import Engine, EngineConfig, ROLES, save_engine
from backend.lifecycle import SessionSettings, authorize, recover
from backend.research_state import ResearchSettings, begin
from backend.upstox_secret import WindowsTokenStore


def configure(store, profiles, **router_options):
    for profile in profiles:
        store.set_setting("ai_provider:" + profile.provider, ProviderConfig(
            enabled=True, free_tier_confirmed=True, daily_tokens=50000).model_dump_json())
    store.set_setting("ai_router", RouterSettings(profiles=profiles, **router_options).model_dump_json())
    return authorize(store, SessionSettings(), int(time()) + 7200)


def successful():
    return httpx2.Response(200, json={"choices": [{"message": {"content": '{"valid": true}'}}],
                                     "usage": {"prompt_tokens": 22, "completion_tokens": 3}})


def invoke(router, store, session):
    def validate(raw):
        answer = json.loads(raw)
        if answer != {"valid": True}:
            raise ValueError("Expected a validated structure")
        return answer

    return asyncio.run(router.complete(store, "News", "validate", {"symbol": "INFY"}, validate, session_id=session))


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_gemini_save_discovery_and_credential_preservation(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    database = Store(tmp_path / "db.sqlite")
    monkeypatch.setattr(server, "store", database)
    monkeypatch.setattr(server.providers, "secret", lambda name: WindowsTokenStore(tmp_path / (name + ".dpapi")))
    fixture_key = "AIza" + "example-credential-for-local-test-only"

    def upstream(request):
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/openai/models"
        assert request.headers["authorization"] == "Bearer " + fixture_key
        return httpx2.Response(200, json={"data": [{"id": "gemini-test-model"}]})

    monkeypatch.setattr(server.providers, "transport", httpx2.MockTransport(upstream))
    with TestClient(server.app, base_url="http://localhost") as client:
        saved = client.put("/api/providers/gemini", json={"token": fixture_key, "enabled": True,
            "endpoint": "https://generativelanguage.googleapis.com/v1beta/", "input_usd_per_million": None,
            "output_usd_per_million": 0, "timeout": ""})
        assert saved.status_code == 200 and fixture_key not in saved.text
        assert client.post("/api/providers/gemini/test").json()["models"] == ["gemini-test-model"]
        assert client.put("/api/providers/gemini", json={"model": "models/gemini-test-model"}).is_success
        assert client.put("/api/providers/openai", json={"model": "openai-test"}).is_success
        public = client.get("/api/providers")
        assert fixture_key not in public.text and fixture_key.encode() not in (tmp_path / "db.sqlite").read_bytes()
        assert client.post("/api/providers/gemini/test").is_success
        invalid = client.put("/api/providers/gemini", json={"token": fixture_key, "daily_requests": -2})
        assert invalid.status_code == 422 and "daily requests" in invalid.text and fixture_key not in invalid.text
    assert config_for(database, "gemini").model == "gemini-test-model"
    assert config_for(database, "openai").model == "openai-test"


def test_gemini_quota_switches_model_and_recovers_after_restart(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    session = configure(store, [ModelProfile(provider="gemini", model=name, tier="free") for name in ("gemini-a", "gemini-b")])
    calls = []

    def upstream(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == "gemini-a" and calls.count(model) == 1:
            return httpx2.Response(429, headers={"Retry-After": "120"}, json={"error": {"status": "RESOURCE_EXHAUSTED"}})
        return successful()

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    chosen = invoke(AIRouter(providers), store, session)[1]
    assert chosen["model"] == "gemini-b" and "rate limit" in chosen["reason"]
    restarted = Store(store.path)
    recover(restarted)
    session = authorize(restarted, SessionSettings(), int(time()) + 7200)
    router = AIRouter(providers)
    assert invoke(router, restarted, session)[1]["model"] == "gemini-b"
    assert calls == ["gemini-a", "gemini-b", "gemini-b"]
    with store.connect() as conn:
        assert conn.execute("SELECT blocked_until FROM ai_router_circuits").fetchone()[0] > time() + 100
        conn.execute("UPDATE ai_router_circuits SET blocked_until=unixepoch()-1")
    assert invoke(router, restarted, session)[1]["model"] == "gemini-a"


def test_cloud_outage_and_bad_output_fall_through_to_installed_ollama(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    session = configure(store, [ModelProfile(provider=name, model=model, tier="free") for name, model in
                               (("gemini", "gemini-test"), ("groq", "groq-test"), ("ollama", "local:latest"))])
    calls = []

    def upstream(request):
        calls.append(request.url.host)
        if request.url.host == "generativelanguage.googleapis.com":
            return httpx2.Response(503)
        if request.url.host == "api.groq.com":
            return httpx2.Response(200, json={"choices": [{"message": {"content": "unstructured"}}]})
        if request.url.path == "/api/tags":
            return httpx2.Response(200, json={"models": [{"name": "local:latest", "size": 100}]})
        assert request.url.path == "/api/chat" and json.loads(request.content)["keep_alive"] == "5m"
        return httpx2.Response(200, json={"message": {"content": '{"valid": true}'}, "prompt_eval_count": 22, "eval_count": 3})

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers)
    assert invoke(router, store, session)[1]["provider"] == "ollama"
    assert calls[:2] == ["generativelanguage.googleapis.com", "api.groq.com"]
    with store.connect() as conn:
        assert {row[0] for row in conn.execute("SELECT status FROM ai_router_attempts")} == {"FAILED", "INVALID_OUTPUT", "VALID"}
    providers.local_inventory.clear()
    providers.transport = httpx2.MockTransport(lambda _: httpx2.Response(503))
    with pytest.raises(ProviderError):
        invoke(AIRouter(providers), store, session)


def test_free_mode_excludes_paid_and_zero_pricing_does_not_verify_model(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    session = configure(store, [ModelProfile(provider="openai", model="paid", tier="paid", input_rate=1, output_rate=1),
                               ModelProfile(provider="gemini", model="unverified")], paid_authorized=True)
    providers = Providers(httpx2.MockTransport(lambda _: pytest.fail("A prohibited model reached the transport")))
    with pytest.raises(ProviderError, match="No eligible model"):
        invoke(AIRouter(providers), store, session)


def test_all_five_independent_specialists_use_authorized_cloud_when_ollama_is_down(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    # context_tokens=3000 fits all 5 projected external_inbound payloads (1939-2479 bytes after prompt
    # updates in 95363df/fa29c44) while still rejecting raw payloads containing 250 bars (5463-5998 bytes).
    configure(store, [ModelProfile(provider="ollama", model="unavailable", tier="free", complex=True),
                      ModelProfile(provider="groq", model="fallback", tier="free", complex=True, context_tokens=3000)])
    research = begin(store, ResearchSettings(mode="individual", symbols=["INFY"], ai_calls=8))
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True))
    attempted = []
    projected = []

    def upstream(request):
        attempted.append(request.url.host)
        if request.url.host == "127.0.0.1":
            raise httpx2.ConnectError("Ollama unavailable", request=request)
        body = json.loads(request.content)
        payload = json.loads(body["messages"][1]["content"])
        projected.append(payload)
        ids = payload["evidence"]
        answer = json.dumps({"decision": "HOLD", "evidence": [next(iter(ids))],
                             "rationale": "Projection only", "limitations": "Incomplete evidence", "objections": []})
        return httpx2.Response(200, json={"choices": [{"message": {"content": answer}}],
                                         "usage": {"prompt_tokens": 22, "completion_tokens": 30}})

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers)
    engine = Engine(None, providers, router)
    raw = {"symbol": "INFY", "evidence": {
        "market": {"indicators": {"relative_volume": 1.5}, "bars": ["raw-candles"] * 250},
        "news": {"articles": [{"ref": "https://example.org/private-path", "title": "raw-title",
                               "summary": "raw-summary", "published_at": "2026-12-05"}]},
        "fundamental": {"excerpt": '{"revenue": 100, "personal_note": "raw-note"}'},
    }}

    async def review_all():
        for role in ROLES:
            result, _, error = await engine.review(store, role, "ollama", raw, 10, "unavailable", research_id=research)
            assert not error and result.decision == "HOLD"

    asyncio.run(review_all())
    assert attempted == ["127.0.0.1"] + ["api.groq.com"] * 5
    assert all("raw-" not in json.dumps(payload) and "private-path" not in json.dumps(payload) for payload in projected)
    assert not store.orders()


def test_private_evidence_uses_loopback_backup_and_excludes_remote_compatible(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    session = configure(store, [
        ModelProfile(provider="ollama", model="unavailable", tier="free", complex=True),
        ModelProfile(provider="groq", model="cloud", tier="free", complex=True),
        ModelProfile(provider="compatible", model="local-backup", tier="free", complex=True),
    ])
    store.set_setting("ai_provider:compatible", ProviderConfig(enabled=True, endpoint="http://127.0.0.1:1234/v1").model_dump_json())
    attempted = []

    def upstream(request):
        attempted.append(request.url.port)
        if request.url.path == "/api/tags":
            raise httpx2.ConnectError("Ollama unavailable", request=request)
        assert json.loads(json.loads(request.content)["messages"][1]["content"]) == {"local_only": True}
        return successful()

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers)
    chosen = asyncio.run(router.complete(store, "Critical Review", "review", {"local_only": True}, json.loads,
                                         local_only=True, session_id=session, preferred="ollama/unavailable"))[1]
    assert chosen["provider"] == "compatible" and attempted == [11434, 1234]

    store.set_setting("ai_provider:compatible", ProviderConfig(enabled=True, endpoint="https://example.com/v1").model_dump_json())
    assert not router.ranked(store, "Critical Review", 1024, local_only=True)
    assert {route.profile.provider for route in router.ranked(store, "Critical Review", 1024)} == {"groq"}


@pytest.mark.parametrize("local_down", [False, True])
def test_narrow_cloud_backup_preserves_local_priority_and_limits_projection(tmp_path, monkeypatch, local_down):
    store = Store(tmp_path / "backup.db")
    configure(store, [
        ModelProfile(provider="openai", model="paid", tier="paid", complex=True, input_rate=1, output_rate=1),
        ModelProfile(provider="groq", model="fallback", tier="free", complex=True),
        ModelProfile(provider="compatible", model="local", tier="free", complex=True, json_mode=True),
    ], mode="balanced", paid_authorized=True)
    store.set_setting("ai_provider:compatible", ProviderConfig(
        enabled=True, endpoint="http://127.0.0.1:1234/v1").model_dump_json())
    save_engine(store, EngineConfig(research_cloud_backup=True))
    identifier = begin(store, ResearchSettings(mode="individual", symbols=["TEST"], ai_calls=5,
                                               ai_paid_usd=1, ai_daily_usd=1, ai_monthly_usd=1))
    attempts = []

    def dispatch(request):
        attempts.append(request.url.host)
        payload = json.loads(request.content)
        data = json.loads(payload["messages"][1]["content"])
        if request.url.host == "127.0.0.1":
            assert payload["response_format"]["type"] == "json_schema"
            assert payload["response_format"]["json_schema"]["schema"]["properties"]["decision"]["enum"] == ["APPROVE", "HOLD", "REJECT"]
            assert "raw-statement" in data["evidence"]["fundamental"]["excerpt"]
            if local_down:
                raise httpx2.ConnectError("Local server offline", request=request)
        else:
            assert request.url.host == "api.groq.com"
            assert "response_format" not in payload
            assert data == {"symbol": "TEST", "evidence": {"fundamental": {"reported_ratios": {"P/E": 18.0}}}}
        answer = json.dumps({"decision": "HOLD", "evidence": ["fundamental"], "rationale": "Limited sample",
                             "limitations": "Test", "objections": []})
        return httpx2.Response(200, json={"choices": [{"message": {"content": answer}}],
                                         "usage": {"prompt_tokens": 22, "completion_tokens": 30}})

    providers = Providers(httpx2.MockTransport(dispatch))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    engine = Engine(None, providers, AIRouter(providers))
    raw = {"symbol": "TEST", "evidence": {
        "fundamental": {"excerpt": '{"netProfit": 2, "note": "raw-statement"}',
                        "ratios": [{"name": "P/E", "company_value": 18.0}]}}}
    result, _, error = asyncio.run(engine.review(store, "Fundamental Research", "openai", raw, 10, "paid", research_id=identifier))
    assert not error and result.decision == "HOLD"
    assert attempts == (["127.0.0.1", "api.groq.com"] if local_down else ["127.0.0.1"])
    assert not store.orders()


@pytest.mark.parametrize("independent, market_permission, review_permission", [
    (False, True, False), (False, False, True), (True, False, True), (True, True, False),
])
def test_restricted_evidence_never_uses_cloud(tmp_path, independent, market_permission, review_permission):
    store = Store(tmp_path / "db.sqlite")
    session = configure(store, [ModelProfile(provider="groq", model="cloud", tier="free", complex=True)])
    save_engine(store, EngineConfig(allow_cloud_market_evidence=market_permission, allow_cloud_research_review=review_permission,
                                    research_cloud_backup=not independent))
    providers = Providers(httpx2.MockTransport(lambda _: pytest.fail("Restricted evidence reached a cloud model")))
    engine = Engine(None, providers, AIRouter(providers))
    raw = {"symbol": "INFY", "evidence": {"market": {"indicators": {"relative_volume": 1.5}}}}
    scope = {"research_id": begin(store, ResearchSettings(mode="individual", symbols=["INFY"], ai_calls=8))} if independent else {
        "session_id": session}
    result, _, error = asyncio.run(engine.review(store, "Critical Review", "groq", raw, 10, **scope))
    assert result is None and "requires local inference" in error
    assert not store.orders()


def test_session_review_with_both_cloud_flags_sends_only_projected_payload(tmp_path, monkeypatch):
    # Since commit f34c68ca, local_evidence_required() allows session Critical Review/News on cloud
    # when BOTH allow_cloud_market_evidence and allow_cloud_research_review are explicitly True,
    # strictly via cloud_bundle() allowlist projection (never raw evidence).
    store = Store(tmp_path / "db.sqlite")
    session = configure(store, [ModelProfile(provider="groq", model="cloud", tier="free", complex=True)])
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True,
                                    research_cloud_backup=False))
    seen = []

    def upstream(request):
        body = json.loads(request.content)
        payload = json.loads(body["messages"][1]["content"])
        seen.append(payload)
        answer = json.dumps({"decision": "HOLD", "evidence": ["market"], "rationale": "Projected only",
                             "limitations": "Incomplete evidence", "objections": []})
        return httpx2.Response(200, json={"choices": [{"message": {"content": answer}}],
                                         "usage": {"prompt_tokens": 22, "completion_tokens": 30}})

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    engine = Engine(None, providers, AIRouter(providers))
    raw = {"symbol": "INFY", "evidence": {
        "market": {"indicators": {"relative_volume": 1.5}, "bars": ["raw-candle-secret"]},
        "news": {"articles": [{"ref": "https://example.org/private-slug", "title": "raw-title-secret",
                               "summary": "raw-summary-secret", "published_at": "2026-12-05"}]},
        "fundamental": {"excerpt": '{"revenue": 100, "private_note": "raw-note-secret"}'},
    }}
    result, _, error = asyncio.run(engine.review(store, "Critical Review", "groq", raw, 10, session_id=session))
    assert not error and result is not None and result.decision == "HOLD"
    assert len(seen) == 1
    dumped = json.dumps(seen[0])
    for leak in ("raw-candle-secret", "private-slug", "raw-title-secret", "raw-summary-secret", "raw-note-secret"):
        assert leak not in dumped
    assert seen[0]["evidence"]["market"] == {"relative_volume": 1.5}
    assert seen[0]["evidence"]["fundamental"] == {"revenue": 100}
    assert not store.orders()


def test_weekend_chart_uses_last_real_session_and_persistent_cache(tmp_path, monkeypatch):
    today = date(2026, 12, 5)
    monkeypatch.setattr(upstox, "market_day", lambda: today)
    store = Store(tmp_path / "db.sqlite")
    settings = upstox.MarketSettings(enabled=True)
    calls = []

    def build():
        market = upstox.UpstoxMarket()
        monkeypatch.setattr(market, "symbol_key", lambda *_: "NSE_EQ|INE009A01021")

        def get(_, path):
            calls.append(path)
            if "intraday" in path:
                return {"candles": []}
            return {"candles": [["2026-12-04T09:20:00+05:30", 99, 110, 98, 100, 50],
                                ["2026-12-04T09:15:00+05:30", 98, 103, 98, 99, 70],
                                ["2026-12-03T09:15:00+05:30", 103, 103, 98, 99, 71],
                                ["2026-12-04T09:15:00+05:30", 98, 103, 98, 99, 70]]}

        monkeypatch.setattr(market, "get", get)
        return market

    source, interval, bars = build().chart_data(store, settings, "INFY", "5m")
    assert (source, interval, len(bars)) == ("HISTORICAL", "5m", 2)
    assert [bar["close"] for bar in bars] == [99, 100]
    assert "/minutes/5/2026-12-04/" in calls[-1]
    assert build().chart_data(Store(store.path), settings, "INFY", "5m")[2] == bars
    assert sum("/intraday/" not in path for path in calls) == 1
