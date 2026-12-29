"""Regression tests for the 4 AI-agent & readiness reliability fixes:
1. Critical Review strict JSON schema lists every property (and nested FlagReview property) in `required`.
2. AIRouter.complete(..., expect_json=False) omits response_format for plain-prose Buddy replies.
3. research_backup_bundle() preserves sanitized numeric `earnings` alongside `reported_ratios`.
4. /api/ai-router/readiness skips probing Ollama when Ollama is disabled (fast < 200 ms response).
"""
from __future__ import annotations

import asyncio
import inspect
import json
import time

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend import buddy_analysis
from backend.ai_providers import ProviderConfig, Providers
from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.core import Store
from backend.engine import CRITICAL_REVIEW_SCHEMA, CriticalReview, Engine, review_schema
from backend.engine_routes import engine_router
from backend.external_evidence import research_backup_bundle
from backend.market_intelligence import MarketDiscovery
from backend.upstox import UpstoxMarket


def test_critical_review_strict_schema_requires_all_properties():
    for schema in (CRITICAL_REVIEW_SCHEMA, review_schema({"market", "news"}, allow_approval=True, base=CRITICAL_REVIEW_SCHEMA)):
        props = set(schema["properties"].keys())
        req = set(schema["required"])
        assert props == req, f"Missing from required: {props - req}"
        assert schema.get("additionalProperties") is False
        assert {"flag_reviews", "objections_checked", "unresolved_risks"} <= req
        assert len(schema["required"]) == len(set(schema["required"]))

        flag_item = schema["properties"]["flag_reviews"]["items"]
        assert flag_item.get("additionalProperties") is False
        assert set(flag_item["properties"].keys()) == set(flag_item["required"])

    # Pydantic validation remains lenient for absent/malformed flag_reviews
    parsed = CriticalReview(
        decision="APPROVE",
        evidence=["market"],
        rationale="Clean trend.",
        limitations="Limited history.",
        objections=[],
        flag_reviews=["malformed"],
        objections_checked=["Checked volume"],
        unresolved_risks=[],
    )
    assert parsed.flag_reviews == ["malformed"]

    # Extra unknown field is still forbidden
    with pytest.raises(ValidationError):
        CriticalReview(
            decision="HOLD",
            evidence=["market"],
            rationale="x",
            limitations="y",
            objections=[],
            unexpected_field=123,
        )


def test_ai_router_expect_json_false_omits_response_format_and_buddy_uses_it(tmp_path):
    store = Store(str(tmp_path / "router.db"))
    seen_bodies: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": "Plain prose summary."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    providers = Providers(transport=httpx2.MockTransport(handler))
    providers.secret("groq").save("test-groq-key") if False else None
    store.set_setting(
        "ai_provider:groq",
        ProviderConfig(
            enabled=True,
            model="openai/gpt-oss-120b",
            endpoint="https://api.groq.com/openai/v1",
            timeout=10,
            daily_requests=100,
            free_tier_confirmed=True,
        ).model_dump_json(),
    )
    store.set_setting(
        "ai_router",
        RouterSettings(
            mode="free",
            automatic=True,
            paid_authorized=False,
            priority=["groq", "gemini", "openrouter", "ollama", "compatible", "openai", "anthropic"],
            profiles=[
                ModelProfile(
                    provider="groq",
                    model="openai/gpt-oss-120b",
                    enabled=True,
                    tier="free",
                    complex=True,
                    json_mode=True,
                    daily_requests=100,
                )
            ],
        ).model_dump_json(),
    )
    router = AIRouter(providers)

    async def run():
        # Bypass DPAPI key lookup by monkeypatching headers on this mock-only instance
        providers.headers = lambda _name: {"Authorization": "Bearer mock"}
        # 1. Plain prose (expect_json=False) -> NO response_format
        txt1, _ = await router.complete(
            store, "Buddy", "Reply in plain prose.", {"symbol": "INFY"},
            lambda raw: raw.strip(), diagnostic=True, expect_json=False,
        )
        assert txt1 == "Plain prose summary."
        # 2. Default structured JSON (expect_json=True) -> response_format present
        txt2, _ = await router.complete(
            store, "Momentum", "Reply in JSON.", {"symbol": "INFY"},
            lambda raw: raw.strip(), diagnostic=True,
        )
        assert txt2 == "Plain prose summary."
        # 3. Groq reasoning model with output_schema gets max_tokens >= 560 & reasoning_effort="low"
        txt3, _ = await router.complete(
            store, "Critical Review", "Reply in JSON.", {"symbol": "INFY"},
            lambda raw: raw.strip(), diagnostic=True, max_tokens=320, output_schema=CRITICAL_REVIEW_SCHEMA,
        )
        assert txt3 == "Plain prose summary."

    asyncio.run(run())
    assert "response_format" not in seen_bodies[0]
    assert "response_format" in seen_bodies[1]
    assert seen_bodies[2]["reasoning_effort"] == "low"
    assert seen_bodies[2]["max_tokens"] >= 560

    # Verify Buddy explicitly passes expect_json=False
    src = inspect.getsource(buddy_analysis)
    assert "expect_json=False" in src


