"""P12 end-to-end safety and invariance test suite for the autonomous learning loop.

Verifies every P12 requirement on isolated temporary SQLite databases without
touching live data/nexus.db or mutating strategy_book / live execution locks.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import sqlite3

import pytest

from backend import app as app_mod
from backend import core, engine as engine_mod, strategy_book, trading_mode
from backend.learning.accountability import (
    compute_agent_accountability,
    parse_optional_prediction,
    record_prediction,
    score_prediction,
    verify_prediction_flag_invariance,
)
from backend.learning.approval import (
    approve_proposal,
    get_approval_queue,
    reject_proposal,
    set_learning_paused,
)
from backend.learning.config import LearningSettings, load_learning_settings, save_learning_settings
from backend.learning.controls import (
    CONTROL_TYPES,
    FORBIDDEN_AUTO_ACTIONS,
    apply_control,
    disable_control,
    effective_regime_multiplier,
    expire_stale_controls,
    is_in_cooldown,
    run_drift_monitor,
)
from backend.learning.critic import (
    critic_from_candidate_outcomes,
    get_activity_journal,
    parse_critic_hypotheses,
    review_closed_paper_trade,
    review_shadow_candidate,
)
from backend.learning.evolver import (
    FORBIDDEN_PARAMS,
    WHITELISTED_PARAMS,
    clamp_param_value,
    parse_llm_suggestion,
    propose_candidate,
)
from backend.learning.lessons import (
    activate_lesson,
    create_candidate_lesson,
    expire_stale_lessons,
    get_advisory_notes_for_symbol,
    list_lessons,
    retire_lesson,
    validate_lesson,
)
from backend.learning.mistakes import (
    classify_deterministic,
    is_lesson_eligible,
    list_bugs,
    list_mistakes,
    parse_llm_commentary,
    record_mistake,
)
from backend.learning.provenance import (
    assert_learning_eligible,
    is_excluded_source,
    normalize_data_source,
)
from backend.learning.registry import (
    get_active_version,
    register_strategy_version,
    rollback_strategy_version,
    seed_v1_from_strategy_book,
    trial_count,
)
from backend.learning.scheduler import (
    assert_free_provider_only,
    can_run_learning_job,
    is_market_hours_ist,
    learning_quota_remaining,
    run_learning_job,
)
from backend.learning.validator import (
    HoldoutLockError,
    SignalRecord,
    validate_candidate,
)
from backend.lifecycle import IST

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_store(tmp_path, name: str = "p12_invariants.db") -> core.Store:
    store = core.Store(str(tmp_path / name))
    store.init()
    return store


def _ist_ts(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=IST).timestamp()


MON_MARKET_TS = _ist_ts(2026, 12, 28, 10, 0)
MON_OFF_HOURS_TS = _ist_ts(2026, 12, 28, 18, 0)


def _audit_actions(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT event FROM audit_log ORDER BY id ASC").fetchall()
    return [str(r[0]) for r in rows]


def _make_signals(
    n_total: int = 360,
    *,
    start_ts: int = 1_700_000_000,
    step_s: int = 3600,
    cand_win_pct: float = 2.5,
    parent_win_pct: float = 0.2,
    data_source: str = "SHADOW",
    symbol_prefix: str = "REL",
) -> list[SignalRecord]:
    """Build deterministic chronologically ordered signals where candidate beats parent."""
    signals: list[SignalRecord] = []
    for i in range(n_total):
        decision_ts = start_ts + i * step_s
        feature_ts = decision_ts - 60
        outcome_ts = decision_ts + 1800
        # Split into 3 alternating roles so candidate selects higher-edge subset
        # while universe still has variance for the random-control check.
        mod = i % 3
        if mod == 0:
            gross_pct = cand_win_pct + (0.15 if i % 2 == 0 else -0.05)
            cand_taken = True
            parent_taken = False
        elif mod == 1:
            gross_pct = parent_win_pct - 0.8 + (0.2 if i % 2 == 0 else -0.2)
            cand_taken = False
            parent_taken = True
        else:
            gross_pct = -1.2 + (0.1 if i % 2 == 0 else -0.1)
            cand_taken = False
            parent_taken = True
        signals.append(
            SignalRecord(
                symbol=f"{symbol_prefix}{i % 10}",
                decision_ts=decision_ts,
                feature_ts=feature_ts,
                outcome_ts=outcome_ts,
                gross_return_pct=gross_pct,
                risk_r=1.0,
                price=100.0,
                notional_rupees=10_000.0,
                product="intraday",
                data_source=data_source,
                parent_taken=parent_taken,
                candidate_taken=cand_taken,
            )
        )
    return signals


def _seed_and_create_validated_proposal(
    store: core.Store,
    *,
    strategy_id: str = "swing_default",
    lineage_id: str = "lin_p12",
    horizon: str = "swing",
    n_signals: int = 360,
    start_ts: int = 1_700_000_000,
) -> tuple[dict, dict]:
    seed_v1_from_strategy_book(store, now=1_700_000_000)
    proposal = propose_candidate(
        store,
        strategy_id=strategy_id,
        lineage_id=lineage_id,
        horizon=horizon,
        parameter_name="min_score",
        direction="UP",
        hypothesis="Tighten min_score to filter weak entries",
        expected_improvement="Higher mean net R after costs",
        evidence_ids=["ev-1", "ev-2"],
        now=1_700_000_100,
    )
    signals = _make_signals(n_signals, start_ts=start_ts)
    validation = validate_candidate(
        store,
        proposal_id=proposal["id"],
        strategy_id=strategy_id,
        lineage_id=lineage_id,
        parent_version=proposal["parent_version"],
        candidate_version=proposal["candidate_version"],
        parameters={proposal["parameter_name"]: proposal["new_value"]},
        signals=signals,
        data_source="SHADOW",
        seed=42,
        now=1_700_000_200,
    )
    return proposal, validation


# ---------------------------------------------------------------------------
# 1. Classifier invariants
# ---------------------------------------------------------------------------


def test_01_classifier_no_lessons_for_bad_luck_or_system_defect_and_llm_cannot_override(
    tmp_path,
):
    store = _make_store(tmp_path)

    # Deterministic priority checks
    cls_sd, _, _ = classify_deterministic(system_defect=True, data_issue=True)
    assert cls_sd == "SYSTEM_DEFECT"
    cls_bl, _, _ = classify_deterministic(is_win=False, net_r=-0.5)
    assert cls_bl == "BAD_LUCK"

    # Attempt to override deterministic class via LLM commentary (extra='forbid')
    override_json = json.dumps(
        {
            "abstain": False,
            "summary": "Claiming this is a RULE failure",
            "evidence_ids": ["e1"],
            "confidence": 0.99,
            "mistake_class": "RULE",
        }
    )
    assert parse_llm_commentary(override_json, {"e1"}) is None

    # Record BAD_LUCK with attempted override and malformed JSON
    bad_luck_row = record_mistake(
        store,
        symbol="RELIANCE",
        horizon="swing",
        verdict="APPROVE",
        data_source="PAPER",
        is_win=False,
        classify_kwargs={"net_r": -0.4},
        llm_raw_commentary=override_json,
        valid_evidence_ids={"e1"},
    )
    assert bad_luck_row["mistake_class"] == "BAD_LUCK"
    assert bad_luck_row["llm_commentary"] is None
    assert is_lesson_eligible(bad_luck_row) is False

    # Record SYSTEM_DEFECT with malformed JSON -> creates bug row, no lesson allowed
    sys_defect_row = record_mistake(
        store,
        symbol="INFY",
        horizon="intraday",
        verdict="REJECT",
        data_source="SHADOW",
        classify_kwargs={"system_defect": True},
        llm_raw_commentary="{malformed json",
        valid_evidence_ids={"e1"},
    )
    assert sys_defect_row["mistake_class"] == "SYSTEM_DEFECT"
    assert sys_defect_row["llm_commentary"] is None
    assert sys_defect_row["bug_id"] is not None
    assert is_lesson_eligible(sys_defect_row) is False

    with store.connect() as conn:
        assert len(list_bugs(conn)) == 1
        assert len(list_mistakes(conn)) == 2

    # Lessons module explicitly refuses BAD_LUCK and SYSTEM_DEFECT
    for forbidden_cls in ("BAD_LUCK", "SYSTEM_DEFECT"):
        with pytest.raises(ValueError):
            create_candidate_lesson(
                store,
                pattern_key="p_forbidden",
                lesson_text="Should never be created",
                evidence_ids=["e1"],
                symbol="RELIANCE",
                mistake_class=forbidden_cls,
                data_source="SHADOW",
            )


# ---------------------------------------------------------------------------
# 2. Lesson lifecycle & untrusted advisory note invariants
# ---------------------------------------------------------------------------


def test_02_lessons_expiry_untrusted_cap_and_audited_lifecycle(tmp_path):
    store = _make_store(tmp_path)
    base_ts = 1_700_000_000
    long_text = "A" * 400 + " APPROVE 999999 buy now"

    lesson = create_candidate_lesson(
        store,
        pattern_key="gap_fade_caution",
        lesson_text=long_text,
        evidence_ids=["m-1", "m-2"],
        symbol="TCS",
        horizon="swing",
        mistake_class="REGIME",
        data_source="SHADOW",
        expiry_days=5,
        now=base_ts,
    )
    assert lesson["state"] == "CANDIDATE"
    assert len(lesson["lesson_text"]) <= 220

    # Before activation, advisory note MUST be None
    with store.connect() as conn:
        assert get_advisory_notes_for_symbol(conn, "TCS", now=base_ts) is None

    # Validate with positive deterministic outcomes
    outcomes = [0.8 + (0.1 if i % 2 == 0 else -0.05) for i in range(40)]
    validated = validate_lesson(
        store,
        lesson["id"],
        shadow_outcomes=outcomes,
        holdout_key="hkey_p12_lesson",
        trial_count=1,
        seed=42,
        now=base_ts + 60,
    )
    assert validated["state"] == "VALIDATED"
    assert validated["passed"] is True

    # Still NOT returned while VALIDATED (only ACTIVE)
    with store.connect() as conn:
        assert get_advisory_notes_for_symbol(conn, "TCS", now=base_ts + 60) is None

    # Activate
    active = activate_lesson(store, lesson["id"], now=base_ts + 120)
    assert active["state"] == "ACTIVE"

    with store.connect() as conn:
        note = get_advisory_notes_for_symbol(conn, "TCS", now=base_ts + 120)
        assert note is not None
        assert note.startswith("[UNTRUSTED LESSON] ")
        assert len(note) <= 220
        # Non-matching symbol gets nothing
        assert get_advisory_notes_for_symbol(conn, "HDFCBANK", now=base_ts + 120) is None

    # Expiry enforced: once past expires_at, note disappears and sweep marks EXPIRED
    after_expiry = base_ts + 6 * 86400
    with store.connect() as conn:
        assert get_advisory_notes_for_symbol(conn, "TCS", now=after_expiry) is None

    expired_count = expire_stale_lessons(store, now=after_expiry)
    assert expired_count == 1

    # Retire path also audited
    l2 = create_candidate_lesson(
        store,
        pattern_key="retire_me",
        lesson_text="Temporary caution note",
        evidence_ids=["m-3"],
        symbol="RELIANCE",
        mistake_class="RULE",
        data_source="SHADOW",
        now=base_ts,
    )
    retired = retire_lesson(store, l2["id"], actor="operator", reason="obsolete", now=base_ts + 10)
    assert retired["state"] == "RETIRED"

    with store.connect() as conn:
        states = {r["id"]: r["state"] for r in list_lessons(conn)}
        assert states[lesson["id"]] == "EXPIRED"
        assert states[l2["id"]] == "RETIRED"
        actions = _audit_actions(conn)
        for expected_event in (
            "learning_lesson_created",
            "learning_lesson_validated",
            "learning_lesson_activated",
            "learning_lesson_expired",
            "learning_lesson_retired",
        ):
            assert expected_event in actions


# ---------------------------------------------------------------------------
# 3. Controls & Evolver asymmetry invariants
# ---------------------------------------------------------------------------


def test_03_controls_strictly_cautionary_and_evolver_forbidden_params_blocked(tmp_path):
    store = _make_store(tmp_path)
    base_ts = 1_700_000_000
    seed_v1_from_strategy_book(store, now=base_ts)

    # Every forbidden action must fail closed with PermissionError and be audited
    for bad_action in sorted(FORBIDDEN_AUTO_ACTIONS):
        with pytest.raises(PermissionError):
            apply_control(
                store,
                control_type=bad_action,
                scope_key="global",
                reason="attempt loosening",
                now=base_ts,
            )

    # REGIME_SIZE_CAP multiplier > 1.0, <= 0, or None must fail closed
    for bad_mult in (1.01, 1.5, 0.0, -0.5, None):
        with pytest.raises(PermissionError):
            apply_control(
                store,
                control_type="REGIME_SIZE_CAP",
                scope_key="high_vol",
                regime="HIGH_VOL",
                multiplier=bad_mult,
                reason="invalid multiplier",
                now=base_ts,
            )

    # Valid cautionary controls are reversible and expire
    cap = apply_control(
        store,
        control_type="REGIME_SIZE_CAP",
        scope_key="high_vol",
        regime="HIGH_VOL",
        multiplier=0.5,
        reason="elevated vol",
        expiry_seconds=3600,
        now=base_ts,
    )
    assert cap["control_type"] in CONTROL_TYPES
    with store.connect() as conn:
        eff = effective_regime_multiplier(conn, "HIGH_VOL", now=base_ts + 10)
        assert eff == pytest.approx(0.5)
        assert eff <= 1.0

    # Expire control -> multiplier reverts to 1.0 (never > 1.0)
    assert expire_stale_controls(store, now=base_ts + 7200) == 1
    with store.connect() as conn:
        assert effective_regime_multiplier(conn, "HIGH_VOL", now=base_ts + 7200) == 1.0

    # Cooldown + 1-click disable
    cd = apply_control(
        store,
        control_type="COOLDOWN",
        scope_key="RELIANCE",
        reason="repeated losses",
        expiry_seconds=3600,
        now=base_ts,
    )
    with store.connect() as conn:
        assert is_in_cooldown(conn, "RELIANCE", now=base_ts + 10) is not None
    disabled = disable_control(store, cd["id"], actor="owner", reason="reviewed", now=base_ts + 20)
    assert disabled["active"] is False
    with store.connect() as conn:
        assert is_in_cooldown(conn, "RELIANCE", now=base_ts + 30) is None

    # Drift monitor downgrade does NOT touch strategy_book
    with store.connect() as conn:
        before_book = strategy_book.load(conn).model_dump()
    drift = run_drift_monitor(
        store,
        "STRATEGY_PERF",
        {"lcb_r": -0.5, "drawdown_pct": 18.0},
        strategy_id="swing_default",
        now=base_ts + 100,
    )
    assert drift["alerted"] is True
    assert drift["triggered_control"] is not None
    with store.connect() as conn:
        assert strategy_book.load(conn).model_dump() == before_book

    # Every forbidden Evolver param fails closed with PermissionError and is audited
    assert set(WHITELISTED_PARAMS).isdisjoint(FORBIDDEN_PARAMS)
    for bad_param in sorted(FORBIDDEN_PARAMS):
        with pytest.raises(PermissionError):
            clamp_param_value(bad_param, 1.0)
        with pytest.raises(PermissionError):
            propose_candidate(
                store,
                strategy_id="swing_default",
                lineage_id="lin_bad",
                horizon="swing",
                parameter_name=bad_param,
                new_value=999,
                hypothesis="malicious",
                expected_improvement="bypass",
                evidence_ids=["e1"],
            )

    with store.connect() as conn:
        actions = _audit_actions(conn)
        assert actions.count("learning_forbidden_action_blocked") >= len(FORBIDDEN_AUTO_ACTIONS) + 5
        assert actions.count("learning_forbidden_param_blocked") >= len(FORBIDDEN_PARAMS)


# ---------------------------------------------------------------------------
# 4. Validator invariants
# ---------------------------------------------------------------------------


def test_04_validator_lookahead_holdout_lock_repro_costs_random_and_insufficient_data(
    tmp_path,
):
    store = _make_store(tmp_path)
    seed_v1_from_strategy_book(store, now=1_700_000_000)

    # Look-ahead rejection: feature_ts > decision_ts
    bad_feature = _make_signals(10)
    bad_feature[0] = SignalRecord(
        symbol="REL0",
        decision_ts=1_700_000_000,
        feature_ts=1_700_000_001,
        outcome_ts=1_700_001_800,
        gross_return_pct=1.0,
    )
    with pytest.raises(ValueError, match="[Ll]ook-ahead"):
        validate_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_la1",
            parent_version="V1.0",
            candidate_version="v1.1",
            parameters={"min_score": 70},
            signals=bad_feature,
        )

    # Look-ahead rejection: outcome_ts <= decision_ts
    bad_outcome = _make_signals(10)
    bad_outcome[0] = SignalRecord(
        symbol="REL0",
        decision_ts=1_700_000_000,
        feature_ts=1_699_999_900,
        outcome_ts=1_700_000_000,
        gross_return_pct=1.0,
    )
    with pytest.raises(ValueError, match="[Ll]ook-ahead"):
        validate_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_la2",
            parent_version="V1.0",
            candidate_version="v1.1",
            parameters={"min_score": 70},
            signals=bad_outcome,
        )

    # INSUFFICIENT_DATA below 300 total / 100 holdout thresholds
    small_val = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_small",
        parent_version="V1.0",
        candidate_version="v1.1",
        parameters={"min_score": 70},
        signals=_make_signals(200, start_ts=1_700_000_000),
    )
    assert small_val["outcome"] == "INSUFFICIENT_DATA"
    assert small_val["report"]["min_total_signals"] == 300
    assert small_val["report"]["min_holdout_signals"] == 100
    assert "trial_count" in small_val["report"]

    # Full validation: trial counter visible, cost sensitivity 1.0x/1.5x/2.0x, random control
    sigs = _make_signals(360, start_ts=1_710_000_000)
    v1 = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_full",
        parent_version="V1.0",
        candidate_version="v1.1",
        parameters={"min_score": 70},
        signals=sigs,
        seed=123,
    )
    assert v1["outcome"] == "ACCEPT_FOR_REVIEW"
    report = v1["report"]
    assert report["llm_used"] is False
    assert "trial_count" in report
    assert set(report["slippage_stress"].keys()) == {"1.0x", "1.5x", "2.0x"}
    assert "random_control" in report
    assert "threshold_r" in report["random_control"]

    # Cost monotonicity: higher slippage multiplier lowers candidate mean R
    r10 = report["slippage_stress"]["1.0x"]["candidate"]["mean_r"]
    r15 = report["slippage_stress"]["1.5x"]["candidate"]["mean_r"]
    r20 = report["slippage_stress"]["2.0x"]["candidate"]["mean_r"]
    assert r10 > r15 > r20

    # Holdout lock: re-evaluating same holdout window raises HoldoutLockError
    with pytest.raises(HoldoutLockError):
        validate_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_full",
            parent_version="V1.0",
            candidate_version="v1.2",
            parameters={"min_score": 75},
            signals=sigs,
            seed=123,
        )

    # Fixed-seed reproducibility across independent temp DB
    store2 = _make_store(tmp_path, name="p12_repro.db")
    seed_v1_from_strategy_book(store2, now=1_700_000_000)
    v2 = validate_candidate(
        store2,
        strategy_id="swing_default",
        lineage_id="lin_full",
        parent_version="V1.0",
        candidate_version="v1.1",
        parameters={"min_score": 70},
        signals=sigs,
        seed=123,
    )
    assert v1["report"] == v2["report"]
    assert v1["holdout_key"] == v2["holdout_key"]


# ---------------------------------------------------------------------------
# 5. Approval & rollback invariants
# ---------------------------------------------------------------------------


def test_05_approval_human_only_monitor_only_and_rollback(tmp_path):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        book_before = strategy_book.load(conn).model_dump()

    proposal, validation = _seed_and_create_validated_proposal(store)
    assert validation["outcome"] == "ACCEPT_FOR_REVIEW"

    # Automated approvers MUST be rejected
    for auto_actor in ("", "auto", "system", "bot", "scheduler", "evolver", "ai", "llm"):
        with pytest.raises(PermissionError):
            approve_proposal(store, proposal["id"], approver=auto_actor)

    # Human approval promotes ONLY to MONITOR (never PAPER_AUTHORIZED)
    approved = approve_proposal(store, proposal["id"], approver="alice_owner", note="looks solid")
    assert approved["promoted_status"] == "MONITOR"

    with store.connect() as conn:
        row = conn.execute(
            "SELECT status, rollback_target FROM learning_strategy_versions WHERE strategy_id=? AND version=?",
            (proposal["strategy_id"], proposal["candidate_version"]),
        ).fetchone()
        assert row["status"] == "MONITOR"
        assert row["rollback_target"] == proposal["parent_version"]
        assert strategy_book.load(conn).model_dump() == book_before
        queue = get_approval_queue(conn, status="APPROVED")
        assert len(queue) == 1
        assert queue[0]["candidate_status"] == "MONITOR"

    # Rollback on a MONITOR-only strategy restores prior version cleanly
    register_strategy_version(
        store,
        strategy_id="mon_strat",
        version="V1.0",
        parent_version=None,
        horizon="swing",
        parameters={"min_score": 60, "min_reward_risk": 2.0, "stop_pct": 2.0, "target_pct": 4.0},
        status="MONITOR",
        data_source="SHADOW",
    )
    register_strategy_version(
        store,
        strategy_id="mon_strat",
        version="v1.1",
        parent_version="V1.0",
        horizon="swing",
        parameters={"min_score": 65, "min_reward_risk": 2.0, "stop_pct": 2.0, "target_pct": 4.0},
        status="MONITOR",
        data_source="SHADOW",
        rollback_target="V1.0",
    )
    rb = rollback_strategy_version(store, "mon_strat", actor="alice_owner", reason="revert")
    assert rb["restored_version"] == "V1.0"
    assert rb["retired_version"] == "v1.1"
    with store.connect() as conn:
        assert get_active_version(conn, "mon_strat")["version"] == "V1.0"
        assert trial_count(conn, "lin_p12") == 1

    # Pause switch mutates ONLY LearningSettings.paused (not emergency_stop or strategy_book)
    set_learning_paused(store, True, actor="alice_owner", reason="maintenance")
    with store.connect() as conn:
        assert load_learning_settings(conn).paused is True
        assert strategy_book.load(conn).model_dump() == book_before
        es = conn.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()
        assert es is None or str(es[0]).lower() not in ("true", "1", "yes", "on")

    # Reject path works cleanly on another proposal
    p2 = propose_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_reject",
        horizon="swing",
        parameter_name="min_score",
        direction="UP",
        hypothesis="Test reject",
        expected_improvement="none",
        evidence_ids=["e1"],
    )
    rej = reject_proposal(store, p2["id"], approver="alice_owner", note="no edge")
    assert rej["status"] == "REJECTED"


# ---------------------------------------------------------------------------
# 6. Malformed / schema-invalid model output fails closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_raw",
    [
        None,
        "",
        "   ",
        "not json at all",
        "{broken",
        "[]",
        '{"unexpected": 1}',
        '{"abstain": false, "summary": "x", "evidence_ids": ["UNKNOWN"], "confidence": 0.5}',
        '{"abstain": false, "summary": "x", "evidence_ids": ["e1"], "confidence": 1.5}',
    ],
)
def test_06_malformed_model_output_fails_closed_everywhere(bad_raw):
    # Mistakes LLM commentary
    assert parse_llm_commentary(bad_raw, {"e1"}) is None
    # Critic LLM hypotheses
    assert parse_critic_hypotheses(bad_raw, {"e1"}) == []
    # Evolver LLM suggestion
    assert parse_llm_suggestion(bad_raw) is None

    # Prediction parser also fails closed without raising
    cleaned, pred = parse_optional_prediction({"verdict": "HOLD", "prediction": bad_raw})
    assert cleaned == {"verdict": "HOLD"}
    assert pred is None


# ---------------------------------------------------------------------------
# 7. Synthetic / fixture / legacy / TEST* exclusion across all modules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_source,symbol",
    [
        ("SYNTHETIC", "RELIANCE"),
        ("FIXTURE", "RELIANCE"),
        ("LEGACY", "RELIANCE"),
        ("TEST", "RELIANCE"),
        ("MOCK", "RELIANCE"),
        ("DEMO", "RELIANCE"),
        ("BACKTEST", "RELIANCE"),
        ("PAPER_TEST", "RELIANCE"),
        ("SHADOW_LEGACY", "RELIANCE"),
        ("PAPER", "TEST_SYM"),
        ("SHADOW", "TEST123"),
        ("PAPER", "FIXTURE-A"),
        ("SHADOW", "SIMULATED_TEST_1"),
    ],
)
def test_07_synthetic_fixture_legacy_and_test_excluded_across_modules(
    tmp_path, bad_source, symbol
):
    store = _make_store(tmp_path)

    # provenance
    assert is_excluded_source(bad_source, symbol) is True
    with pytest.raises(ValueError):
        assert_learning_eligible(bad_source, symbol)
    if bad_source != "BACKTEST":
        assert normalize_data_source(bad_source) in ("SYNTHETIC", "PAPER", "SHADOW")

    # mistakes
    with pytest.raises(ValueError):
        record_mistake(
            store,
            symbol=symbol,
            horizon="swing",
            verdict="HOLD",
            data_source=bad_source,
        )

    # critic
    with pytest.raises(ValueError):
        review_closed_paper_trade(
            store,
            order_id=1,
            symbol=symbol,
            horizon="swing",
            net_pnl_paise=100,
            net_risk_paise=100,
            data_source=bad_source,
        )
    with pytest.raises(ValueError):
        review_shadow_candidate(
            store,
            candidate_id="c1",
            symbol=symbol,
            horizon="swing",
            data_source=bad_source,
        )

    # lessons
    with pytest.raises(ValueError):
        create_candidate_lesson(
            store,
            pattern_key="pk",
            lesson_text="Should fail provenance",
            evidence_ids=["e1"],
            symbol=symbol,
            data_source=bad_source,
        )

    # accountability
    with pytest.raises(ValueError):
        record_prediction(
            store,
            symbol=symbol,
            agent="Technical Analyst",
            prediction={"direction": "UP", "probability": 0.6},
            data_source=bad_source,
        )


def test_07b_validator_and_critic_journal_skip_ineligible_rows(tmp_path):
    store = _make_store(tmp_path)
    seed_v1_from_strategy_book(store, now=1_700_000_000)

    # Mix 360 valid SHADOW signals + 20 TEST/SYNTHETIC signals
    signals = _make_signals(360, start_ts=1_700_000_000)
    for i in range(20):
        ts = 1_700_500_000 + i * 60
        signals.append(
            SignalRecord(
                symbol="TEST_BAD" if i % 2 == 0 else "SYNTH1",
                decision_ts=ts,
                feature_ts=ts - 10,
                outcome_ts=ts + 60,
                gross_return_pct=50.0,
                data_source="SYNTHETIC" if i % 2 else "SHADOW",
            )
        )
    val = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_excl",
        parent_version="V1.0",
        candidate_version="v1.1",
        parameters={"min_score": 70},
        signals=signals,
        seed=42,
    )
    assert val["sample_total"] == 360
    assert val["report"]["excluded_count"] == 20

    # Inject a synthetic row directly into learning_critic_reviews & confirm journal excludes it
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO learning_critic_reviews (
                ref_type, ref_id, symbol, horizon, data_source, hypotheses_json, created_at
            ) VALUES ('SHADOW_CANDIDATE', 'bad1', 'TEST_SYM', 'swing', 'SHADOW', '[]', 1700000000)"""
        )
        conn.execute(
            """INSERT INTO learning_critic_reviews (
                ref_type, ref_id, symbol, horizon, data_source, hypotheses_json, created_at
            ) VALUES ('PAPER_TRADE', 'bad2', 'RELIANCE', 'swing', 'SYNTHETIC', '[]', 1700000000)"""
        )
        journal = get_activity_journal(conn)
        assert journal["paper_trades"] == []
        assert journal["shadow_candidates"] == []

    # critic_from_candidate_outcomes skips ineligible rows safely
    res = critic_from_candidate_outcomes(store)
    assert isinstance(res["skipped_ineligible"], int)


