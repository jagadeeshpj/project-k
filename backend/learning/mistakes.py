"""Mistake ledger, deterministic classifier, and bug list for the learning loop (P2).

Every record is classified deterministically BEFORE optional LLM commentary is
attached. Commentary is strictly advisory, validated with extra='forbid', and
can never supply or override ``mistake_class``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.learning.provenance import (
    assert_learning_eligible,
    is_excluded_source,
    normalize_data_source,
)

MISTAKE_CLASSES: tuple[str, ...] = (
    "SYSTEM_DEFECT",
    "DATA",
    "RULE",
    "THESIS",
    "EXECUTION",
    "REGIME",
    "BAD_LUCK",
)

NON_LESSON_CLASSES: frozenset[str] = frozenset({"BAD_LUCK", "SYSTEM_DEFECT"})


class MistakeLLMCommentary(BaseModel):
    """Advisory-only LLM commentary attached to a mistake ledger row.

    ``extra='forbid'`` guarantees fields such as ``mistake_class`` are rejected.
    """

    model_config = ConfigDict(extra="forbid")

    abstain: bool = False
    summary: str = Field("", max_length=400)
    evidence_ids: list[str] = Field(default_factory=list, max_length=10)
    confidence: float = Field(0.0, ge=0.0, le=1.0)


def parse_llm_commentary(
    raw: str | None,
    valid_evidence_ids: set[str],
) -> dict[str, Any] | None:
    """Parse and validate optional LLM commentary; fail closed to ``None``.

    Returns ``None`` on empty/non-string input, malformed JSON, schema errors
    (including forbidden extra keys like ``mistake_class``), or unknown
    evidence IDs.
    """
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    try:
        commentary = MistakeLLMCommentary.model_validate(parsed)
    except ValidationError:
        return None
    allowed = valid_evidence_ids if valid_evidence_ids is not None else set()
    if any(eid not in allowed for eid in commentary.evidence_ids):
        return None
    return commentary.model_dump()


def classify_deterministic(
    *,
    system_defect: bool = False,
    data_issue: bool = False,
    rule_failed_after_ai: bool = False,
    slippage_delta_bps: float | None = None,
    slippage_tolerance_bps: float = 15.0,
    regime_mismatch: bool = False,
    is_win: bool | None = None,
    net_r: float | None = None,
    normal_variance_r: float = 1.0,
    thesis_invalidated: bool = False,
) -> tuple[str, float, list[str]]:
    """Classify a trade or blocked candidate deterministically.

    Priority order:
    SYSTEM_DEFECT -> DATA -> RULE -> EXECUTION -> REGIME -> THESIS -> BAD_LUCK.

    Handles wins, losses, and blocked candidates uniformly.
    """
    if system_defect:
        return ("SYSTEM_DEFECT", 0.99, ["system_defect_flag"])
    if data_issue:
        return ("DATA", 0.95, ["data_issue_flag"])
    if rule_failed_after_ai:
        return ("RULE", 0.92, ["rule_failed_after_ai"])
    if slippage_delta_bps is not None and slippage_delta_bps > slippage_tolerance_bps:
        return (
            "EXECUTION",
            0.88,
            [f"slippage_delta_bps:{slippage_delta_bps:.2f}>{slippage_tolerance_bps:.2f}"],
        )
    if regime_mismatch:
        return ("REGIME", 0.80, ["regime_mismatch_flag"])
    if thesis_invalidated:
        return ("THESIS", 0.78, ["thesis_invalidated_flag"])

    evidence: list[str] = []
    if is_win is True:
        evidence.append("win_no_defect_flags")
        if net_r is not None:
            evidence.append(f"net_r:{net_r:.2f}")
        return ("BAD_LUCK", 0.60, evidence)
    if net_r is not None and -normal_variance_r <= net_r < 0:
        return (
            "BAD_LUCK",
            0.70,
            [f"loss_within_normal_variance:{net_r:.2f}>=-{normal_variance_r:.2f}"],
        )
    if net_r is not None and net_r < -normal_variance_r:
        return (
            "BAD_LUCK",
            0.50,
            [f"loss_exceeds_normal_variance_no_flag:{net_r:.2f}<-{normal_variance_r:.2f}"],
        )
    return ("BAD_LUCK", 0.55, ["no_deterministic_fault_flags"])


def _json_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True)


def _decode_json_field(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None


def _row_to_mistake_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["prediction"] = _decode_json_field(data.get("prediction_json"))
    data["realized_label"] = _decode_json_field(data.get("realized_label_json"))
    data["counterfactual"] = _decode_json_field(data.get("counterfactual_json"))
    data["classifier_evidence"] = _decode_json_field(data.get("classifier_evidence_json")) or []
    data["llm_commentary"] = _decode_json_field(data.get("llm_commentary_json"))
    data["is_win"] = None if data.get("is_win") is None else bool(data["is_win"])
    data["is_blocked_candidate"] = bool(data.get("is_blocked_candidate"))
    return data


def _row_to_bug_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["evidence"] = _decode_json_field(data.get("evidence_json")) or []
    return data


def _record_mistake_in_conn(
    store,
    conn: sqlite3.Connection,
    *,
    symbol: str,
    horizon: str,
    verdict: str,
    data_source: str,
    prediction: Any = None,
    realized_label: Any = None,
    evidence_hash: str | None = None,
    decision_id: int | None = None,
    opportunity_id: str | None = None,
    order_id: int | None = None,
    strategy_version: str | None = None,
    prompt_version: str | None = None,
    model_version: str | None = None,
    regime: str | None = None,
    cost_r: float | None = None,
    counterfactual: Any = None,
    is_win: bool | None = None,
    is_blocked_candidate: bool = False,
    classify_kwargs: dict[str, Any] | None = None,
    file_hint: str | None = None,
    bug_summary: str | None = None,
    llm_raw_commentary: str | None = None,
    valid_evidence_ids: set[str] | None = None,
) -> dict[str, Any]:
    norm_source = assert_learning_eligible(data_source, symbol)

    kw = dict(classify_kwargs or {})
    if "is_win" not in kw and is_win is not None:
        kw["is_win"] = is_win
    mistake_class, confidence, evidence_list = classify_deterministic(**kw)

    commentary = parse_llm_commentary(llm_raw_commentary, valid_evidence_ids or set())

    prior_row = conn.execute(
        """SELECT COUNT(*) FROM learning_mistake_ledger
           WHERE symbol=? AND horizon=? AND mistake_class=?""",
        (symbol, horizon, mistake_class),
    ).fetchone()
    repeat_count = int(prior_row[0] if prior_row else 0) + 1

    ts = int(time.time())
    evidence_json = json.dumps(evidence_list)
    is_win_int = None if is_win is None else int(bool(is_win))
    blocked_int = int(bool(is_blocked_candidate))

    cur = conn.execute(
        """INSERT INTO learning_mistake_ledger (
            decision_id, opportunity_id, order_id, symbol, horizon, verdict,
            prediction_json, realized_label_json, evidence_hash,
            strategy_version, prompt_version, model_version, regime, cost_r,
            repeat_count, counterfactual_json, mistake_class,
            classifier_confidence, classifier_evidence_json,
            llm_commentary_json, is_win, is_blocked_candidate,
            data_source, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            decision_id,
            opportunity_id,
            order_id,
            symbol,
            horizon,
            verdict,
            _json_or_none(prediction),
            _json_or_none(realized_label),
            evidence_hash,
            strategy_version,
            prompt_version,
            model_version,
            regime,
            cost_r,
            repeat_count,
            _json_or_none(counterfactual),
            mistake_class,
            confidence,
            evidence_json,
            _json_or_none(commentary),
            is_win_int,
            blocked_int,
            norm_source,
            ts,
        ),
    )
    mistake_id = int(cur.lastrowid)

    bug_id: int | None = None
    if mistake_class == "SYSTEM_DEFECT":
        summary = bug_summary or f"SYSTEM_DEFECT on {symbol} ({horizon}, verdict={verdict})"
        bug_cur = conn.execute(
            """INSERT INTO learning_bug_list (
                mistake_id, symbol, file_hint, summary, evidence_json, status, created_at
            ) VALUES (?, ?, ?, ?, ?, 'OPEN', ?)""",
            (mistake_id, symbol, file_hint, summary, evidence_json, ts),
        )
        bug_id = int(bug_cur.lastrowid)

    row = conn.execute(
        "SELECT * FROM learning_mistake_ledger WHERE id=?",
        (mistake_id,),
    ).fetchone()
    record = _row_to_mistake_dict(row)
    record["bug_id"] = bug_id

    store.audit(
        "learning_mistake_recorded",
        {
            "mistake_id": mistake_id,
            "symbol": symbol,
            "horizon": horizon,
            "verdict": verdict,
            "mistake_class": mistake_class,
            "classifier_confidence": confidence,
            "repeat_count": repeat_count,
            "data_source": norm_source,
            "is_blocked_candidate": bool(is_blocked_candidate),
            "bug_id": bug_id,
            "has_llm_commentary": commentary is not None,
        },
        conn,
        actor="system",
    )
    return record


