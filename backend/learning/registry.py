"""Strategy version registry, trial counter, V1.0 seeding, and rollback."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend import strategy_book
from backend.learning.provenance import VALID_DATA_SOURCES, normalize_data_source

STRATEGY_STATUSES: tuple[str, ...] = (
    "RESEARCH",
    "SHADOW",
    "MONITOR",
    "PAPER_AUTHORIZED",
    "REJECTED",
    "RETIRED",
)

ACTIVE_STATUS_ORDER = ("PAPER_AUTHORIZED", "MONITOR", "SHADOW")

_FORBIDDEN_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "authorized",
        "capital_rupees",
        "max_positions",
        "max_trade_risk_rupees",
        "emergency_stop",
        "mode",
        "live_orders",
        "paper_only",
    }
)


class BoundedStrategyParams(BaseModel):
    """Bounded strategy parameters permitted for autonomous learning proposals.

    Explicitly excludes authorization, capital, position-cap, and risk-limit flags.
    """

    model_config = ConfigDict(extra="forbid")

    min_score: int = Field(0, ge=0, le=100)
    min_reward_risk: float = Field(1.5, ge=1.5, le=10.0)
    stop_pct: float = Field(2.0, gt=0.0, le=50.0)
    target_pct: float = Field(4.0, gt=0.0, le=500.0)
    min_hold_days: int = Field(0, ge=0, le=3650)
    max_hold_days: int = Field(0, ge=0, le=3650)
    cooldown_minutes: int | None = Field(default=None, ge=0, le=10080)

    @model_validator(mode="after")
    def _validate_hold_days(self) -> BoundedStrategyParams:
        if self.min_hold_days > self.max_hold_days:
            raise ValueError("min_hold_days must be at or below max_hold_days")
        return self


def validate_strategy_params(params: dict[str, Any]) -> dict[str, Any]:
    """Validate and return bounded strategy parameters as a plain dict."""
    if not isinstance(params, dict):
        raise ValueError("Strategy parameters must be a dict")
    forbidden = _FORBIDDEN_PARAM_KEYS.intersection(params.keys())
    if forbidden:
        raise ValueError(
            f"Forbidden risk/authorization parameter keys: {', '.join(sorted(forbidden))}"
        )
    return BoundedStrategyParams.model_validate(params).model_dump(exclude_none=True)


def get_code_version() -> str:
    """Return short git SHA if available, else 'unknown'."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        sha = (proc.stdout or "").strip()
        if proc.returncode == 0 and sha:
            return sha
    except Exception:
        pass
    return "unknown"


def _row_to_strategy_dict(row: sqlite3.Row | tuple[Any, ...], columns: list[str] | None = None) -> dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        data = dict(row)
    else:
        assert columns is not None
        data = dict(zip(columns, row))
    data["parameters"] = json.loads(data["parameters_json"])
    data["evidence_links"] = json.loads(data["evidence_links_json"])
    return data


def _row_to_trial_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _extract_bounded_from_strategy(s: strategy_book.Strategy) -> dict[str, Any]:
    return validate_strategy_params(
        {
            "min_score": s.min_score,
            "min_reward_risk": s.min_reward_risk,
            "stop_pct": s.stop_pct,
            "target_pct": s.target_pct,
            "min_hold_days": s.min_hold_days,
            "max_hold_days": s.max_hold_days,
        }
    )


def seed_v1_from_strategy_book(store, *, now: int | None = None) -> list[dict[str, Any]]:
    """Idempotently seed V1.0 strategy versions from current strategy_book without mutating it."""
    ts = int(time.time()) if now is None else int(now)
    code_ver = get_code_version()
    created: list[dict[str, Any]] = []
    with store.connect() as conn:
        book = strategy_book.load(conn)
        for horizon, strat in book.strategies.items():
            strategy_id = f"{horizon}_default"
            exists = conn.execute(
                "SELECT 1 FROM learning_strategy_versions WHERE strategy_id=? AND version='V1.0'",
                (strategy_id,),
            ).fetchone()
            if exists:
                continue
            params = _extract_bounded_from_strategy(strat)
            status = "PAPER_AUTHORIZED" if strat.authorized else "MONITOR"
            approved_at = ts if status == "PAPER_AUTHORIZED" else None
            approver = "strategy_book" if status == "PAPER_AUTHORIZED" else None
            cur = conn.execute(
                """INSERT INTO learning_strategy_versions (
                    strategy_id, version, parent_version, horizon, hypothesis,
                    parameters_json, status, data_source, evidence_links_json,
                    created_at, approved_at, approver, rollback_target, code_version
                ) VALUES (?, 'V1.0', NULL, ?, ?, ?, ?, 'PAPER', '[]', ?, ?, ?, NULL, ?)""",
                (
                    strategy_id,
                    horizon,
                    "Baseline V1.0 seeded from strategy_book",
                    json.dumps(params, sort_keys=True),
                    status,
                    ts,
                    approved_at,
                    approver,
                    code_ver,
                ),
            )
            record = _row_to_strategy_dict(
                conn.execute(
                    "SELECT * FROM learning_strategy_versions WHERE id=?",
                    (cur.lastrowid,),
                ).fetchone()
            )
            store.audit(
                "learning_strategy_v1_seeded",
                {
                    "strategy_id": strategy_id,
                    "version": "V1.0",
                    "horizon": horizon,
                    "status": status,
                    "parameters": params,
                    "code_version": code_ver,
                },
                conn,
                actor="system",
            )
            created.append(record)
    return created


