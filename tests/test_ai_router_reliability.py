import asyncio
import json
from time import monotonic, time

import httpx2
import pytest

from backend.ai_providers import ProviderConfig, ProviderError, Providers
from backend.ai_router import AIRouter, ModelProfile, RouterSettings, _cooldown_seconds
from backend.core import Store
from backend.lifecycle import SessionSettings, authorize


def _setup(tmp_path, profiles, **router_opts):
    store = Store(tmp_path / "reliability.db")
    for p in profiles:
        store.set_setting("ai_provider:" + p.provider, ProviderConfig(
            enabled=True, free_tier_confirmed=True, daily_tokens=50000, daily_requests=200,
        ).model_dump_json())
    store.set_setting("ai_router", RouterSettings(profiles=profiles, **router_opts).model_dump_json())
    session = authorize(store, SessionSettings(), int(time()) + 7200)
    return store, session


def _ok_json(payload='{"valid": true}'):
    return httpx2.Response(200, json={
        "choices": [{"message": {"content": payload}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 10},
    })


def test_openrouter_reasoning_truncation_classified(tmp_path, monkeypatch):
    store, session = _setup(tmp_path, [
        ModelProfile(provider="openrouter", model="nvidia/nemotron-3.5-super-vl:free", tier="free"),
    ])

    def upstream(_req):
        return httpx2.Response(200, json={
            "choices": [{
                "finish_reason": "length",
                "message": {"role": "assistant", "content": None, "reasoning": "thinking..."},
            }],
            "usage": {"prompt_tokens": 36, "completion_tokens": 400,
                      "completion_tokens_details": {"reasoning_tokens": 400}},
        })

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers, pacing_seconds={"openrouter": 0.0})
    with pytest.raises(ProviderError) as exc:
        asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "INFY"}, json.loads, session_id=session))
    assert exc.value.status == 422
    assert exc.value.kind == "reasoning_truncated"
    assert "max_tokens" in str(exc.value)
    with store.connect() as conn:
        row = conn.execute("SELECT failures, blocked_until FROM ai_router_circuits WHERE provider='openrouter'").fetchone()
    assert row is not None and row[0] == 1 and 200 < row[1] - int(time()) <= 310


def test_openrouter_http_200_error_envelope_and_list_content(tmp_path, monkeypatch):
    store, session = _setup(tmp_path, [
        ModelProfile(provider="openrouter", model="nvidia/nemotron-3.5-super-vl:free", tier="free"),
    ])

    # 1. HTTP 200 with embedded error envelope -> classified as rate_limit (429)
    providers = Providers(httpx2.MockTransport(
        lambda _req: httpx2.Response(200, json={"error": {"code": 429, "message": "Rate limit exceeded"}})
    ))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers, pacing_seconds={"openrouter": 0.0})
    with pytest.raises(ProviderError) as exc:
        asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "INFY"}, json.loads, session_id=session))
    assert exc.value.status == 429 and exc.value.kind == "rate_limit"

    # 2. List content parts -> extracted cleanly
    providers.transport = httpx2.MockTransport(lambda _req: httpx2.Response(200, json={
        "choices": [{"finish_reason": "stop", "message": {"content": [{"type": "text", "text": '{"valid": true}'}]}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }))
    with store.connect() as conn:
        conn.execute("DELETE FROM ai_router_circuits")
    result, _ = asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "INFY"}, json.loads, session_id=session))
    assert result == {"valid": True}


def test_groq_http_400_classification_and_secret_redaction(tmp_path, monkeypatch):
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="openai/gpt-oss-120b", tier="free", complex=True),
    ])

    # 1. json_validate_failed -> invalid_schema
    providers = Providers(httpx2.MockTransport(lambda _req: httpx2.Response(400, json={
        "error": {"code": "json_validate_failed", "message": "Failed to validate JSON for key gsk_SECRET1234567890"}
    })))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers, pacing_seconds={"groq": 0.0})
    with pytest.raises(ProviderError) as exc:
        asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "TCS"}, json.loads, session_id=session))
    assert exc.value.status == 400 and exc.value.kind == "invalid_schema"
    assert "gsk_SECRET" not in str(exc.value)
    assert "[REDACTED]" in str(exc.value)

    # 2. Unsupported param -> invalid_request (short 120s first cooldown, NOT 900s)
    with store.connect() as conn:
        conn.execute("DELETE FROM ai_router_circuits")
    providers.transport = httpx2.MockTransport(lambda _req: httpx2.Response(400, json={
        "error": {"code": "invalid_request_error", "message": "Unsupported parameter: foo"}
    }))
    with pytest.raises(ProviderError) as exc2:
        asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "TCS"}, json.loads, session_id=session))
    assert exc2.value.status == 400 and exc2.value.kind == "invalid_request"
    with store.connect() as conn:
        until = conn.execute("SELECT blocked_until FROM ai_router_circuits WHERE provider='groq'").fetchone()[0]
    delta = until - int(time())
    assert 100 <= delta <= 130


