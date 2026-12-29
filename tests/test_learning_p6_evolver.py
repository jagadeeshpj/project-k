"""Unit tests for P6 — Evolver (bounded proposal generator)."""

from __future__ import annotations

import json

import pytest

from backend import core, strategy_book
from backend.learning.evolver import (
    FORBIDDEN_PARAMS,
    WHITELISTED_PARAMS,
    LLMEvolverSuggestion,
    clamp_param_value,
    list_proposals,
    parse_llm_suggestion,
    propose_candidate,
)
from backend.learning.registry import (
    get_active_version,
    list_strategy_versions,
    seed_v1_from_strategy_book,
    trial_count,
)


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_evolver.db"))
    store.init()
    strategy_book.authorize(store, "swing", min_score=70, stop_pct=4.0, target_pct=10.0)
    seed_v1_from_strategy_book(store, now=1700000000)
    return store


def test_whitelisted_params_spec_and_clamping():
    expected_keys = {
        "min_score",
        "min_reward_risk",
        "stop_pct",
        "target_pct",
        "cooldown_minutes",
    }
    assert set(WHITELISTED_PARAMS.keys()) == expected_keys

    # int bounds and step snapping
    assert clamp_param_value("min_score", 40) == 50
    assert clamp_param_value("min_score", 120) == 95
    assert clamp_param_value("min_score", 63) == 65
    assert isinstance(clamp_param_value("min_score", 65), int)

    assert clamp_param_value("cooldown_minutes", 1) == 5
    assert clamp_param_value("cooldown_minutes", 500) == 120
    assert clamp_param_value("cooldown_minutes", 17) == 15
    assert isinstance(clamp_param_value("cooldown_minutes", 15), int)

    # float bounds and step snapping
    assert clamp_param_value("min_reward_risk", 0.5) == 1.5
    assert clamp_param_value("min_reward_risk", 9.0) == 4.0
    assert clamp_param_value("min_reward_risk", 2.13) == 2.25
    assert isinstance(clamp_param_value("min_reward_risk", 2.25), float)

    assert clamp_param_value("stop_pct", 0.1) == 0.5
    assert clamp_param_value("stop_pct", 20.0) == 10.0
    assert clamp_param_value("stop_pct", 3.26) == 3.5

    assert clamp_param_value("target_pct", 0.5) == 1.5
    assert clamp_param_value("target_pct", 99.0) == 25.0
    assert clamp_param_value("target_pct", 8.2) == 8.0

    # invalid numeric values
    with pytest.raises(ValueError):
        clamp_param_value("min_score", True)
    with pytest.raises(ValueError):
        clamp_param_value("stop_pct", float("nan"))
    with pytest.raises(ValueError):
        clamp_param_value("stop_pct", float("inf"))


