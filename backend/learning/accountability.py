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
import re
import sqlite3
import time
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.learning.config import load_learning_settings
from backend.learning.provenance import assert_learning_eligible, normalize_data_source
from backend.learning.schema import ensure_learning_schema

CRITICAL_REVIEW_AGENT = "Critical Review"

_HORIZON_DEFAULT_SECONDS = 86400
_HORIZON_UNIT_SECONDS: dict[str, int] = {
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 7 * 86400,
}
_HORIZON_NAMED_SECONDS: dict[str, int] = {
    "intraday": 6 * 3600,
    "day": 86400,
    "swing": 5 * 86400,
    "short_term": 20 * 86400,
    "positional": 20 * 86400,
    "long_term": 90 * 86400,
    "multibagger": 365 * 86400,
}
_HORIZON_DURATION_RE = re.compile(r"(?:^|[_\-\s])(\d+)\s*([mhdw])(?:$|[_\-\s])", re.IGNORECASE)
_PREDICTION_TRACE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("prediction_id", "TEXT"),
    ("target_ts", "INTEGER"),
    ("provider", "TEXT"),
    ("model", "TEXT"),
    ("verdict", "TEXT"),
)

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


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _ensure_prediction_trace_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add traceability columns and unique prediction_id index."""
    ensure_learning_schema(conn)
    existing = _table_columns(conn, "learning_agent_predictions")
    for col_name, col_type in _PREDICTION_TRACE_COLUMNS:
        if col_name not in existing:
            conn.execute(
                f"ALTER TABLE learning_agent_predictions ADD COLUMN {col_name} {col_type}"
            )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_learning_agent_predictions_pid "
        "ON learning_agent_predictions(prediction_id) WHERE prediction_id IS NOT NULL"
    )


def _horizon_seconds(horizon: str | None) -> int:
    """Convert a horizon label (e.g. 'intraday', 'swing_5d', '30m') into seconds."""
    if not horizon:
        return _HORIZON_DEFAULT_SECONDS
    norm = str(horizon).strip().lower()
    if not norm:
        return _HORIZON_DEFAULT_SECONDS
    if norm in _HORIZON_NAMED_SECONDS:
        return _HORIZON_NAMED_SECONDS[norm]
    match = _HORIZON_DURATION_RE.search(norm)
    if match:
        qty = max(1, int(match.group(1)))
        unit = match.group(2).lower()
        return qty * _HORIZON_UNIT_SECONDS[unit]
    if "intraday" in norm:
        return _HORIZON_NAMED_SECONDS["intraday"]
    if "swing" in norm:
        return _HORIZON_NAMED_SECONDS["swing"]
    if "positional" in norm:
        return _HORIZON_NAMED_SECONDS["positional"]
    return _HORIZON_DEFAULT_SECONDS


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return default


def _row_to_prediction_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    raw_refs = data.get("evidence_refs_json")
    raw_risks = data.get("flagged_risks_json")
    data["evidence_refs"] = _parse_json_safe(raw_refs, [])
    data["flagged_risks"] = _parse_json_safe(raw_risks, [])
    data["abstain"] = bool(data.get("abstain"))
    if data.get("risk_materialized") is not None:
        data["risk_materialized"] = bool(data["risk_materialized"])
    if not data.get("prediction_id") and data.get("id") is not None:
        data["prediction_id"] = str(data["id"])
    created_at = data.get("created_at")
    duration_seconds = _horizon_seconds(data.get("horizon"))
    target_ts = data.get("target_ts")
    if target_ts is None and created_at is not None:
        target_ts = int(created_at) + duration_seconds
        data["target_ts"] = target_ts
    data["outcome_horizon"] = {
        "horizon": data.get("horizon"),
        "duration_seconds": duration_seconds,
        "target_ts": target_ts,
    }
    data.setdefault("provider", None)
    data.setdefault("model", None)
    data.setdefault("verdict", None)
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
    prediction_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    verdict: str | None = None,
    target_ts: int | None = None,
    created_at: int | None = None,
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
    ts = int(time.time()) if created_at is None else int(created_at)
    pid = (
        prediction_id.strip()
        if isinstance(prediction_id, str) and prediction_id.strip()
        else f"pred-{uuid.uuid4().hex[:16]}"
    )
    resolved_target_ts = (
        int(target_ts)
        if target_ts is not None
        else ts + _horizon_seconds(validated.horizon)
    )
    clean_provider = provider.strip() if isinstance(provider, str) and provider.strip() else None
    clean_model = model.strip() if isinstance(model, str) and model.strip() else None
    clean_verdict = verdict.strip() if isinstance(verdict, str) and verdict.strip() else None
    evidence_refs_json = json.dumps(validated.evidence_refs)
    flagged_risks_json = json.dumps(validated.flagged_risks)

    params = (
        pid,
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
        ts,
        resolved_target_ts,
        clean_provider,
        clean_model,
        clean_verdict,
    )
    sql = """
        INSERT INTO learning_agent_predictions (
            prediction_id,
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
            created_at,
            target_ts,
            provider,
            model,
            verdict
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    def _insert(c: sqlite3.Connection) -> dict[str, Any]:
        _ensure_prediction_trace_columns(c)
        cur = c.execute(sql, params)
        row = c.execute(
            "SELECT * FROM learning_agent_predictions WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return _row_to_prediction_dict(row)

    if conn is not None:
        return _insert(conn)

    with store.connect() as c:
        return _insert(c)


def _lookup_prediction_row(
    conn: sqlite3.Connection,
    prediction_id: int | str,
) -> sqlite3.Row | None:
    if not _table_exists(conn, "learning_agent_predictions"):
        return None
    if isinstance(prediction_id, bool):
        return None
    cols = _table_columns(conn, "learning_agent_predictions")
    if isinstance(prediction_id, int):
        return conn.execute(
            "SELECT * FROM learning_agent_predictions WHERE id = ?",
            (prediction_id,),
        ).fetchone()
    raw = str(prediction_id).strip()
    if not raw:
        return None
    if "prediction_id" in cols:
        row = conn.execute(
            "SELECT * FROM learning_agent_predictions WHERE prediction_id = ?",
            (raw,),
        ).fetchone()
        if row is not None:
            return row
    if raw.isdigit():
        return conn.execute(
            "SELECT * FROM learning_agent_predictions WHERE id = ?",
            (int(raw),),
        ).fetchone()
    return None


def score_prediction(
    store,
    prediction_id: int | str,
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
        row = _lookup_prediction_row(c, prediction_id)
        if row is None:
            raise ValueError(f"Prediction {prediction_id} not found")

        row_pk = int(row["id"])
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
            (realized, risk_int, brier_score, scored_at, row_pk),
        )
        updated = c.execute(
            "SELECT * FROM learning_agent_predictions WHERE id = ?",
            (row_pk,),
        ).fetchone()
        return _row_to_prediction_dict(updated)

    if conn is not None:
        return _apply(conn)
    with store.connect() as c:
        return _apply(c)


def _fetch_linked_outcomes(
    conn: sqlite3.Connection,
    pred: dict[str, Any],
) -> list[dict[str, Any]]:
    if not _table_exists(conn, "candidate_outcomes"):
        return []
    cols = _table_columns(conn, "candidate_outcomes")
    direct_clauses: list[str] = []
    direct_params: list[Any] = []

    opp_id = pred.get("opportunity_id")
    if opp_id and "candidate_id" in cols:
        direct_clauses.append("candidate_id = ?")
        direct_params.append(str(opp_id))
    decision_id = pred.get("decision_id")
    if decision_id is not None and "decision_id" in cols:
        direct_clauses.append("decision_id = ?")
        direct_params.append(int(decision_id))

    refs = [str(r).strip() for r in (pred.get("evidence_refs") or []) if str(r).strip()]
    if refs and "candidate_id" in cols:
        cand_refs = list(
            dict.fromkeys(
                r[5:] if r.startswith("cand:") else r
                for r in refs
                if not r.startswith("outcome:")
            )
        )
        if cand_refs:
            ph = ",".join("?" for _ in cand_refs)
            direct_clauses.append(f"candidate_id IN ({ph})")
            direct_params.extend(cand_refs)
    if refs and "id" in cols:
        outcome_ids: list[int] = []
        for r in refs:
            if r.startswith("outcome:") and r[8:].isdigit():
                outcome_ids.append(int(r[8:]))
        if outcome_ids:
            ph = ",".join("?" for _ in outcome_ids)
            direct_clauses.append(f"id IN ({ph})")
            direct_params.extend(outcome_ids)

    rows: list[sqlite3.Row] = []
    if direct_clauses:
        sql = (
            "SELECT * FROM candidate_outcomes WHERE "
            + " OR ".join(direct_clauses)
            + " ORDER BY id ASC"
        )
        rows = conn.execute(sql, direct_params).fetchall()

    if not rows and "symbol" in cols:
        symbol = str(pred.get("symbol") or "").strip().upper()
        if symbol:
            fallback_clauses = ["UPPER(symbol) = ?"]
            fallback_params: list[Any] = [symbol]
            created_at = pred.get("created_at")
            if created_at is not None and "labeled_at" in cols:
                fallback_clauses.append("labeled_at >= ?")
                fallback_params.append(int(created_at))
            horizon = str(pred.get("horizon") or "").strip().lower()
            if horizon and "horizon" in cols:
                fallback_clauses.append(
                    "(horizon IS NULL OR horizon = '' OR LOWER(horizon) = ?)"
                )
                fallback_params.append(horizon)
            sql = (
                "SELECT * FROM candidate_outcomes WHERE "
                + " AND ".join(fallback_clauses)
                + " ORDER BY id ASC"
            )
            rows = conn.execute(sql, fallback_params).fetchall()

    seen: set[int] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        row_id = item.get("id")
        if row_id is not None:
            if int(row_id) in seen:
                continue
            seen.add(int(row_id))
        out.append(item)
    return out


def _fetch_linked_critic_reviews(
    conn: sqlite3.Connection,
    pred: dict[str, Any],
    outcomes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not _table_exists(conn, "learning_critic_reviews"):
        return []
    direct_clauses: list[str] = []
    direct_params: list[Any] = []

    decision_id = pred.get("decision_id")
    if decision_id is not None:
        direct_clauses.append("decision_id = ?")
        direct_params.append(int(decision_id))

    ref_ids: list[str] = []
    if pred.get("opportunity_id"):
        ref_ids.append(str(pred["opportunity_id"]))
    for outcome in outcomes:
        cid = outcome.get("candidate_id")
        if cid:
            ref_ids.append(str(cid))
    ref_ids = list(dict.fromkeys(ref_ids))
    if ref_ids:
        ph = ",".join("?" for _ in ref_ids)
        direct_clauses.append(f"ref_id IN ({ph})")
        direct_params.extend(ref_ids)

    rows: list[sqlite3.Row] = []
    if direct_clauses:
        sql = (
            "SELECT * FROM learning_critic_reviews WHERE "
            + " OR ".join(direct_clauses)
            + " ORDER BY id ASC"
        )
        rows = conn.execute(sql, direct_params).fetchall()

    if not rows:
        symbol = str(pred.get("symbol") or "").strip().upper()
        if symbol:
            fallback_clauses = ["UPPER(symbol) = ?"]
            fallback_params: list[Any] = [symbol]
            horizon = str(pred.get("horizon") or "").strip().lower()
            if horizon:
                fallback_clauses.append(
                    "(horizon IS NULL OR horizon = '' OR LOWER(horizon) = ?)"
                )
                fallback_params.append(horizon)
            sql = (
                "SELECT * FROM learning_critic_reviews WHERE "
                + " AND ".join(fallback_clauses)
                + " ORDER BY id ASC"
            )
            rows = conn.execute(sql, fallback_params).fetchall()

    seen: set[int] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        row_id = int(item["id"])
        if row_id in seen:
            continue
        seen.add(row_id)
        item["hypotheses"] = _parse_json_safe(item.get("hypotheses_json"), [])
        out.append(item)
    return out


def _collect_evidence_keys(
    pred: dict[str, Any],
    outcomes: list[dict[str, Any]],
    critic_reviews: list[dict[str, Any]],
) -> set[str]:
    keys: set[str] = set()
    pid = pred.get("prediction_id")
    if pid:
        keys.add(str(pid))
        keys.add(f"pred:{pid}")
    row_id = pred.get("id")
    if row_id is not None:
        keys.add(str(row_id))
        keys.add(f"pred:{row_id}")
    if pred.get("opportunity_id"):
        opp = str(pred["opportunity_id"])
        keys.add(opp)
        keys.add(f"cand:{opp}")
    if pred.get("decision_id") is not None:
        did = str(pred["decision_id"])
        keys.add(did)
        keys.add(f"decision:{did}")
    for ref in pred.get("evidence_refs") or []:
        if ref:
            keys.add(str(ref).strip())
    for outcome in outcomes:
        if outcome.get("id") is not None:
            keys.add(f"outcome:{outcome['id']}")
        cid = outcome.get("candidate_id")
        if cid:
            keys.add(str(cid))
            keys.add(f"cand:{cid}")
    for rev in critic_reviews:
        rid = rev.get("id")
        if rid is not None:
            keys.add(f"critic:{rid}")
            keys.add(f"rev:{rid}")
            keys.add(f"review:{rid}")
        ref_id = rev.get("ref_id")
        if ref_id:
            keys.add(str(ref_id))
            if rev.get("ref_type"):
                keys.add(f"{rev['ref_type']}:{ref_id}")
        for hyp in rev.get("hypotheses") or []:
            if isinstance(hyp, dict):
                for eid in hyp.get("evidence_ids") or []:
                    if eid:
                        keys.add(str(eid).strip())
    return keys


def _fetch_linked_lessons(
    conn: sqlite3.Connection,
    pred: dict[str, Any],
    evidence_keys: set[str],
) -> list[dict[str, Any]]:
    if not _table_exists(conn, "learning_lessons"):
        return []
    symbol = str(pred.get("symbol") or "").strip().upper()
    horizon = str(pred.get("horizon") or "").strip().lower()
    rows = conn.execute("SELECT * FROM learning_lessons ORDER BY id ASC").fetchall()

    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        evidence_ids = _parse_json_safe(item.get("evidence_ids_json"), [])
        if not isinstance(evidence_ids, list):
            evidence_ids = []
        evidence_set = {str(e).strip() for e in evidence_ids if str(e).strip()}

        lesson_sym = str(item.get("symbol") or "").strip().upper() or None
        lesson_hzn = str(item.get("horizon") or "").strip().lower() or None

        evidence_match = bool(evidence_set & evidence_keys)
        sym_hzn_match = bool(
            symbol
            and lesson_sym == symbol
            and (lesson_hzn is None or not horizon or lesson_hzn == horizon)
        )
        if not (evidence_match or sym_hzn_match):
            continue

        item["evidence_ids"] = evidence_ids
        item["validation_stats"] = _parse_json_safe(item.get("validation_stats_json"), None)
        out.append(item)
    return out


def _fetch_linked_validations(
    conn: sqlite3.Connection,
    outcomes: list[dict[str, Any]],
    lessons: list[dict[str, Any]],
    evidence_keys: set[str],
) -> list[dict[str, Any]]:
    if not _table_exists(conn, "learning_validations"):
        return []

    holdout_keys: set[str] = set()
    for lesson in lessons:
        stats = lesson.get("validation_stats")
        if isinstance(stats, dict) and stats.get("holdout_key"):
            holdout_keys.add(str(stats["holdout_key"]))

    proposal_ids: set[int] = set()
    if _table_exists(conn, "learning_proposals") and evidence_keys:
        for prow in conn.execute(
            "SELECT id, evidence_ids_json FROM learning_proposals"
        ).fetchall():
            eids = _parse_json_safe(prow[1], [])
            if isinstance(eids, list) and ({str(e).strip() for e in eids} & evidence_keys):
                proposal_ids.add(int(prow[0]))

    strategy_ids = {
        str(o["strategy"]).strip()
        for o in outcomes
        if o.get("strategy") and str(o["strategy"]).strip()
    }

    clauses: list[str] = []
    params: list[Any] = []
    if holdout_keys:
        ph = ",".join("?" for _ in holdout_keys)
        clauses.append(f"holdout_key IN ({ph})")
        params.extend(sorted(holdout_keys))
    if proposal_ids:
        ph = ",".join("?" for _ in proposal_ids)
        clauses.append(f"proposal_id IN ({ph})")
        params.extend(sorted(proposal_ids))
    if strategy_ids:
        ph = ",".join("?" for _ in strategy_ids)
        clauses.append(f"strategy_id IN ({ph})")
        params.extend(sorted(strategy_ids))

    if not clauses:
        return []

    sql = (
        "SELECT * FROM learning_validations WHERE "
        + " OR ".join(clauses)
        + " ORDER BY id ASC"
    )
    out: list[dict[str, Any]] = []
    for row in conn.execute(sql, params).fetchall():
        item = dict(row)
        item["windows"] = _parse_json_safe(item.get("windows_json"), {})
        item["parameters"] = _parse_json_safe(item.get("parameters_json"), {})
        item["report"] = _parse_json_safe(item.get("report_json"), {})
        out.append(item)
    return out


def get_prediction_trace(
    conn: sqlite3.Connection,
    prediction_id: int | str,
) -> dict[str, Any] | None:
    """Trace a prediction end-to-end across outcomes, critic reviews, lessons, and validations.

    Returns ``None`` if the prediction is not found.
    """
    row = _lookup_prediction_row(conn, prediction_id)
    if row is None:
        return None

    prediction = _row_to_prediction_dict(row)
    prediction["timestamp"] = prediction.get("created_at")

    candidate_outcomes = _fetch_linked_outcomes(conn, prediction)
    critic_reviews = _fetch_linked_critic_reviews(conn, prediction, candidate_outcomes)
    evidence_keys = _collect_evidence_keys(prediction, candidate_outcomes, critic_reviews)
    lessons = _fetch_linked_lessons(conn, prediction, evidence_keys)
    validations = _fetch_linked_validations(conn, candidate_outcomes, lessons, evidence_keys)

    has_validated_lesson = any(
        l.get("state") in ("VALIDATED", "ACTIVE") for l in lessons
    )
    trace_complete = bool(
        candidate_outcomes
        and critic_reviews
        and lessons
        and (validations or has_validated_lesson)
    )

    return {
        "prediction_id": prediction["prediction_id"],
        "prediction": prediction,
        "candidate_outcomes": candidate_outcomes,
        "critic_reviews": critic_reviews,
        "lessons": lessons,
        "validations": validations,
        "trace_complete": trace_complete,
    }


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


def compute_strategy_performance(
    conn: sqlite3.Connection,
    *,
    data_source: str | None = None,
) -> dict[str, Any]:
    """Compute strategy-scoped performance, drawdown, prediction accuracy & calibration metrics.

    Strictly excludes synthetic/fixture/legacy/test/mock/demo rows and never claims profitability.
    Normalizes `positional` -> `short_term` so Positional maps cleanly onto `HORIZONS`.
    """
    from backend.learning.provenance import is_excluded_source
    from backend.shortlist_types import HORIZONS
    from backend.strategy_book import canonical_horizon, display_name

    def _safe_fetchall(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        try:
            cur = conn.execute(sql, params)
            cols = [d[0] for d in cur.description or ()]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        except sqlite3.OperationalError:
            return []

    norm_filter = normalize_data_source(data_source) if data_source else None

    # 1. Outcomes by strategy horizon
    outcome_rows = _safe_fetchall(
        """SELECT horizon, ret_1d_pct, net_ret_1d_pct, r_multiple, data_source, labeled_at
           FROM candidate_outcomes
           ORDER BY labeled_at ASC"""
    )
    outcomes_by_h: dict[str, list[dict[str, Any]]] = {hz: [] for hz in HORIZONS}
    for r in outcome_rows:
        src = normalize_data_source(r.get("data_source"))
        if is_excluded_source(src):
            continue
        if norm_filter and src != norm_filter:
            continue
        hz = canonical_horizon(r.get("horizon") or "intraday")
        if hz not in outcomes_by_h:
            continue
        outcomes_by_h[hz].append(r)

    # 2. Predictions by strategy horizon
    pred_rows = _safe_fetchall(
        """SELECT horizon, direction, probability, abstain, realized_outcome, brier_score, scored_at, data_source
           FROM learning_agent_predictions"""
    )
    preds_by_h: dict[str, list[dict[str, Any]]] = {hz: [] for hz in HORIZONS}
    for r in pred_rows:
        src = normalize_data_source(r.get("data_source"))
        if is_excluded_source(src):
            continue
        if norm_filter and src != norm_filter:
            continue
        hz = canonical_horizon(r.get("horizon") or "intraday")
        if hz not in preds_by_h:
            continue
        preds_by_h[hz].append(r)

    # 3. Active lessons per strategy horizon
    lesson_rows = _safe_fetchall(
        """SELECT horizon, COUNT(*) AS cnt FROM learning_lessons
           WHERE state IN ('VALIDATED', 'ACTIVE')
           GROUP BY horizon"""
    )
    lessons_by_h: dict[str, int] = {}
    for r in lesson_rows:
        hz = canonical_horizon(r.get("horizon") or "")
        if hz:
            lessons_by_h[hz] = lessons_by_h.get(hz, 0) + int(r.get("cnt") or 0)

    # 4. Active registry version per strategy horizon (optional)
    version_rows = _safe_fetchall(
        """SELECT strategy_id, version FROM learning_strategy_versions
           WHERE status IN ('ACTIVE', 'MONITOR')
           ORDER BY created_at DESC"""
    )
    version_by_h: dict[str, str] = {}
    for r in version_rows:
        hz = canonical_horizon(r.get("strategy_id") or "")
        if hz and hz not in version_by_h:
            version_by_h[hz] = str(r.get("version"))

    strategies_out: dict[str, dict[str, Any]] = {}
    for hz in HORIZONS:
        o_rows = outcomes_by_h[hz]
        returns: list[float] = []
        r_mults: list[float] = []
        for r in o_rows:
            val = r.get("net_ret_1d_pct") if r.get("net_ret_1d_pct") is not None else r.get("ret_1d_pct")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                returns.append(float(val))
            rm = r.get("r_multiple")
            if isinstance(rm, (int, float)) and not isinstance(rm, bool):
                r_mults.append(float(rm))

        n = len(returns)
        wins = [x for x in returns if x > 0]
        win_rate = round(len(wins) / n, 4) if n > 0 else None
        avg_ret = round(sum(returns) / n, 4) if n > 0 else None
        expectancy = round(sum(r_mults) / len(r_mults), 4) if r_mults else avg_ret

        # Simple cumulative equity drawdown over ordered chronological returns (%)
        peak = eq = max_dd = 0.0
        for ret in returns:
            eq += ret
            if eq > peak:
                peak = eq
            if peak - eq > max_dd:
                max_dd = peak - eq

        p_rows = preds_by_h[hz]
        scored = hits = abstained = 0
        probs: list[float] = []
        briers: list[float] = []
        for p in p_rows:
            if _is_abstain_row(p):
                abstained += 1
                continue
            if p.get("probability") is not None:
                probs.append(float(p["probability"]))
            if p.get("brier_score") is not None:
                briers.append(float(p["brier_score"]))
            hit = _infer_hit_binary(p)
            if hit is not None:
                scored += 1
                hits += hit
        pred_acc = round(hits / scored, 4) if scored > 0 else None
        avg_prob = round(sum(probs) / len(probs), 4) if probs else None
        avg_brier = round(sum(briers) / len(briers), 4) if briers else None
        cal_gap = round(avg_prob - pred_acc, 4) if (avg_prob is not None and pred_acc is not None) else None

        strategies_out[hz] = {
            "display_name": display_name(hz),
            "sample_count": n,
            "win_rate": win_rate,
            "expectancy": expectancy,
            "avg_return_pct": avg_ret,
            "max_drawdown_pct": round(max_dd, 4) if n > 0 else 0.0,
            "predictions_total": len(p_rows),
            "predictions_abstained": abstained,
            "predictions_scored": scored,
            "prediction_accuracy": pred_acc,
            "avg_brier": avg_brier,
            "calibration_gap": cal_gap,
            "active_lessons_count": lessons_by_h.get(hz, 0),
            "active_version_id": version_by_h.get(hz),
        }

    return {
        "data_source": norm_filter,
        "data_notice": "No profitability claimed; advisory memory and validation remain strictly out-of-sample.",
        "strategies": strategies_out,
    }
