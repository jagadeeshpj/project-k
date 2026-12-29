"""P10 tests for /api/learning/* FastAPI routes."""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.core import Store
from backend.learning import scheduler
from backend.learning.controls import apply_control, run_drift_monitor
from backend.learning.critic import review_closed_paper_trade, review_shadow_candidate
from backend.learning.lessons import create_candidate_lesson
from backend.learning.mistakes import record_mistake
from backend.learning.registry import record_trial, register_strategy_version
from backend.learning.routes import DATA_NOTICE, learning_router
from backend.learning.schema import ensure_learning_schema


def _make_app(store: Store, *, allow_local: bool = True) -> FastAPI:
    app = FastAPI()

    def _guard(_request):
        if not allow_local:
            raise HTTPException(403, "Open settings on the local Nexus address")

    app.include_router(learning_router(lambda: store, _guard))
    return app


def _seed_proposal_with_validation(
    store: Store,
    *,
    strategy_id: str = "swing_default",
    parent_version: str = "V1.0",
    candidate_version: str = "V1.1",
    outcome: str = "ACCEPT_FOR_REVIEW",
    data_source: str = "SHADOW",
    with_validation: bool = True,
    holdout_key: str = "hk-1",
) -> int:
    now = int(time.time())
    with store.connect() as conn:
        ensure_learning_schema(conn)
        has_parent = conn.execute(
            "SELECT 1 FROM learning_strategy_versions WHERE strategy_id=? AND version=?",
            (strategy_id, parent_version),
        ).fetchone()
        if not has_parent:
            register_strategy_version(
                store,
                strategy_id=strategy_id,
                version=parent_version,
                parent_version=None,
                horizon="swing",
                parameters={"min_score": 60, "min_reward_risk": 2.0, "stop_pct": 2.0, "target_pct": 4.0},
                status="MONITOR",
                data_source="PAPER",
                conn=conn,
                now=now,
            )
        register_strategy_version(
            store,
            strategy_id=strategy_id,
            version=candidate_version,
            parent_version=parent_version,
            horizon="swing",
            parameters={"min_score": 65, "min_reward_risk": 2.0, "stop_pct": 2.0, "target_pct": 4.0},
            status="SHADOW",
            data_source=data_source,
            conn=conn,
            now=now,
        )
        cur = conn.execute(
            """INSERT INTO learning_proposals (
                lineage_id, strategy_id, parent_version, candidate_version,
                parameter_name, old_value_json, new_value_json,
                hypothesis, expected_improvement, evidence_ids_json,
                trial_number, status, proposer, created_at
            ) VALUES (?, ?, ?, ?, 'min_score', '60', '65', 'Tighten score', 'Lower drawdown', '["m1"]', 1, 'VALIDATED', 'deterministic_grid', ?)""",
            ("lin-swing", strategy_id, parent_version, candidate_version, now),
        )
        proposal_id = int(cur.lastrowid)
        record_trial(
            store,
            lineage_id="lin-swing",
            strategy_id=strategy_id,
            candidate_version=candidate_version,
            proposal_id=proposal_id,
            hypothesis="Tighten score",
            conn=conn,
            now=now,
        )
        if with_validation:
            conn.execute(
                """INSERT INTO learning_validations (
                    proposal_id, strategy_id, candidate_version, parent_version,
                    holdout_key, outcome, data_source, sample_total, sample_holdout,
                    seed, code_version, windows_json, parameters_json, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 320, 110, 42, 'abc123', '{}', '{}', '{}', ?)""",
                (proposal_id, strategy_id, candidate_version, parent_version, holdout_key, outcome, data_source, now),
            )
    return proposal_id


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "test_p10_routes.db")


@pytest.fixture()
def client(store):
    return TestClient(_make_app(store))


