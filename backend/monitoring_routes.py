"""Read-only, localhost-guarded monitoring overview endpoint (Phase 6)."""

from __future__ import annotations

import json
import sqlite3
from time import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from backend.learning.accountability import _infer_hit_binary, _is_abstain_row
from backend.perf_log import latency_percentiles


def _safe_rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    """Read-only query helper: missing tables or columns yield empty defaults."""
    try:
        return [dict(row) for row in conn.execute(sql, args).fetchall()]
    except sqlite3.OperationalError:
        return []


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _provider_health(conn: sqlite3.Connection, now: int) -> dict[str, Any]:
    attempts = _safe_rows(
        conn,
        """SELECT provider, model,
                  COUNT(*) AS attempts,
                  SUM(CASE WHEN status NOT IN ('VALID', 'OK', 'SUCCESS', 'STARTED') THEN 1 ELSE 0 END) AS failures,
                  SUM(CASE WHEN status LIKE '%429%' OR status = 'RATE_LIMITED'
                           OR LOWER(COALESCE(reason, '')) LIKE '%429%'
                           OR LOWER(COALESCE(reason, '')) LIKE '%rate limit%'
                           THEN 1 ELSE 0 END) AS rate_limited_429,
                  AVG(latency_ms) AS avg_latency_ms
           FROM ai_router_attempts
           GROUP BY provider, model
           ORDER BY attempts DESC, provider ASC, model ASC""",
    )
    circuits = _safe_rows(
        conn,
        """SELECT provider, model, failures, blocked_until, message
           FROM ai_router_circuits
           WHERE blocked_until > ?
           ORDER BY blocked_until DESC, provider ASC, model ASC""",
        (now,),
    )
    by_route = [
        {
            "provider": row["provider"],
            "model": row["model"],
            "attempts": int(row["attempts"] or 0),
            "failures": int(row["failures"] or 0),
            "rate_limited_429": int(row["rate_limited_429"] or 0),
            "avg_latency_ms": round(float(row["avg_latency_ms"]), 2) if row["avg_latency_ms"] is not None else None,
        }
        for row in attempts
    ]
    active_circuits = [
        {
            "provider": row["provider"],
            "model": row["model"],
            "failures": int(row["failures"] or 0),
            "blocked_until": int(row["blocked_until"] or 0),
            "remaining_s": max(0, int(row["blocked_until"] or 0) - now),
            "message": row["message"] or "",
        }
        for row in circuits
    ]
    return {
        "total_attempts": sum(r["attempts"] for r in by_route),
        "total_failures": sum(r["failures"] for r in by_route),
        "total_rate_limited_429": sum(r["rate_limited_429"] for r in by_route),
        "by_route": by_route,
        "active_circuits": active_circuits,
    }


def _scanner_funnel(conn: sqlite3.Connection) -> dict[str, Any]:
    pool_rows = _safe_rows(
        conn,
        "SELECT horizon, COUNT(*) AS cnt FROM shortlist_pool GROUP BY horizon ORDER BY horizon ASC",
    )
    pool_by_horizon = {str(r["horizon"]): int(r["cnt"] or 0) for r in pool_rows if r.get("horizon") is not None}
    cycle_rows = _safe_rows(
        conn,
        """SELECT id, window, trigger, started, ended, state, stats
           FROM shortlist_cycles
           ORDER BY started DESC, rowid DESC
           LIMIT 1""",
    )
    latest_cycle = None
    if cycle_rows:
        row = cycle_rows[0]
        stats = _parse_json_obj(row.get("stats"))
        latest_cycle = {
            "id": row.get("id"),
            "window": row.get("window"),
            "trigger": row.get("trigger"),
            "started": row.get("started"),
            "ended": row.get("ended"),
            "state": row.get("state"),
            "stats": stats,
            "horizon_coverage": stats.get("horizon_coverage"),
        }
    return {
        "pool_by_horizon": pool_by_horizon,
        "pool_total": sum(pool_by_horizon.values()),
        "latest_cycle": latest_cycle,
    }


