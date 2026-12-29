"""Unit tests for P8 — Approval queue, MONITOR-only promotion, and pause switch."""

from __future__ import annotations

import json

import pytest

from backend import core, strategy_book
from backend.learning.approval import (
    approve_proposal,
    get_approval_queue,
    reject_proposal,
    set_learning_paused,
)
from backend.learning.config import load_learning_settings
from backend.learning.evolver import propose_candidate
from backend.learning.registry import (
    get_active_version,
    rollback_strategy_version,
    seed_v1_from_strategy_book,
)


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_approval.db"))
    store.init()
    strategy_book.authorize(store, "swing", min_score=70, stop_pct=4.0, target_pct=10.0)
    seed_v1_from_strategy_book(store, now=1700000000)
    return store


def _create_proposal(store, *, lineage_id: str = "lin_swing", param: str = "min_score") -> dict:
    return propose_candidate(
        store,
        strategy_id="swing_default",
        lineage_id=lineage_id,
        horizon="swing",
        parameter_name=param,
        direction="UP",
        hypothesis="Test raising min_score improves expectancy",
        expected_improvement="+0.15R net expectancy",
        evidence_ids=["ev-101"],
        now=1700000100,
    )


def _insert_validation(
    store,
    proposal: dict,
    *,
    outcome: str = "ACCEPT_FOR_REVIEW",
    data_source: str = "SHADOW",
    holdout_key: str = "hk-1",
    sample_total: int = 350,
    sample_holdout: int = 120,
    report: dict | None = None,
) -> int:
    payload = report if report is not None else {"delta_mean_r": 0.22, "p_value": 0.03}
    with store.connect() as conn:
        cur = conn.execute(
            """INSERT INTO learning_validations (
                proposal_id, strategy_id, candidate_version, parent_version,
                holdout_key, outcome, data_source, sample_total, sample_holdout,
                seed, code_version, windows_json, parameters_json, report_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                proposal["id"],
                proposal["strategy_id"],
                proposal["candidate_version"],
                proposal["parent_version"],
                holdout_key,
                outcome,
                data_source,
                sample_total,
                sample_holdout,
                42,
                "abc1234",
                json.dumps({"train": [1, 200], "holdout": [201, 350]}),
                json.dumps({proposal["parameter_name"]: proposal["new_value"]}),
                json.dumps(payload),
                1700000200,
            ),
        )
        return int(cur.lastrowid)


def _audit_actions(store) -> list[str]:
    with store.connect() as conn:
        rows = conn.execute("SELECT event FROM audit_log ORDER BY id ASC").fetchall()
        return [r[0] for r in rows]


def test_queue_payload_fields_with_and_without_validation(tmp_path):
    store = _make_store(tmp_path)
    prop_unval = _create_proposal(store, lineage_id="lin_unval", param="min_score")
    prop_val = _create_proposal(store, lineage_id="lin_val", param="target_pct")
    _insert_validation(
        store,
        prop_val,
        outcome="ACCEPT_FOR_REVIEW",
        data_source="PAPER",
        holdout_key="hk-val",
        report={"delta_mean_r": 0.31},
    )

    with store.connect() as conn:
        queue = get_approval_queue(conn)
        assert len(queue) == 2

        by_id = {item["id"]: item for item in queue}

        unval = by_id[prop_unval["id"]]
        assert unval["parameter_diff"] == {
            "parameter": "min_score",
            "old": 70,
            "new": 75,
        }
        assert unval["trial_count"] == 1
        assert unval["has_validation"] is False
        assert unval["validation"] is None
        assert unval["validation_outcome"] is None
        assert unval["data_source"] == "SHADOW"

        val = by_id[prop_val["id"]]
        assert val["parameter_diff"] == {
            "parameter": "target_pct",
            "old": 10.0,
            "new": 10.5,
        }
        assert val["trial_count"] == 1
        assert val["has_validation"] is True
        assert val["validation_outcome"] == "ACCEPT_FOR_REVIEW"
        assert val["validation"]["report"] == {"delta_mean_r": 0.31}
        assert val["data_source"] == "PAPER"

        filtered = get_approval_queue(conn, status="OPEN")
        assert len(filtered) == 2
        assert get_approval_queue(conn, status="APPROVED") == []


@pytest.mark.parametrize("bad_approver", ["", "   ", "auto", "AUTO", "system", "System", "bot"])
def test_approve_rejects_empty_or_automated_approver(tmp_path, bad_approver):
    store = _make_store(tmp_path)
    prop = _create_proposal(store)
    _insert_validation(store, prop, outcome="ACCEPT_FOR_REVIEW")

    with pytest.raises(PermissionError):
        approve_proposal(store, prop["id"], approver=bad_approver, note="attempt")

    with store.connect() as conn:
        status = conn.execute(
            "SELECT status FROM learning_proposals WHERE id=?", (prop["id"],)
        ).fetchone()[0]
        assert status == "OPEN"


def test_approve_refused_without_validation(tmp_path):
    store = _make_store(tmp_path)
    prop = _create_proposal(store)

    with pytest.raises(ValueError, match="without a validation"):
        approve_proposal(store, prop["id"], approver="alice")


@pytest.mark.parametrize("bad_outcome", ["INSUFFICIENT_DATA", "REJECT"])
def test_approve_refused_on_non_accept_validation(tmp_path, bad_outcome):
    store = _make_store(tmp_path)
    prop = _create_proposal(store)
    _insert_validation(store, prop, outcome=bad_outcome, holdout_key=f"hk-{bad_outcome}")

    with pytest.raises(ValueError, match=bad_outcome):
        approve_proposal(store, prop["id"], approver="alice")

    with store.connect() as conn:
        row = conn.execute(
            "SELECT status FROM learning_strategy_versions WHERE strategy_id=? AND version=?",
            (prop["strategy_id"], prop["candidate_version"]),
        ).fetchone()
        assert row[0] == "RESEARCH"


def test_approve_promotes_strictly_to_monitor_and_leaves_strategy_book_untouched(tmp_path):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        book_before = strategy_book.load(conn).model_dump()

    prop = _create_proposal(store)
    _insert_validation(store, prop, outcome="ACCEPT_FOR_REVIEW", data_source="PAPER")

    res = approve_proposal(
        store,
        prop["id"],
        approver="pj_operator",
        note="Looks robust in holdout",
        now=1700000300,
    )

    assert res["status"] == "APPROVED"
    assert res["promoted_status"] == "MONITOR"
    assert res["rollback_target"] == prop["parent_version"]
    assert res["approver"] == "pj_operator"
    assert res["decision_note"] == "Looks robust in holdout"

    with store.connect() as conn:
        book_after = strategy_book.load(conn).model_dump()
        assert book_after == book_before

        strat_row = conn.execute(
            """SELECT status, approved_at, approver, rollback_target
               FROM learning_strategy_versions
               WHERE strategy_id=? AND version=?""",
            (prop["strategy_id"], prop["candidate_version"]),
        ).fetchone()
        assert strat_row["status"] == "MONITOR"
        assert strat_row["status"] != "PAPER_AUTHORIZED"
        assert strat_row["approved_at"] == 1700000300
        assert strat_row["approver"] == "pj_operator"
        assert strat_row["rollback_target"] == prop["parent_version"]

        prop_row = conn.execute(
            "SELECT status, decided_at, decided_by, decision_note FROM learning_proposals WHERE id=?",
            (prop["id"],),
        ).fetchone()
        assert prop_row["status"] == "APPROVED"
        assert prop_row["decided_at"] == 1700000300
        assert prop_row["decided_by"] == "pj_operator"
        assert prop_row["decision_note"] == "Looks robust in holdout"

    assert "learning_proposal_approved_to_monitor" in _audit_actions(store)


def test_reject_proposal_marks_rejected_and_audits(tmp_path):
    store = _make_store(tmp_path)
    prop = _create_proposal(store)

    res = reject_proposal(
        store,
        prop["id"],
        approver="pj_operator",
        note="Overfits recent regime",
        now=1700000400,
    )
    assert res["status"] == "REJECTED"
    assert res["approver"] == "pj_operator"

    with store.connect() as conn:
        prop_row = conn.execute(
            "SELECT status, decided_at, decided_by, decision_note FROM learning_proposals WHERE id=?",
            (prop["id"],),
        ).fetchone()
        assert prop_row["status"] == "REJECTED"
        assert prop_row["decided_by"] == "pj_operator"
        assert prop_row["decision_note"] == "Overfits recent regime"

        strat_row = conn.execute(
            "SELECT status FROM learning_strategy_versions WHERE strategy_id=? AND version=?",
            (prop["strategy_id"], prop["candidate_version"]),
        ).fetchone()
        assert strat_row["status"] == "REJECTED"

    assert "learning_proposal_rejected" in _audit_actions(store)


def test_rollback_restores_parent_after_monitor_promotion(tmp_path):
    store = core.Store(str(tmp_path / "test_rollback.db"))
    store.init()
    # Keep strategy_book unauthorized so V1.0 seeds as MONITOR, allowing approved v1.1 MONITOR
    # to become the active MONITOR version with rollback_target='V1.0'.
    seed_v1_from_strategy_book(store, now=1700000000)

    prop = _create_proposal(store)
    _insert_validation(store, prop, outcome="ACCEPT_FOR_REVIEW")
    approve_proposal(store, prop["id"], approver="alice", note="Promote to monitor", now=1700000300)

    with store.connect() as conn:
        active = get_active_version(conn, "swing_default")
        assert active is not None
        assert active["version"] == prop["candidate_version"]
        assert active["status"] == "MONITOR"
        assert active["rollback_target"] == "V1.0"

    rb = rollback_strategy_version(store, "swing_default", actor="alice", reason="Regression", now=1700000500)
    assert rb["retired_version"] == prop["candidate_version"]
    assert rb["restored_version"] == "V1.0"
    assert rb["restored_status"] == "MONITOR"

    with store.connect() as conn:
        active_after = get_active_version(conn, "swing_default")
        assert active_after is not None
        assert active_after["version"] == "V1.0"
        assert active_after["status"] == "MONITOR"


def test_pause_switch_audited_without_touching_trading(tmp_path):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        book_before = strategy_book.load(conn).model_dump()
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES ('emergency_stop', 'false')"
        )

    paused_res = set_learning_paused(
        store, True, actor="pj_operator", reason="Investigating feed anomaly"
    )
    assert paused_res["paused"] is True
    assert paused_res["previous_paused"] is False

    with store.connect() as conn:
        assert load_learning_settings(conn).paused is True
        assert strategy_book.load(conn).model_dump() == book_before
        es = conn.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()[0]
        assert es == "false"

    resumed_res = set_learning_paused(
        store, False, actor="pj_operator", reason="Anomaly resolved"
    )
    assert resumed_res["paused"] is False
    assert resumed_res["previous_paused"] is True

    with store.connect() as conn:
        assert load_learning_settings(conn).paused is False

    actions = _audit_actions(store)
    assert "learning_layer_paused" in actions
    assert "learning_layer_resumed" in actions
