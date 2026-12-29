"""Unit tests for P7 — Deterministic Candidate Validator (NO LLM)."""

from __future__ import annotations

import pytest

from backend import core, strategy_book
from backend.learning.evolver import propose_candidate
from backend.learning.registry import seed_v1_from_strategy_book
from backend.learning.validator import (
    BEAT_PARENT_FORMULA,
    HoldoutLockError,
    SignalRecord,
    block_bootstrap_ci,
    check_no_lookahead,
    list_validations,
    random_control_percentile,
    round_trip_cost_r,
    validate_candidate,
)


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_validator.db"))
    store.init()
    strategy_book.authorize(store, "swing", min_score=70, stop_pct=4.0, target_pct=10.0)
    seed_v1_from_strategy_book(store, now=1700000000)
    return store


def _make_strong_signals(n: int = 350, *, start_ts: int = 1700000000) -> list[dict]:
    """Build deterministic SHADOW signals where candidate strongly outperforms parent."""
    signals: list[dict] = []
    for i in range(n):
        decision_ts = start_ts + i * 3600
        # Candidate selectively captures high-return winners and skips losers.
        is_winner = (i % 3 != 0)
        gross_ret = 2.4 + (i % 5) * 0.15 if is_winner else -1.6
        signals.append(
            {
                "symbol": "INFY" if i % 2 == 0 else "TCS",
                "decision_ts": decision_ts,
                "feature_ts": decision_ts - 60,
                "outcome_ts": decision_ts + 1800,
                "gross_return_pct": gross_ret,
                "risk_r": 1.0,
                "price": 1500.0,
                "notional_rupees": 2500.0,
                "product": "intraday",
                "data_source": "SHADOW",
                "parent_taken": True,
                "candidate_taken": is_winner,
            }
        )
    return signals


def test_lookahead_guard_rejects_future_features_and_early_outcomes():
    good = [
        SignalRecord(
            symbol="RELIANCE",
            decision_ts=1000,
            feature_ts=999,
            outcome_ts=1001,
            gross_return_pct=1.0,
        )
    ]
    check_no_lookahead(good)

    with pytest.raises(ValueError, match="feature_ts"):
        check_no_lookahead(
            [
                {
                    "symbol": "RELIANCE",
                    "decision_ts": 1000,
                    "feature_ts": 1001,
                    "outcome_ts": 2000,
                    "gross_return_pct": 1.0,
                }
            ]
        )

    with pytest.raises(ValueError, match="outcome_ts"):
        check_no_lookahead(
            [
                {
                    "symbol": "RELIANCE",
                    "decision_ts": 1000,
                    "feature_ts": 900,
                    "outcome_ts": 1000,
                    "gross_return_pct": 1.0,
                }
            ]
        )


def test_holdout_lock_blocks_reuse_and_allows_later_period(tmp_path):
    store = _make_store(tmp_path)
    signals = _make_strong_signals(350)

    first = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_lock",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=signals,
        data_source="SHADOW",
        seed=42,
    )
    assert first["outcome"] == "ACCEPT_FOR_REVIEW"

    # Re-running the exact same lineage + holdout window must raise HoldoutLockError.
    with pytest.raises(HoldoutLockError, match="Holdout window is locked"):
        validate_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_lock",
            parent_version="V1.0",
            candidate_version="V1.2",
            parameters={"min_score": 80},
            signals=signals,
            data_source="SHADOW",
            seed=42,
        )

    # A later holdout period has a different holdout key and is allowed.
    later_signals = _make_strong_signals(350, start_ts=1710000000)
    later = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_lock",
        parent_version="V1.0",
        candidate_version="V1.2",
        parameters={"min_score": 80},
        signals=later_signals,
        data_source="SHADOW",
        seed=42,
    )
    assert later["holdout_key"] != first["holdout_key"]
    assert later["outcome"] == "ACCEPT_FOR_REVIEW"


def test_insufficient_data_below_300_or_100_holdout(tmp_path):
    store = _make_store(tmp_path)

    # Below 300 total signals
    small = _make_strong_signals(120)
    res_small = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_small",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=small,
        data_source="SHADOW",
    )
    assert res_small["outcome"] == "INSUFFICIENT_DATA"
    assert res_small["sample_total"] == 120
    assert res_small["sample_holdout"] == 36
    assert res_small["report"]["reason"] == "INSUFFICIENT_DATA"
    assert res_small["report"]["min_total_signals"] == 300
    assert res_small["report"]["min_holdout_signals"] == 100

    # >= 300 total signals but < 100 holdout (300 * 0.30 = 90)
    low_holdout = _make_strong_signals(300, start_ts=1705000000)
    res_holdout = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_low_holdout",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=low_holdout,
        data_source="SHADOW",
    )
    assert res_holdout["outcome"] == "INSUFFICIENT_DATA"
    assert res_holdout["sample_total"] == 300
    assert res_holdout["sample_holdout"] == 90


