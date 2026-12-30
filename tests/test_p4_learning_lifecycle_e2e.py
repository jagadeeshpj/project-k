"""Phase 4 end-to-end tests: persistent learning memory & outcome traceability.

All tests run on isolated ``tmp_path`` SQLite databases. Live ``data/nexus.db``,
port 8001, paid AI slots, and live-execution locks are never touched.
"""

from __future__ import annotations

import json
import sqlite3

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from backend import core, strategy_book, trading_mode
from backend.learning.accountability import (
    get_prediction_trace,
    record_prediction,
    score_prediction,
)
from backend.learning.config import (
    LearningSettings,
    load_learning_settings,
    save_learning_settings,
)
from backend.learning.critic import review_shadow_candidate
from backend.learning.evolver import propose_candidate
from backend.learning.lessons import (
    activate_lesson,
    create_candidate_lesson,
    expire_stale_lessons,
    retire_lesson,
    retrieve_advisory_lessons,
    validate_lesson,
)
from backend.learning.registry import seed_v1_from_strategy_book
from backend.learning.routes import learning_router
from backend.learning.schema import ensure_learning_schema
from backend.learning.validator import SignalRecord, validate_candidate


def _make_store(tmp_path, name: str = "p4_lifecycle.db") -> core.Store:
    store = core.Store(str(tmp_path / name))
    store.init()
    with store.connect() as conn:
        ensure_learning_schema(conn)
    return store


def _make_client(store: core.Store, *, allow_local: bool = True) -> TestClient:
    app = FastAPI()

    def _guard(_request):
        if not allow_local:
            raise HTTPException(403, "Open settings on the local Nexus address")

    app.include_router(learning_router(lambda: store, _guard))
    return TestClient(app)


def _make_walk_forward_signals(
    n_total: int = 360,
    *,
    start_ts: int = 1_700_000_000,
    step_s: int = 3600,
    symbol_prefix: str = "INFY",
) -> list[SignalRecord]:
    signals: list[SignalRecord] = []
    for i in range(n_total):
        decision_ts = start_ts + i * step_s
        feature_ts = decision_ts - 60
        outcome_ts = decision_ts + 1800
        mod = i % 3
        if mod == 0:
            gross_pct = 2.4 + (0.15 if i % 2 == 0 else -0.05)
            cand_taken = True
            parent_taken = False
        elif mod == 1:
            gross_pct = -0.6 + (0.2 if i % 2 == 0 else -0.2)
            cand_taken = False
            parent_taken = True
        else:
            gross_pct = -1.2 + (0.1 if i % 2 == 0 else -0.1)
            cand_taken = False
            parent_taken = True
        signals.append(
            SignalRecord(
                symbol=f"{symbol_prefix}{i % 5}",
                decision_ts=decision_ts,
                feature_ts=feature_ts,
                outcome_ts=outcome_ts,
                gross_return_pct=gross_pct,
                risk_r=1.0,
                price=100.0,
                notional_rupees=10_000.0,
                product="intraday",
                data_source="SHADOW",
                parent_taken=parent_taken,
                candidate_taken=cand_taken,
            )
        )
    return signals