def test_all_read_routes_empty_db(client):
    endpoints = [
        "/api/learning/status",
        "/api/learning/summary",
        "/api/learning/registry",
        "/api/learning/mistakes",
        "/api/learning/bugs",
        "/api/learning/critic",
        "/api/learning/lessons",
        "/api/learning/controls",
        "/api/learning/drift",
        "/api/learning/proposals",
        "/api/learning/validations",
        "/api/learning/accountability",
        "/api/learning/runs",
        "/api/learning/settings",
    ]
    for path in endpoints:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} failed: {resp.text}"

    status = client.get("/api/learning/status").json()
    assert status["state"] == "WAITING_FOR_DATA"
    assert status["paused"] is False
    assert status["labeled_total"] == 0
    assert status["data_notice"] == DATA_NOTICE

    summary = client.get("/api/learning/summary").json()
    assert summary["data_readiness"]["validation_status"] == "INSUFFICIENT_DATA"
    assert "paper" in summary["critic"]
    assert "shadow" in summary["critic"]


def test_populated_reads_separate_paper_and_shadow_and_exclude_synthetic(store, client):
    now = int(time.time())
    with store.connect() as conn:
        ensure_learning_schema(conn)
        conn.execute(
            "INSERT INTO candidate_outcomes (symbol, candidate_id, data_source, labeled_at) VALUES (?, ?, ?, ?)",
            ("RELIANCE", "c1", "PAPER", now),
        )
        conn.execute(
            "INSERT INTO candidate_outcomes (symbol, candidate_id, data_source, labeled_at) VALUES (?, ?, ?, ?)",
            ("TCS", "c2", "SHADOW", now),
        )
        conn.execute(
            "INSERT INTO candidate_outcomes (symbol, candidate_id, data_source, labeled_at) VALUES (?, ?, ?, ?)",
            ("SYNTHETIC_FOO", "c3", "SYNTHETIC", now),
        )
        conn.execute(
            "INSERT INTO candidate_outcomes (symbol, candidate_id, data_source, labeled_at) VALUES (?, ?, ?, ?)",
            ("INFY", "c4", "FIXTURE", now),
        )

    record_mistake(
        store,
        symbol="RELIANCE",
        horizon="swing",
        verdict="SKIP",
        data_source="PAPER",
        classify_kwargs={"system_defect": True},
        bug_summary="bug in indicator",
    )
    record_mistake(
        store,
        symbol="TCS",
        horizon="swing",
        verdict="ENTER",
        data_source="SHADOW",
        classify_kwargs={"data_issue": True},
    )
    review_closed_paper_trade(
        store,
        order_id=101,
        symbol="RELIANCE",
        horizon="swing",
        net_pnl_paise=50000,
        net_risk_paise=25000,
        data_source="PAPER",
    )
    review_shadow_candidate(
        store,
        candidate_id="cand-202",
        symbol="TCS",
        horizon="swing",
        net_r=0.75,
        data_source="SHADOW",
    )
    create_candidate_lesson(
        store,
        pattern_key="gap_up_fade",
        lesson_text="Watch opening range",
        evidence_ids=["e1"],
        symbol="TCS",
        data_source="SHADOW",
    )
    run_drift_monitor(
        store,
        "INDICATOR_DIST",
        {"psi": 0.35, "z_shift": 3.0},
    )
    _seed_proposal_with_validation(store)

    status = client.get("/api/learning/status").json()
    assert status["labeled_total"] == 2
    assert status["open_bugs"] == 1
    assert status["pending_approvals"] == 1

    summary = client.get("/api/learning/summary").json()
    assert summary["data_readiness"]["paper_labeled"] == 1
    assert summary["data_readiness"]["shadow_labeled"] == 1
    assert summary["data_readiness"]["excluded_rows"] == 2
    assert summary["critic"]["paper"]["count"] == 1
    assert summary["critic"]["shadow"]["count"] == 1
    assert summary["mistake_counts_by_source"]["PAPER"]["SYSTEM_DEFECT"] == 1
    assert summary["mistake_counts_by_source"]["SHADOW"]["DATA"] == 1
    assert summary["lesson_counts"]["CANDIDATE"] == 1

    critic = client.get("/api/learning/critic").json()
    assert len(critic["paper_trades"]) == 1
    assert len(critic["shadow_candidates"]) == 1
    assert critic["summary"]["PAPER"]["count"] == 1
    assert critic["summary"]["SHADOW"]["count"] == 1

    assert len(client.get("/api/learning/bugs").json()["items"]) == 1
    assert len(client.get("/api/learning/mistakes?data_source=PAPER").json()["items"]) == 1
    assert len(client.get("/api/learning/lessons?state=CANDIDATE&symbol=TCS").json()["items"]) == 1
    assert len(client.get("/api/learning/drift?monitor_type=INDICATOR_DIST").json()["items"]) == 1
    assert len(client.get("/api/learning/proposals").json()["items"]) == 1
    assert len(client.get("/api/learning/validations").json()["items"]) == 1

    registry = client.get("/api/learning/registry").json()
    assert len(registry["versions"]) == 2
    assert registry["trial_counts"]["lin-swing"] == 1


