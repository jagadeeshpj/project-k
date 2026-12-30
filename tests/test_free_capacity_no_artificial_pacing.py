"""Tests verifying removal of unnecessary AI pacing and maximization of verified free quotas."""
from __future__ import annotations

from datetime import datetime
from time import time

from fastapi.testclient import TestClient

from backend import app as server
from backend.ai_router import ModelProfile, RouterSettings
from backend.budget_pacing import SessionPacer
from backend.continuous_scheduler import SchedulerSettings
from backend.core import SCHEMA_VERSION, Store
from backend.learning.config import LearningSettings, save_learning_settings
from backend.learning.distributed_learning import (
    _TASK_PRIORITIES,
    distributed_learning_metrics,
    run_distributed_learning_cycle,
)
from backend.learning.provider_discovery import (
    assert_verified_free_profile,
    discover_free_learning_providers,
    record_provider_usage,
)
from backend.lifecycle import IST
from backend.trading_mode import REAL_ORDERS_PERMITTED


def _save_router(store: Store, profiles: list[ModelProfile], *, disabled: list[str] | None = None) -> None:
    rs = RouterSettings(
        mode="free",
        paid_authorized=False,
        providers_disabled=disabled or [],
        profiles=profiles,
    )
    store.set_setting("ai_router", rs.model_dump_json())


# --- 1. Zero arbitrary reserves or window throttling by default ------------------------------------

def test_default_pacer_and_scheduler_have_zero_artificial_reserves(tmp_path):
    store = Store(str(tmp_path / "p.db"))
    sched = SchedulerSettings()
    assert sched.held_reserve_pct == 0
    assert sched.afternoon_reserve_pct == 0

    pacer = SessionPacer(store)
    assert pacer.held_reserve_pct == 0
    assert pacer.afternoon_reserve_pct == 0

    for hh, mm in ((9, 30), (12, 0), (14, 30)):
        ts = int(datetime(2026, 12, 30, hh, mm, tzinfo=IST).timestamp())
        # 490 of 500 calls used -> still allowed, NEVER WINDOW_PACED!
        d = pacer.evaluate(500, calls_needed=5, now=ts, used_calls_override=490)
        assert d.allowed is True
        assert d.state == "OK"
        assert d.held_reserve_calls == 0
        assert d.afternoon_reserve_calls == 0
        assert d.next_window_at is None

    # Only CAP_REACHED when actual remaining < calls_needed
    ts_open = int(datetime(2026, 12, 30, 9, 30, tzinfo=IST).timestamp())
    cap = pacer.evaluate(500, calls_needed=5, now=ts_open, used_calls_override=498)
    assert cap.allowed is False and cap.state == "CAP_REACHED"


# --- 2. Real free quotas used (no artificial 40/40/30 clamp) + combined usage tracking -------------

