"""Items 3-14: Comprehensive tests for continuous parallel scheduler, pacing, token buckets,
dedupe, cheap pre-AI checks, two-wave review, graceful drain/startup, restart marker,
Emergency Stop persistence, and restart script safety refusal.
"""

from __future__ import annotations

from datetime import datetime
import json
import subprocess
from time import time

import pytest

from backend.budget_pacing import SessionPacer
from backend.continuous_scheduler import (
    PriorityReviewQueue,
    SchedulerSettings,
    load_scheduler_settings,
    save_scheduler_settings,
)
from backend.core import Store
from backend.graceful_lifecycle import (
    DrainController,
    StartupStateMachine,
    handle_open_session_on_startup,
)
from backend.lifecycle import IST, SessionSettings, authorize
from backend.pre_ai_checks import PreAICheckTracker
from backend.rate_limit_buckets import RateLimitBucketStore, parse_rate_limit_headers
from backend.review_dedupe import ReviewDedupeGate
from backend.two_wave_review import TwoWaveConfig, replay_two_wave_decisions, should_run_wave_2


def test_priority_queue_held_first_dedupe_backpressure_and_expiry(tmp_path):
    store = Store(tmp_path / "q.sqlite")
    q = PriorityReviewQueue(store, SchedulerSettings(max_queue_size=5, lease_seconds=60))
    now = int(datetime(2026, 12, 28, 10, 0, tzinfo=IST).timestamp())

    assert q.enqueue("CAND1", score=80, evidence_hash="h1", now=now) == (True, "QUEUED")
    assert q.enqueue("CAND1", score=80, evidence_hash="h1", now=now) == (False, "DUPLICATE")
    for i in range(2, 6):
        assert q.enqueue(f"CAND{i}", score=70 + i, evidence_hash=f"h{i}", now=now) == (True, "QUEUED")
    # Queue full -> non-held rejected with backpressure
    assert q.enqueue("CAND6", score=99, evidence_hash="h6", now=now) == (False, "QUEUE_FULL")
    # Held position NEVER starved by queue_full backpressure and is claimed FIRST
    assert q.enqueue("HELD1", is_held_position=True, score=10, evidence_hash="hh", now=now) == (True, "QUEUED")

    first = q.claim("worker-1", now=now)
    assert first is not None and first["symbol"] == "HELD1"
    # Restart releases leased item back to QUEUED without duplicate
    assert q.release_for_restart() == 1
    reclaimed = q.claim("worker-2", now=now + 5)
    assert reclaimed is not None and reclaimed["symbol"] == "HELD1"
    q.complete(reclaimed["idempotency_key"])

    # Next IST day expires remaining queued items
    next_day = int(datetime(2026, 12, 29, 9, 15, tzinfo=IST).timestamp())
    assert q.claim("worker-2", now=next_day) is None
    assert q.stats(now=now)["expired"] >= 2


def test_scheduler_settings_persisted_and_live_reloadable(tmp_path):
    store = Store(tmp_path / "s.sqlite")
    q = PriorityReviewQueue(store)
    save_scheduler_settings(store, SchedulerSettings(max_concurrent_reviews=3, max_queue_size=40, held_reserve_pct=30))
    reloaded = q.reload_settings()
    assert reloaded.max_concurrent_reviews == 3
    assert reloaded.max_queue_size == 40
    assert load_scheduler_settings(store).held_reserve_pct == 30


