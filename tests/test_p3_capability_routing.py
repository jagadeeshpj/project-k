"""Phase 3B tests for ModelCapabilityProfile and capability-based routing."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from time import time

from fastapi.encoders import jsonable_encoder
import pytest

from backend.ai_providers import ProviderConfig, Providers
from backend.ai_router import (
    AIRouter,
    DEFAULT_MODEL_PACING,
    DEFAULT_MODEL_RPM_CAPS,
    ModelCapabilityProfile,
    ModelProfile,
    ROLE_MODEL_EXCLUSIONS,
    RouterSettings,
)
from backend.core import Store
from backend.learning.schema import ensure_learning_schema
from backend.lifecycle import day_key


def _configure_store(tmp_path, profiles, **router_opts):
    store = Store(tmp_path / "caps.db")
    seen = {p.provider for p in profiles}
    for provider in seen:
        store.set_setting(
            "ai_provider:" + provider,
            ProviderConfig(
                enabled=True,
                free_tier_confirmed=True,
                daily_tokens=500_000,
                monthly_tokens=5_000_000,
                daily_requests=500,
            ).model_dump_json(),
        )
    store.set_setting(
        "ai_router",
        RouterSettings(profiles=profiles, **router_opts).model_dump_json(),
    )
    return store


def _insert_attempt(conn, *, created, day, provider, model, agent, work, status, latency_ms=None):
    conn.execute(
        """INSERT INTO ai_router_attempts(created, day, provider, model, agent, work, status, latency_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (created, day, provider, model, agent, work, status, latency_ms),
    )


def _insert_decision_and_prediction(
    conn,
    *,
    symbol,
    agent,
    work,
    brier_score=None,
    risk_materialized=None,
    scored_at=None,
    abstain=0,
):
    did = conn.execute(
        "INSERT INTO decisions(symbol, score, action, reports, created_at) VALUES (?, ?, ?, ?, ?)",
        (symbol, 75.0, "HOLD", "[]", "2026-12-30T00:00:00Z"),
    ).lastrowid
    conn.execute(
        "INSERT OR REPLACE INTO research_decisions(candidate, decision_id) VALUES (?, ?)",
        (work, did),
    )
    conn.execute(
        """INSERT INTO learning_agent_predictions(
               decision_id, symbol, agent, direction, horizon, probability, abstain,
               realized_outcome, risk_materialized, brier_score, data_source, created_at, scored_at
           ) VALUES (?, ?, ?, 'UP', 'intraday', 0.7, ?, 0.02, ?, ?, 'SHADOW', ?, ?)""",
        (did, symbol, agent, abstain, risk_materialized, brier_score, int(time()), scored_at),
    )


def test_capability_profile_all_dimensions_and_neutral_defaults(tmp_path):
    profile = ModelProfile(
        provider="groq",
        model="qwen/qwen3.8-27b",
        tier="free",
        complex=True,
        json_mode=True,
        context_tokens=64_000,
        daily_requests=100,
    )
    store = _configure_store(tmp_path, [profile])
    router = AIRouter(Providers())

    cap = router.capability_profile(store, profile, agent="Fundamental Research")
    assert isinstance(cap, ModelCapabilityProfile)
    with pytest.raises(FrozenInstanceError):
        cap.composite_score = 0.0  # type: ignore[misc]

    assert cap.provider == "groq"
    assert cap.model == "qwen/qwen3.8-27b"
    assert cap.json_reliability == 0.75
    assert cap.latency_score == 0.5
    assert cap.context_capacity == 0.5
    assert cap.reasoning_quality == pytest.approx(0.35 + 0.35 + 0.15 + 0.15 * 0.5, abs=1e-4)
    assert cap.provider_health == 1.0
    assert cap.historical_accuracy == 0.5
    assert 0.0 <= cap.composite_score <= 1.0
    assert cap.attempts == 0
    assert cap.labelled_predictions == 0