@pytest.mark.parametrize(
    "param_name,direction,expected_new",
    [
        ("min_score", "UP", 75),
        ("min_reward_risk", "UP", 1.75),
        ("stop_pct", "DOWN", 3.5),
        ("target_pct", "UP", 10.5),
        ("cooldown_minutes", "UP", 35),
    ],
)
def test_every_whitelisted_param_proposes_research_candidate(
    tmp_path, param_name, direction, expected_new
):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        book_before = strategy_book.load(conn).model_dump()
        active_before = get_active_version(conn, "swing_default")
        assert active_before is not None

    proposal = propose_candidate(
        store,
        strategy_id="swing_default",
        lineage_id=f"lin_{param_name}",
        horizon="swing",
        parameter_name=param_name,
        direction=direction,
        hypothesis=f"Test stepping {param_name} {direction}",
        expected_improvement="Higher expectancy",
        evidence_ids=["ev-1", "ev-2"],
        now=1700000100,
    )

    assert proposal["status"] == "OPEN"
    assert proposal["parameter_name"] == param_name
    assert proposal["new_value"] == expected_new
    assert proposal["candidate_version"] == "v1.1"
    assert proposal["parent_version"] == active_before["version"]
    assert proposal["trial_number"] == 1
    assert proposal["evidence_ids"] == ["ev-1", "ev-2"]

    with store.connect() as conn:
        # Live strategy_book untouched
        assert strategy_book.load(conn).model_dump() == book_before
        # Active version unchanged
        active_after = get_active_version(conn, "swing_default")
        assert active_after is not None
        assert active_after["version"] == active_before["version"]
        assert active_after["status"] == active_before["status"]
        # Registered version is RESEARCH only with rollback_target
        versions = list_strategy_versions(conn, strategy_id="swing_default")
        cand = [v for v in versions if v["version"] == "v1.1"][0]
        assert cand["status"] == "RESEARCH"
        assert cand["rollback_target"] == active_before["version"]
        assert cand["parameters"][param_name] == expected_new
        # Trial incremented
        assert trial_count(conn, f"lin_{param_name}") == 1
        # Audited
        audit_row = conn.execute(
            "SELECT event FROM audit_log WHERE event='learning_proposal_created' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit_row is not None


@pytest.mark.parametrize(
    "forbidden_param",
    sorted(FORBIDDEN_PARAMS),
)
def test_every_forbidden_param_fails_closed_and_audits(tmp_path, forbidden_param):
    store = _make_store(tmp_path)
    with pytest.raises(PermissionError):
        clamp_param_value(forbidden_param, 1)

    with pytest.raises(PermissionError):
        propose_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_forbidden",
            horizon="swing",
            parameter_name=forbidden_param,
            new_value=1,
            hypothesis="Should fail",
            expected_improvement="None",
            evidence_ids=["ev-1"],
        )

    with store.connect() as conn:
        audit_rows = conn.execute(
            "SELECT detail FROM audit_log WHERE event='learning_forbidden_param_blocked'"
        ).fetchall()
        assert len(audit_rows) == 1
        payload = json.loads(audit_rows[0][0])
        assert payload["parameter_name"] == forbidden_param
        assert payload["reason"] == "forbidden_param"
        assert list_proposals(conn) == []
        assert trial_count(conn, "lin_forbidden") == 0


def test_unknown_param_fails_closed_and_audits(tmp_path):
    store = _make_store(tmp_path)
    with pytest.raises(PermissionError):
        propose_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_unknown",
            horizon="swing",
            parameter_name="mystery_param",
            new_value=10,
            hypothesis="Should fail",
            expected_improvement="None",
            evidence_ids=["ev-1"],
        )

    with store.connect() as conn:
        row = conn.execute(
            "SELECT detail FROM audit_log WHERE event='learning_forbidden_param_blocked'"
        ).fetchone()
        assert row is not None
        assert json.loads(row[0])["reason"] == "not_whitelisted"


def test_empty_evidence_ids_raises_value_error(tmp_path):
    store = _make_store(tmp_path)
    with pytest.raises(ValueError, match="evidence_ids"):
        propose_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_no_ev",
            horizon="swing",
            parameter_name="min_score",
            direction="UP",
            hypothesis="No evidence",
            expected_improvement="None",
            evidence_ids=[],
        )


def test_one_open_proposal_per_lineage_and_trial_increment(tmp_path):
    store = _make_store(tmp_path)
    p1 = propose_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_lock",
        horizon="swing",
        parameter_name="min_score",
        direction="UP",
        hypothesis="First proposal",
        expected_improvement="Better precision",
        evidence_ids=["ev-1"],
        now=1700000100,
    )
    assert p1["trial_number"] == 1
    assert p1["candidate_version"] == "v1.1"

    with pytest.raises(ValueError, match="Open proposal already exists for lineage"):
        propose_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_lock",
            horizon="swing",
            parameter_name="stop_pct",
            direction="DOWN",
            hypothesis="Second concurrent proposal",
            expected_improvement="Should be blocked",
            evidence_ids=["ev-2"],
        )

    # Close the first proposal -> second proposal allowed and increments trial_number
    with store.connect() as conn:
        conn.execute(
            "UPDATE learning_proposals SET status='REJECTED', decided_at=1700000200 WHERE id=?",
            (p1["id"],),
        )

    p2 = propose_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_lock",
        horizon="swing",
        parameter_name="stop_pct",
        direction="DOWN",
        hypothesis="Second proposal after close",
        expected_improvement="Tighter stop",
        evidence_ids=["ev-2"],
        now=1700000300,
    )
    assert p2["trial_number"] == 2
    assert p2["candidate_version"] == "v1.2"

    with store.connect() as conn:
        assert trial_count(conn, "lin_lock") == 2
        assert len(list_proposals(conn, lineage_id="lin_lock")) == 2
        assert len(list_proposals(conn, status="OPEN")) == 1
        assert len(list_proposals(conn, status="REJECTED")) == 1
        assert len(list_proposals(conn, limit=1)) == 1