def test_budget_pacing_reserves_held_and_afternoon_and_cap_reached(tmp_path):
    store = Store(tmp_path / "p.sqlite")
    pacer = SessionPacer(store, held_reserve_pct=20, afternoon_reserve_pct=25)
    morning = int(datetime(2026, 12, 28, 10, 0, tzinfo=IST).timestamp())
    afternoon = int(datetime(2026, 12, 28, 14, 0, tzinfo=IST).timestamp())

    # Total=100: held_reserve=20, afternoon_reserve=25, pool=55, open window=30% of 55 = 16
    pacer.record(15, total_budget_calls=100, now=morning)
    d = pacer.evaluate(100, calls_needed=5, is_held_position=False, now=morning)
    assert not d.allowed and d.state == "WINDOW_PACED"

    # Held position is NOT blocked by window pacing
    dh = pacer.evaluate(100, calls_needed=5, is_held_position=True, now=morning)
    assert dh.allowed and dh.state == "OK"

    # Afternoon unlocks afternoon reserve
    da = pacer.evaluate(100, calls_needed=5, is_held_position=False, now=afternoon)
    assert da.allowed and da.state == "OK"

    # Exhaust budget -> CAP_REACHED
    pacer.record(85, total_budget_calls=100, now=afternoon)
    dc = pacer.evaluate(100, calls_needed=5, is_held_position=False, now=afternoon)
    assert not dc.allowed and dc.state == "CAP_REACHED"


def test_rate_limit_buckets_persist_expire_and_override(tmp_path):
    store = Store(tmp_path / "rl.sqlite")
    bs = RateLimitBucketStore(store)
    now = int(time())
    bs.update_from_headers(
        "groq",
        "openai/gpt-oss-120b",
        {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "60"},
        now=now,
    )
    ok, reason, wait = bs.can_send("groq", "openai/gpt-oss-120b", now=now + 10)
    assert not ok and reason == "RPM_EXHAUSTED" and wait == 50

    # Expired exhaustion is ignored automatically
    ok2, _, _ = bs.can_send("groq", "openai/gpt-oss-120b", now=now + 61)
    assert ok2

    # Live non-zero header overrides persisted exhausted state immediately
    bs.update_from_headers("groq", "openai/gpt-oss-120b", {"x-ratelimit-remaining-requests": "5"}, now=now + 15)
    ok3, _, _ = bs.can_send("groq", "openai/gpt-oss-120b", now=now + 15)
    assert ok3


def test_dedupe_and_material_change_gate():
    gate = ReviewDedupeGate(ttl_seconds=300)
    now = 1_700_000_000
    assert gate.should_review("INFY", "hashA", now=now) == (True, None)
    assert gate.should_review("INFY", "hashA", now=now + 60) == (False, "UNCHANGED_EVIDENCE_TTL")
    assert gate.should_review("INFY", "hashA", material_change=True, now=now + 65) == (True, None)
    assert gate.should_review("INFY", "hashA", new_verified_filing=True, now=now + 70) == (True, None)
    assert gate.should_review("INFY", "hashB", now=now + 75) == (True, None)
    assert gate.stats()["skip_counts"]["UNCHANGED_EVIDENCE_TTL"] == 1


def test_cheap_pre_ai_checks_skip_only():
    tracker = PreAICheckTracker(calls_per_review=5)
    assert tracker.check(quote_fresh=True, closed_5m_bars=8, has_cached_financials=True) == (True, None)
    assert tracker.check(quote_fresh=False, closed_5m_bars=8, has_cached_financials=True) == (False, "STALE_QUOTE")
    assert tracker.check(quote_fresh=True, closed_5m_bars=3, has_cached_financials=True) == (False, "INSUFFICIENT_5M_BARS")
    assert tracker.check(quote_fresh=True, closed_5m_bars=8, has_cached_financials=False) == (False, "MISSING_CACHED_FINANCIALS")
    assert tracker.check(quote_fresh=True, closed_5m_bars=8, has_cached_financials=True, cost_feasible=False) == (False, "COST_INFEASIBLE")
    assert tracker.check(quote_fresh=True, closed_5m_bars=8, has_cached_financials=True, strategy_authorized=False) == (False, "STRATEGY_NOT_AUTHORIZED")
    assert tracker.stats()["estimated_calls_saved"] == 25


