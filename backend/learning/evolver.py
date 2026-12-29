"""Bounded evolutionary proposal generator for the autonomous learning loop (P6).

Enforces strict code-defined parameter whitelists, forbidden risk/authorization
guards, one-open-proposal-per-lineage locks, atomic trial counting, and
RESEARCH-only strategy version registration.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.learning.registry import (
    get_active_version,
    record_trial,
    register_strategy_version,
)

WHITELISTED_PARAMS: dict[str, dict[str, Any]] = {
    "min_score": {"min": 50, "max": 95, "step": 5, "kind": "int"},
    "min_reward_risk": {"min": 1.5, "max": 4.0, "step": 0.25, "kind": "float"},
    "stop_pct": {"min": 0.5, "max": 10.0, "step": 0.5, "kind": "float"},
    "target_pct": {"min": 1.5, "max": 25.0, "step": 0.5, "kind": "float"},
    "cooldown_minutes": {"min": 5, "max": 120, "step": 5, "kind": "int"},
}

FORBIDDEN_PARAMS: frozenset[str] = frozenset(
    {
        "authorized",
        "capital_rupees",
        "max_positions",
        "max_trade_risk_rupees",
        "max_daily_loss_rupees",
        "buy_cap",
        "emergency_stop",
        "kill_switch",
        "REAL_ORDERS_PERMITTED",
        "live_execution_enabled",
        "cost_model",
        "slippage_bps",
        "spread_bps",
        "dq_gates",
        "unanimity",
        "approval_logic",
        "guardian_rules",
        "risk_limits",
        "acceptance_criteria",
        "min_total_signals",
        "min_holdout_signals",
        "min_reward_risk_floor",
        "paper_mode",
    }
)

_DEFAULT_PARAM_VALUES: dict[str, int | float] = {
    "min_score": 65,
    "min_reward_risk": 2.0,
    "stop_pct": 2.0,
    "target_pct": 4.0,
    "cooldown_minutes": 30,
}

_MAJOR_RE = re.compile(r"^[vV]?(\d+)")


class LLMEvolverSuggestion(BaseModel):
    """Strict advisory-only schema for optional LLM evolver suggestions."""

    model_config = ConfigDict(extra="forbid")

    abstain: bool = False
    parameter_name: str = ""
    direction: Literal["UP", "DOWN", "NONE"] = "NONE"
    rationale: str = Field("", max_length=300)


def _is_forbidden_or_unknown(name: str) -> bool:
    if not isinstance(name, str) or not name:
        return True
    if name in FORBIDDEN_PARAMS:
        return True
    if name not in WHITELISTED_PARAMS:
        return True
    return False


def parse_llm_suggestion(raw: str | None) -> dict[str, Any] | None:
    """Parse optional LLM evolver output, failing closed to None on any issue."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        parsed = LLMEvolverSuggestion.model_validate(payload)
    except ValidationError:
        return None
    if parsed.abstain:
        return None
    if _is_forbidden_or_unknown(parsed.parameter_name):
        return None
    if parsed.direction == "NONE":
        return None
    return parsed.model_dump()


def clamp_param_value(name: str, value: float | int) -> float | int:
    """Strictly clamp a whitelisted parameter value to bounds and snap to step.

    Raises PermissionError if the parameter is forbidden or not whitelisted.
    """
    if _is_forbidden_or_unknown(name):
        raise PermissionError(f"Parameter {name!r} is forbidden or not whitelisted")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Parameter {name!r} value must be numeric, got {type(value).__name__}")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"Parameter {name!r} value must be finite, got {value!r}")

    spec = WHITELISTED_PARAMS[name]
    lo = float(spec["min"])
    hi = float(spec["max"])
    step = float(spec["step"])

    clamped = max(lo, min(hi, val))
    steps = round((clamped - lo) / step)
    snapped = lo + steps * step
    snapped = max(lo, min(hi, snapped))

    if spec["kind"] == "int":
        return int(round(snapped))
    return round(float(snapped), 6)