def test_provider_discovery_uses_real_daily_requests_and_combined_usage(tmp_path):
    store = Store(str(tmp_path / "q.db"))
    now = int(time())
    day_ist = datetime.fromtimestamp(now, IST).date().isoformat()
    _save_router(
        store,
        [
            ModelProfile(provider="gemini", model="gemini-3.5-flash", enabled=True, tier="free", daily_requests=1000, complex=True),
            ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", daily_requests=95, complex=True),
            ModelProfile(provider="compatible", model="local-qwen", enabled=True, tier="free", daily_requests=50, complex=True),
            ModelProfile(provider="openai", model="gpt-4o", enabled=True, tier="paid", input_rate=2.5, output_rate=10.0),
            ModelProfile(provider="groq", model="unverified-m", enabled=True, tier="unverified"),
        ],
    )
    with store.connect() as conn:
        # Simulate 10 router attempts + 5 learning calls against groq/qwen3.8-27b (total 15/95 -> 80 remaining)
        for i in range(10):
            conn.execute(
                """INSERT INTO ai_router_attempts(provider, model, agent, day, created, status, latency_ms, reason)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("groq", "qwen/qwen3.8-27b", "Momentum", day_ist, now - i, "VALID" if i < 8 else "FAILED", 1200.0, None),
            )
        for i in range(5):
            record_provider_usage(conn, provider="groq", model="qwen/qwen3.8-27b", status="OK", now_ts=now - i)

        disc = discover_free_learning_providers(conn, now=now)

    assert disc["summary"]["eligible"] == 3
    assert disc["summary"]["rejected"] == 2
    # Real quotas: 1000 + 95 + 50 = 1145 (NOT artificially clamped to 40+40+30=110!)
    assert disc["summary"]["total_daily_cap"] == 1145
    assert disc["summary"]["total_used_today"] == 15
    assert disc["summary"]["total_failed_today"] == 2
    assert disc["summary"]["total_remaining_quota"] == 1130
    by_key = {(p["provider"], p["model"]): p for p in disc["eligible"]}
    assert by_key[("gemini", "gemini-3.5-flash")]["daily_cap"] == 1000
    assert by_key[("groq", "qwen/qwen3.8-27b")]["remaining_quota"] == 80
    assert by_key[("groq", "qwen/qwen3.8-27b")]["router_used_today"] == 10
    assert by_key[("groq", "qwen/qwen3.8-27b")]["learning_used_today"] == 5
    assert by_key[("groq", "qwen/qwen3.8-27b")]["failed_today"] == 2


# --- 3. Exhausted/429 failover strictly free-only & never paid -------------------------------------

def test_exhausted_provider_fails_over_to_free_and_never_calls_paid(tmp_path):
    store = Store(str(tmp_path / "fo.db"))
    now = int(time())
    _save_router(
        store,
        [
            ModelProfile(provider="gemini", model="gemini-3.5-flash", enabled=True, tier="free", daily_requests=20, complex=True),
            ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", daily_requests=20, complex=True),
            ModelProfile(provider="openai", model="gpt-4o", enabled=True, tier="paid", input_rate=2.5, output_rate=10.0),
        ],
    )
    called_providers: list[str] = []

    def flaky_invoker(provider: dict, task_type: str, payload: dict) -> dict:
        called_providers.append(provider["provider"])
        assert_verified_free_profile({**provider, "enabled": True, "input_rate": 0.0, "output_rate": 0.0})
        if provider["provider"] == "gemini":
            raise RuntimeError("HTTP 429 rate limit exceeded")
        return {"findings": {"ok": True}, "tokens_in": 100, "tokens_out": 50, "latency_ms": 200.0, "verdict": "AGREE"}

    res = run_distributed_learning_cycle(
        store,
        ai_invoke=flaky_invoker,
        now_ts=now,
        bypass_scheduler_gate_for_test=True,
    )
    assert res["ran"] is True
    assert res["ai_completed"] > 0
    assert "groq" in called_providers
    assert "openai" not in called_providers  # NEVER falls back to paid!


def test_all_free_exhausted_queues_next_window_with_explicit_deferral_reason(tmp_path):
    store = Store(str(tmp_path / "ex.db"))
    now = int(time())
    _save_router(
        store,
        [
            ModelProfile(provider="groq", model="tiny-free", enabled=True, tier="free", daily_requests=1),
            ModelProfile(provider="openai", model="gpt-4o", enabled=True, tier="paid", input_rate=2.5, output_rate=10.0),
        ],
    )
    with store.connect() as conn:
        record_provider_usage(conn, provider="groq", model="tiny-free", status="OK", now_ts=now)

    def must_not_call(*_a, **_kw):
        raise AssertionError("Paid provider must NEVER be called when all free providers are exhausted")

    res = run_distributed_learning_cycle(
        store,
        ai_invoke=must_not_call,
        now_ts=now,
        bypass_scheduler_gate_for_test=True,
    )
    assert res["ran"] is True
    assert res["ai_completed"] == 0
    assert res["queued_next_window"] > 0
    assert res["deferral_reason"] == "ALL_FREE_PROVIDERS_EXHAUSTED"


# --- 4. Priority ordering, full-free capacity toggle & lifecycle API -------------------------------

def test_continuous_learning_priorities_and_full_free_capacity_setting():
    assert _TASK_PRIORITIES["MAIN_BRAIN_RECOMMENDATIONS"] < _TASK_PRIORITIES["EVALUATE_PREDICTIONS"]
    assert _TASK_PRIORITIES["EVALUATE_PREDICTIONS"] < _TASK_PRIORITIES["STRATEGY_CONDITIONS"]
    assert _TASK_PRIORITIES["STRATEGY_CONDITIONS"] < _TASK_PRIORITIES["CANDIDATE_LESSONS"]
    ls = LearningSettings()
    assert ls.learning_ai_daily_calls == 100
    assert ls.use_full_verified_free_capacity is True


def test_lifecycle_and_metrics_expose_free_providers_without_misleading_paced(tmp_path, monkeypatch):
    assert REAL_ORDERS_PERMITTED is False
    assert SCHEMA_VERSION == 18

    store = Store(str(tmp_path / "lc.db"))
    monkeypatch.setattr(server, "store", store)
    save_learning_settings(store, LearningSettings(use_full_verified_free_capacity=True))
    _save_router(
        store,
        [
            ModelProfile(provider="gemini", model="gemini-3.5-flash", enabled=True, tier="free", daily_requests=500, complex=True),
            ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", daily_requests=95, complex=True),
        ],
    )
    client = TestClient(server.app, base_url="http://127.0.0.1")
    lc = client.get("/api/system/lifecycle")
    assert lc.status_code == 200
    body = lc.json()
    assert body["pacing"]["state"] != "WINDOW_PACED"
    fp = body["free_providers"]
    assert fp["eligible_count"] == 2
    assert fp["total_remaining_quota"] == 595
    assert fp["deferral_reason"] is None

    with store.connect() as conn:
        m = distributed_learning_metrics(conn)
    assert m["effective_ai_capacity_today"] == 595
    assert m["total_verified_free_remaining_quota"] == 595
    assert m["deferral_reason"] is None