def test_fixed_seed_reproducibility(tmp_path):
    vals = [0.5, -0.3, 1.2, 0.8, -0.1, 1.5, 0.2, 0.9, -0.4, 0.7]
    assert block_bootstrap_ci(vals, seed=42, resamples=300) == block_bootstrap_ci(
        vals, seed=42, resamples=300
    )
    assert random_control_percentile(vals, 5, seed=42, trials=200) == random_control_percentile(
        vals, 5, seed=42, trials=200
    )

    store = _make_store(tmp_path)
    signals = _make_strong_signals(350)
    r1 = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_repro_a",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=signals,
        seed=77,
    )
    r2 = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_repro_b",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=signals,
        seed=77,
    )
    assert r1["report"]["slippage_stress"] == r2["report"]["slippage_stress"]
    assert r1["report"]["random_control"] == r2["report"]["random_control"]
    assert r1["report"]["checks"] == r2["report"]["checks"]


def test_cost_sensitivity_slippage_multipliers(tmp_path):
    sig = {"notional_rupees": 2500.0, "product": "intraday", "risk_r": 1.0}
    c1 = round_trip_cost_r(sig, slippage_bps=5.0, spread_bps=10.0, slippage_mult=1.0)
    c15 = round_trip_cost_r(sig, slippage_bps=5.0, spread_bps=10.0, slippage_mult=1.5)
    c2 = round_trip_cost_r(sig, slippage_bps=5.0, spread_bps=10.0, slippage_mult=2.0)
    assert 0.0 < c1 < c15 < c2

    # Higher risk_r reduces cost expressed in R-multiples proportionally.
    c_2r = round_trip_cost_r(
        {"notional_rupees": 2500.0, "product": "intraday", "risk_r": 2.0},
        slippage_bps=5.0,
        spread_bps=10.0,
        slippage_mult=1.0,
    )
    assert c_2r == pytest.approx(c1 / 2.0, rel=1e-9)

    store = _make_store(tmp_path)
    # Marginally positive at 1.0x slippage, negative at 1.5x and 2.0x.
    # Base cost ~0.27% (fees + 20bps friction); +50% adds 0.05%.
    base_cost_pct = c1
    marginal_signals = []
    start_ts = 1700000000
    for i in range(350):
        ts = start_ts + i * 3600
        marginal_signals.append(
            {
                "symbol": "HDFCBANK",
                "decision_ts": ts,
                "feature_ts": ts - 30,
                "outcome_ts": ts + 1800,
                "gross_return_pct": base_cost_pct + 0.02,
                "risk_r": 1.0,
                "notional_rupees": 2500.0,
                "product": "intraday",
                "data_source": "SHADOW",
                "parent_taken": True,
                "candidate_taken": True,
            }
        )
    res = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_cost_stress",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=marginal_signals,
        data_source="SHADOW",
        slippage_bps=5.0,
        spread_bps=10.0,
    )
    stress = res["report"]["slippage_stress"]
    assert stress["1.0x"]["candidate"]["mean_r"] > 0.0
    assert stress["1.5x"]["candidate"]["mean_r"] < 0.0
    assert stress["2.0x"]["candidate"]["mean_r"] < stress["1.5x"]["candidate"]["mean_r"]
    assert res["report"]["checks"]["positive_under_plus50_slippage"] is False
    assert res["outcome"] == "REJECT"


def test_random_control_comparison(tmp_path):
    store = _make_store(tmp_path)
    # Candidate picks average/identical trades to universe -> cannot beat 95th percentile random control.
    signals = []
    start_ts = 1700000000
    for i in range(350):
        ts = start_ts + i * 3600
        gross = 2.0 if i % 2 == 0 else -0.5
        signals.append(
            {
                "symbol": "SBIN",
                "decision_ts": ts,
                "feature_ts": ts - 60,
                "outcome_ts": ts + 1800,
                "gross_return_pct": gross,
                "risk_r": 1.0,
                "data_source": "SHADOW",
                "parent_taken": True,
                "candidate_taken": (i % 3 != 0),
            }
        )
    res = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_rand_ctrl",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=signals,
        data_source="SHADOW",
        seed=42,
    )
    assert res["report"]["random_control"]["percentile"] == 95.0
    assert res["report"]["checks"]["beats_random_control"] is False
    assert res["outcome"] == "REJECT"


