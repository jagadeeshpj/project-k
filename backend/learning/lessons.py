"""Advisory lesson lifecycle for the autonomous learning loop (P4).

Lessons are strictly untrusted advisory memory: they never authorize orders,
change risk limits, or auto-promote without deterministic block-bootstrap
validation on an explicit holdout.
"""

from __future__ import annotations

import json
import math
import random
import sqlite3
import time
from typing import Any

from backend.learning.config import load_learning_settings
from backend.learning.provenance import assert_learning_eligible, is_excluded_source
from backend.learning.schema import ensure_learning_schema

LESSON_STATES: tuple[str, ...] = (
    "CANDIDATE",
    "VALIDATED",
    "ACTIVE",
    "EXPIRED",
    "RETIRED",
)

_NON_LESSON_MISTAKE_CLASSES: frozenset[str] = frozenset({"BAD_LUCK", "SYSTEM_DEFECT"})
_EXPIRABLE_STATES: tuple[str, ...] = ("CANDIDATE", "VALIDATED", "ACTIVE")
_UNTRUSTED_PREFIX = "[UNTRUSTED LESSON] "
_HARD_MAX_NOTE_CHARS = 220
_SECONDS_PER_DAY = 86400


def _now_ts(now: int | None) -> int:
    return int(time.time()) if now is None else int(now)


def _normalize_symbol(symbol: str | None) -> str | None:
    if symbol is None:
        return None
    cleaned = symbol.strip().upper()
    return cleaned or None


def _truncate_clean(text: str, max_chars: int) -> str:
    collapsed = " ".join(text.split())
    if max_chars <= 0:
        return ""
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[:max_chars].rstrip()


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]))