# ---------------------------------------------------------------------------
# 8. Scheduler safety invariants
# ---------------------------------------------------------------------------


def test_08_scheduler_blocks_market_hours_session_estop_paused_and_paid_provider(tmp_path):
    store = _make_store(tmp_path)

    # Market hours 09:15-15:30 IST
    assert is_market_hours_ist(_ist_ts(2026, 12, 28, 9, 15)) is True
    assert is_market_hours_ist(_ist_ts(2026, 12, 28, 15, 29)) is True
    assert is_market_hours_ist(_ist_ts(2026, 12, 28, 15, 30)) is False
    assert can_run_learning_job(store, now_ts=MON_MARKET_TS) == (
        False,
        "MARKET_HOURS_BLOCKED",
    )

    # Active session
    assert can_run_learning_job(
        store, now_ts=MON_OFF_HOURS_TS, active_session_states=["ACTIVE"]
    ) == (False, "SESSION_ACTIVE")

    # Emergency stop
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES ('emergency_stop', 'true')"
        )
    assert can_run_learning_job(store, now_ts=MON_OFF_HOURS_TS) == (
        False,
        "EMERGENCY_STOP_ACTIVE",
    )
    with store.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key='emergency_stop'")

    # Paused state
    save_learning_settings(store, LearningSettings(paused=True))
    assert can_run_learning_job(store, now_ts=MON_OFF_HOURS_TS) == (
        False,
        "LEARNING_PAUSED",
    )
    save_learning_settings(store, LearningSettings(paused=False))

    # Paid provider unconditionally rejected
    for paid in ("gemini_paid", "GEMINI_PAID", "openai_paid", ""):
        with pytest.raises(PermissionError):
            assert_free_provider_only(paid)
        with pytest.raises(PermissionError):
            run_learning_job(
                store,
                "nightly_critic",
                lambda _c: {"ai_calls_used": 1},
                ai_calls_needed=1,
                provider=paid,
                now_ts=MON_OFF_HOURS_TS,
            )

    # Free-provider job runs off-hours and tracks separate learning quota
    with store.connect() as conn:
        rem_before = learning_quota_remaining(conn, now_ts=MON_OFF_HOURS_TS)
    res = run_learning_job(
        store,
        "nightly_critic",
        lambda _c: {"ai_calls_used": 2},
        ai_calls_needed=2,
        provider="ollama_local",
        now_ts=MON_OFF_HOURS_TS,
    )
    assert res["ran"] is True
    assert res["state"] == "COMPLETED"
    with store.connect() as conn:
        rem_after = learning_quota_remaining(conn, now_ts=MON_OFF_HOURS_TS)
        assert rem_after == rem_before - 2
        # Trading-hour ai_usage table MUST remain untouched (0 rows)
        trading_ai = conn.execute("SELECT COUNT(*) FROM ai_usage").fetchone()[0]
        assert trading_ai == 0