def test_settings_put_valid_and_validation_errors(client):
    defaults = client.get("/api/learning/settings").json()
    defaults["min_total_signals"] = 400
    defaults["min_holdout_signals"] = 120
    resp = client.put("/api/learning/settings", json=defaults)
    assert resp.status_code == 200
    assert resp.json()["min_total_signals"] == 400

    # Extra key rejected with 422
    bad_extra = dict(defaults, unexpected_flag=True)
    assert client.put("/api/learning/settings", json=bad_extra).status_code == 422

    # Invalid bounds (holdout >= total) rejected with 422
    bad_bounds = dict(defaults, min_total_signals=100, min_holdout_signals=100)
    assert client.put("/api/learning/settings", json=bad_bounds).status_code == 422


def test_pause_and_unpause(client):
    resp = client.post("/api/learning/pause", json={"paused": True, "reason": "maintenance"})
    assert resp.status_code == 200
    assert resp.json()["paused"] is True
    assert client.get("/api/learning/status").json()["state"] == "PAUSED"

    resp = client.post("/api/learning/pause", json={"paused": False, "reason": "done"})
    assert resp.status_code == 200
    assert resp.json()["paused"] is False
    assert client.get("/api/learning/status").json()["paused"] is False


def test_control_disable(store, client):
    with store.connect() as conn:
        ensure_learning_schema(conn)
    ctrl = apply_control(
        store,
        control_type="COOLDOWN",
        scope_key="RELIANCE",
        reason="repeated failure",
    )
    assert client.get("/api/learning/controls?active_only=true").json()["items"]

    resp = client.post(
        f"/api/learning/controls/{ctrl['id']}/disable",
        json={"reason": "reviewed"},
    )
    assert resp.status_code == 200
    assert resp.json()["active"] is False
    assert client.get("/api/learning/controls?active_only=true").json()["items"] == []

    # Unknown control -> 404
    assert client.post("/api/learning/controls/99999/disable", json={"reason": "x"}).status_code == 404