def _register_strategy_version_in_conn(
    store,
    conn: sqlite3.Connection,
    *,
    strategy_id: str,
    version: str,
    parent_version: str | None,
    horizon: str,
    parameters: dict[str, Any],
    status: str = "RESEARCH",
    hypothesis: str | None = None,
    data_source: str = "SHADOW",
    evidence_links: list[str] | None = None,
    approver: str | None = None,
    rollback_target: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    if status not in STRATEGY_STATUSES:
        raise ValueError(f"Invalid strategy status: {status!r}")
    norm_source = normalize_data_source(data_source)
    if norm_source not in VALID_DATA_SOURCES:
        raise ValueError(f"Invalid data_source: {data_source!r}")
    validated_params = validate_strategy_params(parameters)
    links = list(evidence_links) if evidence_links else []
    ts = int(time.time()) if now is None else int(now)
    approved_at = ts if approver or status == "PAPER_AUTHORIZED" else None
    code_ver = get_code_version()
    cur = conn.execute(
        """INSERT INTO learning_strategy_versions (
            strategy_id, version, parent_version, horizon, hypothesis,
            parameters_json, status, data_source, evidence_links_json,
            created_at, approved_at, approver, rollback_target, code_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            strategy_id,
            version,
            parent_version,
            horizon,
            hypothesis,
            json.dumps(validated_params, sort_keys=True),
            status,
            norm_source,
            json.dumps(links),
            ts,
            approved_at,
            approver,
            rollback_target,
            code_ver,
        ),
    )
    record = _row_to_strategy_dict(
        conn.execute(
            "SELECT * FROM learning_strategy_versions WHERE id=?",
            (cur.lastrowid,),
        ).fetchone()
    )
    store.audit(
        "learning_strategy_version_registered",
        {
            "strategy_id": strategy_id,
            "version": version,
            "parent_version": parent_version,
            "horizon": horizon,
            "status": status,
            "data_source": norm_source,
            "rollback_target": rollback_target,
            "code_version": code_ver,
        },
        conn,
        actor=approver or "system",
    )
    return record


def register_strategy_version(
    store,
    *,
    strategy_id: str,
    version: str,
    parent_version: str | None,
    horizon: str,
    parameters: dict[str, Any],
    status: str = "RESEARCH",
    hypothesis: str | None = None,
    data_source: str = "SHADOW",
    evidence_links: list[str] | None = None,
    approver: str | None = None,
    rollback_target: str | None = None,
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Register a new bounded strategy version with full provenance metadata."""
    kwargs = dict(
        strategy_id=strategy_id,
        version=version,
        parent_version=parent_version,
        horizon=horizon,
        parameters=parameters,
        status=status,
        hypothesis=hypothesis,
        data_source=data_source,
        evidence_links=evidence_links,
        approver=approver,
        rollback_target=rollback_target,
        now=now,
    )
    if conn is not None:
        return _register_strategy_version_in_conn(store, conn, **kwargs)
    with store.connect() as c:
        return _register_strategy_version_in_conn(store, c, **kwargs)


def list_strategy_versions(
    conn: sqlite3.Connection,
    strategy_id: str | None = None,
    horizon: str | None = None,
) -> list[dict[str, Any]]:
    """List strategy versions optionally filtered by strategy_id and/or horizon."""
    clauses: list[str] = []
    params: list[Any] = []
    if strategy_id is not None:
        clauses.append("strategy_id=?")
        params.append(strategy_id)
    if horizon is not None:
        clauses.append("horizon=?")
        params.append(horizon)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM learning_strategy_versions{where} ORDER BY id ASC",
        params,
    ).fetchall()
    return [_row_to_strategy_dict(r) for r in rows]


def get_active_version(conn: sqlite3.Connection, strategy_id: str) -> dict[str, Any] | None:
    """Return the highest-precedence active version for a strategy_id."""
    for status in ACTIVE_STATUS_ORDER:
        row = conn.execute(
            """SELECT * FROM learning_strategy_versions
               WHERE strategy_id=? AND status=?
               ORDER BY id DESC LIMIT 1""",
            (strategy_id, status),
        ).fetchone()
        if row is not None:
            return _row_to_strategy_dict(row)
    return None


def _record_trial_in_conn(
    store,
    conn: sqlite3.Connection,
    *,
    lineage_id: str,
    strategy_id: str,
    candidate_version: str,
    proposal_id: int | None = None,
    hypothesis: str | None = None,
    status: str = "TESTING",
    now: int | None = None,
) -> dict[str, Any]:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    ts = int(time.time()) if now is None else int(now)
    next_num = conn.execute(
        "SELECT COALESCE(MAX(trial_number), 0) + 1 FROM learning_trial_registry WHERE lineage_id=?",
        (lineage_id,),
    ).fetchone()[0]
    cur = conn.execute(
        """INSERT INTO learning_trial_registry (
            lineage_id, strategy_id, candidate_version, trial_number,
            proposal_id, hypothesis, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (lineage_id, strategy_id, candidate_version, next_num, proposal_id, hypothesis, status, ts),
    )
    record = _row_to_trial_dict(
        conn.execute(
            "SELECT * FROM learning_trial_registry WHERE id=?",
            (cur.lastrowid,),
        ).fetchone()
    )
    store.audit(
        "learning_trial_recorded",
        {
            "lineage_id": lineage_id,
            "strategy_id": strategy_id,
            "candidate_version": candidate_version,
            "trial_number": next_num,
            "proposal_id": proposal_id,
            "status": status,
        },
        conn,
        actor="system",
    )
    return record


def record_trial(
    store,
    *,
    lineage_id: str,
    strategy_id: str,
    candidate_version: str,
    proposal_id: int | None = None,
    hypothesis: str | None = None,
    status: str = "TESTING",
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Atomically increment and record a trial within a strategy lineage."""
    kwargs = dict(
        lineage_id=lineage_id,
        strategy_id=strategy_id,
        candidate_version=candidate_version,
        proposal_id=proposal_id,
        hypothesis=hypothesis,
        status=status,
        now=now,
    )
    if conn is not None:
        return _record_trial_in_conn(store, conn, **kwargs)
    with store.connect() as c:
        return _record_trial_in_conn(store, c, **kwargs)


def trial_count(conn: sqlite3.Connection, lineage_id: str) -> int:
    """Return the total number of trials recorded for a lineage."""
    row = conn.execute(
        "SELECT COUNT(*) FROM learning_trial_registry WHERE lineage_id=?",
        (lineage_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def list_trials(conn: sqlite3.Connection, lineage_id: str | None = None) -> list[dict[str, Any]]:
    """List recorded trials, optionally filtered by lineage_id."""
    if lineage_id is not None:
        rows = conn.execute(
            "SELECT * FROM learning_trial_registry WHERE lineage_id=? ORDER BY trial_number ASC",
            (lineage_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM learning_trial_registry ORDER BY lineage_id ASC, trial_number ASC"
        ).fetchall()
    return [_row_to_trial_dict(r) for r in rows]


def _rollback_in_conn(
    store,
    conn: sqlite3.Connection,
    strategy_id: str,
    *,
    actor: str = "operator",
    reason: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    active = get_active_version(conn, strategy_id)
    if active is None:
        raise ValueError(f"No active strategy version found for {strategy_id!r}")
    target_version = active.get("rollback_target")
    if not target_version:
        raise ValueError(
            f"Active version {active['version']!r} of {strategy_id!r} has no rollback_target"
        )
    target_row = conn.execute(
        "SELECT * FROM learning_strategy_versions WHERE strategy_id=? AND version=?",
        (strategy_id, target_version),
    ).fetchone()
    if target_row is None:
        raise ValueError(
            f"Rollback target {target_version!r} does not exist for {strategy_id!r}"
        )
    ts = int(time.time()) if now is None else int(now)
    restored_status = active["status"]
    conn.execute(
        "UPDATE learning_strategy_versions SET status='RETIRED' WHERE id=?",
        (active["id"],),
    )
    conn.execute(
        """UPDATE learning_strategy_versions
           SET status=?, approved_at=?, approver=?
           WHERE id=?""",
        (restored_status, ts, actor, target_row["id"]),
    )
    result = {
        "strategy_id": strategy_id,
        "retired_version": active["version"],
        "restored_version": target_version,
        "restored_status": restored_status,
        "reason": reason,
        "actor": actor,
        "timestamp": ts,
    }
    store.audit("learning_strategy_rolled_back", result, conn, actor=actor)
    return result


def rollback_strategy_version(
    store,
    strategy_id: str,
    *,
    actor: str = "operator",
    reason: str = "",
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """One-action audited rollback restoring rollback_target and retiring active version."""
    if conn is not None:
        return _rollback_in_conn(store, conn, strategy_id, actor=actor, reason=reason, now=now)
    with store.connect() as c:
        return _rollback_in_conn(store, c, strategy_id, actor=actor, reason=reason, now=now)
