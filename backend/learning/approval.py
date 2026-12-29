"""P8 — Approval queue, MONITOR-only promotion, rejection, and learning pause switch.

Strict safety guarantees:
- Human approver identity required for proposal approval (rejects empty / automated actors).
- Approval requires an explicit latest validation outcome of ``ACCEPT_FOR_REVIEW``.
- Promotion writes strictly ``MONITOR`` status to ``learning_strategy_versions``
  — NEVER ``PAPER_AUTHORIZED`` — and never touches ``settings.strategy_book``.
- Pause switch mutates only ``LearningSettings.paused`` and never touches trading
  settings or ``emergency_stop``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from backend.learning.config import load_learning_settings, save_learning_settings
from backend.learning.registry import trial_count

_AUTOMATED_APPROVERS: frozenset[str] = frozenset(
    {
        "auto",
        "automated",
        "system",
        "bot",
        "daemon",
        "scheduler",
        "evolver",
        "cron",
        "ai",
        "llm",
    }
)


def _validate_human_approver(approver: str) -> str:
    if not isinstance(approver, str):
        raise PermissionError("Human approver identity must be a non-empty string")
    clean = approver.strip()
    if not clean:
        raise PermissionError("Approver identity must not be empty")
    if clean.lower() in _AUTOMATED_APPROVERS:
        raise PermissionError(
            f"Automated approver {clean!r} is not permitted; human identity required"
        )
    return clean


def _parse_json_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return default


def _row_to_validation_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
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


def _fetch_latest_validation(
    conn: sqlite3.Connection, proposal_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM learning_validations
           WHERE proposal_id=?
           ORDER BY id DESC
           LIMIT 1""",
        (proposal_id,),
    ).fetchone()