def _agent_accuracy(conn: sqlite3.Connection) -> dict[str, Any]:
    pred_rows = _safe_rows(
        conn,
        """SELECT horizon, direction, probability, abstain, realized_outcome, brier_score, scored_at
           FROM learning_agent_predictions""",
    )
    pred_groups: dict[str, list[dict[str, Any]]] = {}
    for row in pred_rows:
        hz = str(row.get("horizon") or "unknown")
        pred_groups.setdefault(hz, []).append(row)

    outcome_rows = _safe_rows(
        conn,
        """SELECT COALESCE(horizon, 'unknown') AS horizon,
                  COUNT(*) AS outcomes,
                  AVG(ret_1d_pct) AS avg_ret_1d_pct,
                  AVG(net_ret_1d_pct) AS avg_net_ret_1d_pct,
                  SUM(CASE WHEN COALESCE(net_ret_1d_pct, ret_1d_pct) > 0 THEN 1 ELSE 0 END) AS positive_count,
                  SUM(CASE WHEN COALESCE(net_ret_1d_pct, ret_1d_pct) IS NOT NULL THEN 1 ELSE 0 END) AS labeled_return_count
           FROM candidate_outcomes
           GROUP BY COALESCE(horizon, 'unknown')
           ORDER BY horizon ASC""",
    )
    outcomes_by_horizon = {
        str(r["horizon"]): {
            "outcomes": int(r["outcomes"] or 0),
            "avg_ret_1d_pct": round(float(r["avg_ret_1d_pct"]), 4) if r["avg_ret_1d_pct"] is not None else None,
            "avg_net_ret_1d_pct": round(float(r["avg_net_ret_1d_pct"]), 4) if r["avg_net_ret_1d_pct"] is not None else None,
            "positive_rate": (
                round(int(r["positive_count"] or 0) / int(r["labeled_return_count"]), 4)
                if int(r["labeled_return_count"] or 0) > 0
                else None
            ),
        }
        for r in outcome_rows
    }

    by_horizon: dict[str, dict[str, Any]] = {}
    all_horizons = sorted(set(pred_groups) | set(outcomes_by_horizon))
    for hz in all_horizons:
        items = pred_groups.get(hz, [])
        abstained = sum(1 for r in items if _is_abstain_row(r))
        hits = 0
        scored = 0
        probs: list[float] = []
        briers: list[float] = []
        for r in items:
            if _is_abstain_row(r):
                continue
            if r.get("probability") is not None:
                probs.append(float(r["probability"]))
            if r.get("brier_score") is not None:
                briers.append(float(r["brier_score"]))
            hit = _infer_hit_binary(r)
            if hit is not None:
                scored += 1
                hits += hit
        accuracy = round(hits / scored, 4) if scored > 0 else None
        avg_prob = round(sum(probs) / len(probs), 4) if probs else None
        avg_brier = round(sum(briers) / len(briers), 4) if briers else None
        calibration_gap = round(avg_prob - accuracy, 4) if (avg_prob is not None and accuracy is not None) else None
        by_horizon[hz] = {
            "predictions": len(items),
            "abstained": abstained,
            "scored": scored,
            "hits": hits,
            "accuracy": accuracy,
            "avg_probability": avg_prob,
            "avg_brier": avg_brier,
            "calibration_gap": calibration_gap,
            "candidate_outcomes": outcomes_by_horizon.get(
                hz,
                {"outcomes": 0, "avg_ret_1d_pct": None, "avg_net_ret_1d_pct": None, "positive_rate": None},
            ),
        }

    return {
        "total_predictions": len(pred_rows),
        "total_outcomes": sum(v["outcomes"] for v in outcomes_by_horizon.values()),
        "by_horizon": by_horizon,
    }


def _learning_validations(conn: sqlite3.Connection) -> dict[str, Any]:
    counts_rows = _safe_rows(
        conn,
        "SELECT outcome, COUNT(*) AS cnt FROM learning_validations GROUP BY outcome ORDER BY outcome ASC",
    )
    recent_rows = _safe_rows(
        conn,
        """SELECT id, proposal_id, strategy_id, candidate_version, parent_version,
                  outcome, data_source, sample_total, sample_holdout, created_at
           FROM learning_validations
           ORDER BY created_at DESC, id DESC
           LIMIT 20""",
    )
    return {
        "counts_by_outcome": {str(r["outcome"]): int(r["cnt"] or 0) for r in counts_rows if r.get("outcome") is not None},
        "recent": recent_rows,
    }


def monitoring_router(current_store, localhost_settings, *, app_state=None, perf_dir=None) -> APIRouter:
    """Create the localhost-guarded read-only monitoring router."""
    router = APIRouter(prefix="/api/monitoring")

    @router.get("/overview")
    def overview(request: Request):
        localhost_settings(request)
        raw_wh = getattr(app_state, "worker_health", None) if app_state is not None else None
        worker_health = dict(raw_wh) if isinstance(raw_wh, dict) else {}
        now = int(time())
        store = current_store()
        with store.connect() as conn:
            from backend.learning.accountability import compute_strategy_performance
            from backend.learning.distributed_learning import distributed_learning_metrics
            from backend.main_brain_allocator import get_control_state, list_proposals

            mb_ctrl = get_control_state(conn)
            mb_hist = list_proposals(conn, limit=10)
            mb_pending = sum(1 for p in mb_hist if p.get("status") == "PENDING_APPROVAL")
            mb_last = mb_hist[0] if mb_hist else None

            payload = {
                "worker_health": worker_health,
                "provider_health": _provider_health(conn, now),
                "scanner_funnel": _scanner_funnel(conn),
                "agent_accuracy": _agent_accuracy(conn),
                "learning_validations": _learning_validations(conn),
                "strategy_metrics": compute_strategy_performance(conn),
                "distributed_learning": distributed_learning_metrics(conn),
                "main_brain_status": {
                    "mode": mb_ctrl["mode"],
                    "last_proposal_id": mb_ctrl.get("last_proposal_id"),
                    "pending_approval_count": mb_pending,
                    "last_confidence": mb_last["confidence"] if mb_last else None,
                    "multibagger_policy": "RESEARCH_ONLY_NO_ORDER_PATH",
                },
                "latency_percentiles": latency_percentiles(log_dir=perf_dir),
            }
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    return router