def record_mistake(
    store,
    *,
    symbol: str,
    horizon: str,
    verdict: str,
    data_source: str,
    prediction: Any = None,
    realized_label: Any = None,
    evidence_hash: str | None = None,
    decision_id: int | None = None,
    opportunity_id: str | None = None,
    order_id: int | None = None,
    strategy_version: str | None = None,
    prompt_version: str | None = None,
    model_version: str | None = None,
    regime: str | None = None,
    cost_r: float | None = None,
    counterfactual: Any = None,
    is_win: bool | None = None,
    is_blocked_candidate: bool = False,
    classify_kwargs: dict[str, Any] | None = None,
    file_hint: str | None = None,
    bug_summary: str | None = None,
    llm_raw_commentary: str | None = None,
    valid_evidence_ids: set[str] | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Classify and persist a mistake ledger row (plus bug row for SYSTEM_DEFECT)."""
    if conn is not None:
        return _record_mistake_in_conn(
            store,
            conn,
            symbol=symbol,
            horizon=horizon,
            verdict=verdict,
            data_source=data_source,
            prediction=prediction,
            realized_label=realized_label,
            evidence_hash=evidence_hash,
            decision_id=decision_id,
            opportunity_id=opportunity_id,
            order_id=order_id,
            strategy_version=strategy_version,
            prompt_version=prompt_version,
            model_version=model_version,
            regime=regime,
            cost_r=cost_r,
            counterfactual=counterfactual,
            is_win=is_win,
            is_blocked_candidate=is_blocked_candidate,
            classify_kwargs=classify_kwargs,
            file_hint=file_hint,
            bug_summary=bug_summary,
            llm_raw_commentary=llm_raw_commentary,
            valid_evidence_ids=valid_evidence_ids,
        )
    with store.connect() as c:
        return _record_mistake_in_conn(
            store,
            c,
            symbol=symbol,
            horizon=horizon,
            verdict=verdict,
            data_source=data_source,
            prediction=prediction,
            realized_label=realized_label,
            evidence_hash=evidence_hash,
            decision_id=decision_id,
            opportunity_id=opportunity_id,
            order_id=order_id,
            strategy_version=strategy_version,
            prompt_version=prompt_version,
            model_version=model_version,
            regime=regime,
            cost_r=cost_r,
            counterfactual=counterfactual,
            is_win=is_win,
            is_blocked_candidate=is_blocked_candidate,
            classify_kwargs=classify_kwargs,
            file_hint=file_hint,
            bug_summary=bug_summary,
            llm_raw_commentary=llm_raw_commentary,
            valid_evidence_ids=valid_evidence_ids,
        )


def is_lesson_eligible(row: dict[str, Any]) -> bool:
    """Return True only when a mistake row may generate candidate lessons."""
    mistake_class = row.get("mistake_class")
    if mistake_class not in MISTAKE_CLASSES or mistake_class in NON_LESSON_CLASSES:
        return False
    if is_excluded_source(row.get("data_source"), row.get("symbol")):
        return False
    return True


def list_mistakes(
    conn: sqlite3.Connection,
    *,
    symbol: str | None = None,
    mistake_class: str | None = None,
    horizon: str | None = None,
    data_source: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Query mistake ledger rows ordered newest first."""
    clauses: list[str] = []
    params: list[Any] = []
    if symbol is not None:
        clauses.append("symbol=?")
        params.append(symbol)
    if mistake_class is not None:
        clauses.append("mistake_class=?")
        params.append(mistake_class)
    if horizon is not None:
        clauses.append("horizon=?")
        params.append(horizon)
    if data_source is not None:
        clauses.append("data_source=?")
        params.append(normalize_data_source(data_source))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, int(limit)))
    rows = conn.execute(
        f"SELECT * FROM learning_mistake_ledger {where} ORDER BY id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_row_to_mistake_dict(r) for r in rows]


def list_bugs(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Query bug list rows created from SYSTEM_DEFECT mistakes."""
    if status is not None:
        rows = conn.execute(
            "SELECT * FROM learning_bug_list WHERE status=? ORDER BY id DESC LIMIT ?",
            (status, max(1, int(limit))),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM learning_bug_list ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [_row_to_bug_dict(r) for r in rows]


def mistake_counts_by_class(
    conn: sqlite3.Connection,
    *,
    data_source: str | None = None,
) -> dict[str, int]:
    """Return mistake counts for every class in MISTAKE_CLASSES."""
    counts = {cls: 0 for cls in MISTAKE_CLASSES}
    if data_source is not None:
        rows = conn.execute(
            """SELECT mistake_class, COUNT(*) FROM learning_mistake_ledger
               WHERE data_source=? GROUP BY mistake_class""",
            (normalize_data_source(data_source),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT mistake_class, COUNT(*) FROM learning_mistake_ledger GROUP BY mistake_class"
        ).fetchall()
    for cls, cnt in rows:
        if cls in counts:
            counts[cls] = int(cnt)
    return counts