def test_two_wave_replay_equivalence(tmp_path):
    store = Store(tmp_path / "tw.sqlite")
    with store.connect() as conn:
        # 1 BUY (all 5 APPROVE/BUY) -> runs wave 2
        conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES(?,?,?,?,?)",
            ("BUY1", 90, "BUY", json.dumps([
                {"agent": r, "verdict": "BUY"} for r in ("Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review")
            ]), "2026-12-28T10:00:00"),
        )
        # 1 HOLD (Wave 1 rejects) -> skips wave 2, 0 mismatch
        conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES(?,?,?,?,?)",
            ("HLD1", 80, "HOLD", json.dumps([
                {"agent": "Critical Review", "verdict": "HOLD"},
                {"agent": "Momentum", "verdict": "BUY"},
                {"agent": "Quantitative", "verdict": "BUY"},
                {"agent": "Fundamental Research", "verdict": "BUY"},
                {"agent": "News", "verdict": "BUY"},
            ]), "2026-12-28T10:05:00"),
        )
        res = replay_two_wave_decisions(conn, TwoWaveConfig(enabled=True, full_panel_sample_pct=0))
    assert res["outcome_mismatches"] == 0
    assert res["calls_saved"] == 2
    assert res["wave_2_skipped_decisions"] == 1
    assert should_run_wave_2({"Critical Review": "HOLD"}, enabled=False) is True  # default OFF always runs full


def test_drain_restart_marker_resume_vs_crash_and_startup_machine(tmp_path):
    store = Store(tmp_path / "dr.sqlite")
    q = PriorityReviewQueue(store)
    now = int(time())
    authorize(store, SessionSettings(mode="paper", duration="60"), now + 3600, now=now)
    q.enqueue("RELIANCE", is_held_position=True, now=now)
    leased = q.claim("w1", now=now)
    assert leased is not None

    dc = DrainController(deadline_s=90)
    assert dc.begin_drain(store, now=now)["state"] == "DRAINING"
    assert not dc.entries_allowed()
    done = dc.finish_drain(store, queue=q, expected_return_s=120, now=now + 5)
    assert done["state"] == "DRAINED"
    assert done["checkpointed_tasks"] == 1

    # Valid fresh marker resumes session in PAUSED entries state (not INTERRUPTED)
    res = handle_open_session_on_startup(store, max_marker_age_s=600, now=now + 60)
    assert res["action"] == "RESUMED_PAUSED" and res["valid_marker"] is True

    # Without a marker (crash path), open session is marked INTERRUPTED
    res2 = handle_open_session_on_startup(store, max_marker_age_s=600, now=now + 120)
    assert res2["action"] == "INTERRUPTED" and res2["valid_marker"] is False

    # Startup state machine: entries blocked until READY after cool-off
    sm = StartupStateMachine(cooloff_s=180, health_timeout_s=300)
    assert sm.advance(reconcile_ok=False, feeds_ok=False, now=now) == "RECONCILING"
    assert not sm.entries_allowed()
    assert sm.advance(reconcile_ok=True, feeds_ok=False, now=now + 10) == "FEED_WAIT"
    assert not sm.entries_allowed()
    assert sm.advance(reconcile_ok=True, feeds_ok=True, now=now + 20) == "FEED_WAIT"
    assert sm.advance(reconcile_ok=True, feeds_ok=True, now=now + 199) == "FEED_WAIT"
    assert sm.advance(reconcile_ok=True, feeds_ok=True, now=now + 200) == "READY"
    assert sm.entries_allowed()

    # Emergency Stop forces BLOCKED
    assert sm.advance(reconcile_ok=True, feeds_ok=True, emergency_stop=True, now=now + 205) == "BLOCKED"
    assert not sm.entries_allowed()


def test_restart_script_dry_run():
    res = subprocess.run(
        [
            "pwsh", "-NoProfile", "-File", "scripts/graceful_restart.ps1",
            "-DryRun", "-ForceInSession", "-ConfirmPhrase", "I UNDERSTAND RESTARTING DURING SESSION",
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert res.returncode == 0
    assert "DRY RUN" in res.stdout
