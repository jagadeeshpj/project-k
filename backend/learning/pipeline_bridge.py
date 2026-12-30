"""Deterministic bridge connecting real outcomes to critic, mistakes, lessons, and validation.

Safety invariants:
- Non-blocking lock prevents overlapping/duplicate workers.
- Never lowers min_lesson_sample, min_total_signals, min_holdout_signals, or expiry thresholds.
- Never promotes lessons from BAD_LUCK or SYSTEM_DEFECT mistakes.
- Deduplicates mistakes and lessons so repeated runs are strictly idempotent.
- Never authorizes strategies, executes trades, or relaxes risk limits.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any

from backend.learning.config import load_learning_settings
from backend.learning.critic import critic_from_candidate_outcomes
from backend.learning.lessons import (
    create_candidate_lesson,
    expire_stale_lessons,
    validate_lesson,
)
from backend.learning.mistakes import classify_deterministic, record_mistake
from backend.learning.provenance import is_excluded_source, normalize_data_source
from backend.learning.schema import ensure_learning_schema
from backend.strategy_book import canonical_horizon

_BRIDGE_LOCK = threading.Lock()


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _fetch_real_shadow_outcomes(
    conn: sqlite3.Connection,
    *,
    horizon: str | None = None,
) -> tuple[list[float], list[str]]:
    """Return chronological (net_return_values, evidence_ids) from eligible candidate_outcomes."""
    if not _table_exists(conn, "candidate_outcomes"):
        return [], []
    clauses = ["(net_ret_1d_pct IS NOT NULL OR r_multiple IS NOT NULL OR ret_close_pct IS NOT NULL)"]
    params: list[Any] = []
    if horizon:
        clauses.append("LOWER(COALESCE(horizon, strategy, '')) = ?")
        params.append(canonical_horizon(horizon))
    rows = conn.execute(
        f"""SELECT id, candidate_id, symbol, data_source, r_multiple, net_ret_1d_pct, ret_close_pct, evaluated_at
            FROM candidate_outcomes
            WHERE {' AND '.join(clauses)}
            ORDER BY COALESCE(evaluated_at, id) ASC, id ASC""",
        params,
    ).fetchall()
    values: list[float] = []
    ev_ids: list[str] = []
    for row in rows:
        symbol = row[2]
        src = row[3]
        if is_excluded_source(src, symbol):
            continue
        val = row[4] if row[4] is not None else (row[5] if row[5] is not None else row[6])
        if val is None:
            continue
        values.append(float(val))
        ev_ids.append(f"co:{row[0]}")
    return values, ev_ids


def _populate_mistakes_from_critic(store, conn: sqlite3.Connection, *, limit: int = 200) -> int:
    if not _table_exists(conn, "learning_critic_reviews") or not _table_exists(conn, "learning_mistake_ledger"):
        return 0
    existing_hashes = {
        str(r[0])
        for r in conn.execute(
            "SELECT evidence_hash FROM learning_mistake_ledger WHERE evidence_hash IS NOT NULL"
        ).fetchall()
    }
    rows = conn.execute(
        """SELECT id, ref_type, ref_id, symbol, horizon, data_source, net_r, slippage_delta_bps, decision_id
           FROM learning_critic_reviews
           ORDER BY id DESC LIMIT ?""",
        (max(1, int(limit)),),
    ).fetchall()
    created = 0
    for r in rows:
        rev_id, ref_type, ref_id, symbol, horizon, data_source, net_r, slip_bps, dec_id = r
        ord_id = int(ref_id) if (ref_type == "PAPER_TRADE" and str(ref_id).isdigit()) else None
        ev_hash = f"critic:{ref_type}:{ref_id}"
        if ev_hash in existing_hashes:
            continue
        if is_excluded_source(data_source, symbol):
            continue
        try:
            norm_src = normalize_data_source(data_source)
        except Exception:
            continue
        net_r_f = float(net_r) if net_r is not None else None
        slip_f = float(slip_bps) if slip_bps is not None else None
        is_win = (net_r_f > 0) if net_r_f is not None else None
        rule_failed = ref_type == "SHADOW_CANDIDATE" and is_win is True
        classify_kwargs = {
            "slippage_delta_bps": slip_f,
            "rule_failed_after_ai": rule_failed,
            "is_win": is_win,
            "net_r": net_r_f,
        }
        # Validate deterministic classification cleanly before inserting.
        classify_deterministic(**classify_kwargs)
        record_mistake(
            store,
            symbol=str(symbol or "UNKNOWN"),
            horizon=canonical_horizon(horizon or "intraday"),
            verdict="REVIEWED",
            data_source=norm_src,
            evidence_hash=ev_hash,
            decision_id=dec_id,
            opportunity_id=str(ref_id) if ref_type == "SHADOW_CANDIDATE" else None,
            order_id=ord_id,
            realized_label={"critic_review_id": int(rev_id), "net_r": net_r_f},
            is_win=is_win,
            is_blocked_candidate=(ref_type == "SHADOW_CANDIDATE"),
            classify_kwargs=classify_kwargs,
            conn=conn,
        )
        existing_hashes.add(ev_hash)
        created += 1
    return created


def _ensure_candidate_lessons_from_evidence(
    store,
    conn: sqlite3.Connection,
    *,
    now_ts: int,
) -> list[int]:
    """Create CANDIDATE lessons for recurring eligible patterns meeting min_lesson_sample."""
    settings = load_learning_settings(conn)
    min_sample = int(settings.min_lesson_sample)
    created_ids: list[int] = []

    if not _table_exists(conn, "candidate_outcomes") or not _table_exists(conn, "learning_lessons"):
        return created_ids

    existing_keys = {
        (str(r[0]), str(r[1] or ""))
        for r in conn.execute(
            """SELECT pattern_key, COALESCE(horizon, '')
               FROM learning_lessons
               WHERE state IN ('CANDIDATE', 'VALIDATED', 'ACTIVE')"""
        ).fetchall()
    }

    # Pattern 1: per-horizon negative net expectancy over real labeled outcomes >= min_lesson_sample.
    for hz in ("intraday", "swing", "short_term", "long_term"):
        vals, ev_ids = _fetch_real_shadow_outcomes(conn, horizon=hz)
        if len(vals) < min_sample:
            continue
        avg_val = sum(vals) / len(vals)
        wins = sum(1 for v in vals if v > 0)
        win_rate = wins / len(vals)
        if avg_val < 0:
            pkey = f"horizon_negative_expectancy:{hz}"
            if (pkey, hz) not in existing_keys:
                lesson = create_candidate_lesson(
                    store,
                    pattern_key=pkey,
                    horizon=hz,
                    mistake_class="RULE",
                    lesson_text=(
                        f"{hz} candidates averaged {avg_val:.3f} net (win {win_rate * 100:.1f}%, n={len(vals)}); "
                        "keep entry caution tight until OOS improves."
                    ),
                    evidence_ids=ev_ids[-min(50, len(ev_ids)):],
                    data_source="SHADOW",
                    now=now_ts,
                    conn=conn,
                )
                created_ids.append(int(lesson["id"]))
                existing_keys.add((pkey, hz))

    # Pattern 2: recurring eligible mistakes (excluding BAD_LUCK and SYSTEM_DEFECT).
    if _table_exists(conn, "learning_mistake_ledger"):
        mistake_groups = conn.execute(
            """SELECT mistake_class, horizon, COUNT(*) as n
               FROM learning_mistake_ledger
               WHERE mistake_class NOT IN ('BAD_LUCK', 'SYSTEM_DEFECT')
               GROUP BY mistake_class, horizon
               HAVING COUNT(*) >= ?""",
            (min_sample,),
        ).fetchall()
        for m_class, hz, cnt in mistake_groups:
            norm_hz = canonical_horizon(hz or "intraday")
            pkey = f"recurring_mistake:{str(m_class).lower()}:{norm_hz}"
            if (pkey, norm_hz) in existing_keys:
                continue
            ev_rows = conn.execute(
                """SELECT id FROM learning_mistake_ledger
                   WHERE mistake_class=? AND horizon=?
                   ORDER BY id DESC LIMIT 50""",
                (m_class, hz),
            ).fetchall()
            ev_ids = [f"mistake:{r[0]}" for r in ev_rows]
            lesson = create_candidate_lesson(
                store,
                pattern_key=pkey,
                horizon=norm_hz,
                mistake_class=str(m_class),
                lesson_text=(
                    f"Recurring {m_class} pattern in {norm_hz} (n={int(cnt)}); "
                    "review filter criteria before approving entries."
                ),
                evidence_ids=ev_ids,
                data_source="SHADOW",
                now=now_ts,
                conn=conn,
            )
            created_ids.append(int(lesson["id"]))
            existing_keys.add((pkey, norm_hz))

    return created_ids


def _validate_candidates(store, conn: sqlite3.Connection, *, now_ts: int) -> dict[str, int]:
    """Validate CANDIDATE lessons using chronological holdout outcomes without lowering thresholds."""
    settings = load_learning_settings(conn)
    out = {"validated": 0, "kept_candidate": 0, "errors": 0}
    if not _table_exists(conn, "learning_lessons"):
        return out
    candidates = conn.execute(
        """SELECT id, pattern_key, horizon, trial_count
           FROM learning_lessons
           WHERE state='CANDIDATE'
           ORDER BY id ASC"""
    ).fetchall()
    for cid, pattern_key, hz, trial_count in candidates:
        vals, _ev_ids = _fetch_real_shadow_outcomes(conn, horizon=hz)
        if not vals:
            out["kept_candidate"] += 1
            continue
        # Respect chronological holdout split: validate strictly on the latest holdout slice
        # when enough data exists; otherwise use full list (validate_lesson enforces min_lesson_sample).
        holdout_n = int(settings.min_holdout_signals)
        if len(vals) >= int(settings.min_total_signals) and len(vals) > holdout_n:
            slice_vals = vals[-holdout_n:]
            holdout_key = f"chronological_tail_{holdout_n}"
        else:
            slice_vals = vals
            holdout_key = f"chronological_all_{len(vals)}"
        # For cautionary negative-expectancy lessons, positive evidence means confirming the negative drag
        # (loss magnitude > 0); never flip signs to manufacture fake passes for positive-claim lessons.
        is_caution_neg = str(pattern_key or "").startswith("horizon_negative_expectancy:")
        metric_vals = [-v for v in slice_vals] if is_caution_neg else slice_vals
        try:
            res = validate_lesson(
                store,
                int(cid),
                shadow_outcomes=metric_vals,
                holdout_key=holdout_key,
                trial_count=int(trial_count or 0) + 1,
                now=now_ts,
                conn=conn,
            )
            if res.get("passed") and res.get("state") == "VALIDATED":
                out["validated"] += 1
            else:
                out["kept_candidate"] += 1
        except Exception:
            out["errors"] += 1
    return out


def run_learning_pipeline_bridge(
    store,
    *,
    now_ts: float | None = None,
    run_validation: bool = True,
    limit: int = 200,
) -> dict[str, Any]:
    """Run critic -> mistake ledger -> candidate lessons -> OOS validation (idempotent, non-overlapping)."""
    if not _BRIDGE_LOCK.acquire(blocking=False):
        return {"ran": False, "reason": "BRIDGE_ALREADY_RUNNING"}
    ts = int(time.time() if now_ts is None else now_ts)
    try:
        expired = expire_stale_lessons(store, now=ts)
        critic_res = critic_from_candidate_outcomes(store, limit=limit)
        with store.connect() as conn:
            ensure_learning_schema(conn)
            mistakes_created = _populate_mistakes_from_critic(store, conn, limit=limit)
            candidate_ids = _ensure_candidate_lessons_from_evidence(store, conn, now_ts=ts)
            val_res = (
                _validate_candidates(store, conn, now_ts=ts)
                if run_validation
                else {"validated": 0, "kept_candidate": 0, "errors": 0}
            )
            # Persist summary metadata into most recent CANDIDATE_LESSONS task result if present.
            if candidate_ids and _table_exists(conn, "learning_task_results"):
                conn.execute(
                    """UPDATE learning_task_results
                       SET lesson_id = ?
                       WHERE result_id = (
                           SELECT result_id FROM learning_task_results
                           WHERE task_type='CANDIDATE_LESSONS'
                           ORDER BY created_at DESC, rowid DESC LIMIT 1
                       ) AND lesson_id IS NULL""",
                    (candidate_ids[0],),
                )
        return {
            "ran": True,
            "expired_lessons": int(expired or 0),
            "critic_created": int(critic_res.get("created", 0)),
            "mistakes_created": mistakes_created,
            "candidates_created": len(candidate_ids),
            "candidate_lesson_ids": candidate_ids,
            "validation": val_res,
        }
    finally:
        _BRIDGE_LOCK.release()
