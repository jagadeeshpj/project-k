"""P9 per-agent prediction accountability and calibration analytics.

Safety invariants:
- Malformed optional ``prediction`` fields NEVER fail a specialist review.
- Provenance is enforced on every write via ``assert_learning_eligible``.
- Agents are scored strictly on directional/probability accuracy (Brier score)
  or risk materialization (Critical Review) — NEVER on trade P&L.
- Calibration deciles stay hidden (``[]``) until ``scored_count >= min_calibration_sample``.
- Replay invariance confirms stripping ``prediction`` leaves verdicts and
  non-prediction fields 100% unchanged.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.learning.config import load_learning_settings
from backend.learning.provenance import assert_learning_eligible, normalize_data_source

CRITICAL_REVIEW_AGENT = "Critical Review"

Direction = Literal["UP", "DOWN", "FLAT", "ABSTAIN"]
MoveBucket = Literal[
    "FLAT",
    "SMALL_UP",
    "LARGE_UP",
    "SMALL_DOWN",
    "LARGE_DOWN",
    "ABSTAIN",
]


class SpecialistPrediction(BaseModel):
    """Optional structured prediction emitted alongside a specialist review."""

    model_config = ConfigDict(extra="forbid")

    direction: Direction = "ABSTAIN"
    horizon: str = Field("intraday", min_length=1, max_length=32)
    move_bucket: MoveBucket = "ABSTAIN"
    probability: float = Field(0.5, ge=0.0, le=1.0)
    abstain: bool = False
    evidence_refs: list[str] = Field(default_factory=list, max_length=6)
    invalidation: str = Field("", max_length=240)
    flagged_risks: list[str] = Field(default_factory=list, max_length=6)


def _is_critical_review(agent: str | None) -> bool:
    return bool(agent and agent.strip().lower() == CRITICAL_REVIEW_AGENT.lower())


def _is_abstain_row(row: sqlite3.Row | dict[str, Any]) -> bool:
    return bool(row["abstain"]) or row["direction"] == "ABSTAIN"


def _row_to_prediction_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    raw_refs = data.get("evidence_refs_json")
    raw_risks = data.get("flagged_risks_json")
    data["evidence_refs"] = json.loads(raw_refs) if raw_refs else []
    data["flagged_risks"] = json.loads(raw_risks) if raw_risks else []
    data["abstain"] = bool(data.get("abstain"))
    if data.get("risk_materialized") is not None:
        data["risk_materialized"] = bool(data["risk_materialized"])
    return data


def _direction_outcome_binary(direction: str | None, realized_outcome: float) -> float:
    if direction == "DOWN":
        return 1.0 if realized_outcome < 0 else 0.0
    if direction == "FLAT":
        return 1.0 if realized_outcome == 0.0 else 0.0
    return 1.0 if realized_outcome > 0 else 0.0


def _infer_hit_binary(row: dict[str, Any]) -> int | None:
    brier = row.get("brier_score")
    if brier is None:
        return None
    prob = float(row["probability"] if row.get("probability") is not None else 0.5)
    if abs(prob - 0.5) > 1e-9:
        err_hit = abs(float(brier) - (prob - 1.0) ** 2)
        err_miss = abs(float(brier) - prob**2)
        return 1 if err_hit < err_miss else 0
    realized = row.get("realized_outcome")
    if realized is None:
        return None
    return int(_direction_outcome_binary(row.get("direction"), float(realized)))


def parse_optional_prediction(
    raw_payload: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Strip optional ``prediction`` from a raw specialist payload.

    Returns ``(cleaned_payload_without_prediction, validated_prediction_or_None)``.
    Malformed prediction payloads never raise and never fail the specialist review.
    """
    if raw_payload is None or not isinstance(raw_payload, dict):
        return raw_payload, None

    cleaned = {k: v for k, v in raw_payload.items() if k != "prediction"}
    if "prediction" not in raw_payload:
        return cleaned, None

    raw_prediction = raw_payload["prediction"]
    if not isinstance(raw_prediction, dict):
        return cleaned, None

    try:
        validated = SpecialistPrediction.model_validate(raw_prediction)
    except (ValidationError, TypeError, ValueError):
        return cleaned, None

    return cleaned, validated.model_dump()