def _block_bootstrap_stats(
    outcomes: list[float],
    *,
    resamples: int,
    seed: int,
) -> dict[str, Any]:
    n = len(outcomes)
    vals = [float(x) for x in outcomes]
    sample_mean = sum(vals) / n
    block_size = max(1, min(5, n // 5))
    max_start = n - block_size

    rng = random.Random(seed)
    boot_means: list[float] = []
    for _ in range(resamples):
        drawn: list[float] = []
        while len(drawn) < n:
            start = rng.randrange(0, max_start + 1)
            drawn.extend(vals[start : start + block_size])
        boot_means.append(sum(drawn[:n]) / n)

    boot_means.sort()
    lcb = _percentile(boot_means, 2.5)
    ucb = _percentile(boot_means, 97.5)
    return {
        "mean": round(sample_mean, 8),
        "lcb": round(lcb, 8),
        "ucb": round(ucb, 8),
        "sample_size": n,
        "block_size": block_size,
        "resamples": resamples,
        "seed": seed,
    }


def _row_to_dict(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    keys = (
        "id",
        "symbol",
        "pattern_key",
        "horizon",
        "lesson_text",
        "state",
        "evidence_ids_json",
        "trial_count",
        "sample_size",
        "validation_stats_json",
        "created_at",
        "validated_at",
        "activated_at",
        "expires_at",
        "retired_at",
        "retire_reason",
        "data_source",
    )
    data = {k: row[i] for i, k in enumerate(keys)}
    data["evidence_ids"] = json.loads(data.pop("evidence_ids_json") or "[]")
    raw_stats = data.pop("validation_stats_json")
    data["validation_stats"] = json.loads(raw_stats) if raw_stats else None
    return data


_SELECT_COLS = (
    "id, symbol, pattern_key, horizon, lesson_text, state, evidence_ids_json, "
    "trial_count, sample_size, validation_stats_json, created_at, validated_at, "
    "activated_at, expires_at, retired_at, retire_reason, data_source"
)


def _fetch_lesson(conn: sqlite3.Connection, lesson_id: int) -> dict[str, Any]:
    row = conn.execute(
        f"SELECT {_SELECT_COLS} FROM learning_lessons WHERE id=?",
        (int(lesson_id),),
    ).fetchone()
    if row is None:
        raise ValueError(f"Lesson {lesson_id} not found")
    return _row_to_dict(row)


def create_candidate_lesson(
    store,
    *,
    pattern_key: str,
    lesson_text: str,
    evidence_ids: list[str],
    symbol: str | None = None,
    horizon: str | None = None,
    mistake_class: str | None = None,
    data_source: str = "SHADOW",
    expiry_days: int | None = None,
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Create a CANDIDATE advisory lesson with provenance and hygiene guards."""
    if mistake_class is not None:
        norm_class = mistake_class.strip().upper()
        if norm_class in _NON_LESSON_MISTAKE_CLASSES:
            raise ValueError(
                f"Cannot create lesson from mistake_class={norm_class!r}"
            )

    cleaned_evidence = [str(e).strip() for e in (evidence_ids or []) if str(e).strip()]
    if not cleaned_evidence:
        raise ValueError("evidence_ids must not be empty")

    cleaned_pattern = (pattern_key or "").strip()
    if not cleaned_pattern:
        raise ValueError("pattern_key must not be empty")

    if not lesson_text or not str(lesson_text).strip():
        raise ValueError("lesson_text must not be empty")

    norm_symbol = _normalize_symbol(symbol)
    norm_source = assert_learning_eligible(data_source, norm_symbol)
    from backend.strategy_book import canonical_horizon
    norm_horizon = canonical_horizon(horizon) if isinstance(horizon, str) and horizon.strip() else None

    if expiry_days is not None and int(expiry_days) < 1:
        raise ValueError("expiry_days must be >= 1")

    ts = _now_ts(now)

    def _run(c: sqlite3.Connection) -> dict[str, Any]:
        ensure_learning_schema(c)
        settings = load_learning_settings(c)
        note_cap = min(settings.max_advisory_note_chars, _HARD_MAX_NOTE_CHARS)
        capped_text = _truncate_clean(str(lesson_text), note_cap)
        if not capped_text:
            raise ValueError("lesson_text must not be empty after normalization")

        ttl_days = settings.lesson_expiry_days if expiry_days is None else int(expiry_days)
        expires_at = ts + ttl_days * _SECONDS_PER_DAY

        cur = c.execute(
            """INSERT INTO learning_lessons(
                symbol, pattern_key, horizon, lesson_text, state,
                evidence_ids_json, trial_count, sample_size,
                validation_stats_json, created_at, expires_at, data_source
            ) VALUES (?, ?, ?, ?, 'CANDIDATE', ?, 0, 0, NULL, ?, ?, ?)""",
            (
                norm_symbol,
                cleaned_pattern,
                norm_horizon,
                capped_text,
                json.dumps(cleaned_evidence),
                ts,
                expires_at,
                norm_source,
            ),
        )
        lesson_id = int(cur.lastrowid)
        store.audit(
            "learning_lesson_created",
            {
                "lesson_id": lesson_id,
                "symbol": norm_symbol,
                "pattern_key": cleaned_pattern,
                "horizon": norm_horizon,
                "mistake_class": mistake_class.strip().upper() if mistake_class else None,
                "data_source": norm_source,
                "evidence_count": len(cleaned_evidence),
                "expires_at": expires_at,
            },
            c,
            actor="learning_loop",
        )
        return _fetch_lesson(c, lesson_id)

    if conn is not None:
        return _run(conn)
    with store.connect() as c:
        return _run(c)


def validate_lesson(
    store,
    lesson_id: int,
    *,
    shadow_outcomes: list[float],
    holdout_key: str,
    trial_count: int,
    seed: int = 42,
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Validate a CANDIDATE lesson using deterministic block bootstrap."""
    cleaned_holdout = (holdout_key or "").strip()
    if not cleaned_holdout:
        raise ValueError("holdout_key must be non-empty")
    if int(trial_count) < 0:
        raise ValueError("trial_count must be >= 0")

    outcomes = [float(x) for x in shadow_outcomes]
    ts = _now_ts(now)

    def _run(c: sqlite3.Connection) -> dict[str, Any]:
        ensure_learning_schema(c)
        settings = load_learning_settings(c)
        lesson = _fetch_lesson(c, lesson_id)
        if lesson["state"] != "CANDIDATE":
            raise ValueError(
                f"Lesson {lesson_id} must be CANDIDATE to validate (got {lesson['state']})"
            )

        sample_size = len(outcomes)
        if sample_size < settings.min_lesson_sample:
            stats = {
                "mean": round(sum(outcomes) / sample_size, 8) if sample_size else None,
                "lcb": None,
                "ucb": None,
                "sample_size": sample_size,
                "min_lesson_sample": settings.min_lesson_sample,
                "holdout_key": cleaned_holdout,
                "seed": int(seed),
                "trial_count": int(trial_count),
                "passed": False,
                "reason": "insufficient_sample",
            }
            c.execute(
                """UPDATE learning_lessons
                   SET sample_size=?, trial_count=?, validation_stats_json=?
                   WHERE id=?""",
                (sample_size, int(trial_count), json.dumps(stats), int(lesson_id)),
            )
            result = _fetch_lesson(c, lesson_id)
            result["passed"] = False
            result["reason"] = "insufficient_sample"
            return result

        stats = _block_bootstrap_stats(
            outcomes,
            resamples=settings.bootstrap_resamples,
            seed=int(seed),
        )
        stats["holdout_key"] = cleaned_holdout
        stats["trial_count"] = int(trial_count)

        if stats["lcb"] > 0.0:
            stats["passed"] = True
            stats["reason"] = "passed"
            c.execute(
                """UPDATE learning_lessons
                   SET state='VALIDATED', sample_size=?, trial_count=?,
                       validation_stats_json=?, validated_at=?
                   WHERE id=?""",
                (
                    sample_size,
                    int(trial_count),
                    json.dumps(stats),
                    ts,
                    int(lesson_id),
                ),
            )
            store.audit(
                "learning_lesson_validated",
                {
                    "lesson_id": int(lesson_id),
                    "holdout_key": cleaned_holdout,
                    "trial_count": int(trial_count),
                    "sample_size": sample_size,
                    "mean": stats["mean"],
                    "lcb": stats["lcb"],
                    "ucb": stats["ucb"],
                    "seed": int(seed),
                },
                c,
                actor="learning_loop",
            )
            result = _fetch_lesson(c, lesson_id)
            result["passed"] = True
            result["reason"] = "passed"
            return result

        stats["passed"] = False
        stats["reason"] = "lcb_not_positive"
        c.execute(
            """UPDATE learning_lessons
               SET sample_size=?, trial_count=?, validation_stats_json=?
               WHERE id=?""",
            (sample_size, int(trial_count), json.dumps(stats), int(lesson_id)),
        )
        result = _fetch_lesson(c, lesson_id)
        result["passed"] = False
        result["reason"] = "lcb_not_positive"
        return result

    if conn is not None:
        return _run(conn)
    with store.connect() as c:
        return _run(c)


def activate_lesson(
    store,
    lesson_id: int,
    *,
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Activate a VALIDATED, non-expired lesson."""
    ts = _now_ts(now)

    def _run(c: sqlite3.Connection) -> dict[str, Any]:
        ensure_learning_schema(c)
        lesson = _fetch_lesson(c, lesson_id)
        if lesson["state"] != "VALIDATED":
            raise ValueError(
                f"Lesson {lesson_id} must be VALIDATED to activate (got {lesson['state']})"
            )
        if int(lesson["expires_at"]) <= ts:
            raise ValueError(f"Lesson {lesson_id} is expired and cannot be activated")

        c.execute(
            "UPDATE learning_lessons SET state='ACTIVE', activated_at=? WHERE id=?",
            (ts, int(lesson_id)),
        )
        store.audit(
            "learning_lesson_activated",
            {
                "lesson_id": int(lesson_id),
                "symbol": lesson["symbol"],
                "pattern_key": lesson["pattern_key"],
                "activated_at": ts,
            },
            c,
            actor="learning_loop",
        )
        return _fetch_lesson(c, lesson_id)

    if conn is not None:
        return _run(conn)
    with store.connect() as c:
        return _run(c)


def retire_lesson(
    store,
    lesson_id: int,
    *,
    actor: str = "operator",
    reason: str = "",
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Retire a lesson with an audited reason."""
    ts = _now_ts(now)
    cleaned_reason = str(reason or "").strip()

    def _run(c: sqlite3.Connection) -> dict[str, Any]:
        ensure_learning_schema(c)
        lesson = _fetch_lesson(c, lesson_id)
        c.execute(
            """UPDATE learning_lessons
               SET state='RETIRED', retired_at=?, retire_reason=?
               WHERE id=?""",
            (ts, cleaned_reason, int(lesson_id)),
        )
        store.audit(
            "learning_lesson_retired",
            {
                "lesson_id": int(lesson_id),
                "previous_state": lesson["state"],
                "reason": cleaned_reason,
                "retired_at": ts,
            },
            c,
            actor=actor,
        )
        return _fetch_lesson(c, lesson_id)

    if conn is not None:
        return _run(conn)
    with store.connect() as c:
        return _run(c)


def expire_stale_lessons(
    store,
    *,
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Expire all CANDIDATE/VALIDATED/ACTIVE lessons with expires_at <= now."""
    ts = _now_ts(now)
    placeholders = ",".join("?" for _ in _EXPIRABLE_STATES)

    def _run(c: sqlite3.Connection) -> int:
        ensure_learning_schema(c)
        rows = c.execute(
            f"SELECT id, state, expires_at FROM learning_lessons "
            f"WHERE state IN ({placeholders}) AND expires_at <= ?",
            (*_EXPIRABLE_STATES, ts),
        ).fetchall()
        if not rows:
            return 0
        ids = [int(r[0]) for r in rows]
        id_placeholders = ",".join("?" for _ in ids)
        c.execute(
            f"UPDATE learning_lessons SET state='EXPIRED' WHERE id IN ({id_placeholders})",
            ids,
        )
        for row in rows:
            store.audit(
                "learning_lesson_expired",
                {
                    "lesson_id": int(row[0]),
                    "previous_state": row[1],
                    "expires_at": int(row[2]),
                    "expired_at": ts,
                },
                c,
                actor="learning_loop",
            )
        return len(ids)

    if conn is not None:
        return _run(conn)
    with store.connect() as c:
        return _run(c)


def get_advisory_notes_for_symbol(
    conn: sqlite3.Connection,
    symbol: str,
    *,
    now: int | None = None,
    max_chars: int = _HARD_MAX_NOTE_CHARS,
) -> str | None:
    """Return strictly bounded untrusted advisory notes for ACTIVE lessons only."""
    ensure_learning_schema(conn)
    cap = min(int(max_chars), _HARD_MAX_NOTE_CHARS)
    if cap <= 0:
        return None

    norm_symbol = _normalize_symbol(symbol)
    if norm_symbol is None:
        return None

    ts = _now_ts(now)
    rows = conn.execute(
        """SELECT lesson_text FROM learning_lessons
           WHERE state='ACTIVE'
             AND expires_at > ?
             AND (symbol = ? OR symbol IS NULL)
           ORDER BY activated_at DESC, id DESC""",
        (ts, norm_symbol),
    ).fetchall()
    if not rows:
        return None

    combined = " | ".join(_truncate_clean(str(r[0]), cap) for r in rows if str(r[0]).strip())
    if not combined:
        return None

    full = f"{_UNTRUSTED_PREFIX}{combined}"
    if len(full) <= cap:
        return full
    return full[:cap].rstrip()


def retrieve_advisory_lessons(
    conn: sqlite3.Connection,
    *,
    horizon: str | None = None,
    symbol: str | None = None,
    now: int | None = None,
    require_enabled_flag: bool = True,
) -> list[dict[str, Any]]:
    """Retrieve non-expired, validated/active advisory lessons independent of AI provider.

    When ``require_enabled_flag=True`` (default), returns ``[]`` unless the
    persisted ``advisory_notes_enabled`` learning setting is explicitly ``True``.
    Never auto-enables the flag, never returns expired/unvalidated/rejected/synthetic
    lessons, and never relaxes risk limits.
    """
    ensure_learning_schema(conn)
    if require_enabled_flag:
        settings = load_learning_settings(conn)
        if not bool(settings.advisory_notes_enabled):
            return []

    ts = _now_ts(now)
    clauses: list[str] = [
        "state IN ('VALIDATED', 'ACTIVE')",
        "expires_at > ?",
    ]
    params: list[Any] = [ts]

    norm_symbol = _normalize_symbol(symbol)
    if norm_symbol is not None:
        clauses.append("(UPPER(symbol) = ? OR symbol IS NULL)")
        params.append(norm_symbol)

    from backend.strategy_book import canonical_horizon
    norm_horizon = canonical_horizon(horizon) if isinstance(horizon, str) and horizon.strip() else None
    if norm_horizon is not None:
        clauses.append("(LOWER(horizon) = ? OR horizon IS NULL)")
        params.append(norm_horizon)

    rows = conn.execute(
        f"SELECT {_SELECT_COLS} FROM learning_lessons "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY CASE state WHEN 'ACTIVE' THEN 0 ELSE 1 END, "
        "COALESCE(activated_at, validated_at, created_at) DESC, id DESC",
        params,
    ).fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_dict(row)
        if is_excluded_source(item.get("data_source"), item.get("symbol")):
            continue
        if int(item["expires_at"]) <= ts:
            continue
        if item["state"] not in ("VALIDATED", "ACTIVE"):
            continue
        stats = item.get("validation_stats")
        if isinstance(stats, dict) and stats.get("passed") is False:
            continue

        note_text = _truncate_clean(str(item["lesson_text"]), _HARD_MAX_NOTE_CHARS)
        bounded_note = f"{_UNTRUSTED_PREFIX}{note_text}"[:_HARD_MAX_NOTE_CHARS].rstrip()
        results.append(
            {
                **item,
                "source_evidence": list(item["evidence_ids"]),
                "text": item["lesson_text"],
                "note": bounded_note,
                "validation_status": item["state"],
                "provider_independent": True,
            }
        )
    return results


def ensure_lesson_retrieval_schema(conn: sqlite3.Connection) -> None:
    """Create additive learning_lesson_retrievals table (outside SCHEMA_VERSION / TABLE_NAMES)."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS learning_lesson_retrievals (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               retrieved_at INTEGER NOT NULL,
               consumer TEXT NOT NULL,
               symbol TEXT,
               horizon TEXT,
               decision_id INTEGER,
               lesson_ids_json TEXT NOT NULL,
               validated_count INTEGER NOT NULL DEFAULT 0,
               unverified_count INTEGER NOT NULL DEFAULT 0,
               outcome_r REAL,
               improved INTEGER
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_lesson_retrievals_decision ON learning_lesson_retrievals(decision_id)"
    )


def record_lesson_retrieval(
    conn: sqlite3.Connection,
    *,
    consumer: str,
    symbol: str | None = None,
    horizon: str | None = None,
    decision_id: int | None = None,
    validated_lesson_ids: list[int] | tuple[int, ...] = (),
    unverified_count: int = 0,
    now: int | None = None,
) -> int:
    """Persist an auditable record of which lessons were retrieved for a review or proposal."""
    ensure_lesson_retrieval_schema(conn)
    ids = [int(x) for x in (validated_lesson_ids or ())]
    cur = conn.execute(
        """INSERT INTO learning_lesson_retrievals(
               retrieved_at, consumer, symbol, horizon, decision_id,
               lesson_ids_json, validated_count, unverified_count
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            _now_ts(now),
            str(consumer or "unknown")[:64],
            _normalize_symbol(symbol),
            str(horizon).strip().lower() if horizon else None,
            int(decision_id) if decision_id is not None else None,
            json.dumps(ids),
            len(ids),
            max(0, int(unverified_count)),
        ),
    )
    return int(cur.lastrowid)


def retrieval_impact_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    """Summarize lesson retrieval counts and post-retrieval improved outcome rate."""
    ensure_lesson_retrieval_schema(conn)
    row = conn.execute(
        """SELECT COUNT(*),
                  SUM(CASE WHEN validated_count > 0 THEN 1 ELSE 0 END),
                  SUM(CASE WHEN improved IS NOT NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN improved = 1 THEN 1 ELSE 0 END),
                  AVG(CASE WHEN outcome_r IS NOT NULL THEN outcome_r ELSE NULL END)
           FROM learning_lesson_retrievals"""
    ).fetchone()
    total = int(row[0] or 0)
    with_validated = int(row[1] or 0)
    attributed = int(row[2] or 0)
    improved = int(row[3] or 0)
    avg_r = round(float(row[4]), 4) if row[4] is not None else None
    return {
        "total": total,
        "with_validated_lessons": with_validated,
        "attributed": attributed,
        "improved": improved,
        "improved_rate": round(improved / attributed, 4) if attributed > 0 else None,
        "avg_outcome_r": avg_r,
    }


def list_lessons(
    conn: sqlite3.Connection,
    *,
    state: str | None = None,
    symbol: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List lessons optionally filtered by state and symbol."""
    ensure_learning_schema(conn)
    clauses: list[str] = []
    params: list[Any] = []

    if state is not None:
        norm_state = state.strip().upper()
        if norm_state not in LESSON_STATES:
            raise ValueError(f"Invalid lesson state: {state!r}")
        clauses.append("state = ?")
        params.append(norm_state)

    if symbol is not None:
        norm_symbol = _normalize_symbol(symbol)
        if norm_symbol is not None:
            clauses.append("symbol = ?")
            params.append(norm_symbol)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, int(limit))
    params.append(safe_limit)
    rows = conn.execute(
        f"SELECT {_SELECT_COLS} FROM learning_lessons {where} ORDER BY id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_row_to_dict(r) for r in rows]
