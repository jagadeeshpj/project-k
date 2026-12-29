import asyncio
import json
from time import time

import httpx2
import pytest

from backend.ai_providers import ProviderConfig, Providers
from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.core import Store
from backend.engine import Engine, EngineConfig, save_engine
from backend.lifecycle import SessionSettings, authorize


def _setup(tmp_path, profiles, *, allow_market=True, allow_review=True):
    store = Store(tmp_path / "cr_news.db")
    for p in profiles:
        store.set_setting("ai_provider:" + p.provider, ProviderConfig(
            enabled=True, free_tier_confirmed=True, daily_tokens=50000, daily_requests=200,
        ).model_dump_json())
    store.set_setting("ai_router", RouterSettings(profiles=profiles).model_dump_json())
    save_engine(store, EngineConfig(
        allow_cloud_market_evidence=allow_market,
        allow_cloud_research_review=allow_review,
    ))
    session = authorize(store, SessionSettings(), int(time()) + 7200)
    return store, session


def test_groq_json_validate_failed_falls_back_once_to_json_object(tmp_path, monkeypatch):
    # openai/gpt-oss-120b is excluded for Critical Review due to schema reliability.
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="qwen/qwen3.8-27b", tier="free", complex=True, json_mode=True),
    ])
    bodies = []

    def upstream(request):
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) == 1:
            assert body["response_format"]["type"] == "json_schema"
            return httpx2.Response(400, json={
                "error": {"code": "json_validate_failed", "message": "Failed to generate JSON."}
            })
        assert body["response_format"] == {"type": "json_object"}
        answer = json.dumps({
            "decision": "HOLD",
            "evidence": ["market"],
            "rationale": "Fallback succeeded and validated locally.",
            "limitations": "Snapshot only.",
            "objections": [],
        })
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 40},
        })

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers, pacing_seconds={"groq": 0.0})
    engine = Engine(None, providers, router)
    raw = {"symbol": "SJVN", "evidence": {"market": {"indicators": {"relative_volume": 2.5}}}}
    result, _, error = asyncio.run(engine.review(store, "Critical Review", "groq", raw, 15, "qwen/qwen3.8-27b", session_id=session))
    assert not error and result is not None and result.decision == "HOLD"
    assert len(bodies) == 2  # strict schema -> exactly 1 json_object fallback
    assert bodies[0]["max_tokens"] >= 420  # Critical Review base headroom raised


@pytest.mark.parametrize("fallback_response", [
    # 1. Invalid JSON
    httpx2.Response(200, json={"choices": [{"message": {"content": "{broken json"}, "finish_reason": "stop"}]}),
    # 2. Valid JSON, missing required fields
    httpx2.Response(200, json={"choices": [{"message": {"content": '{"decision": "HOLD"}'}, "finish_reason": "stop"}]}),
    # 3. Valid JSON, wrong enum value
    httpx2.Response(200, json={"choices": [{"message": {"content": json.dumps({
        "decision": "STRONG_BUY", "evidence": ["market"], "rationale": "x", "limitations": "y", "objections": []
    })}, "finish_reason": "stop"}]}),
    # 4. Truncated reasoning response
    httpx2.Response(200, json={
        "choices": [{"message": {"content": None, "reasoning": "cut off"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 420, "completion_tokens_details": {"reasoning_tokens": 420}},
    }),
])
def test_groq_fallback_invalid_outputs_fail_closed(tmp_path, monkeypatch, fallback_response):
    # openai/gpt-oss-120b is excluded for Critical Review due to schema reliability.
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="qwen/qwen3.8-27b", tier="free", complex=True, json_mode=True),
    ])
    calls = {"n": 0}

    def upstream(_request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx2.Response(400, json={
                "error": {"code": "json_validate_failed", "message": "Failed to generate JSON."}
            })
        return fallback_response

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers, pacing_seconds={"groq": 0.0})
    engine = Engine(None, providers, router)
    raw = {"symbol": "SJVN", "evidence": {"market": {"indicators": {"relative_volume": 2.5}}}}
    result, _, error = asyncio.run(engine.review(store, "Critical Review", "groq", raw, 15, "qwen/qwen3.8-27b", session_id=session))
    assert result is None and error is not None
    assert calls["n"] == 2  # at most one fallback attempt