def _extract_major_version(version: str | None) -> int:
    if not version:
        return 1
    match = _MAJOR_RE.match(str(version).strip())
    if not match:
        return 1
    try:
        return max(1, int(match.group(1)))
    except ValueError:
        return 1


def _row_to_proposal_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["old_value"] = json.loads(data["old_value_json"])
    data["new_value"] = json.loads(data["new_value_json"])
    data["evidence_ids"] = json.loads(data["evidence_ids_json"])
    return data


def _audit_blocked_param(
    store,
    conn: sqlite3.Connection | None,
    *,
    strategy_id: str,
    lineage_id: str,
    parameter_name: str,
) -> None:
    reason = "forbidden_param" if parameter_name in FORBIDDEN_PARAMS else "not_whitelisted"
    payload = {
        "strategy_id": strategy_id,
        "lineage_id": lineage_id,
        "parameter_name": parameter_name,
        "reason": reason,
    }
    if conn is not None:
        store.audit("learning_forbidden_param_blocked", payload, conn, actor="evolver")
        return
    with store.connect() as c:
        store.audit("learning_forbidden_param_blocked", payload, c, actor="evolver")


def _propose_candidate_in_conn(
    store,
    conn: sqlite3.Connection,
    *,
    strategy_id: str,
    lineage_id: str,
    horizon: str,
    parameter_name: str,
    new_value: float | int | None,
    direction: str,
    hypothesis: str,
    expected_improvement: str,
    evidence_ids: list[str],
    llm_raw_suggestion: str | None,
    now: int | None,
) -> dict[str, Any]:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")

    clean_evidence = [str(e).strip() for e in (evidence_ids or []) if str(e).strip()]
    if not clean_evidence:
        raise ValueError("evidence_ids must be non-empty")

    open_row = conn.execute(
        "SELECT id FROM learning_proposals WHERE lineage_id=? AND status='OPEN' LIMIT 1",
        (lineage_id,),
    ).fetchone()
    if open_row is not None:
        raise ValueError("Open proposal already exists for lineage")

    active = get_active_version(conn, strategy_id)
    parent_version = str(active["version"]) if active else "V1.0"
    parent_params: dict[str, Any] = dict(active["parameters"]) if active else {}

    raw_old = parent_params.get(parameter_name)
    if raw_old is None:
        raw_old = _DEFAULT_PARAM_VALUES[parameter_name]
    old_value = clamp_param_value(parameter_name, raw_old)

    spec = WHITELISTED_PARAMS[parameter_name]
    if new_value is None:
        dir_norm = str(direction).upper().strip()
        if dir_norm not in ("UP", "DOWN"):
            raise ValueError(f"direction must be 'UP' or 'DOWN', got {direction!r}")
        delta = spec["step"] if dir_norm == "UP" else -spec["step"]
        candidate_value = clamp_param_value(parameter_name, float(old_value) + float(delta))
    else:
        candidate_value = clamp_param_value(parameter_name, new_value)

    if candidate_value == old_value:
        raise ValueError("Proposed value unchanged from parent")

    parsed_llm = parse_llm_suggestion(llm_raw_suggestion)
    proposer = (
        "llm_advisory_grid"
        if parsed_llm is not None and parsed_llm.get("parameter_name") == parameter_name
        else "deterministic_grid"
    )

    major = _extract_major_version(parent_version)
    next_trial_num = int(
        conn.execute(
            "SELECT COALESCE(MAX(trial_number), 0) + 1 FROM learning_trial_registry WHERE lineage_id=?",
            (lineage_id,),
        ).fetchone()[0]
    )
    candidate_version = f"v{major}.{next_trial_num}"
    suffix_num = next_trial_num
    while (
        conn.execute(
            "SELECT 1 FROM learning_strategy_versions WHERE strategy_id=? AND version=?",
            (strategy_id, candidate_version),
        ).fetchone()
        is not None
    ):
        suffix_num += 1
        candidate_version = f"v{major}.{suffix_num}"

    ts = int(time.time()) if now is None else int(now)

    candidate_params = dict(parent_params)
    candidate_params[parameter_name] = candidate_value

    register_strategy_version(
        store,
        strategy_id=strategy_id,
        version=candidate_version,
        parent_version=parent_version,
        horizon=horizon,
        parameters=candidate_params,
        status="RESEARCH",
        hypothesis=hypothesis,
        data_source="SHADOW",
        evidence_links=clean_evidence,
        rollback_target=parent_version,
        conn=conn,
        now=ts,
    )

    cur = conn.execute(
        """INSERT INTO learning_proposals (
            lineage_id, strategy_id, parent_version, candidate_version,
            parameter_name, old_value_json, new_value_json, hypothesis,
            expected_improvement, evidence_ids_json, trial_number, status,
            proposer, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)""",
        (
            lineage_id,
            strategy_id,
            parent_version,
            candidate_version,
            parameter_name,
            json.dumps(old_value),
            json.dumps(candidate_value),
            hypothesis,
            expected_improvement,
            json.dumps(clean_evidence),
            next_trial_num,
            proposer,
            ts,
        ),
    )
    proposal_id = int(cur.lastrowid)

    trial = record_trial(
        store,
        lineage_id=lineage_id,
        strategy_id=strategy_id,
        candidate_version=candidate_version,
        proposal_id=proposal_id,
        hypothesis=hypothesis,
        status="TESTING",
        conn=conn,
        now=ts,
    )
    if trial["trial_number"] != next_trial_num:
        conn.execute(
            "UPDATE learning_proposals SET trial_number=? WHERE id=?",
            (trial["trial_number"], proposal_id),
        )

    record = _row_to_proposal_dict(
        conn.execute("SELECT * FROM learning_proposals WHERE id=?", (proposal_id,)).fetchone()
    )
    store.audit(
        "learning_proposal_created",
        {
            "proposal_id": proposal_id,
            "lineage_id": lineage_id,
            "strategy_id": strategy_id,
            "parent_version": parent_version,
            "candidate_version": candidate_version,
            "parameter_name": parameter_name,
            "old_value": old_value,
            "new_value": candidate_value,
            "trial_number": record["trial_number"],
            "proposer": proposer,
            "llm_suggestion_accepted": parsed_llm is not None,
        },
        conn,
        actor="evolver",
    )
    return record


