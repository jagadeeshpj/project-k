"""Comprehensive tests for distributed free-only learning engine (v2)."""

from __future__ import annotations

from datetime import datetime
import json
import threading

from fastapi.testclient import TestClient
import pytest

from backend import app as server
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import SCHEMA_VERSION, Store
from backend.learning.config import LearningSettings, save_learning_settings
from backend.learning.distributed_learning import (
    build_main_brain_learning_handoff,
    compute_deterministic_learning_bundle,
    distributed_learning_metrics,
    enqueue_learning_task,
    filter_valid_predictions,
    recover_distributed_learning_queue,
    run_distributed_learning_cycle,
    select_provider_for_task,
)
from backend.learning.distributed_schema import DISTRIBUTED_TABLE_NAMES
from backend.learning.provider_discovery import (
    assert_verified_free_profile,
    discover_free_learning_providers,
    record_provider_usage,
)
from backend.learning.schema import TABLE_NAMES
from backend.lifecycle import IST
from backend.rate_limit_buckets import RateLimitBucketStore


def _ist_ts(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=IST).timestamp())


# Monday 2026-12-28 10:00 IST (during NSE market hours)
MON_MARKET_TS = _ist_ts(2026, 12, 28, 10, 0)
# Monday 2026-12-28 18:00 IST (outside NSE market hours)
MON_OFF_HOURS_TS = _ist_ts(2026, 12, 28, 18, 0)


def _make_store(tmp_path, name: str = "dist_learning.db") -> Store:
    store = Store(str(tmp_path / name))
    store.init()
    return store


def _save_router_settings(store: Store, router_settings: RouterSettings) -> None:
    store.set_setting("ai_router", router_settings.model_dump_json())


def _two_free_plus_paid_profiles() -> RouterSettings:
    return RouterSettings(
        mode="free",
        automatic=True,
        paid_authorized=False,
        profiles=[
            ModelProfile(
                provider="gemini",
                model="gemini-2.0-flash",
                enabled=True,
                tier="free",
                complex=True,
                json_mode=True,
                context_tokens=128_000,
                daily_requests=40,
            ),
            ModelProfile(
                provider="groq",
                model="llama-3.3-70b-versatile",
                enabled=True,
                tier="free",
                complex=True,
                json_mode=True,
                context_tokens=64_000,
                daily_requests=40,
            ),
            ModelProfile(
                provider="openai",
                model="gpt-4o",
                enabled=True,
                tier="paid",
                complex=True,
                json_mode=True,
                context_tokens=128_000,
                daily_requests=100,
                input_rate=2.5,
                output_rate=10.0,
            ),
        ],
    )


