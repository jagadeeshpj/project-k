import asyncio
import json
from time import time

import httpx2
import pytest

from backend.ai_providers import ProviderConfig, ProviderError, Providers
from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.core import Store
from backend.lifecycle import SessionSettings, authorize


def _setup(tmp_path, profiles, **router_opts):
    store = Store(tmp_path / "reservation_circuit.db")
    for p in profiles:
        store.set_setting(
            "ai_provider:" + p.provider,
            ProviderConfig(
                enabled=True,
                free_tier_confirmed=True,
                daily_tokens=50000,
                daily_requests=200,
            ).model_dump_json(),
        )
    store.set_setting("ai_router", RouterSettings(profiles=profiles, **router_opts).model_dump_json())
    session = authorize(store, SessionSettings(), int(time()) + 7200)
    return store, session


def _router_with_error(exc):
    providers = Providers(httpx2.MockTransport(lambda _: pytest.fail("Unexpected HTTP call")))

    async def fail_complete(*args, **kwargs):
        raise exc

    providers.complete = fail_complete
    return AIRouter(providers, pacing_seconds={"groq": 0.0, "gemini": 0.0})


@pytest.mark.parametrize(
    "error",
    [
        ProviderError("Candidate AI reservation expired or exhausted"),
        ProviderError("Local cap reached", kind="reservation"),
        ProviderError("Local cap reached", kind="budget"),
        ProviderError("Configured AI budget exceeded"),
    ],
)
def test_local_budget_and_reservation_errors_do_not_trip_circuit(tmp_path, error):
    store, session = _setup(tmp_path, [
        ModelProfile(provider="groq", model="qwen/qwen3-32b", tier="free", complex=True),
    ])
    router = _router_with_error(error)

    with pytest.raises(ProviderError) as exc_info:
        asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "INFY"}, json.loads, session_id=session))

    assert str(exc_info.value) == str(error)
    with store.connect() as conn:
        attempts = conn.execute("SELECT status, reason FROM ai_router_attempts").fetchall()
        circuits = conn.execute("SELECT * FROM ai_router_circuits").fetchall()

    assert len(attempts) == 1
    assert attempts[0]["status"] == "BUDGET_BLOCKED"
    assert attempts[0]["reason"] == str(error)
    assert circuits == []
    # Model remains eligible for routing because no circuit cooldown was recorded.
    assert len(router.ranked(store, "Momentum", 256, session=None)) == 1


@pytest.mark.parametrize(
    "error",
    [
        ProviderError("Rate limit exceeded", 429, kind="rate_limit"),
        ProviderError("Rate limit exceeded for token budget reservation", 429),
        ProviderError("Quota reservation exhausted upstream", kind="rate_limit"),
    ],
)
def test_upstream_429_and_rate_limit_still_trip_circuit(tmp_path, error):
    store, session = _setup(tmp_path, [
        ModelProfile(provider="gemini", model="gemini-2.5-flash", tier="free", complex=True),
    ])
    router = _router_with_error(error)
    now = int(time())

    with pytest.raises(ProviderError):
        asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "TCS"}, json.loads, session_id=session))

    with store.connect() as conn:
        attempts = conn.execute("SELECT status FROM ai_router_attempts").fetchall()
        circuits = conn.execute(
            "SELECT provider, model, failures, blocked_until FROM ai_router_circuits"
        ).fetchall()

    assert len(attempts) == 1
    assert attempts[0]["status"] == "FAILED"
    assert len(circuits) == 1
    assert circuits[0]["provider"] == "gemini"
    assert circuits[0]["model"] == "gemini-2.5-flash"
    assert circuits[0]["failures"] == 1
    assert circuits[0]["blocked_until"] > now


def test_no_eligible_model_reports_more_than_three_profiles_including_gemini(tmp_path):
    profiles = [
        ModelProfile(provider="groq", model="groq-model-1", tier="free", complex=True),
        ModelProfile(provider="groq", model="groq-model-2", tier="free", complex=True),
        ModelProfile(provider="groq", model="groq-model-3", tier="free", complex=True),
        ModelProfile(provider="gemini", model="gemini-flash-a", tier="free", complex=True),
        ModelProfile(provider="gemini", model="gemini-flash-b", tier="free", complex=True),
    ]
    store, session = _setup(tmp_path, profiles)
    now = int(time())
    with store.connect() as conn:
        for p in profiles:
            conn.execute(
                "INSERT INTO ai_router_circuits VALUES(?,?,?,?,?)",
                (p.provider, p.model, 1, now + 600, "cooldown"),
            )

    router = AIRouter(Providers(httpx2.MockTransport(lambda _: pytest.fail("Unexpected HTTP call"))))
    with pytest.raises(ProviderError, match="No eligible model") as exc_info:
        asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "RELIANCE"}, json.loads, session_id=session))

    message = str(exc_info.value)
    for p in profiles:
        assert p.model in message
        assert "cooldown" in message


def test_no_eligible_model_caps_rejections_at_eight(tmp_path):
    profiles = [
        ModelProfile(provider="groq", model=f"groq-m-{i}", tier="free", complex=True)
        for i in range(1, 7)
    ] + [
        ModelProfile(provider="gemini", model=f"gemini-m-{i}", tier="free", complex=True)
        for i in range(1, 5)
    ]
    store, session = _setup(tmp_path, profiles)
    now = int(time())
    with store.connect() as conn:
        for p in profiles:
            conn.execute(
                "INSERT INTO ai_router_circuits VALUES(?,?,?,?,?)",
                (p.provider, p.model, 1, now + 600, "cooldown"),
            )

    router = AIRouter(Providers(httpx2.MockTransport(lambda _: pytest.fail("Unexpected HTTP call"))))
    with pytest.raises(ProviderError, match="No eligible model") as exc_info:
        asyncio.run(router.complete(store, "Momentum", "p", {"symbol": "HDFCBANK"}, json.loads, session_id=session))

    message = str(exc_info.value)
    for i in range(1, 7):
        assert f"groq-m-{i}" in message
    assert "gemini-m-1" in message
    assert "gemini-m-2" in message
    assert "gemini-m-3" not in message
    assert "gemini-m-4" not in message


def test_router_status_excludes_tuple_assignment_keys_for_jsonable_encoder(tmp_path):
    from fastapi.encoders import jsonable_encoder

    profiles = [ModelProfile(provider="gemini", model="gemini-3.5-flash", tier="free", complex=True)]
    store, _ = _setup(tmp_path, profiles)
    router = AIRouter(Providers(httpx2.MockTransport(lambda _: pytest.fail("Unexpected HTTP call"))))
    router.assignments[("work-123", "Critical Review")] = {"provider": "gemini", "model": "gemini-3.5-flash"}
    router.assignments["Critical Review"] = {"provider": "gemini", "model": "gemini-3.5-flash"}

    status = router.status(store)
    assert "Critical Review" in status["assignments"]
    assert ("work-123", "Critical Review") not in status["assignments"]
    # Must encode cleanly without TypeError: cannot use 'list' as a dict key
    encoded = jsonable_encoder(status)
    assert encoded["assignments"]["Critical Review"]["provider"] == "gemini"
    # Internal tuple key stays intact for concurrent-review isolation
    assert ("work-123", "Critical Review") in router.assignments