def test_capability_dimensions_respond_to_telemetry_circuits_and_rate_limits(tmp_path):
    now = int(time())
    day = day_key(now)
    profile = ModelProfile(
        provider="groq",
        model="test-model",
        tier="free",
        complex=True,
        json_mode=True,
        context_tokens=128_000,
    )
    store = _configure_store(tmp_path, [profile])
    with store.connect() as conn:
        for i in range(4):
            _insert_attempt(
                conn,
                created=now - 100 - i,
                day=day,
                provider="groq",
                model="test-model",
                agent="Fundamental Research",
                work=f"ok-{i}",
                status="VALID",
                latency_ms=1000,
            )
        _insert_attempt(
            conn,
            created=now - 90,
            day=day,
            provider="groq",
            model="test-model",
            agent="Fundamental Research",
            work="bad-1",
            status="INVALID_OUTPUT",
            latency_ms=1000,
        )
        # Expired cooldown with zero failures -> healthy (1.0)
        conn.execute(
            "INSERT INTO ai_router_circuits VALUES (?, ?, ?, ?, ?)",
            ("groq", "test-model", 0, now - 10, "expired"),
        )

    router = AIRouter(Providers())
    healthy = router.capability_profile(store, profile, agent="Fundamental Research", now=now)
    assert healthy.json_reliability == pytest.approx(0.8, abs=1e-4)
    assert healthy.context_capacity == 1.0
    assert healthy.reasoning_quality == 1.0
    assert healthy.latency_score == pytest.approx(1.0 / (1.0 + 1000.0 / 3500.0), abs=1e-4)
    assert healthy.provider_health == 1.0
    assert healthy.attempts == 5

    # Active cooldown -> provider_health == 0.0
    with store.connect() as conn:
        conn.execute(
            "UPDATE ai_router_circuits SET failures=2, blocked_until=? WHERE provider='groq'",
            (now + 300,),
        )
    cooling = router.capability_profile(store, profile, agent="Fundamental Research", now=now)
    assert cooling.provider_health == 0.0
    assert cooling.composite_score < healthy.composite_score

    # Expired cooldown with prior failures -> penalized (< 1.0)
    with store.connect() as conn:
        conn.execute(
            "UPDATE ai_router_circuits SET failures=3, blocked_until=? WHERE provider='groq'",
            (now - 5,),
        )
    degraded = router.capability_profile(store, profile, agent="Fundamental Research", now=now)
    assert 0.0 < degraded.provider_health < 1.0

    # Rate-limit remaining fraction caps provider_health
    rl_cap = router.capability_profile(
        store,
        profile,
        agent="Fundamental Research",
        rate_limits={
            ("groq", "test-model"): {
                "limit_requests": 100,
                "remaining_requests": 20,
                "reset_requests_at": now + 600,
            }
        },
        now=now,
    )
    assert rl_cap.provider_health == pytest.approx(0.2, abs=1e-4)


def test_composite_weighting_differs_for_complex_vs_routine_roles(tmp_path):
    now = int(time())
    day = day_key(now)
    deep = ModelProfile(
        provider="groq",
        model="deep-slow",
        tier="free",
        complex=True,
        json_mode=True,
        context_tokens=128_000,
    )
    fast = ModelProfile(
        provider="groq",
        model="fast-lite",
        tier="free",
        complex=False,
        json_mode=False,
        context_tokens=8_192,
    )
    store = _configure_store(tmp_path, [deep, fast])
    with store.connect() as conn:
        ensure_learning_schema(conn)
        for i in range(4):
            _insert_attempt(
                conn,
                created=now - 50 - i,
                day=day,
                provider="groq",
                model="deep-slow",
                agent="Fundamental Research",
                work=f"d-{i}",
                status="VALID",
                latency_ms=14_000,
            )
            _insert_decision_and_prediction(
                conn,
                symbol="INFY",
                agent="Fundamental Research",
                work=f"d-{i}",
                brier_score=0.05,
                scored_at=now,
            )
            _insert_attempt(
                conn,
                created=now - 50 - i,
                day=day,
                provider="groq",
                model="fast-lite",
                agent="Momentum",
                work=f"f-{i}",
                status="VALID",
                latency_ms=200,
            )
            _insert_decision_and_prediction(
                conn,
                symbol="TCS",
                agent="Momentum",
                work=f"f-{i}",
                brier_score=0.45,
                scored_at=now,
            )

    router = AIRouter(Providers())
    deep_complex = router.capability_profile(store, deep, agent="Fundamental Research", now=now)
    deep_routine = router.capability_profile(store, deep, agent="Momentum", now=now)
    fast_complex = router.capability_profile(store, fast, agent="Fundamental Research", now=now)
    fast_routine = router.capability_profile(store, fast, agent="Momentum", now=now)

    assert deep_complex.historical_accuracy == pytest.approx(0.95, abs=1e-4)
    assert deep_complex.labelled_predictions == 4
    assert fast_routine.historical_accuracy == pytest.approx(0.55, abs=1e-4)
    assert fast_routine.labelled_predictions == 4

    # Complex role favors high reasoning/accuracy/reliability over latency.
    assert deep_complex.composite_score > fast_complex.composite_score
    assert deep_complex.composite_score > deep_routine.composite_score
    # Routine role boosts fast model significantly relative to complex weighting.
    assert fast_routine.composite_score > fast_complex.composite_score


def test_historical_accuracy_gracefully_defaults_when_table_empty_or_missing(tmp_path):
    profile = ModelProfile(provider="groq", model="solo", tier="free", complex=True)
    store = _configure_store(tmp_path, [profile])
    router = AIRouter(Providers())

    # Table missing
    missing = router.capability_profile(store, profile, agent="Fundamental Research")
    assert missing.historical_accuracy == 0.5
    assert missing.labelled_predictions == 0

    # Table exists but empty
    with store.connect() as conn:
        ensure_learning_schema(conn)
    empty = router.capability_profile(store, profile, agent="Fundamental Research")
    assert empty.historical_accuracy == 0.5
    assert empty.labelled_predictions == 0