def test_full_lifecycle_trace_and_provider_independent_memory(tmp_path):
    store = _make_store(tmp_path)
    base_ts = 1_700_000_000
    seed_v1_from_strategy_book(store, now=base_ts)

    with store.connect() as conn:
        book_before = strategy_book.load(conn).model_dump()
        defaults = load_learning_settings(conn)
        assert defaults.advisory_notes_enabled is False
        assert defaults.agent_predictions_enabled is False

    # 1. Record prediction while active provider is Groq.
    pred = record_prediction(
        store,
        symbol="TCS",
        agent="Technical Analyst",
        prediction={
            "direction": "UP",
            "horizon": "swing_5d",
            "move_bucket": "SMALL_UP",
            "probability": 0.74,
            "evidence_refs": ["breakout:15m", "cand-tcs-001"],
            "invalidation": "Close below 3850",
        },
        decision_id=101,
        opportunity_id="cand-tcs-001",
        regime="TREND",
        data_source="SHADOW",
        provider="groq",
        model="llama-3.3-70b-versatile",
        verdict="APPROVE",
        created_at=base_ts,
    )
    assert pred is not None
    pid = pred["prediction_id"]
    assert pid.startswith("pred-")
    assert pred["provider"] == "groq"
    assert pred["model"] == "llama-3.3-70b-versatile"
    assert pred["verdict"] == "APPROVE"
    assert pred["target_ts"] == base_ts + 5 * 86400
    assert pred["outcome_horizon"]["duration_seconds"] == 5 * 86400

    # Incomplete trace after prediction alone.
    with store.connect() as conn:
        t1 = get_prediction_trace(conn, pid)
        assert t1 is not None
        assert t1["trace_complete"] is False
        assert t1["candidate_outcomes"] == []
        assert t1["critic_reviews"] == []
        assert t1["lessons"] == []
        assert t1["validations"] == []

    # 2. Record no-lookahead candidate_outcome (evaluated/labeled strictly after prediction).
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO candidate_outcomes (
                symbol, candidate_id, state_at_decision, strategy, horizon,
                reference_price, evaluated_at, ret_1d_pct, mfe_pct, mae_pct,
                data_source, net_ret_1d_pct, cost_pct, labeled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "TCS",
                "cand-tcs-001",
                "APPROVED",
                "swing_default",
                "swing_5d",
                3900.0,
                base_ts + 86400,
                1.85,
                2.4,
                -0.4,
                "SHADOW",
                1.62,
                0.23,
                base_ts + 90000,
            ),
        )

    score_prediction(store, pid, realized_outcome=1.62)

    # 3. Record post-trade critic review linked to the same candidate/decision.
    critic_rev = review_shadow_candidate(
        store,
        candidate_id="cand-tcs-001",
        symbol="TCS",
        horizon="swing_5d",
        decision_id=101,
        net_r=1.62,
        mfe_pct=2.4,
        mae_pct=-0.4,
        hold_seconds=86400,
        exit_reason="TARGET_HIT",
        regime="TREND",
        data_source="SHADOW",
        llm_raw_response=json.dumps(
            {
                "abstain": False,
                "hypotheses": [
                    {
                        "hypothesis": "Breakout held above prior range with clean follow-through.",
                        "evidence_ids": ["cand-tcs-001", pid],
                        "confidence": 0.72,
                    }
                ],
            }
        ),
        valid_evidence_ids={"cand-tcs-001", pid},
    )

    # 4. Create candidate lesson citing critic & prediction evidence (still unvalidated).
    lesson = create_candidate_lesson(
        store,
        pattern_key="swing_breakout_hold",
        lesson_text="Prefer swing breakouts that retain volume on retest.",
        evidence_ids=[f"critic:{critic_rev['id']}", pid, "cand-tcs-001"],
        symbol="TCS",
        horizon="swing_5d",
        mistake_class="THESIS",
        data_source="SHADOW",
        expiry_days=30,
        now=base_ts + 95000,
    )

    # Trace is still incomplete while lesson is CANDIDATE (unvalidated).
    with store.connect() as conn:
        t_cand = get_prediction_trace(conn, pid)
        assert t_cand is not None
        assert len(t_cand["candidate_outcomes"]) == 1
        assert len(t_cand["critic_reviews"]) == 1
        assert len(t_cand["lessons"]) == 1
        assert t_cand["lessons"][0]["state"] == "CANDIDATE"
        assert t_cand["trace_complete"] is False

    # 5a. Validate lesson via deterministic block bootstrap.
    validated_lesson = validate_lesson(
        store,
        lesson["id"],
        shadow_outcomes=[0.8 + (0.1 if i % 3 == 0 else -0.05) for i in range(40)],
        holdout_key="hkey_tcs_lesson_001",
        trial_count=1,
        seed=42,
        now=base_ts + 100000,
    )
    assert validated_lesson["state"] == "VALIDATED"
    assert validated_lesson["passed"] is True

    # 5b. Run walk-forward strategy validation producing a learning_validations row.
    proposal = propose_candidate(
        store,
        strategy_id="swing_default",
        lineage_id="lin_p4_e2e",
        horizon="swing",
        parameter_name="min_score",
        direction="UP",
        hypothesis="Filter low-conviction entries on swing breakouts",
        expected_improvement="Higher mean net R after costs",
        evidence_ids=[f"critic:{critic_rev['id']}", pid],
        now=base_ts + 100100,
    )
    val_result = validate_candidate(
        store,
        proposal_id=proposal["id"],
        strategy_id="swing_default",
        lineage_id="lin_p4_e2e",
        parent_version=proposal["parent_version"],
        candidate_version=proposal["candidate_version"],
        parameters={proposal["parameter_name"]: proposal["new_value"]},
        signals=_make_walk_forward_signals(360, start_ts=base_ts + 200000),
        data_source="SHADOW",
        seed=42,
        now=base_ts + 100200,
    )
    assert val_result["outcome"] == "ACCEPT_FOR_REVIEW"

    # 6. Full end-to-end trace returns all linked artifacts & trace_complete=True.
    with store.connect() as conn:
        trace = get_prediction_trace(conn, pid)
        assert trace is not None
        assert trace["prediction_id"] == pid
        assert trace["prediction"]["agent"] == "Technical Analyst"
        assert trace["prediction"]["symbol"] == "TCS"
        assert trace["prediction"]["horizon"] == "swing_5d"
        assert trace["prediction"]["provider"] == "groq"
        assert trace["prediction"]["model"] == "llama-3.3-70b-versatile"
        assert trace["prediction"]["verdict"] == "APPROVE"
        assert trace["prediction"]["direction"] == "UP"
        assert trace["prediction"]["timestamp"] == base_ts
        assert len(trace["candidate_outcomes"]) == 1
        assert trace["candidate_outcomes"][0]["candidate_id"] == "cand-tcs-001"
        assert len(trace["critic_reviews"]) == 1
        assert trace["critic_reviews"][0]["id"] == critic_rev["id"]
        assert len(trace["lessons"]) == 1
        assert trace["lessons"][0]["id"] == lesson["id"]
        assert trace["lessons"][0]["state"] == "VALIDATED"
        assert len(trace["validations"]) == 1
        assert trace["validations"][0]["id"] == val_result["id"]
        assert trace["trace_complete"] is True

        # Lookup by integer PK resolves the exact same trace.
        trace_by_pk = get_prediction_trace(conn, pred["id"])
        assert trace_by_pk is not None
        assert trace_by_pk["prediction_id"] == pid
        assert get_prediction_trace(conn, "pred-does-not-exist") is None

    # 7. Default-OFF flag returns [] and NEVER auto-enables advisory_notes_enabled.
    with store.connect() as conn:
        assert (
            retrieve_advisory_lessons(
                conn,
                horizon="swing_5d",
                symbol="TCS",
                now=base_ts + 105000,
                require_enabled_flag=True,
            )
            == []
        )
        assert load_learning_settings(conn).advisory_notes_enabled is False

        # Direct call with require_enabled_flag=False still returns only validated non-expired.
        direct_notes = retrieve_advisory_lessons(
            conn,
            horizon="swing_5d",
            symbol="TCS",
            now=base_ts + 105000,
            require_enabled_flag=False,
        )
        assert len(direct_notes) == 1

    # 8. Explicit operator opt-in unlocks provider-independent retrieval (caller switched to Gemini).
    active_provider = "gemini"
    assert active_provider != pred["provider"]
    save_learning_settings(
        store,
        LearningSettings(advisory_notes_enabled=True),
        actor="operator",
    )
    with store.connect() as conn:
        retrieved = retrieve_advisory_lessons(
            conn,
            horizon="swing_5d",
            symbol="TCS",
            now=base_ts + 105000,
            require_enabled_flag=True,
        )
        assert len(retrieved) == 1
        item = retrieved[0]
        assert item["id"] == lesson["id"]
        assert item["horizon"] == "swing_5d"
        assert item["expires_at"] == lesson["expires_at"]
        assert item["source_evidence"] == [f"critic:{critic_rev['id']}", pid, "cand-tcs-001"]
        assert item["text"] == "Prefer swing breakouts that retain volume on retest."
        assert item["note"].startswith("[UNTRUSTED LESSON] ")
        assert item["validation_status"] == "VALIDATED"
        assert item["provider_independent"] is True

        # Horizon and symbol filters exclude mismatches.
        assert (
            retrieve_advisory_lessons(
                conn,
                horizon="intraday",
                symbol="TCS",
                now=base_ts + 105000,
            )
            == []
        )
        assert (
            retrieve_advisory_lessons(
                conn,
                horizon="swing_5d",
                symbol="RELIANCE",
                now=base_ts + 105000,
            )
            == []
        )

        # Risk limits and live-execution locks are completely untouched.
        assert strategy_book.load(conn).model_dump() == book_before
    assert trading_mode.REAL_ORDERS_PERMITTED is False

    # 9. Trace HTTP route returns 200 for known prediction_id and 404 for unknown.
    client = _make_client(store)
    resp_ok = client.get(f"/api/learning/trace/{pid}")
    assert resp_ok.status_code == 200
    body = resp_ok.json()
    assert body["prediction_id"] == pid
    assert body["trace_complete"] is True
    assert body["prediction"]["provider"] == "groq"

    assert client.get("/api/learning/trace/pred-unknown-999").status_code == 404

    remote_client = _make_client(store, allow_local=False)
    assert remote_client.get(f"/api/learning/trace/{pid}").status_code == 403