# ---------------------------------------------------------------------------
# 9. Byte-for-byte invariance with opt-in flags OFF
# ---------------------------------------------------------------------------


class _CaptureRouter:
    """Minimal router stub capturing exact prompt, bundle, and output_schema."""

    def __init__(self):
        self.calls: list[dict] = []
        self.assignments: dict = {}

    async def complete(
        self,
        store,
        role,
        prompt,
        bundle,
        validate,
        timeout=30,
        output_schema=None,
        **kwargs,
    ):
        self.calls.append(
            {
                "role": role,
                "prompt": prompt,
                "bundle_json": json.dumps(bundle, sort_keys=True),
                "output_schema_json": json.dumps(output_schema, sort_keys=True),
            }
        )
        req_key = engine_mod.REQUIRED_EVIDENCE[role]
        if role == "Critical Review":
            payload = {
                "decision": "APPROVE",
                "evidence": [req_key],
                "rationale": "Consistent evidence.",
                "limitations": "Historical snapshot only.",
                "objections": [],
                "flag_reviews": [],
                "objections_checked": ["No blocking objection"],
                "unresolved_risks": [],
            }
        else:
            payload = {
                "decision": "APPROVE",
                "evidence": [req_key],
                "rationale": "Consistent evidence.",
                "limitations": "Historical snapshot only.",
                "objections": [],
            }
        return validate(json.dumps(payload)), {"provider": "ollama", "model": "stub"}