def test_reliable_accurate_model_outranks_flaky_model_regardless_of_key_count(tmp_path):
    now = int(time())
    day = day_key(now)
    flaky = ModelProfile(
        provider="gemini",
        model="flaky-model",
        tier="free",
        complex=True,
        json_mode=True,
        context_tokens=128_000,
        daily_requests=200,
    )
    reliable = ModelProfile(
        provider="groq",
        model="reliable-model",
        tier="free",
        complex=True,
        json_mode=True,
        context_tokens=128_000,
        daily_requests=200,
    )
    # Default priority puts gemini ahead of groq; quality mode must still pick groq by capability.
    store = _configure_store(tmp_path, [flaky, reliable], mode="quality")
    with store.connect() as conn:
        ensure_learning_schema(conn)
        for i in range(5):
            status = "INVALID_OUTPUT" if i < 4 else "VALID"
            _insert_attempt(
                conn,
                created=now - 100 - i,
                day=day,
                provider="gemini",
                model="flaky-model",
                agent="Fundamental Research",
                work=f"g-{i}",
                status=status,
                latency_ms=500,
            )
            _insert_attempt(
                conn,
                created=now - 100 - i,
                day=day,
                provider="groq",
                model="reliable-model",
                agent="Fundamental Research",
                work=f"q-{i}",
                status="VALID",
                latency_ms=1200,
            )
            _insert_decision_and_prediction(
                conn,
                symbol="HDFCBANK",
                agent="Fundamental Research",
                work=f"q-{i}",
                brier_score=0.05,
                scored_at=now,
            )
        # Flaky model's single valid attempt had poor prediction accuracy.
        _insert_decision_and_prediction(
            conn,
            symbol="HDFCBANK",
            agent="Fundamental Research",
            work="g-4",
            brier_score=0.85,
            scored_at=now,
        )

    class ManyKeysProviders(Providers):
        def key_count(self, _store, provider, tier=None):
            return 10 if provider == "gemini" else 1

    router = AIRouter(ManyKeysProviders())
    routes = router.ranked(store, "Fundamental Research", 1024)
    assert [(r.profile.provider, r.profile.model) for r in routes] == [
        ("groq", "reliable-model"),
        ("gemini", "flaky-model"),
    ]
    assert routes[0].capability is not None and routes[1].capability is not None
    assert routes[0].capability.composite_score > routes[1].capability.composite_score


def test_exclusions_pacing_rpm_caps_and_status_additive_fields_intact(tmp_path):
    now = int(time())
    assert ROLE_MODEL_EXCLUSIONS["critical review"] == {("groq", "openai/gpt-oss-120b")}
    assert DEFAULT_MODEL_PACING[("groq", "qwen/qwen3.8-27b")] >= 2.0
    assert DEFAULT_MODEL_RPM_CAPS[("groq", "qwen/qwen3.8-27b")] == 12

    profiles = [
        ModelProfile(provider="groq", model="openai/gpt-oss-120b", tier="free", complex=True, json_mode=True),
        ModelProfile(provider="groq", model="qwen/qwen3.8-27b", tier="free", complex=True, json_mode=True),
    ]
    store = _configure_store(tmp_path, profiles)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO ai_router_circuits VALUES (?, ?, ?, ?, ?)",
            ("openrouter", "some-model", 2, now + 600, "rate limit"),
        )

    router = AIRouter(Providers())
    rejections = []
    routes = router.ranked(store, "Critical Review", 512, rejections=rejections)
    assert [(r.profile.provider, r.profile.model) for r in routes] == [("groq", "qwen/qwen3.8-27b")]
    assert any(ident == "groq/openai/gpt-oss-120b" and "schema reliability" in reason for ident, reason in rejections)

    status = router.status(store)
    assert "capabilities" in status
    assert "provider_health_summary" in status
    assert len(status["capabilities"]) == 2
    assert {c["model"] for c in status["capabilities"]} == {"openai/gpt-oss-120b", "qwen/qwen3.8-27b"}
    for cap in status["capabilities"]:
        for key in (
            "provider",
            "model",
            "json_reliability",
            "reasoning_quality",
            "latency_score",
            "context_capacity",
            "provider_health",
            "historical_accuracy",
            "composite_score",
            "attempts",
            "labelled_predictions",
        ):
            assert key in cap

    summary = status["provider_health_summary"]
    assert summary["groq"]["active_cooldowns"] == 0
    assert summary["groq"]["in_cooldown"] is False
    assert summary["groq"]["health_score"] == 1.0
    assert summary["openrouter"]["active_cooldowns"] == 1
    assert summary["openrouter"]["failures"] == 2
    assert summary["openrouter"]["in_cooldown"] is True
    assert summary["openrouter"]["health_score"] == 0.0

    # Must remain cleanly JSON-serializable for FastAPI responses.
    encoded = jsonable_encoder(status)
    assert len(encoded["capabilities"]) == 2
    assert "openrouter" in encoded["provider_health_summary"]