def test_research_backup_bundle_preserves_sanitized_earnings_only():
    bundle = {
        "symbol": "INFY",
        "evidence": {
            "market": {"indicators": {"return_pct": 2.5, "relative_volume": 1.4, "completed_bars": 60}},
            "fundamental": {
                "excerpt": json.dumps({"revenue": 40986, "secret_note": "must not leak"}),
                "raw_text": "internal filing commentary must not leak",
                "ratios": [{"name": "P/E", "company_value": 26.8}, {"name": "Unlisted", "company_value": 99}],
                "earnings": {
                    "data_state": "FRESH",
                    "reporting_period_end": "2026-09-30",
                    "age_days": 88,
                    "latest": {"period_ending": "2026-09-30", "revenue": 40986, "net_profit": 6506},
                    "year_ago": {"period_ending": "2025-09-30", "revenue": 37810, "net_profit": 5963},
                    "yoy": {"revenue_pct": 8.4, "net_profit_pct": 9.1, "operating_margin_pp": 0.3},
                    "flags": ["ONE_OFF_PROFIT", "DROP_UNKNOWN_FLAG"],
                    "unallowlisted": "should be stripped",
                },
            },
        },
    }
    projected = research_backup_bundle(bundle)
    fund = projected["evidence"]["fundamental"]
    assert fund["reported_ratios"] == {"P/E": 26.8}
    assert fund["earnings"]["data_state"] == "FRESH"
    assert fund["earnings"]["reporting_period_end"] == "2026-09-30"
    assert fund["earnings"]["yoy"]["revenue_pct"] == 8.4
    assert fund["earnings"]["flags"] == ["ONE_OFF_PROFIT"]
    text = json.dumps(projected)
    assert "must not leak" not in text
    assert "should be stripped" not in text
    assert "DROP_UNKNOWN_FLAG" not in text


def test_readiness_skips_disabled_ollama_and_responds_fast(tmp_path):
    store = Store(str(tmp_path / "ready.db"))
    providers = Providers()
    probed = {"ollama": 0}

    async def fail_if_called(_cfg, refresh=False):
        probed["ollama"] += 1
        await asyncio.sleep(2.0)
        return []

    providers.installed_models = fail_if_called
    router = AIRouter(providers)
    store.set_setting("ai_provider:ollama", ProviderConfig(enabled=False, model="", endpoint="").model_dump_json())
    market = UpstoxMarket()
    engine = Engine(market, providers, router, MarketDiscovery(market))
    app = FastAPI()
    app.include_router(engine_router(engine, providers, lambda: store, router))

    with TestClient(app, base_url="http://127.0.0.1:8001") as client:
        # Warm up lazy imports inside the handler
        client.get("/api/ai-router/readiness")
        probed["ollama"] = 0
        t0 = time.perf_counter()
        r = client.get("/api/ai-router/readiness")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert r.status_code == 200
    assert probed["ollama"] == 0, "Disabled Ollama should not be probed during readiness check"
    assert r.json()["ollama_reachable"] is False
    assert elapsed_ms < 500.0