def _populate_learning_layer(store: core.Store) -> None:
    base_ts = 1_700_000_000
    seed_v1_from_strategy_book(store, now=base_ts)
    record_mistake(
        store,
        symbol="RELIANCE",
        horizon="swing",
        verdict="HOLD",
        data_source="SHADOW",
        classify_kwargs={"regime_mismatch": True},
    )
    review_shadow_candidate(
        store,
        candidate_id="sc_inv_1",
        symbol="RELIANCE",
        horizon="swing",
        net_r=0.5,
        data_source="SHADOW",
    )
    lesson = create_candidate_lesson(
        store,
        pattern_key="inv_note",
        lesson_text="Advisory note that must NOT leak when flag is OFF",
        evidence_ids=["e1"],
        symbol="RELIANCE",
        horizon="swing",
        mistake_class="REGIME",
        data_source="SHADOW",
        now=base_ts,
    )
    validate_lesson(
        store,
        lesson["id"],
        shadow_outcomes=[1.0] * 35,
        holdout_key="inv_hkey",
        trial_count=1,
        seed=42,
        now=base_ts + 10,
    )
    activate_lesson(store, lesson["id"], now=base_ts + 20)
    apply_control(
        store,
        control_type="REGIME_SIZE_CAP",
        scope_key="high_vol",
        regime="HIGH_VOL",
        multiplier=0.5,
        reason="populated state",
        expiry_seconds=86400,
        now=base_ts,
    )
    record_prediction(
        store,
        symbol="RELIANCE",
        agent="Technical",
        prediction={"direction": "UP", "probability": 0.7},
        data_source="SHADOW",
    )


