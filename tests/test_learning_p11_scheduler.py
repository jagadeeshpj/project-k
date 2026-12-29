"""Unit tests for P11 offline learning scheduler and separate free-only AI quota."""

from __future__ import annotations

import json
import threading
from datetime import datetime

import pytest

from backend import core
from backend.learning.config import LearningSettings, save_learning_settings
from backend.learning.scheduler import (
    assert_free_provider_only,
    can_run_learning_job,
    is_market_hours_ist,
    learning_quota_remaining,
    learning_quota_used_today,
    list_runs,
    recover_orphaned_runs,
    run_learning_job,
)
from backend.lifecycle import IST
from backend.rate_limit_buckets import RateLimitBucketStore


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_scheduler.db"))
    store.init()
    return store


def _ist_ts(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=IST).timestamp()


# Monday 2026-12-28 10:00 IST (during market hours)
MON_MARKET_TS = _ist_ts(2026, 12, 28, 10, 0)
# Monday 2026-12-28 18:00 IST (off-hours)
MON_OFF_HOURS_TS = _ist_ts(2026, 12, 28, 18, 0)
# Saturday 2026-12-26 11:00 IST (weekend)
SAT_TS = _ist_ts(2026, 12, 26, 11, 0)


def test_is_market_hours_ist_boundaries():
    # Exact open is blocked, exact close is open for learning.
    assert is_market_hours_ist(_ist_ts(2026, 12, 28, 9, 14)) is False
    assert is_market_hours_ist(_ist_ts(2026, 12, 28, 9, 15)) is True
    assert is_market_hours_ist(_ist_ts(2026, 12, 28, 15, 29)) is True
    assert is_market_hours_ist(_ist_ts(2026, 12, 28, 15, 30)) is False
    # Weekends are never market hours.
    assert is_market_hours_ist(SAT_TS) is False
    assert is_market_hours_ist(_ist_ts(2026, 12, 27, 11, 0)) is False


def test_market_hours_refusal(tmp_path):
    store = _make_store(tmp_path)
    allowed, reason = can_run_learning_job(store, now_ts=MON_MARKET_TS)
    assert (allowed, reason) == (False, "MARKET_HOURS_BLOCKED")

    called = False

    def _job(_ctx):
        nonlocal called
        called = True
        return {}

    result = run_learning_job(store, "nightly_critic", _job, now_ts=MON_MARKET_TS)
    assert result == {"ran": False, "reason": "MARKET_HOURS_BLOCKED"}
    assert called is False
    with store.connect() as conn:
        assert list_runs(conn) == []


def test_learning_paused_and_emergency_stop_refusals(tmp_path):
    store = _make_store(tmp_path)
    save_learning_settings(store, LearningSettings(paused=True))

    assert can_run_learning_job(store, now_ts=MON_OFF_HOURS_TS) == (
        False,
        "LEARNING_PAUSED",
    )
    # Paused check runs before emergency stop and market hours.
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES ('emergency_stop', 'true')"
        )
    assert can_run_learning_job(store, now_ts=MON_MARKET_TS) == (
        False,
        "LEARNING_PAUSED",
    )

    save_learning_settings(store, LearningSettings(paused=False))
    assert can_run_learning_job(store, now_ts=MON_OFF_HOURS_TS) == (
        False,
        "EMERGENCY_STOP_ACTIVE",
    )
    assert run_learning_job(
        store, "nightly_critic", lambda _c: {}, now_ts=MON_OFF_HOURS_TS
    ) == {"ran": False, "reason": "EMERGENCY_STOP_ACTIVE"}


def test_session_active_refusal_arg_and_db(tmp_path):
    store = _make_store(tmp_path)
    for state in ("ACTIVE", "PAUSED", "WIND_DOWN"):
        assert can_run_learning_job(
            store, now_ts=MON_OFF_HOURS_TS, active_session_states=[state]
        ) == (False, "SESSION_ACTIVE")

    assert can_run_learning_job(
        store, now_ts=MON_OFF_HOURS_TS, active_session_states=["ENDED"]
    ) == (True, "READY")

    with store.connect() as conn:
        conn.execute(
            """INSERT INTO trading_sessions (
                id, trading_day, state, started, ends, market_close, settings, opening
            ) VALUES ('s1', '2026-12-28', 'ACTIVE', 1000, 2000, 3000, '{}', '{}')"""
        )
    assert can_run_learning_job(store, now_ts=MON_OFF_HOURS_TS) == (
        False,
        "SESSION_ACTIVE",
    )
    with store.connect() as conn:
        assert list_runs(conn) == []