def test_clamping_to_unchanged_value_raises_value_error(tmp_path):
    store = _make_store(tmp_path)
    # min_score is 70; passing 71 snaps back to 70 -> unchanged
    with pytest.raises(ValueError, match="Proposed value unchanged from parent"):
        propose_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_same",
            horizon="swing",
            parameter_name="min_score",
            new_value=71,
            hypothesis="No-op",
            expected_improvement="None",
            evidence_ids=["ev-1"],
        )

    # min_reward_risk starts at 1.5; stepping DOWN clamps to 1.5 -> unchanged
    with pytest.raises(ValueError, match="Proposed value unchanged from parent"):
        propose_candidate(
            store,
            strategy_id="swing_default",
            lineage_id="lin_floor",
            horizon="swing",
            parameter_name="min_reward_risk",
            direction="DOWN",
            hypothesis="Below floor",
            expected_improvement="None",
            evidence_ids=["ev-1"],
        )


def test_llm_suggestion_parsing_fails_closed(tmp_path):
    assert parse_llm_suggestion(None) is None
    assert parse_llm_suggestion("") is None
    assert parse_llm_suggestion("not json{{{") is None
    assert parse_llm_suggestion("[]") is None
    # extra field forbidden
    assert (
        parse_llm_suggestion(
            json.dumps(
                {
                    "abstain": False,
                    "parameter_name": "min_score",
                    "direction": "UP",
                    "rationale": "ok",
                    "extra_field": 123,
                }
            )
        )
        is None
    )
    # abstain -> None
    assert (
        parse_llm_suggestion(
            json.dumps(
                {
                    "abstain": True,
                    "parameter_name": "min_score",
                    "direction": "UP",
                    "rationale": "uncertain",
                }
            )
        )
        is None
    )
    # forbidden param -> None
    assert (
        parse_llm_suggestion(
            json.dumps(
                {
                    "abstain": False,
                    "parameter_name": "capital_rupees",
                    "direction": "UP",
                    "rationale": "increase size",
                }
            )
        )
        is None
    )
    # unknown param -> None
    assert (
        parse_llm_suggestion(
            json.dumps(
                {
                    "abstain": False,
                    "parameter_name": "bogus_param",
                    "direction": "UP",
                    "rationale": "nope",
                }
            )
        )
        is None
    )
    # direction NONE -> None
    assert (
        parse_llm_suggestion(
            json.dumps(
                {
                    "abstain": False,
                    "parameter_name": "min_score",
                    "direction": "NONE",
                    "rationale": "hold",
                }
            )
        )
        is None
    )
    # rationale too long -> None
    assert (
        parse_llm_suggestion(
            json.dumps(
                {
                    "abstain": False,
                    "parameter_name": "min_score",
                    "direction": "UP",
                    "rationale": "x" * 301,
                }
            )
        )
        is None
    )

    valid_raw = json.dumps(
        {
            "abstain": False,
            "parameter_name": "min_score",
            "direction": "UP",
            "rationale": "Tighten entry threshold after weak setups",
        }
    )
    parsed = parse_llm_suggestion(valid_raw)
    assert parsed is not None
    assert parsed["parameter_name"] == "min_score"
    assert parsed["direction"] == "UP"
    assert LLMEvolverSuggestion.model_validate(parsed).parameter_name == "min_score"

    # Malformed LLM raw suggestion never breaks propose_candidate
    store = _make_store(tmp_path)
    p = propose_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_llm_bad",
        horizon="swing",
        parameter_name="min_score",
        direction="UP",
        hypothesis="Deterministic fallback",
        expected_improvement="Safer entries",
        evidence_ids=["ev-1"],
        llm_raw_suggestion='{"parameter_name": "capital_rupees", "direction": "UP"}',
    )
    assert p["parameter_name"] == "min_score"
    assert p["proposer"] == "deterministic_grid"

    # Valid LLM suggestion matching param marks proposer as llm_advisory_grid
    p2 = propose_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_llm_good",
        horizon="swing",
        parameter_name="min_score",
        direction="UP",
        hypothesis="LLM-aligned proposal",
        expected_improvement="Better selectivity",
        evidence_ids=["ev-2"],
        llm_raw_suggestion=valid_raw,
    )
    assert p2["proposer"] == "llm_advisory_grid"
