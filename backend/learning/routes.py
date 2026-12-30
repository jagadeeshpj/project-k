"""FastAPI routes for the autonomous learning loop dashboard and operator controls.

Safety invariants:
- Every route invokes ``localhost_settings(request)`` so learning settings,
  audit-backed controls, and research state stay local to the workstation.
- Read endpoints strictly separate ``PAPER`` and ``SHADOW`` metrics and exclude
  synthetic/fixture/legacy/test/mock/demo rows from readiness counts.
- Proposal approval promotes strictly to ``MONITOR`` (never ``PAPER_AUTHORIZED``).
- Manual trigger runs only offline housekeeping behind ``scheduler.run_learning_job``
  (fails closed during NSE market hours, active session, emergency stop, or paused).
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.learning import scheduler
from backend.learning.accountability import (
    compute_agent_accountability,
    get_prediction_trace,
)
from backend.learning.approval import (
    approve_proposal,
    get_approval_queue,
    reject_proposal,
    set_learning_paused,
)
from backend.learning.config import (
    LearningSettings,
    load_learning_settings,
    save_learning_settings,
)
from backend.learning.controls import (
    disable_control,
    expire_stale_controls,
    list_controls,
    list_drift_alerts,
)
from backend.learning.critic import (
    critic_from_candidate_outcomes,
    get_activity_journal,
)
from backend.learning.distributed_learning import (
    distributed_learning_metrics,
    run_distributed_learning_cycle,
)
from backend.learning.distributed_schema import ensure_distributed_learning_schema
from backend.learning.lessons import (
    LESSON_STATES,
    expire_stale_lessons,
    list_lessons,
)
from backend.learning.mistakes import (
    list_bugs,
    list_mistakes,
    mistake_counts_by_class,
)
from backend.learning.provenance import is_excluded_source, normalize_data_source
from backend.learning.provider_discovery import discover_free_learning_providers
from backend.learning.registry import (
    get_active_version,
    list_strategy_versions,
    list_trials,
    rollback_strategy_version,
    seed_v1_from_strategy_book,
    trial_count,
)
from backend.learning.schema import ensure_learning_schema

DATA_NOTICE = "No profitability claimed; validation stays INSUFFICIENT_DATA until thresholds are met."

FLAG_METADATA: dict[str, dict[str, Any]] = {
    "advisory_notes_enabled": {
        "default": False,
        "explicit_opt_in_required": True,
        "auto_enable_allowed": False,
        "description": (
            "Opt-in only (default False). When explicitly enabled by the operator, "
            "non-expired validated or active advisory lessons may be retrieved as "
            "untrusted context notes. Never auto-enabled and never relaxes risk limits."
        ),
    },
    "agent_predictions_enabled": {
        "default": False,
        "explicit_opt_in_required": True,
        "auto_enable_allowed": False,
        "description": (
            "Opt-in only (default False). When explicitly enabled by the operator, "
            "optional structured agent prediction metadata is parsed and recorded "
            "for accuracy/Brier accountability without altering verdicts or risk limits."
        ),
    },
}

_PROPOSAL_STATUSES: tuple[str, ...] = ("OPEN", "VALIDATED", "APPROVED", "REJECTED", "EXPIRED")
_ALLOWED_TRIGGER_JOBS: frozenset[str] = frozenset({"housekeeping"})
_DISTRIBUTED_QUEUE_STATES: tuple[str, ...] = (
    "PENDING",
    "RUNNING",
    "COMPLETED",
    "FAILED",
    "QUEUED_NEXT_WINDOW",
    "DEDUPED",
)


class _SettingsPutBody(LearningSettings):
    model_config = ConfigDict(extra="forbid")

    flag_metadata: dict[str, Any] | None = None


class PauseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool
    reason: str = Field("", max_length=300)


class ReasonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field("", max_length=300)


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approver: str = Field(..., max_length=120)
    note: str = Field("", max_length=500)


class TriggerRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_type: str = Field("housekeeping", max_length=64)


def _parse_json_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return default


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _count_labeled_outcomes(conn: sqlite3.Connection) -> dict[str, int]:
    """Count eligible non-synthetic rows in ``candidate_outcomes``, split by source."""
    if not _table_exists(conn, "candidate_outcomes"):
        return {"total": 0, "PAPER": 0, "SHADOW": 0, "excluded": 0}
    rows = conn.execute("SELECT symbol, data_source FROM candidate_outcomes").fetchall()
    paper = 0
    shadow = 0
    excluded = 0
    for row in rows:
        symbol = row[0]
        raw_source = row[1]
        if is_excluded_source(raw_source, symbol):
            excluded += 1
            continue
        source = normalize_data_source(raw_source)
        if source == "PAPER":
            paper += 1
        elif source == "SHADOW":
            shadow += 1
        else:
            excluded += 1
    return {
        "total": paper + shadow,
        "PAPER": paper,
        "SHADOW": shadow,
        "excluded": excluded,
    }


def _build_readiness(conn: sqlite3.Connection, settings: LearningSettings) -> dict[str, Any]:
    counts = _count_labeled_outcomes(conn)
    labeled_total = counts["total"]
    min_total = int(settings.min_total_signals)
    min_holdout = int(settings.min_holdout_signals)
    progress_pct = round(min(100.0, (labeled_total / min_total) * 100.0), 1) if min_total > 0 else 0.0
    ready = labeled_total >= min_total
    return {
        "labeled_total": labeled_total,
        "paper_labeled": counts["PAPER"],
        "shadow_labeled": counts["SHADOW"],
        "excluded_rows": counts["excluded"],
        "min_total_signals": min_total,
        "min_holdout_signals": min_holdout,
        "progress_pct": progress_pct,
        "ready": ready,
        "validation_status": "READY" if ready else "INSUFFICIENT_DATA",
        "data_notice": DATA_NOTICE,
    }


def _value_error_status(err: ValueError) -> int:
    msg = str(err).lower()
    if "not found" in msg or "no active" in msg or "does not exist" in msg:
        return 404
    if "already decided" in msg or "already exists" in msg:
        return 409
    return 400


def _list_validations(
    conn: sqlite3.Connection,
    *,
    proposal_id: int | None = None,
    strategy_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if proposal_id is not None:
        clauses.append("proposal_id=?")
        params.append(int(proposal_id))
    if strategy_id is not None:
        clauses.append("strategy_id=?")
        params.append(strategy_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, int(limit)))
    rows = conn.execute(
        f"SELECT * FROM learning_validations {where} ORDER BY id DESC LIMIT ?",
        tuple(params),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        items.append(
            {
                "id": int(row["id"]),
                "proposal_id": int(row["proposal_id"]) if row["proposal_id"] is not None else None,
                "strategy_id": row["strategy_id"],
                "candidate_version": row["candidate_version"],
                "parent_version": row["parent_version"],
                "holdout_key": row["holdout_key"],
                "outcome": row["outcome"],
                "data_source": row["data_source"],
                "sample_total": int(row["sample_total"]),
                "sample_holdout": int(row["sample_holdout"]),
                "seed": int(row["seed"]),
                "code_version": row["code_version"],
                "windows": _parse_json_safe(row["windows_json"], {}),
                "parameters": _parse_json_safe(row["parameters_json"], {}),
                "report": _parse_json_safe(row["report_json"], {}),
                "created_at": int(row["created_at"]),
            }
        )
    return items


def learning_router(
    current_store,
    localhost_settings,
    *,
    sessions=None,
    rate_buckets=None,
    providers=None,
    ai_router=None,
) -> APIRouter:
    """Create the ``/api/learning`` router wired to the active ``Store``."""
    router = APIRouter(prefix="/api/learning", tags=["learning"])

    def _run_housekeeping(store, _ctx: dict[str, Any]) -> dict[str, Any]:
        expired_lessons = expire_stale_lessons(store)
        expired_controls = expire_stale_controls(store)
        seeded = seed_v1_from_strategy_book(store)
        critic_result = critic_from_candidate_outcomes(store)
        return {
            "expired_lessons": expired_lessons,
            "expired_controls": expired_controls,
            "seeded_v1_count": len(seeded),
            "critic": critic_result,
            "ai_calls_used": 0,
        }

    # --- Read endpoints ---

    @router.get("/status")
    def learning_status(request: Request):
        localhost_settings(request)
        store = current_store()
        now_ts = int(time.time())
        with store.connect() as conn:
            ensure_learning_schema(conn)
            settings = load_learning_settings(conn)
            readiness = _build_readiness(conn, settings)
            pending_approvals = int(
                conn.execute(
                    "SELECT COUNT(*) FROM learning_proposals WHERE status IN ('OPEN','VALIDATED')"
                ).fetchone()[0]
            )
            active_controls = int(
                conn.execute(
                    "SELECT COUNT(*) FROM learning_controls WHERE active=1 AND expires_at>?",
                    (now_ts,),
                ).fetchone()[0]
            )
            open_bugs = int(
                conn.execute(
                    "SELECT COUNT(*) FROM learning_bug_list WHERE status='OPEN'"
                ).fetchone()[0]
            )
            is_running = (
                conn.execute(
                    "SELECT 1 FROM learning_runs WHERE state='RUNNING' LIMIT 1"
                ).fetchone()
                is not None
            )
            quota_used = scheduler.learning_quota_used_today(conn)
            quota_remaining = scheduler.learning_quota_remaining(conn)
            # Surface deterministic & distributed advisory activity even when learning_runs is empty.
            from backend.learning.lessons import ensure_lesson_retrieval_schema, retrieval_impact_summary
            from backend.lifecycle import day_key
            ensure_distributed_learning_schema(conn)
            ensure_lesson_retrieval_schema(conn)
            today_ist = day_key()
            last_run_row = conn.execute(
                "SELECT MAX(COALESCE(finished_at, started_at)) FROM learning_runs"
            ).fetchone()
            last_run_at = int(last_run_row[0]) if last_run_row and last_run_row[0] is not None else None
            last_res_row = conn.execute(
                "SELECT MAX(created_at), COUNT(DISTINCT created_at) FROM learning_task_results"
            ).fetchone()
            last_adv_at = int(last_res_row[0]) if last_res_row and last_res_row[0] is not None else None
            res_today_rows = conn.execute(
                "SELECT created_at FROM learning_task_results"
            ).fetchall()
            advisory_cycles_today = len({
                int(r[0]) for r in res_today_rows
                if r[0] is not None and day_key(float(r[0])) == today_ist
            })
            pu_row = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN status='SUCCESS' THEN 1 ELSE 0 END), SUM(CASE WHEN status!='SUCCESS' THEN 1 ELSE 0 END) FROM learning_provider_usage WHERE day_ist=?",
                (today_ist,),
            ).fetchone()
            ai_calls_today = int(pu_row[0] or 0)
            ai_success_today = int(pu_row[1] or 0)
            ai_failed_today = int(pu_row[2] or 0)
            q_counts = {
                str(r[0]): int(r[1])
                for r in conn.execute("SELECT state, COUNT(*) FROM learning_task_queue GROUP BY state").fetchall()
            }
            p_row = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN scored_at IS NOT NULL THEN 1 ELSE 0 END) FROM learning_agent_predictions"
            ).fetchone()
            total_predictions = int(p_row[0] or 0)
            evaluated_predictions = int(p_row[1] or 0)
            l_counts = {
                str(r[0]): int(r[1])
                for r in conn.execute("SELECT state, COUNT(*) FROM learning_lessons GROUP BY state").fetchall()
            }
            ret_summary = retrieval_impact_summary(conn)

        last_cycle_at = max((x for x in (last_run_at, last_adv_at) if x is not None), default=None)
        if last_cycle_at is None:
            last_cycle_source = "none"
        elif last_adv_at is not None and (last_run_at is None or last_adv_at >= last_run_at):
            last_cycle_source = "advisory_distributed"
        else:
            last_cycle_source = "offline_batch"

        offline_blocked = scheduler.is_market_hours_ist()
        if settings.paused:
            state = "PAUSED"
            state_reason = "Learning loop paused by operator setting."
        elif is_running:
            state = "RUNNING"
            state_reason = "Offline learning batch job is currently executing."
        elif readiness["labeled_total"] < readiness["min_total_signals"]:
            state = "WAITING_FOR_DATA"
            state_reason = f"Labeled outcomes {readiness['labeled_total']}/{readiness['min_total_signals']} below threshold."
        elif advisory_cycles_today > 0:
            state = "IDLE"
            state_reason = (
                f"{advisory_cycles_today} advisory cycle(s) executed today (deterministic/free-only); "
                f"offline batch {'deferred until 15:30 IST' if offline_blocked else 'ready'}."
            )
        elif offline_blocked:
            state = "IDLE"
            state_reason = "Advisory learning enabled during market hours; offline heavy batch runs after 15:30 IST."
        else:
            state = "IDLE"
            state_reason = "Ready for next scheduled advisory or post-close learning cycle."

        return {
            "state": state,
            "state_reason": state_reason,
            "pending_approvals": pending_approvals,
            "active_controls": active_controls,
            "open_bugs": open_bugs,
            "labeled_total": readiness["labeled_total"],
            "min_total_signals": readiness["min_total_signals"],
            "min_holdout_signals": readiness["min_holdout_signals"],
            "progress_pct": readiness["progress_pct"],
            "quota_used": quota_used,
            "quota_remaining": quota_remaining,
            "last_cycle_at": last_cycle_at,
            "last_cycle_source": last_cycle_source,
            "advisory_cycles_today": advisory_cycles_today,
            "ai_calls_today": ai_calls_today,
            "provider_usage_summary": {
                "calls": ai_calls_today,
                "successes": ai_success_today,
                "failures": ai_failed_today,
            },
            "pending_tasks": q_counts.get("PENDING", 0),
            "queued_next_window_tasks": q_counts.get("QUEUED_NEXT_WINDOW", 0),
            "total_predictions": total_predictions,
            "evaluated_predictions": evaluated_predictions,
            "candidate_lessons": l_counts.get("CANDIDATE", 0),
            "validated_lessons": l_counts.get("VALIDATED", 0),
            "active_lessons": l_counts.get("ACTIVE", 0),
            "lesson_retrievals_total": ret_summary["total"],
            "lesson_retrieval_improved_rate": ret_summary["improved_rate"],
            "market_hours_blocked": offline_blocked,
            "offline_batch_market_hours_blocked": offline_blocked,
            "advisory_learning_market_hours_allowed": True,
            "paused": bool(settings.paused),
            "data_notice": DATA_NOTICE,
        }

    @router.get("/summary")
    def learning_summary(request: Request):
        localhost_settings(request)
        store = current_store()
        now_ts = int(time.time())
        with store.connect() as conn:
            ensure_learning_schema(conn)
            settings = load_learning_settings(conn)
            readiness = _build_readiness(conn, settings)
            mistake_counts = mistake_counts_by_class(conn)
            mistake_counts_paper = mistake_counts_by_class(conn, data_source="PAPER")
            mistake_counts_shadow = mistake_counts_by_class(conn, data_source="SHADOW")

            lesson_counts = {state: 0 for state in LESSON_STATES}
            for state, cnt in conn.execute(
                "SELECT state, COUNT(*) FROM learning_lessons GROUP BY state"
            ).fetchall():
                if state in lesson_counts:
                    lesson_counts[state] = int(cnt)

            proposal_counts = {status: 0 for status in _PROPOSAL_STATUSES}
            for status, cnt in conn.execute(
                "SELECT status, COUNT(*) FROM learning_proposals GROUP BY status"
            ).fetchall():
                if status in proposal_counts:
                    proposal_counts[status] = int(cnt)

            active_controls = int(
                conn.execute(
                    "SELECT COUNT(*) FROM learning_controls WHERE active=1 AND expires_at>?",
                    (now_ts,),
                ).fetchone()[0]
            )
            open_bugs = int(
                conn.execute(
                    "SELECT COUNT(*) FROM learning_bug_list WHERE status='OPEN'"
                ).fetchone()[0]
            )
            journal = get_activity_journal(conn, limit=500)

        return {
            "mistake_counts": mistake_counts,
            "mistake_counts_by_source": {
                "PAPER": mistake_counts_paper,
                "SHADOW": mistake_counts_shadow,
            },
            "lesson_counts": lesson_counts,
            "active_controls": active_controls,
            "open_bugs": open_bugs,
            "proposal_counts": proposal_counts,
            "critic": {
                "paper": journal["summary"]["PAPER"],
                "shadow": journal["summary"]["SHADOW"],
            },
            "data_readiness": readiness,
            "data_notice": DATA_NOTICE,
        }

    @router.get("/registry")
    def learning_registry(
        request: Request,
        strategy_id: str | None = Query(None),
        horizon: str | None = Query(None),
    ):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            versions = list_strategy_versions(conn, strategy_id=strategy_id, horizon=horizon)
            seen_sids: dict[str, str] = {}
            for v in versions:
                seen_sids[str(v["strategy_id"])] = str(v["horizon"])
            active_by_horizon: dict[str, dict[str, Any] | None] = {}
            for sid, hzn in seen_sids.items():
                active = get_active_version(conn, sid)
                if active is not None or hzn not in active_by_horizon:
                    active_by_horizon[hzn] = active

            lineages: set[str] = set()
            for row in conn.execute(
                "SELECT DISTINCT lineage_id FROM learning_trial_registry"
            ).fetchall():
                if row[0]:
                    lineages.add(str(row[0]))
            for row in conn.execute(
                "SELECT DISTINCT lineage_id FROM learning_proposals"
            ).fetchall():
                if row[0]:
                    lineages.add(str(row[0]))
            trial_counts = {lid: trial_count(conn, lid) for lid in sorted(lineages)}
            trials = list_trials(conn)

        return {
            "versions": versions,
            "active_by_horizon": active_by_horizon,
            "trial_counts": trial_counts,
            "trials": trials,
        }

    @router.get("/mistakes")
    def learning_mistakes(
        request: Request,
        symbol: str | None = Query(None),
        mistake_class: str | None = Query(None),
        horizon: str | None = Query(None),
        data_source: str | None = Query(None),
        limit: int = Query(200, ge=1, le=500),
    ):
        localhost_settings(request)
        store = current_store()
        try:
            with store.connect() as conn:
                ensure_learning_schema(conn)
                items = list_mistakes(
                    conn,
                    symbol=symbol,
                    mistake_class=mistake_class,
                    horizon=horizon,
                    data_source=data_source,
                    limit=limit,
                )
                counts = mistake_counts_by_class(conn, data_source=data_source)
        except ValueError as err:
            raise HTTPException(422, str(err)) from None
        return {
            "items": items,
            "counts_by_class": counts,
            "data_source": normalize_data_source(data_source) if data_source else None,
        }

    @router.get("/bugs")
    def learning_bugs(
        request: Request,
        status: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            items = list_bugs(conn, status=status, limit=limit)
        return {"items": items}

    @router.get("/critic")
    def learning_critic(
        request: Request,
        data_source: str | None = Query(None),
        symbol: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            return get_activity_journal(
                conn,
                data_source=data_source,
                symbol=symbol,
                limit=limit,
            )

    @router.get("/lessons")
    def learning_lessons(
        request: Request,
        state: str | None = Query(None),
        symbol: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ):
        localhost_settings(request)
        store = current_store()
        try:
            with store.connect() as conn:
                ensure_learning_schema(conn)
                items = list_lessons(conn, state=state, symbol=symbol, limit=limit)
        except ValueError as err:
            raise HTTPException(422, str(err)) from None
        return {"items": items}

    @router.get("/controls")
    def learning_controls(
        request: Request,
        active_only: bool = Query(False),
        limit: int = Query(100, ge=1, le=500),
    ):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            items = list_controls(conn, active_only=active_only, limit=limit)
        return {"items": items}

    @router.get("/drift")
    def learning_drift(
        request: Request,
        monitor_type: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            items = list_drift_alerts(conn, monitor_type=monitor_type, limit=limit)
        return {"items": items}

    @router.get("/proposals")
    def learning_proposals(
        request: Request,
        status: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            items = get_approval_queue(conn, status=status, limit=limit)
        return {"items": items}

    @router.get("/validations")
    def learning_validations(
        request: Request,
        proposal_id: int | None = Query(None),
        strategy_id: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            items = _list_validations(
                conn,
                proposal_id=proposal_id,
                strategy_id=strategy_id,
                limit=limit,
            )
        return {"items": items}

    @router.get("/accountability")
    def learning_accountability(
        request: Request,
        agent: str | None = Query(None),
        data_source: str | None = Query(None),
        min_calibration_sample: int | None = Query(None, ge=1, le=5000),
    ):
        localhost_settings(request)
        store = current_store()
        try:
            with store.connect() as conn:
                ensure_learning_schema(conn)
                return compute_agent_accountability(
                    conn,
                    agent=agent,
                    data_source=data_source,
                    min_calibration_sample=min_calibration_sample,
                )
        except ValueError as err:
            raise HTTPException(422, str(err)) from None

    @router.get("/trace/{prediction_id}")
    def learning_trace(request: Request, prediction_id: str):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            trace = get_prediction_trace(conn, prediction_id)
        if trace is None:
            raise HTTPException(404, f"Prediction trace {prediction_id!r} not found")
        return trace

    @router.get("/runs")
    def learning_runs(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
    ):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            items = scheduler.list_runs(conn, limit=limit)
        return {"items": items}

    @router.get("/settings")
    def learning_settings_get(request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            payload = load_learning_settings(conn).model_dump()
        payload["flag_metadata"] = FLAG_METADATA
        return payload

    # --- Mutating endpoints (all localhost-guarded and audited) ---

    @router.put("/settings")
    def learning_settings_put(request: Request, settings: _SettingsPutBody):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
        clean_settings = LearningSettings.model_validate(
            settings.model_dump(exclude={"flag_metadata"})
        )
        saved = save_learning_settings(store, clean_settings, actor="operator")
        return saved.model_dump()

    @router.post("/pause")
    def learning_pause_toggle(request: Request, body: PauseBody):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
        return set_learning_paused(
            store,
            body.paused,
            actor="operator",
            reason=body.reason,
        )

    @router.post("/controls/{control_id}/disable")
    def learning_control_disable(request: Request, control_id: int, body: ReasonBody):
        localhost_settings(request)
        store = current_store()
        try:
            with store.connect() as conn:
                ensure_learning_schema(conn)
            return disable_control(
                store,
                control_id,
                actor="operator",
                reason=body.reason,
            )
        except ValueError as err:
            raise HTTPException(_value_error_status(err), str(err)) from None

    @router.post("/proposals/{proposal_id}/approve")
    def learning_proposal_approve(request: Request, proposal_id: int, body: DecisionBody):
        localhost_settings(request)
        store = current_store()
        try:
            with store.connect() as conn:
                ensure_learning_schema(conn)
            return approve_proposal(
                store,
                proposal_id,
                approver=body.approver,
                note=body.note,
            )
        except PermissionError as err:
            raise HTTPException(403, str(err)) from None
        except ValueError as err:
            raise HTTPException(_value_error_status(err), str(err)) from None

    @router.post("/proposals/{proposal_id}/reject")
    def learning_proposal_reject(request: Request, proposal_id: int, body: DecisionBody):
        localhost_settings(request)
        store = current_store()
        try:
            with store.connect() as conn:
                ensure_learning_schema(conn)
            return reject_proposal(
                store,
                proposal_id,
                approver=body.approver,
                note=body.note,
            )
        except PermissionError as err:
            raise HTTPException(403, str(err)) from None
        except ValueError as err:
            raise HTTPException(_value_error_status(err), str(err)) from None

    @router.post("/registry/{strategy_id}/rollback")
    def learning_registry_rollback(request: Request, strategy_id: str, body: ReasonBody):
        localhost_settings(request)
        store = current_store()
        try:
            with store.connect() as conn:
                ensure_learning_schema(conn)
            return rollback_strategy_version(
                store,
                strategy_id,
                actor="operator",
                reason=body.reason,
            )
        except ValueError as err:
            raise HTTPException(_value_error_status(err), str(err)) from None

    @router.post("/runs/trigger")
    def learning_runs_trigger(request: Request, body: TriggerRunBody):
        localhost_settings(request)
        if body.job_type not in _ALLOWED_TRIGGER_JOBS:
            raise HTTPException(
                422,
                f"Unsupported job_type {body.job_type!r}; allowed: {sorted(_ALLOWED_TRIGGER_JOBS)}",
            )
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
        result = scheduler.run_learning_job(
            store,
            body.job_type,
            lambda ctx: _run_housekeeping(store, ctx),
            inputs={"triggered_by": "operator", "job_type": body.job_type},
            ai_calls_needed=0,
            rate_buckets=rate_buckets,
        )
        if not result.get("ran"):
            raise HTTPException(409, detail=result.get("reason", "LEARNING_JOB_BLOCKED"))
        return result

    # --- Distributed free-tier learning endpoints ---

    @router.get("/distributed/providers")
    def learning_distributed_providers(request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            ensure_distributed_learning_schema(conn)
            return discover_free_learning_providers(conn, rate_buckets=rate_buckets)

    @router.get("/distributed/metrics")
    def learning_distributed_metrics(request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            ensure_distributed_learning_schema(conn)
            return distributed_learning_metrics(conn, rate_buckets=rate_buckets)

    @router.get("/distributed/queue")
    def learning_distributed_queue(
        request: Request,
        state: str | None = Query(None),
        limit: int = Query(50, ge=1, le=200),
    ):
        localhost_settings(request)
        normalized_state: str | None = None
        if state is not None and state.strip():
            normalized_state = state.strip().upper()
            if normalized_state not in _DISTRIBUTED_QUEUE_STATES:
                raise HTTPException(
                    422,
                    f"Unsupported queue state {state!r}; allowed: {list(_DISTRIBUTED_QUEUE_STATES)}",
                )
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            ensure_distributed_learning_schema(conn)
            if normalized_state is not None:
                rows = conn.execute(
                    """SELECT * FROM learning_task_queue
                       WHERE state=?
                       ORDER BY created_at DESC, rowid DESC
                       LIMIT ?""",
                    (normalized_state, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM learning_task_queue
                       ORDER BY created_at DESC, rowid DESC
                       LIMIT ?""",
                    (int(limit),),
                ).fetchall()
        return {"queue": [dict(row) for row in rows]}

    @router.post("/distributed/run")
    def learning_distributed_run(request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            ensure_learning_schema(conn)
            ensure_distributed_learning_schema(conn)
        from backend.learning.ai_invoker import build_free_only_ai_invoker
        from backend.learning.pipeline_bridge import run_learning_pipeline_bridge
        invoker = (
            build_free_only_ai_invoker(store, providers=providers, ai_router=ai_router)
            if (providers is not None or ai_router is not None)
            else None
        )
        bridge_res = run_learning_pipeline_bridge(store, run_validation=True, limit=200)
        cycle_res = run_distributed_learning_cycle(
            store,
            ai_invoke=invoker,
            rate_buckets=rate_buckets,
            advisory_mode=True,
        )
        return {**cycle_res, "pipeline_bridge": bridge_res}

    return router