def test_approve_strictly_to_monitor_and_error_mappings(store, client):
    pid = _seed_proposal_with_validation(store, candidate_version="V1.1", holdout_key="hk-approve")

    # Automated approver -> 403
    r_auto = client.post(
        f"/api/learning/proposals/{pid}/approve",
        json={"approver": "auto", "note": "nope"},
    )
    assert r_auto.status_code == 403

    # Human approver -> MONITOR only (never PAPER_AUTHORIZED)
    r_ok = client.post(
        f"/api/learning/proposals/{pid}/approve",
        json={"approver": "alice", "note": "looks solid"},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["promoted_status"] == "MONITOR"
    assert body["status"] == "APPROVED"

    with store.connect() as conn:
        row = conn.execute(
            "SELECT status FROM learning_strategy_versions WHERE strategy_id='swing_default' AND version='V1.1'"
        ).fetchone()
    assert row[0] == "MONITOR"

    # Already decided -> 409
    r_dup = client.post(
        f"/api/learning/proposals/{pid}/approve",
        json={"approver": "alice", "note": "again"},
    )
    assert r_dup.status_code == 409

    # Missing proposal -> 404
    r_missing = client.post(
        "/api/learning/proposals/99999/approve",
        json={"approver": "alice", "note": "missing"},
    )
    assert r_missing.status_code == 404

    # REJECT outcome validation -> 400
    pid_bad = _seed_proposal_with_validation(
        store,
        candidate_version="V1.2",
        outcome="REJECT",
        holdout_key="hk-reject-val",
    )
    r_bad = client.post(
        f"/api/learning/proposals/{pid_bad}/approve",
        json={"approver": "alice", "note": "try"},
    )
    assert r_bad.status_code == 400


def test_reject_proposal_and_rollback(store, client):
    pid = _seed_proposal_with_validation(store, candidate_version="V1.1", holdout_key="hk-r1")

    # Empty approver -> 403
    assert (
        client.post(f"/api/learning/proposals/{pid}/reject", json={"approver": "   "}).status_code
        == 403
    )

    r_rej = client.post(
        f"/api/learning/proposals/{pid}/reject",
        json={"approver": "bob", "note": "insufficient edge"},
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["status"] == "REJECTED"

    # Approve V1.2 then roll back to V1.0
    pid2 = _seed_proposal_with_validation(store, candidate_version="V1.2", holdout_key="hk-r2")
    assert (
        client.post(
            f"/api/learning/proposals/{pid2}/approve",
            json={"approver": "bob", "note": "monitor it"},
        ).status_code
        == 200
    )

    r_rb = client.post(
        "/api/learning/registry/swing_default/rollback",
        json={"reason": "drift observed"},
    )
    assert r_rb.status_code == 200
    rb = r_rb.json()
    assert rb["retired_version"] == "V1.2"
    assert rb["restored_version"] == "V1.0"

    assert (
        client.post("/api/learning/registry/unknown_strat/rollback", json={"reason": "x"}).status_code
        == 404
    )


def test_non_localhost_guard_blocks_all_routes(store):
    remote_client = TestClient(_make_app(store, allow_local=False))
    assert remote_client.get("/api/learning/status").status_code == 403
    assert remote_client.get("/api/learning/settings").status_code == 403
    assert remote_client.post("/api/learning/pause", json={"paused": True}).status_code == 403
    assert remote_client.post("/api/learning/runs/trigger", json={"job_type": "housekeeping"}).status_code == 403


def test_offline_trigger_gates_and_execution(store, client, monkeypatch):
    # Unsupported job_type -> 422
    assert (
        client.post("/api/learning/runs/trigger", json={"job_type": "train_llm"}).status_code == 422
    )

    # Blocked during market hours -> 409
    monkeypatch.setattr(scheduler, "is_market_hours_ist", lambda now_ts=None: True)
    r_mkt = client.post("/api/learning/runs/trigger", json={"job_type": "housekeeping"})
    assert r_mkt.status_code == 409
    assert r_mkt.json()["detail"] == "MARKET_HOURS_BLOCKED"

    # Outside market hours, blocked when paused -> 409
    monkeypatch.setattr(scheduler, "is_market_hours_ist", lambda now_ts=None: False)
    client.post("/api/learning/pause", json={"paused": True, "reason": "hold"})
    r_paused = client.post("/api/learning/runs/trigger", json={"job_type": "housekeeping"})
    assert r_paused.status_code == 409
    assert r_paused.json()["detail"] == "LEARNING_PAUSED"
    client.post("/api/learning/pause", json={"paused": False, "reason": "resume"})

    # Blocked during emergency stop -> 409
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES ('emergency_stop', 'true')"
        )
    r_estop = client.post("/api/learning/runs/trigger", json={"job_type": "housekeeping"})
    assert r_estop.status_code == 409
    assert r_estop.json()["detail"] == "EMERGENCY_STOP_ACTIVE"
    with store.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key='emergency_stop'")

    # Succeeds offline when clear
    r_ok = client.post("/api/learning/runs/trigger", json={"job_type": "housekeeping"})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["ran"] is True
    assert body["state"] == "COMPLETED"
    assert "expired_lessons" in body["outcome"]
    assert "expired_controls" in body["outcome"]
    assert "seeded_v1_count" in body["outcome"]
    assert "critic" in body["outcome"]

    runs = client.get("/api/learning/runs").json()["items"]
    assert len(runs) == 1
    assert runs[0]["job_type"] == "housekeeping"
    assert runs[0]["state"] == "COMPLETED"


def test_app_registers_learning_routes():
    from backend.app import app

    paths = set(app.openapi()["paths"].keys())
    assert "/api/learning/status" in paths
    assert "/api/learning/proposals/{proposal_id}/approve" in paths
    assert "/api/learning/runs/trigger" in paths
    assert "/api/learning/settings" in paths