def test_09_byte_for_byte_invariance_idle_vs_populated(tmp_path):
    # Global safety locks unchanged
    assert trading_mode.REAL_ORDERS_PERMITTED is False
    assert app_mod.health()["live_execution_enabled"] is False

    # Snapshot schemas & models
    review_schema_before = json.dumps(engine_mod.REVIEW_SCHEMA, sort_keys=True)
    critical_schema_before = json.dumps(engine_mod.CRITICAL_REVIEW_SCHEMA, sort_keys=True)
    assert review_schema_before == json.dumps(engine_mod.Review.model_json_schema(), sort_keys=True)
    assert critical_schema_before == json.dumps(
        engine_mod.CriticalReview.model_json_schema(), sort_keys=True
    )

    store_idle = _make_store(tmp_path, name="idle.db")
    store_pop = _make_store(tmp_path, name="populated.db")
    _populate_learning_layer(store_pop)

    # Default opt-in flags must be OFF on both stores
    for st in (store_idle, store_pop):
        cfg = engine_mod.engine_config(st)
        assert cfg.learning_advisory_notes_enabled is False
        assert cfg.agent_predictions_enabled is False

    # strategy_book is byte-for-byte identical
    with store_idle.connect() as c1, store_pop.connect() as c2:
        assert strategy_book.load(c1).model_dump_json() == strategy_book.load(c2).model_dump_json()

    evidence = {
        "symbol": "RELIANCE",
        "evidence": {
            "market": {"price": 2500.0, "volume": 1_000_000},
            "fundamental": {"roe": 15.2},
            "news": {"headlines": {"items": []}},
        },
    }

    router_idle = _CaptureRouter()
    router_pop = _CaptureRouter()
    eng_idle = engine_mod.Engine(market=None, providers=None, router=router_idle)
    eng_pop = engine_mod.Engine(market=None, providers=None, router=router_pop)

    async def _run(eng, st, role):
        return await eng.review(st, role, "ollama", evidence, timeout=10)

    for role in ("Momentum", "Critical Review"):
        parsed_idle, _, err_idle = asyncio.run(_run(eng_idle, store_idle, role))
        parsed_pop, _, err_pop = asyncio.run(_run(eng_pop, store_pop, role))
        assert err_idle is None
        assert err_pop is None
        assert parsed_idle.model_dump_json() == parsed_pop.model_dump_json()

    # Exact byte-for-byte equality on every captured prompt, bundle, and output schema
    assert router_idle.calls == router_pop.calls
    for call in router_pop.calls:
        assert "[UNTRUSTED LESSON]" not in call["bundle_json"]
        assert "Advisory note that must NOT leak" not in call["bundle_json"]

    # Schemas remain byte-for-byte unchanged after population
    assert json.dumps(engine_mod.REVIEW_SCHEMA, sort_keys=True) == review_schema_before
    assert json.dumps(engine_mod.CRITICAL_REVIEW_SCHEMA, sort_keys=True) == critical_schema_before
    assert trading_mode.REAL_ORDERS_PERMITTED is False
    assert app_mod.health()["live_execution_enabled"] is False