def record_prediction(
    store,
    *,
    symbol: str,
    agent: str,
    prediction: dict[str, Any] | None,
    decision_id: int | None = None,
    opportunity_id: str | None = None,
    regime: str | None = None,
    data_source: str = "SHADOW",
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """Persist a validated specialist prediction into ``learning_agent_predictions``.

    Returns ``None`` when ``prediction`` is ``None``. Raises ``ValueError`` if
    ``data_source`` or ``symbol`` fails provenance checks.
    """
    if prediction is None:
        return None

    normalized_source = assert_learning_eligible(data_source, symbol)
    validated = SpecialistPrediction.model_validate(prediction)
    abstain_int = 1 if (validated.abstain or validated.direction == "ABSTAIN") else 0
    created_at = int(time.time())
    evidence_refs_json = json.dumps(validated.evidence_refs)
    flagged_risks_json = json.dumps(validated.flagged_risks)

    params = (
        decision_id,
        opportunity_id,
        symbol,
        agent,
        validated.direction,
        validated.horizon,
        validated.move_bucket,
        float(validated.probability),
        abstain_int,
        evidence_refs_json,
        validated.invalidation,
        regime,
        flagged_risks_json,
        normalized_source,
        created_at,
    )
    sql = """
        INSERT INTO learning_agent_predictions (
            decision_id,
            opportunity_id,
            symbol,
            agent,
            direction,
            horizon,
            move_bucket,
            probability,
            abstain,
            evidence_refs_json,
            invalidation,
            regime,
            flagged_risks_json,
            data_source,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    if conn is not None:
        cur = conn.execute(sql, params)
        row = conn.execute(
            "SELECT * FROM learning_agent_predictions WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return _row_to_prediction_dict(row)

    with store.connect() as c:
        cur = c.execute(sql, params)
        row = c.execute(
            "SELECT * FROM learning_agent_predictions WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return _row_to_prediction_dict(row)


def score_prediction(
    store,
    prediction_id: int,
    *,
    realized_outcome: float,
    direction_hit: bool | None = None,
    risk_materialized: bool | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Score a stored prediction strictly on accuracy or risk materialization.

    Never scores an agent on whether the associated trade made money.
    """

    def _apply(c: sqlite3.Connection) -> dict[str, Any]:
        row = c.execute(
            "SELECT * FROM learning_agent_predictions WHERE id = ?",
            (prediction_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Prediction {prediction_id} not found")

        scored_at = int(time.time())
        realized = float(realized_outcome)
        is_critical = _is_critical_review(row["agent"])
        is_abstain = _is_abstain_row(row)

        if is_critical:
            brier_score: float | None = None
            risk_int = None if risk_materialized is None else (1 if risk_materialized else 0)
        else:
            risk_int = None if risk_materialized is None else (1 if risk_materialized else 0)
            if is_abstain:
                brier_score = None
            else:
                if direction_hit is not None:
                    outcome_binary = 1.0 if direction_hit else 0.0
                else:
                    outcome_binary = _direction_outcome_binary(row["direction"], realized)
                prob = float(row["probability"] if row["probability"] is not None else 0.5)
                brier_score = (prob - outcome_binary) ** 2

        c.execute(
            """
            UPDATE learning_agent_predictions
               SET realized_outcome = ?,
                   risk_materialized = ?,
                   brier_score = ?,
                   scored_at = ?
             WHERE id = ?
            """,
            (realized, risk_int, brier_score, scored_at, prediction_id),
        )
        updated = c.execute(
            "SELECT * FROM learning_agent_predictions WHERE id = ?",
            (prediction_id,),
        ).fetchone()
        return _row_to_prediction_dict(updated)

    if conn is not None:
        return _apply(conn)
    with store.connect() as c:
        return _apply(c)


def _compute_calibration_deciles(scored_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[int, list[tuple[float, int]]] = {}
    for row in scored_rows:
        hit = _infer_hit_binary(row)
        if hit is None:
            continue
        prob = float(row["probability"] if row.get("probability") is not None else 0.5)
        decile = min(9, max(0, int(prob * 10)))
        buckets.setdefault(decile, []).append((prob, hit))

    deciles: list[dict[str, Any]] = []
    for decile in sorted(buckets):
        items = buckets[decile]
        count = len(items)
        mean_prob = sum(p for p, _ in items) / count
        observed_rate = sum(h for _, h in items) / count
        deciles.append(
            {
                "decile": decile,
                "low": round(decile / 10.0, 1),
                "high": round((decile + 1) / 10.0, 1),
                "count": count,
                "mean_probability": round(mean_prob, 6),
                "observed_rate": round(observed_rate, 6),
            }
        )
    return deciles


def _summarize_group(rows: list[dict[str, Any]], *, is_critical: bool) -> dict[str, Any]:
    sample_count = len(rows)
    abstain_count = sum(1 for r in rows if _is_abstain_row(r))
    abstention_rate = round(abstain_count / sample_count, 6) if sample_count else 0.0

    scored_rows = [r for r in rows if r.get("scored_at") is not None]
    scored_count = len(scored_rows)

    if is_critical:
        risk_scored = [r for r in rows if r.get("risk_materialized") is not None]
        risks_materialized = sum(1 for r in risk_scored if r["risk_materialized"])
        flagged_risks_total = sum(len(r.get("flagged_risks") or []) for r in rows)
        risk_precision = (
            round(risks_materialized / len(risk_scored), 6) if risk_scored else None
        )
        return {
            "sample_count": sample_count,
            "scored_count": scored_count,
            "abstention_rate": abstention_rate,
            "brier_score": None,
            "hit_rate": None,
            "base_rate": None,
            "flagged_risks_total": flagged_risks_total,
            "risks_materialized": risks_materialized,
            "risk_precision": risk_precision,
        }

    brier_rows = [r for r in scored_rows if r.get("brier_score") is not None and not _is_abstain_row(r)]
    brier_score = (
        round(sum(float(r["brier_score"]) for r in brier_rows) / len(brier_rows), 6)
        if brier_rows
        else None
    )
    hits = [h for r in brier_rows if (h := _infer_hit_binary(r)) is not None]
    hit_rate = round(sum(hits) / len(hits), 6) if hits else None
    realized_vals = [float(r["realized_outcome"]) for r in brier_rows if r.get("realized_outcome") is not None]
    base_rate = (
        round(sum(1 for v in realized_vals if v > 0) / len(realized_vals), 6)
        if realized_vals
        else None
    )
    return {
        "sample_count": sample_count,
        "scored_count": scored_count,
        "abstention_rate": abstention_rate,
        "brier_score": brier_score,
        "hit_rate": hit_rate,
        "base_rate": base_rate,
    }


def compute_agent_accountability(
    conn: sqlite3.Connection,
    *,
    agent: str | None = None,
    data_source: str | None = None,
    min_calibration_sample: int | None = None,
) -> dict[str, Any]:
    """Compute per-agent accountability metrics from ``learning_agent_predictions``."""
    min_cal = (
        int(min_calibration_sample)
        if min_calibration_sample is not None
        else load_learning_settings(conn).min_calibration_sample
    )

    clauses: list[str] = []
    params: list[Any] = []
    if agent is not None:
        clauses.append("agent = ?")
        params.append(agent)
    normalized_source: str | None = None
    if data_source is not None:
        normalized_source = normalize_data_source(data_source)
        clauses.append("data_source = ?")
        params.append(normalized_source)

    sql = "SELECT * FROM learning_agent_predictions"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id ASC"

    rows = [_row_to_prediction_dict(r) for r in conn.execute(sql, params).fetchall()]

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["agent"], []).append(row)

    agents_out: dict[str, dict[str, Any]] = {}
    for agent_name in sorted(grouped):
        agent_rows = grouped[agent_name]
        is_critical = _is_critical_review(agent_name)
        summary = _summarize_group(agent_rows, is_critical=is_critical)

        by_regime_raw: dict[str, list[dict[str, Any]]] = {}
        for row in agent_rows:
            regime_key = row.get("regime") or "UNKNOWN"
            by_regime_raw.setdefault(regime_key, []).append(row)
        by_regime = {
            regime_key: _summarize_group(regime_rows, is_critical=is_critical)
            for regime_key, regime_rows in sorted(by_regime_raw.items())
        }

        scored_non_abstain = [
            r
            for r in agent_rows
            if r.get("scored_at") is not None
            and r.get("brier_score") is not None
            and not _is_abstain_row(r)
        ]
        cal_ready = summary["scored_count"] >= min_cal
        calibration_status = "OK" if cal_ready else "INSUFFICIENT_SAMPLE"
        calibration_deciles = (
            _compute_calibration_deciles(scored_non_abstain)
            if (cal_ready and not is_critical)
            else []
        )

        entry: dict[str, Any] = {
            "agent": agent_name,
            **summary,
            "by_regime": by_regime,
            "calibration_status": calibration_status,
            "calibration_deciles": calibration_deciles,
        }
        agents_out[agent_name] = entry

    return {
        "min_calibration_sample": min_cal,
        "data_source": normalized_source,
        "agents": agents_out,
    }


def verify_prediction_flag_invariance(recorded_cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify stripping optional ``prediction`` leaves verdicts and schemas identical."""
    total = len(recorded_cases)
    mismatches = 0
    valid_off = 0
    valid_on = 0

    for case in recorded_cases:
        if not isinstance(case, dict):
            mismatches += 1
            continue

        if "off" in case and "on" in case:
            off_raw = case["off"]
            on_raw = case["on"]
            cleaned_off, _ = parse_optional_prediction(off_raw if isinstance(off_raw, dict) else None)
            cleaned_on, _ = parse_optional_prediction(on_raw if isinstance(on_raw, dict) else None)
        else:
            on_raw = case
            cleaned_on, _ = parse_optional_prediction(on_raw)
            off_raw = {k: v for k, v in on_raw.items() if k != "prediction"}
            cleaned_off, _ = parse_optional_prediction(off_raw)

        off_ok = isinstance(cleaned_off, dict) and "prediction" not in cleaned_off
        on_ok = isinstance(cleaned_on, dict) and "prediction" not in cleaned_on
        if off_ok:
            valid_off += 1
        if on_ok:
            valid_on += 1

        if not (off_ok and on_ok and cleaned_off == cleaned_on):
            mismatches += 1

    return {
        "total": total,
        "mismatches": mismatches,
        "valid_off": valid_off,
        "valid_on": valid_on,
        "invariant": mismatches == 0 and valid_off == total and valid_on == total,
    }
