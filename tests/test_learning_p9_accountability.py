"""Unit tests for P9 per-agent prediction accountability."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend import core
from backend.learning.accountability import (
    CRITICAL_REVIEW_AGENT,
    SpecialistPrediction,
    compute_agent_accountability,
    parse_optional_prediction,
    record_prediction,
    score_prediction,
    verify_prediction_flag_invariance,
)


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_p9.db"))
    store.init()
    return store


def test_specialist_prediction_schema_and_extra_forbid():
    pred = SpecialistPrediction(
        direction="UP",
        horizon="swing_5d",
        move_bucket="SMALL_UP",
        probability=0.72,
        abstain=False,
        evidence_refs=["ev1", "ev2"],
        invalidation="Closes below VWAP",
        flagged_risks=["gap_risk"],
    )
    assert pred.direction == "UP"
    assert pred.probability == pytest.approx(0.72)

    with pytest.raises(ValidationError):
        SpecialistPrediction(direction="UP", extra_field="nope")

    with pytest.raises(ValidationError):
        SpecialistPrediction(probability=1.5)

    with pytest.raises(ValidationError):
        SpecialistPrediction(evidence_refs=[f"r{i}" for i in range(7)])


def test_parse_optional_prediction_strips_and_never_crashes():
    raw = {
        "verdict": "BUY",
        "confidence": 78,
        "summary": "Strong breakout",
        "prediction": {
            "direction": "UP",
            "horizon": "intraday",
            "move_bucket": "SMALL_UP",
            "probability": 0.7,
            "evidence_refs": ["chart:15m"],
        },
    }
    cleaned, pred = parse_optional_prediction(raw)
    assert "prediction" not in cleaned
    assert cleaned["verdict"] == "BUY"
    assert pred is not None
    assert pred["direction"] == "UP"
    assert pred["probability"] == pytest.approx(0.7)
    # Caller dict must not be mutated
    assert "prediction" in raw

    # Malformed predictions never fail the specialist review
    for bad_pred in (
        {"direction": "SIDEWAYS"},
        {"probability": -0.1},
        {"probability": "high"},
        {"direction": "UP", "unexpected": True},
        "not_a_dict",
        123,
        None,
    ):
        bad_raw = {"verdict": "HOLD", "prediction": bad_pred}
        cleaned_bad, parsed_bad = parse_optional_prediction(bad_raw)
        assert cleaned_bad == {"verdict": "HOLD"}
        assert parsed_bad is None

    # Missing prediction field
    no_pred = {"verdict": "PASS", "summary": "ok"}
    cleaned_no, parsed_no = parse_optional_prediction(no_pred)
    assert cleaned_no == {"verdict": "PASS", "summary": "ok"}
    assert parsed_no is None

    # Non-dict payload passes through safely
    assert parse_optional_prediction(None) == (None, None)


def test_record_prediction_provenance_and_persistence(tmp_path):
    store = _make_store(tmp_path)

    assert (
        record_prediction(
            store,
            symbol="RELIANCE",
            agent="Technical Analyst",
            prediction=None,
            data_source="SHADOW",
        )
        is None
    )

    for bad_source in ("SYNTHETIC", "BACKTEST", "FIXTURE", "TEST", "DEMO", "MOCK", ""):
        with pytest.raises(ValueError):
            record_prediction(
                store,
                symbol="RELIANCE",
                agent="Technical Analyst",
                prediction={"direction": "UP", "probability": 0.6},
                data_source=bad_source,
            )

    with pytest.raises(ValueError):
        record_prediction(
            store,
            symbol="SIMULATED_TEST_FOO",
            agent="Technical Analyst",
            prediction={"direction": "UP", "probability": 0.6},
            data_source="SHADOW",
        )

    rec_shadow = record_prediction(
        store,
        symbol="RELIANCE",
        agent="Technical Analyst",
        prediction={
            "direction": "UP",
            "horizon": "intraday",
            "move_bucket": "SMALL_UP",
            "probability": 0.8,
            "evidence_refs": ["rsi_break"],
            "invalidation": "Below 2900",
        },
        decision_id=42,
        opportunity_id="opp-1",
        regime="TREND",
        data_source="SHADOW",
    )
    assert rec_shadow is not None
    assert rec_shadow["data_source"] == "SHADOW"
    assert rec_shadow["abstain"] is False
    assert rec_shadow["evidence_refs"] == ["rsi_break"]

    with store.connect() as conn:
        rec_paper = record_prediction(
            store,
            symbol="TCS",
            agent="Technical Analyst",
            prediction={"direction": "ABSTAIN", "probability": 0.5},
            regime="CHOP",
            data_source="PAPER",
            conn=conn,
        )
    assert rec_paper is not None
    assert rec_paper["data_source"] == "PAPER"
    assert rec_paper["abstain"] is True


def test_brier_score_math_and_non_pnl_scoring(tmp_path):
    store = _make_store(tmp_path)

    # UP hit: realized +2.5% -> outcome=1, brier=(0.8-1)^2 = 0.04
    p1 = record_prediction(
        store,
        symbol="INFY",
        agent="Momentum",
        prediction={"direction": "UP", "probability": 0.8},
        regime="TREND",
        data_source="SHADOW",
    )
    s1 = score_prediction(store, p1["id"], realized_outcome=2.5)
    assert s1["brier_score"] == pytest.approx(0.04)

    # DOWN hit: negative realized_outcome (-1.8%) is a HIT for DOWN, NOT penalized as P&L loss
    p2 = record_prediction(
        store,
        symbol="INFY",
        agent="Momentum",
        prediction={"direction": "DOWN", "probability": 0.7},
        regime="TREND",
        data_source="SHADOW",
    )
    s2 = score_prediction(store, p2["id"], realized_outcome=-1.8)
    assert s2["brier_score"] == pytest.approx((0.7 - 1.0) ** 2)

    # UP miss with explicit direction_hit=False even if realized_outcome is slightly positive
    p3 = record_prediction(
        store,
        symbol="INFY",
        agent="Momentum",
        prediction={"direction": "UP", "probability": 0.6},
        regime="CHOP",
        data_source="SHADOW",
    )
    s3 = score_prediction(store, p3["id"], realized_outcome=0.1, direction_hit=False)
    assert s3["brier_score"] == pytest.approx((0.6 - 0.0) ** 2)

    # Abstain row is never given a Brier score
    p4 = record_prediction(
        store,
        symbol="INFY",
        agent="Momentum",
        prediction={"direction": "UP", "probability": 0.9, "abstain": True},
        regime="CHOP",
        data_source="SHADOW",
    )
    s4 = score_prediction(store, p4["id"], realized_outcome=1.0)
    assert s4["brier_score"] is None

    with store.connect() as conn:
        report = compute_agent_accountability(conn, agent="Momentum", data_source="SHADOW")

    m = report["agents"]["Momentum"]
    assert m["sample_count"] == 4
    assert m["scored_count"] == 4
    assert m["abstention_rate"] == pytest.approx(0.25)
    expected_brier = (0.04 + 0.09 + 0.36) / 3.0
    assert m["brier_score"] == pytest.approx(expected_brier, abs=1e-5)
    assert m["hit_rate"] == pytest.approx(2 / 3, abs=1e-5)
    # base_rate is fraction of non-abstaining scored rows with realized_outcome > 0 (p1, p3)
    assert m["base_rate"] == pytest.approx(2 / 3, abs=1e-5)
    assert m["calibration_status"] == "INSUFFICIENT_SAMPLE"
    assert m["calibration_deciles"] == []
    assert set(m["by_regime"].keys()) == {"TREND", "CHOP"}
    assert m["by_regime"]["TREND"]["hit_rate"] == pytest.approx(1.0)
    assert m["by_regime"]["CHOP"]["hit_rate"] == pytest.approx(0.0)
    assert m["by_regime"]["CHOP"]["abstention_rate"] == pytest.approx(0.5)


def test_calibration_deciles_threshold_100(tmp_path):
    store = _make_store(tmp_path)

    with store.connect() as conn:
        for i in range(99):
            prob = 0.85 if i % 2 == 0 else 0.25
            hit = i % 2 == 0
            rec = record_prediction(
                store,
                symbol="HDFCBANK",
                agent="Quant",
                prediction={"direction": "UP", "probability": prob},
                regime="TREND",
                data_source="PAPER",
                conn=conn,
            )
            score_prediction(
                store,
                rec["id"],
                realized_outcome=1.0 if hit else -1.0,
                conn=conn,
            )

        under = compute_agent_accountability(conn, agent="Quant", data_source="PAPER")
        assert under["min_calibration_sample"] == 100
        q_under = under["agents"]["Quant"]
        assert q_under["scored_count"] == 99
        assert q_under["calibration_status"] == "INSUFFICIENT_SAMPLE"
        assert q_under["calibration_deciles"] == []

        # 100th scored prediction unlocks deciles
        rec100 = record_prediction(
            store,
            symbol="HDFCBANK",
            agent="Quant",
            prediction={"direction": "UP", "probability": 0.85},
            regime="TREND",
            data_source="PAPER",
            conn=conn,
        )
        score_prediction(store, rec100["id"], realized_outcome=1.2, conn=conn)

        at_min = compute_agent_accountability(conn, agent="Quant", data_source="PAPER")
        q_ok = at_min["agents"]["Quant"]
        assert q_ok["scored_count"] == 100
        assert q_ok["calibration_status"] == "OK"
        deciles = {d["decile"]: d for d in q_ok["calibration_deciles"]}
        assert set(deciles.keys()) == {2, 8}
        assert deciles[8]["count"] == 51
        assert deciles[8]["mean_probability"] == pytest.approx(0.85)
        assert deciles[8]["observed_rate"] == pytest.approx(1.0)
        assert deciles[2]["count"] == 49
        assert deciles[2]["mean_probability"] == pytest.approx(0.25)
        assert deciles[2]["observed_rate"] == pytest.approx(0.0)


def test_critical_review_scored_on_risk_materialization_not_pnl(tmp_path):
    store = _make_store(tmp_path)

    # Risk materialized even though trade had positive realized_outcome
    c1 = record_prediction(
        store,
        symbol="ICICIBANK",
        agent=CRITICAL_REVIEW_AGENT,
        prediction={
            "direction": "ABSTAIN",
            "probability": 0.6,
            "flagged_risks": ["earnings_gap", "high_iv"],
        },
        regime="VOLATILE",
        data_source="SHADOW",
    )
    s1 = score_prediction(store, c1["id"], realized_outcome=5.0, risk_materialized=True)
    assert s1["brier_score"] is None
    assert s1["risk_materialized"] is True

    # Risk did NOT materialize even though trade lost money
    c2 = record_prediction(
        store,
        symbol="ICICIBANK",
        agent=CRITICAL_REVIEW_AGENT,
        prediction={
            "direction": "ABSTAIN",
            "probability": 0.5,
            "flagged_risks": ["sector_drag"],
        },
        regime="TREND",
        data_source="SHADOW",
    )
    s2 = score_prediction(store, c2["id"], realized_outcome=-4.0, risk_materialized=False)
    assert s2["brier_score"] is None
    assert s2["risk_materialized"] is False

    with store.connect() as conn:
        report = compute_agent_accountability(conn, agent=CRITICAL_REVIEW_AGENT)

    cr = report["agents"][CRITICAL_REVIEW_AGENT]
    assert cr["brier_score"] is None
    assert cr["flagged_risks_total"] == 3
    assert cr["risks_materialized"] == 1
    assert cr["risk_precision"] == pytest.approx(0.5)
    assert cr["by_regime"]["VOLATILE"]["risk_precision"] == pytest.approx(1.0)
    assert cr["by_regime"]["TREND"]["risk_precision"] == pytest.approx(0.0)


def test_verify_prediction_flag_invariance():
    cases = [
        {"verdict": "BUY", "score": 80},
        {
            "verdict": "SELL",
            "score": 40,
            "prediction": {"direction": "DOWN", "probability": 0.75},
        },
        {
            "verdict": "HOLD",
            "score": 55,
            "prediction": {"direction": "INVALID"},
        },
        {
            "off": {"verdict": "BUY", "score": 70},
            "on": {
                "verdict": "BUY",
                "score": 70,
                "prediction": {"direction": "UP", "probability": 0.65},
            },
        },
    ]
    res = verify_prediction_flag_invariance(cases)
    assert res == {
        "total": 4,
        "mismatches": 0,
        "valid_off": 4,
        "valid_on": 4,
        "invariant": True,
    }

    bad_cases = [
        {
            "off": {"verdict": "HOLD", "score": 50},
            "on": {
                "verdict": "BUY",
                "score": 50,
                "prediction": {"direction": "UP", "probability": 0.9},
            },
        }
    ]
    bad_res = verify_prediction_flag_invariance(bad_cases)
    assert bad_res == {
        "total": 1,
        "mismatches": 1,
        "valid_off": 1,
        "valid_on": 1,
        "invariant": False,
    }