def _seed_sample_outcomes(store: Store, now_ts: int) -> None:
    rows = [
        ("c1", "INFY", "APPROVED", "momentum", "intraday", 100.0, now_ts - 7200, 2.5, 2.2, 0.3, 3.0, -0.4, "PAPER", now_ts - 3600),
        ("c2", "TCS", "APPROVED", "momentum", "intraday", 200.0, now_ts - 7000, -1.8, -2.1, 0.3, 0.4, -2.3, "PAPER", now_ts - 3500),
        ("c3", "HDFCBANK", "REJECTED", "breakout", "swing", 1500.0, now_ts - 6800, 3.2, 2.9, 0.3, 3.8, -0.3, "SHADOW", now_ts - 3400),
        ("c4", "ICICIBANK", "BLOCKED", "breakout", "swing", 1200.0, now_ts - 6600, -1.0, -1.3, 0.3, 0.2, -1.5, "SHADOW", now_ts - 3300),
    ]
    with store.connect() as conn:
        conn.executemany(
            """INSERT INTO candidate_outcomes(
                   candidate_id, symbol, state_at_decision, strategy, horizon,
                   reference_price, evaluated_at, ret_1d_pct, net_ret_1d_pct, cost_pct,
                   mfe_pct, mae_pct, data_source, labeled_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )


# --- 1. Config defaults ---------------------------------------------------------------------------

def test_learning_settings_defaults():
    cfg = LearningSettings()
    assert cfg.learning_ai_daily_calls == 100
    assert cfg.advisory_notes_enabled is False
    assert cfg.agent_predictions_enabled is False


# --- 2. Schema invariants & integrity -------------------------------------------------------------

def test_schema_version_and_distributed_tables_created_cleanly(tmp_path):
    assert SCHEMA_VERSION == 18
    assert len(TABLE_NAMES) == 12
    assert set(DISTRIBUTED_TABLE_NAMES) == {
        "learning_provider_usage",
        "learning_task_queue",
        "learning_task_results",
    }

    store = _make_store(tmp_path, "schema_check.db")
    with store.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        existing = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for tbl in DISTRIBUTED_TABLE_NAMES:
            assert tbl in existing
        for tbl in TABLE_NAMES:
            assert tbl in existing


# --- 3. Provider discovery strict free-only filtering ---------------------------------------------

def test_discover_free_learning_providers_admits_only_verified_free_healthy(tmp_path):
    store = _make_store(tmp_path, "discovery.db")
    now_ts = MON_OFF_HOURS_TS

    router = RouterSettings(
        mode="free",
        automatic=True,
        paid_authorized=False,
        providers_disabled=["compatible"],
        profiles=[
            # Eligible verified free profiles
            ModelProfile(
                provider="gemini",
                model="gemini-2.0-flash",
                enabled=True,
                tier="free",
                complex=True,
                json_mode=True,
                context_tokens=128_000,
                daily_requests=40,
            ),
            ModelProfile(
                provider="openrouter",
                model="meta-llama/llama-3.3-70b-instruct:free",
                enabled=True,
                tier="free",
                complex=True,
                json_mode=True,
                context_tokens=64_000,
                daily_requests=30,
            ),
            # Reject: paid tier with non-zero rates
            ModelProfile(
                provider="openai",
                model="gpt-4o",
                enabled=True,
                tier="paid",
                input_rate=2.5,
                output_rate=10.0,
            ),
            # Reject: unverified tier with zero rates
            ModelProfile(
                provider="groq",
                model="llama-3.1-8b-instant",
                enabled=True,
                tier="unverified",
                input_rate=0.0,
                output_rate=0.0,
            ),
            # Reject: unverified with non-zero rates
            ModelProfile(
                provider="groq",
                model="llama-unverified-paid-rate",
                enabled=True,
                tier="unverified",
                input_rate=0.5,
                output_rate=1.0,
            ),
            # Reject: disabled profile
            ModelProfile(
                provider="ollama",
                model="qwen2.5:7b",
                enabled=False,
                tier="free",
            ),
            # Reject: openrouter without :free (must be unverified in ModelProfile)
            ModelProfile(
                provider="openrouter",
                model="anthropic/claude-3.5-sonnet",
                enabled=True,
                tier="unverified",
                input_rate=0.0,
                output_rate=0.0,
            ),
            # Reject: 'paid' substring inside model name even when tier='free' and zero rate
            ModelProfile(
                provider="gemini",
                model="gemini-paid-preview",
                enabled=True,
                tier="free",
                input_rate=0.0,
                output_rate=0.0,
            ),
            # Reject: provider listed in providers_disabled
            ModelProfile(
                provider="compatible",
                model="local-free-model",
                enabled=True,
                tier="free",
            ),
            # Reject: open circuit
            ModelProfile(
                provider="groq",
                model="circuit-open-model",
                enabled=True,
                tier="free",
            ),
            # Reject: exhausted rate bucket (rpd_remaining == 0)
            ModelProfile(
                provider="groq",
                model="rpd-exhausted-model",
                enabled=True,
                tier="free",
            ),
            # Reject: cooled-down rate bucket
            ModelProfile(
                provider="groq",
                model="cooldown-model",
                enabled=True,
                tier="free",
            ),
        ],
    )
    _save_router_settings(store, router)

    with store.connect() as conn:
        conn.execute(
            """INSERT INTO ai_router_circuits(provider, model, failures, blocked_until, message)
               VALUES (?, ?, ?, ?, ?)""",
            ("groq", "circuit-open-model", 3, now_ts + 600, "open circuit"),
        )

    buckets = RateLimitBucketStore(store)
    buckets.update_from_headers(
        "groq",
        "rpd-exhausted-model",
        {"x-ratelimit-remaining-rpd": "0", "x-ratelimit-reset-requests-day": str(now_ts + 3600)},
        now=now_ts,
    )
    buckets.update_from_headers(
        "groq",
        "cooldown-model",
        {"x-ratelimit-remaining-rpm": "10"},
        cooldown_until=now_ts + 300,
        now=now_ts,
    )

    with store.connect() as conn:
        result = discover_free_learning_providers(conn, rate_buckets=buckets, now=now_ts)

    eligible_keys = {(p["provider"], p["model"]) for p in result["eligible"]}
    assert eligible_keys == {
        ("gemini", "gemini-2.0-flash"),
        ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
    }
    rejected_by_model = {r["model"]: r["reason"] for r in result["rejected"]}
    assert rejected_by_model["gpt-4o"] == "not_verified_free"
    assert rejected_by_model["llama-3.1-8b-instant"] == "not_verified_free"
    assert rejected_by_model["llama-unverified-paid-rate"] == "not_verified_free"
    assert rejected_by_model["qwen2.5:7b"] == "not_verified_free"
    assert rejected_by_model["anthropic/claude-3.5-sonnet"] == "not_verified_free"
    assert rejected_by_model["gemini-paid-preview"] == "not_verified_free"
    assert rejected_by_model["local-free-model"] == "provider_disabled"
    assert rejected_by_model["circuit-open-model"] == "circuit_open"
    assert rejected_by_model["rpd-exhausted-model"] == "RPD_EXHAUSTED"
    assert rejected_by_model["cooldown-model"] == "COOLDOWN_ACTIVE"
    assert result["summary"]["eligible"] == 2
    assert result["summary"]["rejected"] == 10
    assert result["summary"]["total_remaining_quota"] == 70


# --- 4. assert_verified_free_profile hard guard ---------------------------------------------------

@pytest.mark.parametrize(
    "bad_profile",
    [
        {"provider": "openai", "model": "gpt-4o", "enabled": True, "tier": "paid", "input_rate": 2.5, "output_rate": 10.0},
        {"provider": "gemini", "model": "gemini-2.0-flash", "enabled": True, "tier": "unverified", "input_rate": 0, "output_rate": 0},
        {"provider": "gemini", "model": "gemini-2.0-flash", "enabled": True, "tier": "free", "input_rate": 0.01, "output_rate": 0},
        {"provider": "groq", "model": "llama-3.3-70b", "enabled": True, "tier": "free", "input_rate": 0, "output_rate": 0.05},
        {"provider": "openrouter", "model": "meta-llama/llama-3.3-70b", "enabled": True, "tier": "free", "input_rate": 0, "output_rate": 0},
        {"provider": "gemini", "model": "gemini-2.0-flash", "enabled": False, "tier": "free", "input_rate": 0, "output_rate": 0},
        {"provider": "paid_provider", "model": "free-model", "enabled": True, "tier": "free", "input_rate": 0, "output_rate": 0},
        {"provider": "groq", "model": "my-paid-tier-model", "enabled": True, "tier": "free", "input_rate": 0, "output_rate": 0},
        {"provider": "anthropic", "model": "claude-sonnet", "enabled": True, "tier": "free", "input_rate": 0, "output_rate": 0},
    ],
)
def test_assert_verified_free_profile_rejects_bad_profiles(bad_profile):
    with pytest.raises(PermissionError):
        assert_verified_free_profile(bad_profile)


def test_assert_verified_free_profile_accepts_valid_free():
    assert_verified_free_profile(
        {"provider": "gemini", "model": "gemini-2.0-flash", "enabled": True, "tier": "free", "input_rate": 0.0, "output_rate": 0.0}
    )
    assert_verified_free_profile(
        {"provider": "openrouter", "model": "deepseek/deepseek-r1:free", "enabled": True, "tier": "free", "input_rate": 0, "output_rate": 0}
    )


# --- 5. Capability/quota/latency/reliability balancing & exclude_keys -----------------------------

def test_select_provider_for_task_balances_and_excludes_proposer():
    candidates = [
        {
            "provider": "gemini",
            "model": "gemini-fast-simple",
            "tier": "free",
            "complex": False,
            "daily_cap": 40,
            "remaining_quota": 40,
            "reliability": 0.95,
            "avg_latency_ms": 200.0,
            "routing_score": 0.85,
        },
        {
            "provider": "groq",
            "model": "llama-complex-70b",
            "tier": "free",
            "complex": True,
            "daily_cap": 40,
            "remaining_quota": 30,
            "reliability": 0.90,
            "avg_latency_ms": 600.0,
            "routing_score": 0.82,
        },
        {
            "provider": "openai",
            "model": "gpt-4o",
            "tier": "paid",
            "complex": True,
            "daily_cap": 100,
            "remaining_quota": 100,
            "reliability": 0.99,
            "avg_latency_ms": 100.0,
            "routing_score": 0.99,
        },
    ]

    # Complex task prefers complex free model (never paid openai).
    chosen_complex = select_provider_for_task(candidates, "CANDIDATE_LESSONS")
    assert chosen_complex is not None
    assert (chosen_complex["provider"], chosen_complex["model"]) == ("groq", "llama-complex-70b")

    # Fast non-complex task can select higher-headroom/faster simple model.
    chosen_fast = select_provider_for_task(candidates, "EVALUATE_PREDICTIONS")
    assert chosen_fast is not None
    assert (chosen_fast["provider"], chosen_fast["model"]) == ("gemini", "gemini-fast-simple")

    # exclude_keys enforces distinct challenger provider/model.
    challenger = select_provider_for_task(
        candidates,
        "CHALLENGE_LESSONS",
        exclude_keys={(chosen_complex["provider"], chosen_complex["model"])},
    )
    assert challenger is not None
    assert (challenger["provider"], challenger["model"]) == ("gemini", "gemini-fast-simple")

    # Excluding all free providers returns None (never falls back to paid openai).
    none_left = select_provider_for_task(
        candidates,
        "CHALLENGE_LESSONS",
        exclude_keys={("groq", "llama-complex-70b"), ("gemini", "gemini-fast-simple")},
    )
    assert none_left is None


# --- 6. Evidence-hash deduplication ---------------------------------------------------------------

def test_evidence_hash_deduplication_in_queue_and_cycle(tmp_path):
    store = _make_store(tmp_path, "dedupe.db")
    _save_router_settings(store, _two_free_plus_paid_profiles())
    _seed_sample_outcomes(store, MON_OFF_HOURS_TS)

    payload = {"strategy": "momentum", "sample_size": 4, "avg_net_return_pct": 0.25}
    with store.connect() as conn:
        tid1, created1 = enqueue_learning_task(conn, "STRATEGY_CONDITIONS", payload, now_ts=MON_OFF_HOURS_TS)
        tid2, created2 = enqueue_learning_task(conn, "STRATEGY_CONDITIONS", dict(payload), now_ts=MON_OFF_HOURS_TS + 5)
        tid3, created3 = enqueue_learning_task(conn, "STRATEGY_CONDITIONS", {**payload, "sample_size": 5}, now_ts=MON_OFF_HOURS_TS + 5)
    assert created1 is True
    assert created2 is False
    assert tid1 == tid2
    assert created3 is True
    assert tid3 != tid1

    calls: list[tuple[str, str]] = []
    lock = threading.Lock()

    def _stub(provider_entry, task_type, task_payload):
        with lock:
            calls.append((provider_entry["provider"], task_type))
        return {"verdict": "SUPPORT", "findings": {"summary": "ok"}, "tokens_in": 10, "tokens_out": 5, "latency_ms": 12.0}

    first = run_distributed_learning_cycle(
        store,
        ai_invoke=_stub,
        now_ts=MON_OFF_HOURS_TS,
        bypass_scheduler_gate_for_test=True,
    )
    assert first["ran"] is True
    calls_after_first = len(calls)
    assert calls_after_first >= 7

    # Second run with identical evidence dedupes completed tasks; does NOT redispatch.
    second = run_distributed_learning_cycle(
        store,
        ai_invoke=_stub,
        now_ts=MON_OFF_HOURS_TS + 60,
        bypass_scheduler_gate_for_test=True,
    )
    assert second["deduped"] >= 6
    assert len(calls) == calls_after_first


# --- 7. Distributed parallel execution & persistence ----------------------------------------------

def test_distributed_parallel_execution_records_usage_and_results(tmp_path):
    store = _make_store(tmp_path, "parallel.db")
    _save_router_settings(store, _two_free_plus_paid_profiles())
    _seed_sample_outcomes(store, MON_OFF_HOURS_TS)

    providers_seen: set[str] = set()
    lock = threading.Lock()

    def _stub(provider_entry, task_type, _payload):
        assert provider_entry["provider"] != "openai"
        with lock:
            providers_seen.add(provider_entry["provider"])
        return {
            "verdict": "SUPPORT",
            "findings": {"summary": f"{task_type} reviewed by {provider_entry['provider']}"},
            "tokens_in": 120,
            "tokens_out": 45,
            "latency_ms": 88.5,
        }

    # Market-hours gate still fails closed when bypass is False.
    blocked = run_distributed_learning_cycle(store, ai_invoke=_stub, now_ts=MON_MARKET_TS)
    assert blocked["ran"] is False
    assert blocked["reason"] == "MARKET_HOURS_BLOCKED"

    res = run_distributed_learning_cycle(
        store,
        ai_invoke=_stub,
        now_ts=MON_OFF_HOURS_TS,
        max_concurrency=4,
        bypass_scheduler_gate_for_test=True,
    )
    assert res["ran"] is True
    assert res["deterministic_completed"] >= 7
    assert res["ai_completed"] >= 8  # 7 primary + CHALLENGE_LESSONS
    assert res["ai_failed"] == 0
    assert res["challenge_ran"] is True
    assert {"gemini", "groq"} <= providers_seen
    assert "openai" not in providers_seen

    with store.connect() as conn:
        usage_rows = conn.execute(
            "SELECT provider, status, tokens_in, tokens_out, latency_ms FROM learning_provider_usage"
        ).fetchall()
        assert len(usage_rows) >= 8
        assert all(r["provider"] in {"gemini", "groq"} for r in usage_rows)
        assert all(r["status"] == "SUCCESS" for r in usage_rows)
        assert all(r["tokens_in"] == 120 and r["tokens_out"] == 45 for r in usage_rows)
        assert all(r["latency_ms"] == 88.5 for r in usage_rows)

        result_count = conn.execute("SELECT COUNT(*) FROM learning_task_results").fetchone()[0]
        assert result_count >= 8


# --- 8. Provider outage failover (free-only, never paid) ------------------------------------------

def test_provider_outage_fails_over_to_free_provider_never_paid(tmp_path):
    store = _make_store(tmp_path, "failover.db")
    _save_router_settings(store, _two_free_plus_paid_profiles())
    _seed_sample_outcomes(store, MON_OFF_HOURS_TS)

    attempted: list[str] = []
    lock = threading.Lock()

    def _stub(provider_entry, task_type, _payload):
        prov = provider_entry["provider"]
        with lock:
            attempted.append(prov)
        assert prov != "openai"  # Paid fallback strictly forbidden!
        if prov == "gemini":
            raise RuntimeError("429 rate limit exceeded")
        return {
            "verdict": "SUPPORT",
            "findings": {"summary": f"failover ok on {prov}"},
            "tokens_in": 50,
            "tokens_out": 20,
            "latency_ms": 40.0,
        }

    res = run_distributed_learning_cycle(
        store,
        ai_invoke=_stub,
        now_ts=MON_OFF_HOURS_TS,
        bypass_scheduler_gate_for_test=True,
    )
    assert res["ran"] is True
    assert "gemini" in attempted
    assert "groq" in attempted
    assert "openai" not in attempted

    with store.connect() as conn:
        statuses = {
            (r["provider"], r["status"])
            for r in conn.execute("SELECT provider, status FROM learning_provider_usage").fetchall()
        }
        assert ("gemini", "RATE_LIMITED") in statuses
        assert ("groq", "SUCCESS") in statuses
        assert not any(p == "openai" for p, _ in statuses)


# --- 9. Total quota exhaustion / 0 free providers -------------------------------------------------

def test_zero_free_providers_and_quota_exhaustion_runs_deterministic_and_queues(tmp_path):
    store = _make_store(tmp_path, "exhausted.db")
    # Only a paid provider configured -> 0 eligible free providers.
    _save_router_settings(
        store,
        RouterSettings(
            profiles=[
                ModelProfile(
                    provider="openai",
                    model="gpt-4o",
                    enabled=True,
                    tier="paid",
                    input_rate=2.5,
                    output_rate=10.0,
                )
            ]
        ),
    )
    _seed_sample_outcomes(store, MON_OFF_HOURS_TS)

    called = False

    def _never_called(*_args, **_kwargs):
        nonlocal called
        called = True
        return {}

    res = run_distributed_learning_cycle(
        store,
        ai_invoke=_never_called,
        now_ts=MON_OFF_HOURS_TS,
        bypass_scheduler_gate_for_test=True,
    )
    assert called is False
    assert res["ran"] is True
    assert res["reason"] == "DETERMINISTIC_ONLY_NO_FREE_PROVIDERS"
    assert res["deterministic_completed"] == 7
    assert res["ai_completed"] == 0
    assert res["queued_next_window"] == 7

    with store.connect() as conn:
        queued_states = [
            r[0] for r in conn.execute("SELECT state FROM learning_task_queue").fetchall()
        ]
        assert len(queued_states) == 7
        assert all(s == "QUEUED_NEXT_WINDOW" for s in queued_states)

    # Global quota exhaustion case (used_today >= learning_ai_daily_calls).
    store2 = _make_store(tmp_path, "quota_full.db")
    _save_router_settings(store2, _two_free_plus_paid_profiles())
    save_learning_settings(store2, LearningSettings(learning_ai_daily_calls=2))
    with store2.connect() as conn:
        record_provider_usage(conn, provider="gemini", model="gemini-2.0-flash", status="SUCCESS", now_ts=MON_OFF_HOURS_TS)
        record_provider_usage(conn, provider="groq", model="llama-3.3-70b-versatile", status="SUCCESS", now_ts=MON_OFF_HOURS_TS)

    res2 = run_distributed_learning_cycle(
        store2,
        ai_invoke=_never_called,
        now_ts=MON_OFF_HOURS_TS,
        bypass_scheduler_gate_for_test=True,
    )
    assert called is False
    assert res2["ran"] is True
    assert res2["reason"] == "DETERMINISTIC_ONLY_QUOTA_EXHAUSTED"
    assert res2["deterministic_completed"] == 7
    assert res2["queued_next_window"] == 7


# --- 10. Statistical governance -------------------------------------------------------------------

def test_statistical_governance_filters_contamination_and_lookahead(tmp_path):
    now_ts = MON_OFF_HOURS_TS
    sample_preds = [
        # Valid PAPER prediction
        {"decision_id": 1, "opportunity_id": "o1", "symbol": "INFY", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.7, "realized_outcome": 1.2, "data_source": "PAPER", "created_at": now_ts - 100, "scored_at": now_ts - 10},
        # Duplicate of above
        {"decision_id": 1, "opportunity_id": "o1", "symbol": "INFY", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.7, "realized_outcome": 1.2, "data_source": "PAPER", "created_at": now_ts - 100, "scored_at": now_ts - 10},
        # Valid SHADOW prediction
        {"decision_id": 2, "opportunity_id": "o2", "symbol": "TCS", "agent": "News", "direction": "DOWN", "horizon": "swing", "probability": 0.6, "realized_outcome": -0.5, "data_source": "SHADOW", "created_at": now_ts - 200, "scored_at": now_ts - 50},
        # Excluded sources & symbols
        {"decision_id": 3, "opportunity_id": "o3", "symbol": "INFY", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.9, "realized_outcome": 5.0, "data_source": "SYNTHETIC", "created_at": now_ts - 100, "scored_at": now_ts - 10},
        {"decision_id": 4, "opportunity_id": "o4", "symbol": "INFY", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.9, "realized_outcome": 5.0, "data_source": "fixture_run", "created_at": now_ts - 100, "scored_at": now_ts - 10},
        {"decision_id": 5, "opportunity_id": "o5", "symbol": "TEST1", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.9, "realized_outcome": 5.0, "data_source": "PAPER", "created_at": now_ts - 100, "scored_at": now_ts - 10},
        {"decision_id": 6, "opportunity_id": "o6", "symbol": "INFY", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.9, "realized_outcome": 5.0, "data_source": "mock", "created_at": now_ts - 100, "scored_at": now_ts - 10},
        {"decision_id": 7, "opportunity_id": "o7", "symbol": "DEMO1", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.9, "realized_outcome": 5.0, "data_source": "PAPER", "created_at": now_ts - 100, "scored_at": now_ts - 10},
        # Unresolved (scored_at is None)
        {"decision_id": 8, "opportunity_id": "o8", "symbol": "HDFCBANK", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.8, "realized_outcome": None, "data_source": "PAPER", "created_at": now_ts - 100, "scored_at": None},
        # Look-ahead (scored_at < created_at)
        {"decision_id": 9, "opportunity_id": "o9", "symbol": "WIPRO", "agent": "Momentum", "direction": "UP", "horizon": "intraday", "probability": 0.8, "realized_outcome": 2.0, "data_source": "PAPER", "created_at": now_ts - 10, "scored_at": now_ts - 100},
    ]
    valid, drops = filter_valid_predictions(sample_preds)
    assert len(valid) == 2
    assert drops == {
        "excluded_source": 5,
        "unresolved": 1,
        "lookahead": 1,
        "duplicate": 1,
    }

    store = _make_store(tmp_path, "gov.db")
    with store.connect() as conn:
        for p in sample_preds:
            conn.execute(
                """INSERT INTO learning_agent_predictions(
                       decision_id, opportunity_id, symbol, agent, direction, horizon,
                       probability, realized_outcome, data_source, created_at, scored_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    p["decision_id"], p["opportunity_id"], p["symbol"], p["agent"],
                    p["direction"], p["horizon"], p["probability"], p["realized_outcome"],
                    p["data_source"], p["created_at"], p["scored_at"],
                ),
            )
        # Valid + look-ahead (labeled_at < evaluated_at) + excluded candidate_outcomes
        conn.executemany(
            """INSERT INTO candidate_outcomes(
                   candidate_id, symbol, state_at_decision, strategy, horizon,
                   reference_price, evaluated_at, ret_1d_pct, net_ret_1d_pct, cost_pct,
                   data_source, labeled_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                ("ok1", "INFY", "APPROVED", "momentum", "intraday", 100.0, now_ts - 500, 1.5, 1.2, 0.3, "PAPER", now_ts - 100),
                ("la1", "TCS", "APPROVED", "momentum", "intraday", 100.0, now_ts - 100, 9.0, 8.7, 0.3, "PAPER", now_ts - 500),
                ("ex1", "INFY", "APPROVED", "momentum", "intraday", 100.0, now_ts - 500, 9.0, 8.7, 0.3, "SYNTHETIC", now_ts - 100),
                ("dx1", "INFY", "APPROVED", "momentum", "intraday", 100.0, now_ts - 500, 9.0, 8.7, 0.3, "demo", now_ts - 100),
            ],
        )
        bundle = compute_deterministic_learning_bundle(conn, now_ts=now_ts)

    assert bundle["EVALUATE_PREDICTIONS"]["sample_size"] == 2
    assert bundle["EVALUATE_PREDICTIONS"]["calibration_ready"] is False
    assert bundle["drop_counts"]["predictions"] == drops
    assert bundle["drop_counts"]["candidate_outcomes"]["lookahead"] == 1
    assert bundle["drop_counts"]["candidate_outcomes"]["excluded_source"] == 2
    assert bundle["STRATEGY_CONDITIONS"]["sample_size"] == 1


# --- 11. Independent lesson challenge & anti-consensus promotion ----------------------------------

def test_challenge_uses_distinct_provider_detects_conflict_and_never_promotes_by_agreement(tmp_path):
    # Case A: Disagreement -> conflict_detected=1 on distinct challenger provider
    store_conflict = _make_store(tmp_path, "challenge_conflict.db")
    _save_router_settings(store_conflict, _two_free_plus_paid_profiles())
    _seed_sample_outcomes(store_conflict, MON_OFF_HOURS_TS)

    def _conflict_stub(provider_entry, task_type, _payload):
        if task_type == "CHALLENGE_LESSONS":
            return {"verdict": "REJECT", "findings": {"summary": "insufficient evidence, disagree"}, "tokens_in": 40, "tokens_out": 20, "latency_ms": 25.0}
        return {"verdict": "SUPPORT", "findings": {"summary": "looks promising"}, "tokens_in": 40, "tokens_out": 20, "latency_ms": 25.0}

    res_c = run_distributed_learning_cycle(
        store_conflict,
        ai_invoke=_conflict_stub,
        now_ts=MON_OFF_HOURS_TS,
        bypass_scheduler_gate_for_test=True,
    )
    assert res_c["challenge_ran"] is True
    assert res_c["conflicts"] == 1
    ch_info = res_c["results"]["CHALLENGE_LESSONS"]
    assert (ch_info["provider"], ch_info["model"]) != (ch_info["challenger_provider"], ch_info["challenger_model"])
    assert ch_info["conflict_detected"] is True
    assert ch_info["validation_status"] == "PENDING_OOS_VALIDATION"

    with store_conflict.connect() as conn:
        metrics_c = distributed_learning_metrics(conn, now_ts=MON_OFF_HOURS_TS)
        assert metrics_c["conflict_count"] == 1
        assert metrics_c["lessons_promoted_count"] == 0

    # Case B: Unanimous multi-LLM agreement NEVER promotes an unvalidated lesson
    store_agree = _make_store(tmp_path, "challenge_agree.db")
    _save_router_settings(store_agree, _two_free_plus_paid_profiles())
    _seed_sample_outcomes(store_agree, MON_OFF_HOURS_TS)

    def _agree_stub(_provider_entry, _task_type, _payload):
        return {"verdict": "SUPPORT", "findings": {"summary": "strong consensus agree"}, "tokens_in": 30, "tokens_out": 15, "latency_ms": 20.0}

    res_a = run_distributed_learning_cycle(
        store_agree,
        ai_invoke=_agree_stub,
        now_ts=MON_OFF_HOURS_TS,
        bypass_scheduler_gate_for_test=True,
    )
    assert res_a["challenge_ran"] is True
    assert res_a["conflicts"] == 0
    assert res_a["results"]["CHALLENGE_LESSONS"]["validation_status"] == "PENDING_OOS_VALIDATION"
    assert res_a["results"]["CANDIDATE_LESSONS"]["validation_status"] == "PENDING_OOS_VALIDATION"

    with store_agree.connect() as conn:
        metrics_a = distributed_learning_metrics(conn, now_ts=MON_OFF_HOURS_TS)
        assert metrics_a["lessons_promoted_count"] == 0
        assert metrics_a["lessons_pending_oos_count"] >= 1


# --- 12. Restart recovery -------------------------------------------------------------------------

def test_recover_distributed_learning_queue_resets_only_running_and_persists(tmp_path):
    db_name = "restart_recovery.db"
    store1 = _make_store(tmp_path, db_name)
    ts = MON_OFF_HOURS_TS
    with store1.connect() as conn:
        running_id, _ = enqueue_learning_task(conn, "EVALUATE_PREDICTIONS", {"k": "running"}, now_ts=ts)
        done_id, _ = enqueue_learning_task(conn, "FALSE_SIGNALS", {"k": "done"}, now_ts=ts)
        conn.execute(
            """UPDATE learning_task_queue
               SET state = 'RUNNING', assigned_provider = 'gemini', assigned_model = 'gemini-2.0-flash', started_at = ?
               WHERE task_id = ?""",
            (ts, running_id),
        )
        conn.execute(
            """UPDATE learning_task_queue
               SET state = 'COMPLETED', assigned_provider = 'groq', assigned_model = 'llama-3.3-70b-versatile', finished_at = ?
               WHERE task_id = ?""",
            (ts + 5, done_id),
        )

    store2 = Store(str(tmp_path / db_name))
    recovered = recover_distributed_learning_queue(store2, now_ts=ts + 60)
    assert recovered == 1

    store3 = Store(str(tmp_path / db_name))
    with store3.connect() as conn:
        r_row = conn.execute(
            "SELECT state, assigned_provider, assigned_model, started_at, error FROM learning_task_queue WHERE task_id = ?",
            (running_id,),
        ).fetchone()
        c_row = conn.execute(
            "SELECT state, assigned_provider, assigned_model, finished_at FROM learning_task_queue WHERE task_id = ?",
            (done_id,),
        ).fetchone()
        assert r_row["state"] == "PENDING"
        assert r_row["assigned_provider"] is None
        assert r_row["assigned_model"] is None
        assert r_row["started_at"] is None
        assert r_row["error"] == "recovered_after_restart"
        assert c_row["state"] == "COMPLETED"
        assert c_row["assigned_provider"] == "groq"
        assert c_row["finished_at"] == ts + 5


# --- 13. Main Brain handoff safety contract -------------------------------------------------------

def test_build_main_brain_learning_handoff_marks_untrusted_and_non_authorizing(tmp_path):
    store = _make_store(tmp_path, "handoff.db")
    ts = MON_OFF_HOURS_TS
    _seed_sample_outcomes(store, ts)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO learning_lessons(
                   symbol, pattern_key, horizon, lesson_text, state, evidence_ids_json,
                   trial_count, sample_size, created_at, validated_at, expires_at, data_source
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "INFY",
                "momentum_gap_fade",
                "intraday",
                "Avoid chasing extended opening gaps.",
                "VALIDATED",
                json.dumps([1, 2]),
                1,
                35,
                ts - 3600,
                ts - 1800,
                ts + 86400 * 10,
                "SHADOW",
            ),
        )
        conn.execute(
            """INSERT INTO learning_task_results(
                   result_id, task_id, task_type, evidence_hash, provider, model,
                   deterministic_json, ai_findings_json, conflict_detected, validation_status, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "lr-test-1",
                "lt-test-1",
                "MAIN_BRAIN_RECOMMENDATIONS",
                "abc123",
                "gemini",
                "gemini-2.0-flash",
                "{}",
                json.dumps({"summary": "Watch false positives in chop."}),
                0,
                "PENDING_OOS_VALIDATION",
                ts,
            ),
        )
        handoff = build_main_brain_learning_handoff(conn, now_ts=ts)

    assert handoff["auto_apply"] is False
    assert handoff["authorizes_strategy"] is False
    assert len(handoff["untrusted_advisory_notes"]) >= 2
    assert all(n.startswith("[UNTRUSTED LESSON] ") for n in handoff["untrusted_advisory_notes"])
    assert len(handoff["pending_recommendations"]) >= 1
    for rec in handoff["pending_recommendations"]:
        assert rec["auto_apply"] is False
        assert rec["authorizes_strategy"] is False
        assert rec["advisory_only"] is True
        assert rec["note"].startswith("[UNTRUSTED LESSON] ")