def test_win_rate_alone_is_rejected(tmp_path):
    store = _make_store(tmp_path)
    # Candidate has 80% win rate (+0.6% small wins) but -4.0% tail losses -> negative expectancy!
    signals = []
    start_ts = 1700000000
    for i in range(350):
        ts = start_ts + i * 3600
        is_loss = (i % 5 == 0)
        signals.append(
            {
                "symbol": "ICICIBANK",
                "decision_ts": ts,
                "feature_ts": ts - 60,
                "outcome_ts": ts + 1800,
                "gross_return_pct": -4.0 if is_loss else 0.6,
                "risk_r": 1.0,
                "data_source": "SHADOW",
                "parent_taken": False if i % 2 == 0 else True,
                "candidate_taken": True,
            }
        )
    res = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_winrate_trap",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=signals,
        data_source="SHADOW",
    )
    cand = res["report"]["slippage_stress"]["1.0x"]["candidate"]
    assert cand["win_rate"] >= 0.75
    assert cand["mean_r"] < 0.0
    assert res["report"]["checks"]["cand_lcb_r_gt_zero"] is False
    assert res["outcome"] == "REJECT"


def test_synthetic_source_and_records_excluded(tmp_path):
    store = _make_store(tmp_path)
    signals = _make_strong_signals(350)

    with pytest.raises(ValueError, match="excluded"):
        validate_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_synth_fail",
            parent_version="V1.0",
            candidate_version="V1.1",
            parameters={"min_score": 75},
            signals=signals,
            data_source="SYNTHETIC",
        )

    # Embedded synthetic/fixture/legacy rows are stripped before splitting & counted.
    mixed = list(signals)
    mixed.extend(
        [
            {
                "symbol": "INFY",
                "decision_ts": 1705000000,
                "feature_ts": 1704999900,
                "outcome_ts": 1705001000,
                "gross_return_pct": 10.0,
                "data_source": "SYNTHETIC",
            },
            {
                "symbol": "TEST_STOCK",
                "decision_ts": 1705000100,
                "feature_ts": 1705000000,
                "outcome_ts": 1705001100,
                "gross_return_pct": 10.0,
                "data_source": "SHADOW",
            },
        ]
    )
    res = validate_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_mixed_filter",
        parent_version="V1.0",
        candidate_version="V1.1",
        parameters={"min_score": 75},
        signals=mixed,
        data_source="SHADOW",
    )
    assert res["sample_total"] == 350
    assert res["report"]["excluded_count"] == 2
    assert res["outcome"] == "ACCEPT_FOR_REVIEW"


def test_accept_updates_proposal_and_audits_and_reject_does_not(tmp_path):
    store = _make_store(tmp_path)
    proposal_accept = propose_candidate(
        store,
        strategy_id="swing_default",
        horizon="swing",
        lineage_id="lin_accept_prop",
        parameter_name="min_score",
        new_value=75,
        hypothesis="Filter low-conviction entries",
        expected_improvement="+0.3R expectancy",
        evidence_ids=[1, 2, 3],
    )
    signals = _make_strong_signals(350)
    accepted = validate_candidate(
        store,
        proposal_id=proposal_accept["id"],
        strategy_id="swing_default",
        lineage_id="lin_accept_prop",
        parent_version="V1.0",
        candidate_version=proposal_accept["candidate_version"],
        parameters={"min_score": 75},
        signals=signals,
        data_source="SHADOW",
        seed=42,
    )
    assert accepted["outcome"] == "ACCEPT_FOR_REVIEW"
    assert accepted["report"]["llm_used"] is False
    assert accepted["report"]["beat_parent_formula"] == BEAT_PARENT_FORMULA
    assert all(accepted["report"]["checks"].values())

    with store.connect() as conn:
        status = conn.execute(
            "SELECT status FROM learning_proposals WHERE id=?",
            (proposal_accept["id"],),
        ).fetchone()[0]
        assert status == "VALIDATED"
        audit_row = conn.execute(
            "SELECT event FROM audit_log WHERE event='learning_validation_completed' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit_row is not None
        rows = list_validations(conn, proposal_id=proposal_accept["id"])
        assert len(rows) == 1
        assert rows[0]["outcome"] == "ACCEPT_FOR_REVIEW"

    # Weak candidate is REJECTed and does not change proposal status to VALIDATED.
    proposal_reject = propose_candidate(
        store,
        strategy_id="swing_default",
        horizon="swing",
        lineage_id="lin_reject_prop",
        parameter_name="min_score",
        new_value=80,
        hypothesis="Weak hypothesis",
        expected_improvement="None",
        evidence_ids=[4],
    )
    weak_signals = [
        {**s, "gross_return_pct": -0.5, "candidate_taken": True, "parent_taken": True}
        for s in signals
    ]
    rejected = validate_candidate(
        store,
        proposal_id=proposal_reject["id"],
        strategy_id="swing_default",
        lineage_id="lin_reject_prop",
        parent_version="V1.0",
        candidate_version=proposal_reject["candidate_version"],
        parameters={"min_score": 80},
        signals=weak_signals,
        data_source="SHADOW",
        seed=42,
    )
    assert rejected["outcome"] == "REJECT"
    with store.connect() as conn:
        status = conn.execute(
            "SELECT status FROM learning_proposals WHERE id=?",
            (proposal_reject["id"],),
        ).fetchone()[0]
        assert status == "OPEN"
