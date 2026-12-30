"""Comprehensive unit & security tests for Split-Key Role Router & Date-Aware INR Budget Guard."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from backend import app as server
from backend.core import Store
from backend.split_key_router import (
    PAID_PROVIDER_TAG,
    SplitKeyConfig,
    SplitKeyRoleRouter,
    build_native_gemini_payload,
    build_openai_compat_payload,
    classify_rate_limit_reason,
    estimate_paid_cost_inr,
    parse_gemini_response,
    pricing_per_million_usd,
)


def _store(tmp_path: Path) -> Store:
    s = Store(str(tmp_path / "split_key.sqlite"))
    s.init()
    return s


def test_1_main_brain_paid_and_specialists_free_no_spillover(tmp_path):
    store = _store(tmp_path)
    cfg = SplitKeyConfig(
        paid_api_key="PAID-SECRET-123",
        free_api_key="FREE-SECRET-456",
        allow_paid_specialists=False,
        free_only=False,  # explicit opt-out solely to unit-test legacy SplitKeyRoleRouter tier math
    )
    router = SplitKeyRoleRouter(cfg)

    main = router.select_route("MAIN_BRAIN", store)
    assert main.tier == "PAID"
    assert main.model == "gemini-3.8-flash"
    assert main.max_output_tokens == 1200
    assert router.api_key_for_tier(main.tier) == "PAID-SECRET-123"

    for role in ("TECHNICAL", "FUNDAMENTAL", "SENTIMENT", "RISK_MACRO", "CRITICAL_REVIEW"):
        d = router.select_route(role, store)
        assert d.tier == "FREE"
        assert d.model == "gemini-3.5-flash-lite"
        assert router.api_key_for_tier(d.tier) == "FREE-SECRET-456"

    # Zero spillover when free key missing and allow_paid_specialists=False
    no_free = SplitKeyRoleRouter(SplitKeyConfig(paid_api_key="PAID-ONLY", free_api_key="", allow_paid_specialists=False))
    for role in ("TECHNICAL", "FUNDAMENTAL", "SENTIMENT", "RISK_MACRO", "CRITICAL_REVIEW"):
        assert no_free.select_route(role, store).tier == "DETERMINISTIC"

    # Explicit override allowed only when NEXUS_ALLOW_PAID_SPECIALISTS=true and free_only=False
    allowed = SplitKeyRoleRouter(SplitKeyConfig(paid_api_key="PAID-ONLY", free_api_key="", allow_paid_specialists=True, free_only=False))
    assert allowed.select_route("TECHNICAL", store).tier == "PAID"


def test_2_specialist_fallback_model_before_deterministic():
    cfg = SplitKeyConfig(
        free_api_key="FREE-KEY",
        specialist_model="gemini-3.5-flash-lite",
        specialist_fallback_model="gemma-4-31b-it",
        free_max_concurrency=2,
        free_min_spacing_s=0.0,
    )
    router = SplitKeyRoleRouter(cfg)

    async def _run():
        primary_attempts = 0
        fallback_attempts = 0

        async def _primary_rpd():
            nonlocal primary_attempts
            primary_attempts += 1
            raise RuntimeError("HTTP 429 RPD daily limit reached")

        async def _fallback_ok():
            nonlocal fallback_attempts
            fallback_attempts += 1
            return {"verdict": "HOLD", "model": "gemma-4-31b-it"}

        async def _noop_sleep(_s: float):
            return None

        res = await router.execute_specialist_call(
            _primary_rpd,
            role="FUNDAMENTAL",
            fallback_coro_factory=_fallback_ok,
            deterministic_fallback=lambda: {"verdict": "DET"},
            max_retries=2,
            base_backoff_s=0.01,
            sleep_fn=_noop_sleep,
        )
        assert primary_attempts == 3
        assert fallback_attempts == 1
        assert res["source"] == "free_tier_fallback_model"
        assert res["model"] == "gemma-4-31b-it"
        assert res["degraded_reason"] == "RPD"
        assert router.free_fallback_model_count == 1

    asyncio.run(_run())


def test_3_free_tier_concurrency_cap_spacing_and_429_degradation():
    cfg = SplitKeyConfig(
        free_api_key="FREE-KEY",
        free_max_concurrency=2,
        free_min_spacing_s=0.02,
    )
    router = SplitKeyRoleRouter(cfg)

    async def _run():
        in_flight = 0
        peak = 0

        async def _ok_call():
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.03)
            in_flight -= 1
            return {"verdict": "HOLD"}

        results = await asyncio.gather(*[
            router.execute_specialist_call(
                _ok_call,
                role=r,
                deterministic_fallback=lambda: {"verdict": "DET"},
                max_retries=2,
                base_backoff_s=0.01,
            )
            for r in ("TECHNICAL", "FUNDAMENTAL", "SENTIMENT", "RISK_MACRO", "CRITICAL_REVIEW")
        ])
        assert peak <= 2
        assert all(r["source"] == "free_tier_ai" for r in results)

        attempts = 0
        sleeps = []

        async def _fake_sleep(s: float):
            sleeps.append(s)

        async def _always_429():
            nonlocal attempts
            attempts += 1
            raise RuntimeError("HTTP 429 RPM quota exceeded")

        degraded = await router.execute_specialist_call(
            _always_429,
            role="SENTIMENT",
            deterministic_fallback=lambda: {"verdict": "DET_FALLBACK"},
            max_retries=2,
            base_backoff_s=0.01,
            sleep_fn=_fake_sleep,
        )
        assert attempts == 3
        assert len(sleeps) >= 2
        assert degraded["source"] == "deterministic_fallback"
        assert degraded["degraded_reason"] == "RPM"
        assert router.free_retry_count == 2
        assert router.free_degraded_count == 1

    asyncio.run(_run())
    assert classify_rate_limit_reason(RuntimeError("HTTP 503 overloaded")) == "HTTP_503"
    assert classify_rate_limit_reason(RuntimeError("429 TPM limit")) == "TPM"
    assert classify_rate_limit_reason(RuntimeError("429 RPD daily exhausted")) == "RPD"


def test_4_date_aware_pricing_and_fx_rate():
    # Through 2026-12-31: $0.75 / $3.75 per 1M
    assert pricing_per_million_usd("gemini-3.8-flash", as_of_date="2026-12-31") == (0.75, 3.75)
    # Starting 2027-01-01: $1.50 / $7.50 per 1M
    assert pricing_per_million_usd("gemini-3.8-flash", as_of_date="2027-01-01") == (1.50, 7.50)
    # Unknown model conservatively uses $1.50 / $7.50
    assert pricing_per_million_usd("unknown-future-model", as_of_date="2026-12-31") == (1.50, 7.50)

    # FX = 93.0
    assert estimate_paid_cost_inr(1_000_000, 0, model="gemini-3.8-flash", as_of_date="2026-12-31", usd_to_inr=93.0) == 69.75
    assert estimate_paid_cost_inr(0, 1_000_000, model="gemini-3.8-flash", as_of_date="2026-12-31", usd_to_inr=93.0) == 348.75
    assert estimate_paid_cost_inr(1_000_000, 0, model="gemini-3.8-flash", as_of_date="2027-01-01", usd_to_inr=93.0) == 139.5
    assert estimate_paid_cost_inr(0, 1_000_000, model="gemini-3.8-flash", as_of_date="2027-01-01", usd_to_inr=93.0) == 697.5

    # Guards against NaN / negative
    assert estimate_paid_cost_inr(-50, float("nan"), thoughts_tokens=-10) == 0.0


def test_5_thoughts_token_count_billed_against_caps(tmp_path):
    store = _store(tmp_path)
    cfg = SplitKeyConfig(
        paid_api_key="PAID-KEY",
        free_api_key="FREE-KEY",
        paid_daily_cap_inr=45.0,
        paid_monthly_cap_inr=800.0,
        usd_to_inr=93.0,
    )
    router = SplitKeyRoleRouter(cfg)

    native = {
        "candidates": [{"content": {"parts": [{"text": '{"action":"HOLD"}'}]}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 200,
            "thoughtsTokenCount": 800,
        },
    }
    parsed = parse_gemini_response(native)
    assert parsed["thoughts_tokens"] == 800
    assert parsed["billable_output_tokens"] == 1000

    cost = router.budget.record_usage(
        store,
        input_tokens=parsed["input_tokens"],
        output_tokens=parsed["output_tokens"],
        thoughts_tokens=parsed["thoughts_tokens"],
        day="2026-12-22",
    )
    expected = estimate_paid_cost_inr(1000, 200, thoughts_tokens=800, as_of_date="2026-12-22", usd_to_inr=93.0)
    assert cost == expected
    assert cost > estimate_paid_cost_inr(1000, 200, thoughts_tokens=0, as_of_date="2026-12-22", usd_to_inr=93.0)


def test_6_max_tokens_truncation_falls_back_paid_to_free_to_deterministic(tmp_path):
    store = _store(tmp_path)
    cfg = SplitKeyConfig(paid_api_key="PAID-KEY", free_api_key="FREE-KEY", free_only=False)  # explicit unit test of MAX_TOKENS fallback
    router = SplitKeyRoleRouter(cfg)

    async def _run():
        async def _paid_truncated():
            return {
                "candidates": [{"content": {"parts": [{"text": '{"action":"BU'}]}, "finishReason": "MAX_TOKENS"}],
                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 100, "thoughtsTokenCount": 1100},
            }

        async def _free_ok():
            return {
                "candidates": [{"content": {"parts": [{"text": '{"action":"HOLD","reason":"free_ok"}'}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 100},
            }

        res1 = await router.execute_main_brain_call(
            store,
            paid_coro_factory=_paid_truncated,
            free_coro_factory=_free_ok,
            deterministic_fallback=lambda: {"action": "HOLD", "reason": "det"},
            today="2026-12-22",
        )
        assert res1["source"] == "free_tier_ai"
        assert res1["degraded_reason"] == "MAX_TOKENS"
        assert res1["result"]["reason"] == "free_ok"

        async def _free_bad_json():
            return {"candidates": [{"content": {"parts": [{"text": "{broken"}]}, "finishReason": "STOP"}]}

        res2 = await router.execute_main_brain_call(
            store,
            paid_coro_factory=_paid_truncated,
            free_coro_factory=_free_bad_json,
            deterministic_fallback=lambda: {"action": "HOLD", "reason": "det_final"},
            today="2026-12-22",
        )
        assert res2["source"] == "deterministic_fallback"
        assert res2["result"]["reason"] == "det_final"

    asyncio.run(_run())


def test_7_grounding_disabled_by_default():
    native = build_native_gemini_payload("sys", "user", max_output_tokens=1200, thinking_level="low")
    assert "tools" not in native
    assert "googleSearch" not in str(native)
    assert "googleMaps" not in str(native)
    assert native["generationConfig"]["maxOutputTokens"] == 1200
    assert native["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 128}

    oai = build_openai_compat_payload("gemini-3.8-flash", "sys", "user", max_tokens=1200)
    assert "tools" not in oai
    assert "googleSearch" not in str(oai)
    assert "googleMaps" not in str(oai)


def test_8_concurrent_main_brain_budget_lock_and_rollover(tmp_path):
    store = _store(tmp_path)
    cfg = SplitKeyConfig(
        paid_api_key="PAID-KEY",
        free_api_key="FREE-KEY",
        paid_daily_cap_inr=1.0,
        paid_monthly_cap_inr=800.0,
        usd_to_inr=93.0,
        free_only=False,  # explicit unit test of PaidBudgetGuard concurrent cap lock
    )
    router = SplitKeyRoleRouter(cfg)

    async def _run():
        paid_calls = 0

        async def _paid_expensive():
            nonlocal paid_calls
            paid_calls += 1
            await asyncio.sleep(0.01)
            # ~10k output tokens @ $3.75/1M * 93 = ₹3.49 (> ₹1.00 daily cap)
            return {
                "candidates": [{"content": {"parts": [{"text": '{"action":"HOLD"}'}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 10000},
            }

        async def _free_ok():
            return {
                "candidates": [{"content": {"parts": [{"text": '{"action":"HOLD","via":"free"}'}]}, "finishReason": "STOP"}],
            }

        results = await asyncio.gather(*[
            router.execute_main_brain_call(
                store,
                paid_coro_factory=_paid_expensive,
                free_coro_factory=_free_ok,
                deterministic_fallback=lambda: {"action": "HOLD", "via": "det"},
                today="2026-12-22",
            )
            for _ in range(5)
        ])
        # Serialized lock guarantees at most 1 paid call crosses the ₹1.00 cap
        assert paid_calls == 1
        assert sum(1 for r in results if r["source"] == "paid_tier_1") == 1
        assert sum(1 for r in results if r["source"] == "free_tier_ai") == 4

        # Next calendar day automatically unlocks daily cap
        assert router.budget.is_locked(store, today="2026-12-22")[0] is True
        assert router.budget.is_locked(store, today="2026-12-23")[0] is False

    asyncio.run(_run())


def test_9_shared_key_warning_and_zero_secret_leak_on_api(tmp_path, monkeypatch):
    store = _store(tmp_path)
    today = datetime.now(UTC).date().isoformat()
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setenv("GEMINI_PAID_API_KEY", "IDENTICAL-SECRET-KEY-999")
    monkeypatch.setenv("GEMINI_FREE_API_KEY", "IDENTICAL-SECRET-KEY-999")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO ai_usage(provider, day, tokens, cost) VALUES (?, ?, ?, ?)",
            (PAID_PROVIDER_TAG, today, 1000, 50.0),
        )
    client = TestClient(server.app, base_url="http://localhost")
    hy = client.get("/api/hybrid/status")
    assert hy.status_code == 200
    assert hy.json()["paid_budget_locked"] is True
    assert hy.json()["shared_key_warning"] is True
    assert "IDENTICAL-SECRET-KEY-999" not in hy.text

    rr = client.get("/api/ai-router/readiness")
    assert rr.status_code == 200
    assert rr.json()["paid_budget_locked"] is True
    assert rr.json()["shared_key_warning"] is True
    assert "IDENTICAL-SECRET-KEY-999" not in rr.text
    # Call again to verify cache hit still returns live paid_budget_locked & shared_key_warning
    rr2 = client.get("/api/ai-router/readiness")
    assert rr2.status_code == 200
    assert rr2.json()["paid_budget_locked"] is True
    assert rr2.json()["shared_key_warning"] is True
    assert "IDENTICAL-SECRET-KEY-999" not in rr2.text