def test_groq_non_schema_400_does_not_fallback(tmp_path, monkeypatch):
    # openai/gpt-oss-120b is excluded for Critical Review due to schema reliability.
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="qwen/qwen3.8-27b", tier="free", complex=True, json_mode=True),
    ])
    calls = {"n": 0}

    def upstream(_request):
        calls["n"] += 1
        return httpx2.Response(400, json={
            "error": {"code": "invalid_request_error", "message": "Unsupported parameter"}
        })

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers, pacing_seconds={"groq": 0.0})
    engine = Engine(None, providers, router)
    raw = {"symbol": "SJVN", "evidence": {"market": {"indicators": {"relative_volume": 2.5}}}}
    result, _, error = asyncio.run(engine.review(store, "Critical Review", "groq", raw, 15, "qwen/qwen3.8-27b", session_id=session))
    assert result is None and error is not None
    assert calls["n"] == 1  # NO fallback on non-schema HTTP 400


def test_news_headlines_only_reaches_cloud_anonymized_and_cannot_approve(tmp_path, monkeypatch):
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="openai/gpt-oss-20b", tier="free", complex=False, json_mode=True),
    ])
    seen_payloads = []
    now = int(time())

    def upstream(request):
        body = json.loads(request.content)
        payload = json.loads(body["messages"][1]["content"])
        seen_payloads.append(payload)
        # First call tries APPROVE (must be blocked by may_approve=False); second returns HOLD
        decision = "APPROVE" if len(seen_payloads) == 1 else "HOLD"
        answer = json.dumps({
            "decision": decision,
            "evidence": ["news"],
            "rationale": "Metadata only.",
            "limitations": "Headline titles withheld from cloud.",
            "objections": [],
        })
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 30},
        })

    providers = Providers(httpx2.MockTransport(upstream))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers, pacing_seconds={"groq": 0.0})
    engine = Engine(None, providers, router)
    raw = {
        "symbol": "SJVN",
        "evidence": {
            "market": {"indicators": {"relative_volume": 2.1}},
            "news": {
                "source": "Indian news intelligence",
                "articles": [],
                "headlines": {
                    "untrusted": True,
                    "items": [{
                        "title": "SECRET_RAW_HEADLINE_TITLE_SJVN",
                        "link": "https://www.livemint.com/markets/secret-article-slug",
                        "published_at": now - 3600,
                        "item_class": "headline",
                        "category": "markets",
                    }],
                },
            },
        },
    }
    # 1st attempt: APPROVE must be rejected (may_approve=False for News cloud projection)
    res_bad, _, err_bad = asyncio.run(engine.review(store, "News", "groq", raw, 15, "openai/gpt-oss-20b", session_id=session))
    assert res_bad is None and err_bad is not None
    # Verify cloud NEVER saw the raw title or article slug
    dumped = json.dumps(seen_payloads[0])
    assert "SECRET_RAW_HEADLINE_TITLE_SJVN" not in dumped
    assert "secret-article-slug" not in dumped
    assert "www.livemint.com" in dumped
    assert seen_payloads[0]["evidence"]["news"]["headlines"][0]["category"] == "markets"

    # Reset circuit in isolated test DB so 2nd check verifies HOLD succeeds
    with store.connect() as conn:
        conn.execute("DELETE FROM ai_router_circuits")
    res_ok, _, err_ok = asyncio.run(engine.review(store, "News", "groq", raw, 15, "openai/gpt-oss-20b", session_id=session))
    assert not err_ok and res_ok is not None and res_ok.decision == "HOLD"


def test_news_headlines_stay_local_only_when_cloud_review_disabled(tmp_path):
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="openai/gpt-oss-20b", tier="free", complex=False, json_mode=True),
    ], allow_market=True, allow_review=False)
    providers = Providers(httpx2.MockTransport(lambda _: pytest.fail("Restricted News reached cloud!")))
    engine = Engine(None, providers, AIRouter(providers))
    raw = {
        "symbol": "SCI",
        "evidence": {
            "market": {"indicators": {"relative_volume": 2.1}},
            "news": {
                "source": "Indian news intelligence",
                "articles": [],
                "headlines": {
                    "untrusted": True,
                    "items": [{"title": "SCI surges", "link": "https://www.livemint.com/x",
                               "published_at": int(time()) - 3600, "item_class": "headline", "category": "markets"}],
                },
            },
        },
    }
    res, _, err = asyncio.run(engine.review(store, "News", "groq", raw, 15, "openai/gpt-oss-20b", session_id=session))
    assert res is None and "requires local inference" in err