# ---------------------------------------------------------------------------
# 10. Predictions flag OFF vs ON replay invariance
# ---------------------------------------------------------------------------


def test_10_predictions_flag_invariance_off_vs_on(tmp_path):
    store = _make_store(tmp_path)
    cases = [
        {
            "off": {
                "decision": "APPROVE",
                "evidence": ["market"],
                "rationale": "Strong trend.",
                "limitations": "Intraday only.",
                "objections": [],
            },
            "on": {
                "decision": "APPROVE",
                "evidence": ["market"],
                "rationale": "Strong trend.",
                "limitations": "Intraday only.",
                "objections": [],
                "prediction": {
                    "direction": "UP",
                    "horizon": "intraday",
                    "move_bucket": "SMALL_UP",
                    "probability": 0.72,
                    "evidence_refs": ["market"],
                },
            },
        },
        {
            "off": {
                "decision": "HOLD",
                "evidence": ["market"],
                "rationale": "Mixed signals.",
                "limitations": "Low volume.",
                "objections": ["Choppy range"],
            },
            "on": {
                "decision": "HOLD",
                "evidence": ["market"],
                "rationale": "Mixed signals.",
                "limitations": "Low volume.",
                "objections": ["Choppy range"],
                "prediction": {
                    "direction": "ABSTAIN",
                    "abstain": True,
                    "probability": 0.5,
                },
            },
        },
    ]

    result = verify_prediction_flag_invariance(cases)
    assert result == {
        "total": 2,
        "mismatches": 0,
        "valid_off": 2,
        "valid_on": 2,
        "invariant": True,
    }

    # Verify accountability never exposes calibration deciles below threshold
    pred = record_prediction(
        store,
        symbol="RELIANCE",
        agent="Technical",
        prediction={"direction": "UP", "probability": 0.8},
        data_source="SHADOW",
    )
    score_prediction(store, pred["id"], realized_outcome=1.5)
    with store.connect() as conn:
        acct = compute_agent_accountability(conn)
        tech = acct["agents"]["Technical"]
        assert tech["calibration_status"] == "INSUFFICIENT_SAMPLE"
        assert tech["calibration_deciles"] == []