# --- 14. FastAPI route contracts ------------------------------------------------------------------

def test_distributed_learning_fastapi_routes_and_integrations(tmp_path, monkeypatch):
    store = _make_store(tmp_path, "routes.db")
    _save_router_settings(store, _two_free_plus_paid_profiles())
    _seed_sample_outcomes(store, MON_OFF_HOURS_TS)
    monkeypatch.setattr(server, "store", store)
    client = TestClient(server.app, base_url="http://127.0.0.1")

    p_resp = client.get("/api/learning/distributed/providers")
    assert p_resp.status_code == 200
    p_body = p_resp.json()
    assert "eligible" in p_body and "rejected" in p_body and "summary" in p_body
    assert p_body["summary"]["eligible"] == 2
    assert all(item["provider"] != "openai" for item in p_body["eligible"])

    m_resp = client.get("/api/learning/distributed/metrics")
    assert m_resp.status_code == 200
    m_body = m_resp.json()
    assert m_body["global_daily_cap"] == 100
    assert m_body["lessons_promoted_count"] == 0

    q_resp = client.get("/api/learning/distributed/queue")
    assert q_resp.status_code == 200
    assert "queue" in q_resp.json()

    r_resp = client.post("/api/learning/distributed/run")
    assert r_resp.status_code == 200
    r_body = r_resp.json()
    assert "ran" in r_body and "reason" in r_body

    ov_resp = client.get("/api/monitoring/overview")
    assert ov_resp.status_code == 200
    ov_body = ov_resp.json()
    assert "distributed_learning" in ov_body
    assert ov_body["distributed_learning"]["global_daily_cap"] == 100

    mb_resp = client.get("/api/main-brain/state")
    assert mb_resp.status_code == 200
    mb_body = mb_resp.json()
    assert "learning_handoff" in mb_body
    assert mb_body["learning_handoff"]["auto_apply"] is False
    assert mb_body["learning_handoff"]["authorizes_strategy"] is False