def test_error_specific_cooldown_escalation_and_quarantine():
    assert _cooldown_seconds("auth", 401, 1) is None
    assert _cooldown_seconds("billing", 402, 1) == 900
    assert _cooldown_seconds("rate_limit", 429, 1, retry_after=120) == 120
    assert 15 <= _cooldown_seconds("rate_limit", 429, 1) <= 18
    assert _cooldown_seconds("transient", 503, 1) <= 7
    assert _cooldown_seconds("not_found", 404, 1) == 300
    assert _cooldown_seconds("not_found", 404, 2) == 86400
    assert _cooldown_seconds("reasoning_truncated", 422, 1) == 300
    assert _cooldown_seconds("reasoning_truncated", 422, 2) == 86400
    assert _cooldown_seconds("invalid_request", 400, 1) == 120
    assert _cooldown_seconds("invalid_request", 400, 2) == 900
    assert _cooldown_seconds("invalid_request", 400, 3) == 86400
    assert _cooldown_seconds("invalid_schema", 422, 1) == 60
    assert _cooldown_seconds("invalid_schema", 422, 2) == 300
    assert _cooldown_seconds("invalid_schema", 422, 3) == 3600
    assert _cooldown_seconds("invalid_response", 502, 1) == 120
    assert _cooldown_seconds("invalid_response", 502, 3) == 86400


def test_per_provider_concurrency_and_pacing_isolated_across_providers(tmp_path, monkeypatch):
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="g1", tier="free", complex=True),
        ModelProfile(provider="gemini", model="m1", tier="free", complex=True),
    ])
    active_by_host = {"api.groq.com": 0, "generativelanguage.googleapis.com": 0}
    max_by_host = {"api.groq.com": 0, "generativelanguage.googleapis.com": 0}
    dispatches = {"api.groq.com": [], "generativelanguage.googleapis.com": []}

    class AsyncMock(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            host = request.url.host
            dispatches[host].append(monotonic())
            active_by_host[host] += 1
            max_by_host[host] = max(max_by_host[host], active_by_host[host])
            try:
                await asyncio.sleep(0.05)
                return _ok_json()
            finally:
                active_by_host[host] -= 1

    providers = Providers(AsyncMock())
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(
        providers,
        provider_concurrency={"groq": 1, "gemini": 1},
        pacing_seconds={"groq": 0.40, "gemini": 0.0},
    )

    async def run():
        tasks = [
            router.complete(store, "Momentum", "p", {"symbol": "S1"}, json.loads,
                            session_id=session, only="groq/g1"),
            router.complete(store, "Quantitative", "p", {"symbol": "S1"}, json.loads,
                            session_id=session, only="groq/g1"),
            router.complete(store, "Fundamental Research", "p", {"symbol": "S1"}, json.loads,
                            session_id=session, only="groq/g1"),
            router.complete(store, "Critical Review", "p", {"symbol": "S2"}, json.loads,
                            session_id=session, only="gemini/m1"),
        ]
        results = await asyncio.gather(*tasks)
        assert len(results) == 4
        assert all(r[0] == {"valid": True} for r in results)

    asyncio.run(run())
    # Groq never ran more than 1 concurrent request and honored pacing gap
    assert max_by_host["api.groq.com"] == 1
    g_times = dispatches["api.groq.com"]
    assert len(g_times) == 3
    assert g_times[1] - g_times[0] >= 0.35
    assert g_times[2] - g_times[1] >= 0.35
    # Unrelated Gemini call was NOT serialized behind Groq's pacing (~0.80s+)
    assert dispatches["generativelanguage.googleapis.com"][0] < g_times[2]
    # No duplicate approvals — 4 distinct attempt rows recorded
    with store.connect() as conn:
        rows = conn.execute("SELECT provider, agent, status FROM ai_router_attempts").fetchall()
    assert len(rows) == 4
    assert all(r[2] == "VALID" for r in rows)