def test_provider_rate_limited_refusal(tmp_path):
    store = _make_store(tmp_path)
    buckets = RateLimitBucketStore(store)
    buckets.update_from_headers(
        "groq_free",
        "llama-3",
        {"x-ratelimit-remaining-requests": "0"},
        cooldown_until=int(MON_OFF_HOURS_TS) + 300,
        now=int(MON_OFF_HOURS_TS),
    )
    assert can_run_learning_job(
        store,
        now_ts=MON_OFF_HOURS_TS,
        rate_buckets=buckets,
        provider="groq_free",
    ) == (False, "PROVIDER_RATE_LIMITED")
    assert can_run_learning_job(
        store,
        now_ts=MON_OFF_HOURS_TS,
        rate_buckets=buckets,
        provider="gemini_free",
    ) == (True, "READY")


def test_single_flight_lock_db_and_in_process(tmp_path):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO learning_runs (
                id, job_type, state, started_at, inputs_json, versions_json
            ) VALUES ('running-1', 'critic', 'RUNNING', ?, '{}', '{}')""",
            (int(MON_OFF_HOURS_TS) - 60,),
        )
    assert can_run_learning_job(store, now_ts=MON_OFF_HOURS_TS) == (
        False,
        "JOB_ALREADY_RUNNING",
    )
    assert run_learning_job(
        store, "critic", lambda _c: {}, now_ts=MON_OFF_HOURS_TS
    ) == {"ran": False, "reason": "JOB_ALREADY_RUNNING"}

    # Recover the DB row, then verify in-process non-blocking lock.
    recover_orphaned_runs(store, now_ts=int(MON_OFF_HOURS_TS))
    entered = threading.Event()
    release = threading.Event()
    first_result: dict = {}

    def _blocking_job(_ctx):
        entered.set()
        release.wait(timeout=5)
        return {"ok": True}

    t = threading.Thread(
        target=lambda: first_result.update(
            run_learning_job(store, "slow_job", _blocking_job, now_ts=MON_OFF_HOURS_TS)
        )
    )
    t.start()
    assert entered.wait(timeout=5)
    try:
        second = run_learning_job(
            store, "concurrent_job", lambda _c: {"ok": False}, now_ts=MON_OFF_HOURS_TS
        )
        assert second == {"ran": False, "reason": "JOB_ALREADY_RUNNING"}
    finally:
        release.set()
        t.join(timeout=5)
    assert first_result["ran"] is True
    assert first_result["state"] == "COMPLETED"


def test_recover_orphaned_runs(tmp_path):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO learning_runs (
                id, job_type, state, started_at, inputs_json, versions_json
            ) VALUES ('orphan-1', 'evolver', 'RUNNING', 1000, '{}', '{}')"""
        )
        conn.execute(
            """INSERT INTO learning_runs (
                id, job_type, state, started_at, finished_at, inputs_json, versions_json, outcome_json
            ) VALUES ('done-1', 'critic', 'COMPLETED', 900, 950, '{}', '{}', '{}')"""
        )

    count = recover_orphaned_runs(store, now_ts=int(MON_OFF_HOURS_TS))
    assert count == 1

    with store.connect() as conn:
        orphan = conn.execute(
            "SELECT state, finished_at, error FROM learning_runs WHERE id='orphan-1'"
        ).fetchone()
        assert orphan[0] == "ABORTED"
        assert orphan[1] == int(MON_OFF_HOURS_TS)
        assert orphan[2] == "recovered_after_restart"

        done = conn.execute(
            "SELECT state FROM learning_runs WHERE id='done-1'"
        ).fetchone()
        assert done[0] == "COMPLETED"

        audit = conn.execute(
            "SELECT event, detail FROM audit_log WHERE event='learning_run_aborted_on_recovery'"
        ).fetchone()
        assert audit is not None
        assert json.loads(audit[1])["run_id"] == "orphan-1"