def propose_candidate(
    store,
    *,
    strategy_id: str,
    lineage_id: str,
    horizon: str,
    parameter_name: str,
    new_value: float | int | None = None,
    direction: str = "UP",
    hypothesis: str,
    expected_improvement: str,
    evidence_ids: list[str],
    llm_raw_suggestion: str | None = None,
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Create one bounded RESEARCH-only candidate proposal for a lineage."""
    if _is_forbidden_or_unknown(parameter_name):
        _audit_blocked_param(
            store,
            conn,
            strategy_id=strategy_id,
            lineage_id=lineage_id,
            parameter_name=parameter_name,
        )
        raise PermissionError(
            f"Parameter {parameter_name!r} is forbidden or not whitelisted for evolution"
        )

    kwargs = dict(
        strategy_id=strategy_id,
        lineage_id=lineage_id,
        horizon=horizon,
        parameter_name=parameter_name,
        new_value=new_value,
        direction=direction,
        hypothesis=hypothesis,
        expected_improvement=expected_improvement,
        evidence_ids=evidence_ids,
        llm_raw_suggestion=llm_raw_suggestion,
        now=now,
    )
    if conn is not None:
        return _propose_candidate_in_conn(store, conn, **kwargs)
    with store.connect() as c:
        return _propose_candidate_in_conn(store, c, **kwargs)


def list_proposals(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    lineage_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List learning proposals optionally filtered by status and/or lineage_id."""
    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status=?")
        params.append(status)
    if lineage_id is not None:
        clauses.append("lineage_id=?")
        params.append(lineage_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, int(limit))
    params.append(safe_limit)
    rows = conn.execute(
        f"SELECT * FROM learning_proposals{where} ORDER BY id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_row_to_proposal_dict(r) for r in rows]