def test_expired_unvalidated_rejected_synthetic_excluded_and_no_overwrite(tmp_path):
    store = _make_store(tmp_path, name="p4_guards.db")
    base_ts = 1_700_000_000
    save_learning_settings(store, LearningSettings(advisory_notes_enabled=True), actor="operator")

    # Validated & activated lesson (expires in 2 days)
    good = create_candidate_lesson(
        store,
        pattern_key="orb_confirm",
        lesson_text="Require volume above average on opening range breakout.",
        evidence_ids=["ev-good-1"],
        symbol="RELIANCE",
        horizon="intraday",
        data_source="SHADOW",
        expiry_days=2,
        now=base_ts,
    )
    validate_lesson(
        store,
        good["id"],
        shadow_outcomes=[0.7] * 35,
        holdout_key="h_good_orb",
        trial_count=1,
        seed=42,
        now=base_ts + 10,
    )
    activate_lesson(store, good["id"], now=base_ts + 20)

    # Failed candidate version sharing the same pattern_key must NOT overwrite validated lesson.
    failed_cand = create_candidate_lesson(
        store,
        pattern_key="orb_confirm",
        lesson_text="Unproven override candidate text.",
        evidence_ids=["ev-fail-1"],
        symbol="RELIANCE",
        horizon="intraday",
        data_source="SHADOW",
        expiry_days=30,
        now=base_ts + 30,
    )
    failed_res = validate_lesson(
        store,
        failed_cand["id"],
        shadow_outcomes=[(-0.6 if i % 2 == 0 else 0.1) for i in range(35)],
        holdout_key="h_fail_orb",
        trial_count=2,
        seed=42,
        now=base_ts + 40,
    )
    assert failed_res["state"] == "CANDIDATE"
    assert failed_res["passed"] is False

    # Re-validating an already ACTIVE/VALIDATED lesson is rejected (cannot overwrite).
    with pytest.raises(ValueError, match="CANDIDATE"):
        validate_lesson(
            store,
            good["id"],
            shadow_outcomes=[-1.0] * 35,
            holdout_key="h_overwrite_attempt",
            trial_count=3,
            now=base_ts + 50,
        )

    # Retired lesson is never returned.
    retired = create_candidate_lesson(
        store,
        pattern_key="old_pattern",
        lesson_text="Old retired note.",
        evidence_ids=["ev-ret-1"],
        symbol="RELIANCE",
        horizon="intraday",
        data_source="SHADOW",
        expiry_days=30,
        now=base_ts,
    )
    validate_lesson(
        store,
        retired["id"],
        shadow_outcomes=[0.6] * 35,
        holdout_key="h_ret_orb",
        trial_count=1,
        now=base_ts + 10,
    )
    retire_lesson(store, retired["id"], actor="operator", reason="obsolete", now=base_ts + 60)

    # Inject a synthetic row directly to confirm retrieval defense-in-depth skips it.
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO learning_lessons (
                symbol, pattern_key, horizon, lesson_text, state,
                evidence_ids_json, trial_count, sample_size,
                validation_stats_json, created_at, validated_at,
                activated_at, expires_at, data_source
            ) VALUES (?, ?, ?, ?, 'ACTIVE', '["syn-1"]', 1, 40, '{"passed": true}', ?, ?, ?, ?, 'SYNTHETIC')""",
            ("RELIANCE", "syn_pat", "intraday", "Synthetic note", base_ts, base_ts, base_ts, base_ts + 999999),
        )

    # Before expiry: only the validated/active good lesson is returned.
    with store.connect() as conn:
        rows = retrieve_advisory_lessons(
            conn,
            symbol="RELIANCE",
            horizon="intraday",
            now=base_ts + 100,
        )
        assert [r["id"] for r in rows] == [good["id"]]
        assert rows[0]["text"] == "Require volume above average on opening range breakout."

        # After expiry (even before expire_stale_lessons runs): excluded.
        assert (
            retrieve_advisory_lessons(
                conn,
                symbol="RELIANCE",
                horizon="intraday",
                now=base_ts + 3 * 86400,
            )
            == []
        )

    assert expire_stale_lessons(store, now=base_ts + 3 * 86400) >= 1


def test_settings_flag_metadata_and_unique_prediction_ids(tmp_path):
    store = _make_store(tmp_path, name="p4_settings.db")
    client = _make_client(store)

    resp = client.get("/api/learning/settings")
    assert resp.status_code == 200
    data = resp.json()
    assert data["advisory_notes_enabled"] is False
    assert data["agent_predictions_enabled"] is False

    meta = data["flag_metadata"]
    assert set(meta.keys()) == {"advisory_notes_enabled", "agent_predictions_enabled"}
    for flag_name in ("advisory_notes_enabled", "agent_predictions_enabled"):
        entry = meta[flag_name]
        assert entry["default"] is False
        assert entry["explicit_opt_in_required"] is True
        assert entry["auto_enable_allowed"] is False
        assert isinstance(entry["description"], str) and entry["description"]

    # Round-tripping GET payload back to PUT succeeds without persisting flag_metadata.
    data["min_total_signals"] = 350
    put_ok = client.put("/api/learning/settings", json=data)
    assert put_ok.status_code == 200
    assert put_ok.json()["min_total_signals"] == 350
    assert put_ok.json()["advisory_notes_enabled"] is False
    assert put_ok.json()["agent_predictions_enabled"] is False
    assert "flag_metadata" not in put_ok.json()

    # Unknown extra keys remain strictly rejected with 422.
    bad = dict(data, random_unknown_flag=True)
    assert client.put("/api/learning/settings", json=bad).status_code == 422

    # Unique prediction_id enforcement.
    p1 = record_prediction(
        store,
        symbol="HDFCBANK",
        agent="Momentum",
        prediction={"direction": "UP", "horizon": "30m", "probability": 0.65},
        prediction_id="pred-unique-1",
        provider="groq",
        created_at=1_700_000_000,
    )
    p2 = record_prediction(
        store,
        symbol="HDFCBANK",
        agent="Momentum",
        prediction={"direction": "DOWN", "horizon": "intraday", "probability": 0.6},
        provider="gemini",
        created_at=1_700_000_000,
    )
    assert p1["prediction_id"] == "pred-unique-1"
    assert p1["target_ts"] == 1_700_001_800
    assert p2["prediction_id"] != p1["prediction_id"]
    assert p2["target_ts"] == 1_700_021_600

    with pytest.raises(sqlite3.IntegrityError):
        record_prediction(
            store,
            symbol="HDFCBANK",
            agent="Momentum",
            prediction={"direction": "UP", "horizon": "30m", "probability": 0.7},
            prediction_id="pred-unique-1",
        )