def test_free_provider_only_and_separate_quota(tmp_path):
    store = _make_store(tmp_path)
    for bad in ("gemini_paid", "OPENAI_PAID", "paid-tier", ""):
        with pytest.raises(PermissionError):
            assert_free_provider_only(bad)

    assert_free_provider_only("gemini_free")
    assert_free_provider_only("groq_free")

    # Paid provider rejected in run_learning_job without inserting a run row.
    with pytest.raises(PermissionError):
        run_learning_job(
            store,
            "llm_critic",
            lambda _c: {"ai_calls_used": 1},
            ai_calls_needed=1,
            provider="gemini_paid",
            now_ts=MON_OFF_HOURS_TS,
        )

    # Seed ai_usage with a large value; learning quota must NEVER read or touch it.
    with store.connect() as conn:
        has_ai_usage = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_usage'"
        ).fetchone()
        if has_ai_usage:
            conn.execute(
                "INSERT INTO ai_usage(provider, day, tokens, cost) VALUES ('gemini_paid', '2026-12-28', 99999, 12.50)"
            )
            before_ai_usage = conn.execute("SELECT * FROM ai_usage").fetchall()
        else:
            before_ai_usage = None

    save_learning_settings(store, LearningSettings(learning_ai_daily_calls=5))
    with store.connect() as conn:
        assert learning_quota_used_today(conn, now_ts=MON_OFF_HOURS_TS) == 0
        assert learning_quota_remaining(conn, now_ts=MON_OFF_HOURS_TS) == 5

    res1 = run_learning_job(
        store,
        "llm_critic",
        lambda _c: {"ai_calls_used": 3, "notes": 2},
        ai_calls_needed=3,
        provider="gemini_free",
        now_ts=MON_OFF_HOURS_TS,
    )
    assert res1["ran"] is True
    assert res1["state"] == "COMPLETED"

    with store.connect() as conn:
        assert learning_quota_used_today(conn, now_ts=MON_OFF_HOURS_TS) == 3
        assert learning_quota_remaining(conn, now_ts=MON_OFF_HOURS_TS) == 2
        if has_ai_usage:
            after_ai_usage = conn.execute("SELECT * FROM ai_usage").fetchall()
            assert after_ai_usage == before_ai_usage

    # Quota exhaustion blocks job cleanly.
    res2 = run_learning_job(
        store,
        "llm_critic",
        lambda _c: {"ai_calls_used": 3},
        ai_calls_needed=3,
        provider="gemini_free",
        now_ts=MON_OFF_HOURS_TS,
    )
    assert res2 == {"ran": False, "reason": "LEARNING_QUOTA_EXHAUSTED"}

    # Next IST day resets quota usage count.
    next_day_ts = _ist_ts(2026, 12, 29, 18, 0)
    with store.connect() as conn:
        assert learning_quota_used_today(conn, now_ts=next_day_ts) == 0
        assert learning_quota_remaining(conn, now_ts=next_day_ts) == 5


def test_successful_off_hours_job_records_inputs_versions_outcomes_and_audit(tmp_path):
    store = _make_store(tmp_path)

    def _job(ctx):
        assert ctx["job_type"] == "nightly_critic"
        assert ctx["inputs"] == {"window": "7d"}
        assert "code_version" in ctx["versions"]
        return {"reviewed": 12, "ai_calls_used": 0}

    res = run_learning_job(
        store,
        "nightly_critic",
        _job,
        inputs={"window": "7d"},
        versions={"strategy_version": "V1.0"},
        now_ts=MON_OFF_HOURS_TS,
    )
    assert res["ran"] is True
    assert res["state"] == "COMPLETED"
    assert res["outcome"] == {"reviewed": 12, "ai_calls_used": 0}

    with store.connect() as conn:
        runs = list_runs(conn)
        assert len(runs) == 1
        row = runs[0]
        assert row["id"] == res["run_id"]
        assert row["state"] == "COMPLETED"
        assert row["inputs"] == {"window": "7d"}
        assert row["versions"]["strategy_version"] == "V1.0"
        assert row["versions"]["code_version"]
        assert row["outcome"] == {"reviewed": 12, "ai_calls_used": 0}
        assert row["error"] is None

        audit = conn.execute(
            "SELECT detail FROM audit_log WHERE event='learning_run_finished'"
        ).fetchone()
        assert audit is not None
        detail = json.loads(audit[0])
        assert detail["run_id"] == res["run_id"]
        assert detail["state"] == "COMPLETED"