def get_approval_queue(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return proposals joined with latest validation, trial count, diff, and data_source."""
    safe_limit = max(1, int(limit))
    if status is not None:
        rows = conn.execute(
            "SELECT * FROM learning_proposals WHERE status=? ORDER BY id DESC LIMIT ?",
            (status, safe_limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM learning_proposals ORDER BY id DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()

    items: list[dict[str, Any]] = []
    for row in rows:
        proposal_id = int(row["id"])
        old_value = _parse_json_safe(row["old_value_json"], None)
        new_value = _parse_json_safe(row["new_value_json"], None)
        evidence_ids = _parse_json_safe(row["evidence_ids_json"], [])

        val_row = _fetch_latest_validation(conn, proposal_id)
        validation = _row_to_validation_dict(val_row) if val_row is not None else None

        strat_row = conn.execute(
            """SELECT status, data_source, rollback_target
               FROM learning_strategy_versions
               WHERE strategy_id=? AND version=?
               LIMIT 1""",
            (row["strategy_id"], row["candidate_version"]),
        ).fetchone()

        trials = trial_count(conn, row["lineage_id"])
        if validation is not None:
            data_source = str(validation["data_source"])
        elif strat_row is not None and strat_row["data_source"]:
            data_source = str(strat_row["data_source"])
        else:
            data_source = "UNVALIDATED"

        items.append(
            {
                "id": proposal_id,
                "lineage_id": row["lineage_id"],
                "strategy_id": row["strategy_id"],
                "parent_version": row["parent_version"],
                "candidate_version": row["candidate_version"],
                "parameter_name": row["parameter_name"],
                "old_value": old_value,
                "new_value": new_value,
                "parameter_diff": {
                    "parameter": row["parameter_name"],
                    "old": old_value,
                    "new": new_value,
                },
                "hypothesis": row["hypothesis"],
                "expected_improvement": row["expected_improvement"],
                "evidence_ids": evidence_ids,
                "trial_number": int(row["trial_number"]),
                "trial_count": trials,
                "status": row["status"],
                "proposer": row["proposer"],
                "created_at": int(row["created_at"]),
                "decided_at": int(row["decided_at"]) if row["decided_at"] is not None else None,
                "decided_by": row["decided_by"],
                "decision_note": row["decision_note"],
                "candidate_status": strat_row["status"] if strat_row is not None else None,
                "rollback_target": strat_row["rollback_target"] if strat_row is not None else None,
                "has_validation": validation is not None,
                "validation_outcome": validation["outcome"] if validation is not None else None,
                "validation": validation,
                "data_source": data_source,
            }
        )
    return items


def _approve_in_conn(
    store,
    conn: sqlite3.Connection,
    proposal_id: int,
    *,
    approver: str,
    note: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM learning_proposals WHERE id=?",
        (proposal_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Proposal {proposal_id} not found")

    if row["status"] in ("APPROVED", "REJECTED"):
        raise ValueError(f"Proposal {proposal_id} already decided with status {row['status']!r}")

    val_row = _fetch_latest_validation(conn, proposal_id)
    if val_row is None:
        raise ValueError(
            f"Proposal {proposal_id} cannot be approved without a validation report"
        )
    outcome = val_row["outcome"]
    if outcome != "ACCEPT_FOR_REVIEW":
        raise ValueError(
            f"Proposal {proposal_id} validation outcome is {outcome!r}; "
            "requires 'ACCEPT_FOR_REVIEW'"
        )

    strategy_id = row["strategy_id"]
    parent_version = row["parent_version"]
    candidate_version = row["candidate_version"]

    strat_row = conn.execute(
        """SELECT id FROM learning_strategy_versions
           WHERE strategy_id=? AND version=?""",
        (strategy_id, candidate_version),
    ).fetchone()
    if strat_row is None:
        raise ValueError(
            f"Candidate strategy version ({strategy_id!r}, {candidate_version!r}) not found"
        )

    ts = int(time.time()) if now is None else int(now)

    # STRICT MONITOR-ONLY promotion: never PAPER_AUTHORIZED, never strategy_book.
    conn.execute(
        """UPDATE learning_strategy_versions
           SET status='MONITOR',
               approved_at=?,
               approver=?,
               rollback_target=?
           WHERE strategy_id=? AND version=?""",
        (ts, approver, parent_version, strategy_id, candidate_version),
    )
    conn.execute(
        """UPDATE learning_proposals
           SET status='APPROVED',
               decided_at=?,
               decided_by=?,
               decision_note=?
           WHERE id=?""",
        (ts, approver, note, proposal_id),
    )

    result = {
        "proposal_id": int(proposal_id),
        "strategy_id": strategy_id,
        "parent_version": parent_version,
        "candidate_version": candidate_version,
        "status": "APPROVED",
        "promoted_status": "MONITOR",
        "rollback_target": parent_version,
        "validation_id": int(val_row["id"]),
        "validation_outcome": outcome,
        "data_source": val_row["data_source"],
        "approver": approver,
        "decided_at": ts,
        "decision_note": note,
    }
    store.audit(
        "learning_proposal_approved_to_monitor",
        result,
        conn,
        actor=approver,
    )
    return result


def approve_proposal(
    store,
    proposal_id: int,
    *,
    approver: str,
    note: str = "",
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Approve a validated proposal strictly to MONITOR status."""
    clean_approver = _validate_human_approver(approver)
    if conn is not None:
        return _approve_in_conn(
            store, conn, proposal_id, approver=clean_approver, note=note, now=now
        )
    with store.connect() as c:
        return _approve_in_conn(
            store, c, proposal_id, approver=clean_approver, note=note, now=now
        )


def _reject_in_conn(
    store,
    conn: sqlite3.Connection,
    proposal_id: int,
    *,
    approver: str,
    note: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM learning_proposals WHERE id=?",
        (proposal_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Proposal {proposal_id} not found")

    ts = int(time.time()) if now is None else int(now)
    strategy_id = row["strategy_id"]
    candidate_version = row["candidate_version"]

    conn.execute(
        """UPDATE learning_proposals
           SET status='REJECTED',
               decided_at=?,
               decided_by=?,
               decision_note=?
           WHERE id=?""",
        (ts, approver, note, proposal_id),
    )
    conn.execute(
        """UPDATE learning_strategy_versions
           SET status='REJECTED'
           WHERE strategy_id=? AND version=?""",
        (strategy_id, candidate_version),
    )

    result = {
        "proposal_id": int(proposal_id),
        "strategy_id": strategy_id,
        "parent_version": row["parent_version"],
        "candidate_version": candidate_version,
        "status": "REJECTED",
        "approver": approver,
        "decided_at": ts,
        "decision_note": note,
    }
    store.audit(
        "learning_proposal_rejected",
        result,
        conn,
        actor=approver,
    )
    return result


def reject_proposal(
    store,
    proposal_id: int,
    *,
    approver: str,
    note: str = "",
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Reject a proposal and mark its candidate strategy version REJECTED."""
    if not isinstance(approver, str) or not approver.strip():
        raise PermissionError("Approver identity must be a non-empty string")
    clean_approver = approver.strip()
    if conn is not None:
        return _reject_in_conn(
            store, conn, proposal_id, approver=clean_approver, note=note, now=now
        )
    with store.connect() as c:
        return _reject_in_conn(
            store, c, proposal_id, approver=clean_approver, note=note, now=now
        )


def _set_paused_in_conn(
    store,
    conn: sqlite3.Connection,
    paused: bool,
    *,
    actor: str = "operator",
    reason: str = "",
) -> dict[str, Any]:
    current = load_learning_settings(conn)
    new_paused = bool(paused)
    updated = current.model_copy(update={"paused": new_paused})
    saved = save_learning_settings(store, updated, actor=actor, conn=conn)
    event = "learning_layer_paused" if new_paused else "learning_layer_resumed"
    payload = {
        "paused": new_paused,
        "previous_paused": current.paused,
        "reason": reason,
        "actor": actor,
    }
    store.audit(event, payload, conn, actor=actor)
    return {
        **payload,
        "settings": saved.model_dump(),
    }


def set_learning_paused(
    store,
    paused: bool,
    *,
    actor: str = "operator",
    reason: str = "",
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Toggle LearningSettings.paused without touching trading settings or emergency_stop."""
    if conn is not None:
        return _set_paused_in_conn(store, conn, paused, actor=actor, reason=reason)
    with store.connect() as c:
        return _set_paused_in_conn(store, c, paused, actor=actor, reason=reason)
