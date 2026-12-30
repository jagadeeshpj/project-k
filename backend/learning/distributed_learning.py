"""Distributed, free-only, fail-closed autonomous learning engine (v2).

Safety invariants:
- Deterministic core analytics ALWAYS run even when zero free AI providers remain.
- AI tasks use ONLY verified free-tier providers approved by ``provider_discovery``.
  Paid or unverified providers are unconditionally rejected and never used as fallback.
- Global (``learning_ai_daily_calls``) and per-provider daily quotas are enforced
  in IST (``backend.lifecycle.IST``) across parallel workers.
- Multi-LLM agreement NEVER promotes a lesson or authorizes a strategy. Promotion
  requires deterministic out-of-sample (OOS) statistical thresholds
  (``min_lesson_sample``, ``min_total_signals``, ``min_holdout_signals``,
  ``min_calibration_sample``).
- All outputs handed to the Main Brain are strictly untrusted, non-authorizing
  advisory context with ``auto_apply=False`` and ``authorizes_strategy=False``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import hashlib
import json
import sqlite3
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from backend.learning.config import load_learning_settings
from backend.learning.distributed_schema import ensure_distributed_learning_schema
from backend.learning.provenance import is_excluded_source, normalize_data_source
from backend.learning.provider_discovery import (
    assert_verified_free_profile,
    discover_free_learning_providers,
    provider_usage_stats,
    record_provider_usage,
)
from backend.learning.scheduler import (
    assert_free_provider_only,
    can_run_advisory_learning_job,
    can_run_learning_job,
    learning_quota_remaining,
)
from backend.lifecycle import IST

TASK_TYPES: tuple[str, ...] = (
    "EVALUATE_PREDICTIONS",
    "STRATEGY_CONDITIONS",
    "MISSED_OPPORTUNITIES",
    "FALSE_SIGNALS",
    "REGIME_PERFORMANCE",
    "CANDIDATE_LESSONS",
    "CHALLENGE_LESSONS",
    "MAIN_BRAIN_RECOMMENDATIONS",
)

_DISPATCHABLE_TASK_TYPES: tuple[str, ...] = (
    "EVALUATE_PREDICTIONS",
    "STRATEGY_CONDITIONS",
    "MISSED_OPPORTUNITIES",
    "FALSE_SIGNALS",
    "REGIME_PERFORMANCE",
    "CANDIDATE_LESSONS",
    "MAIN_BRAIN_RECOMMENDATIONS",
)

_COMPLEX_TASK_TYPES: frozenset[str] = frozenset(
    {
        "CHALLENGE_LESSONS",
        "CANDIDATE_LESSONS",
        "MAIN_BRAIN_RECOMMENDATIONS",
    }
)

_QUEUE_STATES: tuple[str, ...] = (
    "PENDING",
    "RUNNING",
    "COMPLETED",
    "FAILED",
    "QUEUED_NEXT_WINDOW",
    "DEDUPED",
)

_DEDUPE_STATES: tuple[str, ...] = (
    "PENDING",
    "RUNNING",
    "COMPLETED",
    "QUEUED_NEXT_WINDOW",
)

_TASK_PRIORITIES: dict[str, int] = {
    "MAIN_BRAIN_RECOMMENDATIONS": 1,
    "EVALUATE_PREDICTIONS": 2,
    "STRATEGY_CONDITIONS": 3,
    "REGIME_PERFORMANCE": 3,
    "MISSED_OPPORTUNITIES": 4,
    "FALSE_SIGNALS": 4,
    "CANDIDATE_LESSONS": 5,
    "CHALLENGE_LESSONS": 5,
}

_APPROVED_STATES: frozenset[str] = frozenset(
    {
        "APPROVED",
        "EXECUTED",
        "FILLED",
        "PAPER_FILLED",
        "ENTERED",
        "VALIDATED",
        "BOUGHT",
        "TAKEN",
        "WIN",
        "LOSS",
    }
)

_BLOCKED_STATES: frozenset[str] = frozenset(
    {
        "REJECTED",
        "BLOCKED",
        "FILTERED",
        "SKIPPED",
        "MISSED",
        "EXPIRED",
        "CANCELLED",
        "VETOED",
        "WATCH",
        "HOLD",
        "NO_TRADE",
    }
)

_UNTRUSTED_PREFIX = "[UNTRUSTED LESSON] "
_DISAGREE_VERDICTS: frozenset[str] = frozenset(
    {
        "REJECT",
        "REJECTED",
        "DISAGREE",
        "CONFLICT",
        "CHALLENGE",
        "OPPOSE",
        "REFUTE",
        "CONTRADICT",
        "INVALID",
        "FAIL",
        "FAILED",
    }
)
_SUPPORT_VERDICTS: frozenset[str] = frozenset(
    {
        "SUPPORT",
        "SUPPORTED",
        "AGREE",
        "CONFIRM",
        "CONFIRMED",
        "ACCEPT",
        "ACCEPTED",
        "VALID",
        "PASS",
        "PASSED",
    }
)
_ALLOWED_FREE_PROVIDERS: frozenset[str] = frozenset(
    {"gemini", "groq", "openrouter", "ollama", "compatible"}
)


def _resolve_ts(now_ts: float | None) -> int:
    return int(time.time() if now_ts is None else now_ts)


def _ist_day(now_ts: float | None) -> str:
    return datetime.fromtimestamp(_resolve_ts(now_ts), IST).date().isoformat()


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _rows_as_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    desc = cursor.description
    if not desc:
        return []
    cols = [col[0] for col in desc]
    out: list[dict[str, Any]] = []
    for row in cursor.fetchall():
        if isinstance(row, sqlite3.Row):
            out.append(dict(row))
        else:
            out.append(dict(zip(cols, row)))
    return out


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _begin_immediate_if_needed(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def compute_evidence_hash(task_type: str, payload: dict[str, Any]) -> str:
    """Return canonical SHA-256 hex digest for ``(task_type, payload)``."""
    canonical = json.dumps(
        {"task_type": str(task_type), "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _direction_hit(direction: str | None, realized: float) -> bool | None:
    norm = str(direction or "").strip().upper()
    if not norm or norm == "ABSTAIN":
        return None
    if norm == "UP":
        return realized > 0.0
    if norm == "DOWN":
        return realized < 0.0
    if norm == "FLAT":
        return realized == 0.0
    return None


def filter_valid_predictions(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Filter predictions for provenance, resolution, look-ahead, and uniqueness.

    Returns ``(valid_rows, drop_counts)`` where duplicates are keyed by
    ``(decision_id, opportunity_id, symbol, agent, horizon)``.
    """
    drops: dict[str, int] = {
        "excluded_source": 0,
        "unresolved": 0,
        "lookahead": 0,
        "duplicate": 0,
    }
    valid: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()

    for row in rows:
        data_source = row.get("data_source")
        symbol = row.get("symbol")
        if is_excluded_source(data_source, symbol):
            drops["excluded_source"] += 1
            continue

        scored_at = _safe_int(row.get("scored_at"))
        realized = _safe_float(row.get("realized_outcome"))
        if scored_at is None or realized is None:
            drops["unresolved"] += 1
            continue

        created_at = _safe_int(row.get("created_at"))
        if created_at is not None and scored_at < created_at:
            drops["lookahead"] += 1
            continue

        dedupe_key = (
            row.get("decision_id"),
            row.get("opportunity_id"),
            str(symbol or "").strip().upper(),
            str(row.get("agent") or "").strip(),
            str(row.get("horizon") or "").strip().lower(),
        )
        if dedupe_key in seen:
            drops["duplicate"] += 1
            continue
        seen.add(dedupe_key)

        normalized = dict(row)
        normalized["data_source"] = normalize_data_source(data_source)
        normalized["scored_at"] = scored_at
        normalized["realized_outcome"] = realized
        if created_at is not None:
            normalized["created_at"] = created_at
        valid.append(normalized)

    return valid, drops


def _effective_net_return(row: dict[str, Any]) -> float | None:
    net_1d = _safe_float(row.get("net_ret_1d_pct"))
    if net_1d is not None:
        return net_1d
    cost = _safe_float(row.get("cost_pct")) or 0.0
    ret_1d = _safe_float(row.get("ret_1d_pct"))
    if ret_1d is not None:
        return ret_1d - cost
    ret_close = _safe_float(row.get("ret_close_pct"))
    if ret_close is not None:
        return ret_close - cost
    return None


def _classify_decision_state(state_raw: Any) -> str:
    norm = str(state_raw or "").strip().upper()
    if not norm:
        return "UNKNOWN"
    if norm in _APPROVED_STATES:
        return "APPROVED"
    if norm in _BLOCKED_STATES:
        return "BLOCKED"
    for token in ("REJECT", "BLOCK", "FILTER", "SKIP", "MISS", "EXPIRE", "CANCEL", "VETO"):
        if token in norm:
            return "BLOCKED"
    for token in ("APPROV", "EXEC", "FILL", "ENTER", "BOUGHT", "TAKEN"):
        if token in norm:
            return "APPROVED"
    return "UNKNOWN"


def _filter_valid_outcomes(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    drops: dict[str, int] = {
        "excluded_source": 0,
        "lookahead": 0,
        "duplicate": 0,
        "missing_outcome": 0,
    }
    valid: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for row in rows:
        data_source = row.get("data_source")
        symbol = row.get("symbol")
        if is_excluded_source(data_source, symbol):
            drops["excluded_source"] += 1
            continue

        labeled_at = _safe_int(row.get("labeled_at"))
        evaluated_at = _safe_int(row.get("evaluated_at"))
        if labeled_at is not None and evaluated_at is not None and labeled_at < evaluated_at:
            drops["lookahead"] += 1
            continue

        net_ret = _effective_net_return(row)
        if net_ret is None:
            drops["missing_outcome"] += 1
            continue

        dedupe_key = (
            str(row.get("candidate_id") or "").strip(),
            str(symbol or "").strip().upper(),
        )
        if dedupe_key[0] and dedupe_key in seen:
            drops["duplicate"] += 1
            continue
        if dedupe_key[0]:
            seen.add(dedupe_key)

        item = dict(row)
        item["data_source"] = normalize_data_source(data_source)
        item["effective_net_ret_pct"] = net_ret
        item["decision_bucket"] = _classify_decision_state(row.get("state_at_decision"))
        valid.append(item)

    return valid, drops


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 6)


def _compute_calibration_bins(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[int, list[tuple[float, float]]] = {}
    for row in rows:
        if row.get("abstain") or str(row.get("direction") or "").upper() == "ABSTAIN":
            continue
        hit = _direction_hit(row.get("direction"), float(row["realized_outcome"]))
        if hit is None:
            continue
        prob = _safe_float(row.get("probability"))
        prob = 0.5 if prob is None else max(0.0, min(1.0, prob))
        decile = min(9, max(0, int(prob * 10)))
        buckets.setdefault(decile, []).append((prob, 1.0 if hit else 0.0))

    bins: list[dict[str, Any]] = []
    for decile in sorted(buckets):
        items = buckets[decile]
        count = len(items)
        bins.append(
            {
                "decile": decile,
                "low": round(decile / 10.0, 1),
                "high": round((decile + 1) / 10.0, 1),
                "count": count,
                "mean_prob": round(sum(p for p, _ in items) / count, 6),
                "observed_rate": round(sum(y for _, y in items) / count, 6),
            }
        )
    return bins


def _load_regime_map(conn: sqlite3.Connection, valid_preds: list[dict[str, Any]]) -> dict[str, str]:
    regime_by_key: dict[str, str] = {}
    for pred in valid_preds:
        regime = str(pred.get("regime") or "").strip().upper()
        if not regime:
            continue
        opp_id = str(pred.get("opportunity_id") or "").strip()
        sym = str(pred.get("symbol") or "").strip().upper()
        if opp_id:
            regime_by_key[f"cand:{opp_id}"] = regime
        if sym and f"sym:{sym}" not in regime_by_key:
            regime_by_key[f"sym:{sym}"] = regime

    for table, ref_col in (
        ("learning_critic_reviews", "ref_id"),
        ("learning_mistake_ledger", "opportunity_id"),
    ):
        if not _table_exists(conn, table):
            continue
        rows = _rows_as_dicts(
            conn.execute(f"SELECT {ref_col} AS ref_key, symbol, regime FROM {table}")
        )
        for row in rows:
            regime = str(row.get("regime") or "").strip().upper()
            if not regime:
                continue
            ref_key = str(row.get("ref_key") or "").strip()
            sym = str(row.get("symbol") or "").strip().upper()
            if ref_key and f"cand:{ref_key}" not in regime_by_key:
                regime_by_key[f"cand:{ref_key}"] = regime
            if sym and f"sym:{sym}" not in regime_by_key:
                regime_by_key[f"sym:{sym}"] = regime
    return regime_by_key


def _evaluate_predictions_section(
    valid_preds: list[dict[str, Any]],
    pred_drops: dict[str, int],
    *,
    min_calibration_sample: int,
) -> dict[str, Any]:
    non_abstain = [
        p
        for p in valid_preds
        if not p.get("abstain") and str(p.get("direction") or "").upper() != "ABSTAIN"
    ]
    hits: list[float] = []
    briers: list[float] = []
    by_agent_raw: dict[str, dict[str, Any]] = {}

    for pred in valid_preds:
        agent = str(pred.get("agent") or "UNKNOWN").strip() or "UNKNOWN"
        bucket = by_agent_raw.setdefault(
            agent,
            {"count": 0, "abstain_count": 0, "hits": [], "briers": []},
        )
        bucket["count"] += 1
        is_abstain = bool(pred.get("abstain")) or str(pred.get("direction") or "").upper() == "ABSTAIN"
        if is_abstain:
            bucket["abstain_count"] += 1
            continue

        hit = _direction_hit(pred.get("direction"), float(pred["realized_outcome"]))
        if hit is not None:
            hit_val = 1.0 if hit else 0.0
            hits.append(hit_val)
            bucket["hits"].append(hit_val)

        stored_brier = _safe_float(pred.get("brier_score"))
        if stored_brier is None and hit is not None:
            prob = _safe_float(pred.get("probability"))
            prob = 0.5 if prob is None else max(0.0, min(1.0, prob))
            stored_brier = (prob - (1.0 if hit else 0.0)) ** 2
        if stored_brier is not None:
            briers.append(stored_brier)
            bucket["briers"].append(stored_brier)

    by_agent: dict[str, dict[str, Any]] = {}
    for agent, data in sorted(by_agent_raw.items()):
        by_agent[agent] = {
            "count": data["count"],
            "abstain_count": data["abstain_count"],
            "accuracy": _mean(data["hits"]),
            "mean_brier": _mean(data["briers"]),
        }

    scored_count = len(non_abstain)
    calibration_ready = scored_count >= int(min_calibration_sample)
    return {
        "sample_size": len(valid_preds),
        "scored_non_abstain": scored_count,
        "accuracy": _mean(hits),
        "brier_score": _mean(briers),
        "calibration_ready": calibration_ready,
        "min_calibration_sample": int(min_calibration_sample),
        "calibration_bins": _compute_calibration_bins(non_abstain) if calibration_ready else [],
        "by_agent": by_agent,
        "drop_counts": pred_drops,
    }


def _strategy_conditions_section(valid_outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, dict[str, Any]] = {}
    win_rets: list[float] = []
    loss_rets: list[float] = []
    win_mfe: list[float] = []
    loss_mae: list[float] = []

    for row in valid_outcomes:
        strategy = str(row.get("strategy") or "unknown").strip() or "unknown"
        horizon = str(row.get("horizon") or "unknown").strip().lower() or "unknown"
        key = f"{strategy}|{horizon}"
        bucket = groups.setdefault(
            key,
            {
                "strategy": strategy,
                "horizon": horizon,
                "returns": [],
                "wins": [],
                "losses": [],
                "flat": 0,
                "mfe": [],
                "mae": [],
            },
        )
        net_ret = float(row["effective_net_ret_pct"])
        bucket["returns"].append(net_ret)
        mfe = _safe_float(row.get("mfe_pct"))
        mae = _safe_float(row.get("mae_pct"))
        if mfe is not None:
            bucket["mfe"].append(mfe)
        if mae is not None:
            bucket["mae"].append(mae)

        if net_ret > 0.0:
            bucket["wins"].append(net_ret)
            win_rets.append(net_ret)
            if mfe is not None:
                win_mfe.append(mfe)
        elif net_ret < 0.0:
            bucket["losses"].append(net_ret)
            loss_rets.append(net_ret)
            if mae is not None:
                loss_mae.append(mae)
        else:
            bucket["flat"] += 1

    by_strategy: list[dict[str, Any]] = []
    for key in sorted(groups):
        data = groups[key]
        n = len(data["returns"])
        w = len(data["wins"])
        l_cnt = len(data["losses"])
        by_strategy.append(
            {
                "strategy": data["strategy"],
                "horizon": data["horizon"],
                "sample_size": n,
                "wins": w,
                "losses": l_cnt,
                "flat": data["flat"],
                "win_rate": round(w / n, 6) if n else None,
                "avg_net_return_pct": _mean(data["returns"]),
                "avg_win_pct": _mean(data["wins"]),
                "avg_loss_pct": _mean(data["losses"]),
                "avg_mfe_pct": _mean(data["mfe"]),
                "avg_mae_pct": _mean(data["mae"]),
            }
        )

    return {
        "sample_size": len(valid_outcomes),
        "by_strategy": by_strategy,
        "winning_conditions": {
            "count": len(win_rets),
            "avg_net_return_pct": _mean(win_rets),
            "avg_mfe_pct": _mean(win_mfe),
        },
        "losing_conditions": {
            "count": len(loss_rets),
            "avg_net_return_pct": _mean(loss_rets),
            "avg_mae_pct": _mean(loss_mae),
        },
    }


def _missed_opportunities_section(valid_outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    missed: list[dict[str, Any]] = []
    by_strategy: dict[str, list[float]] = {}
    by_state: dict[str, int] = {}

    for row in valid_outcomes:
        if row["decision_bucket"] != "BLOCKED":
            continue
        net_ret = float(row["effective_net_ret_pct"])
        if net_ret <= 0.0:
            continue
        strategy = str(row.get("strategy") or "unknown").strip() or "unknown"
        state = str(row.get("state_at_decision") or "BLOCKED").strip().upper() or "BLOCKED"
        by_strategy.setdefault(strategy, []).append(net_ret)
        by_state[state] = by_state.get(state, 0) + 1
        missed.append(
            {
                "candidate_id": row.get("candidate_id"),
                "symbol": row.get("symbol"),
                "strategy": strategy,
                "horizon": row.get("horizon"),
                "state_at_decision": state,
                "net_return_pct": round(net_ret, 6),
            }
        )

    missed.sort(key=lambda item: (-item["net_return_pct"], str(item.get("symbol") or "")))
    all_rets = [m["net_return_pct"] for m in missed]
    return {
        "count": len(missed),
        "total_missed_return_pct": round(sum(all_rets), 6) if all_rets else 0.0,
        "avg_missed_return_pct": _mean(all_rets),
        "by_strategy": {
            k: {"count": len(v), "avg_net_return_pct": _mean(v)}
            for k, v in sorted(by_strategy.items())
        },
        "by_state": dict(sorted(by_state.items())),
        "top_missed": missed[:20],
    }


def _false_signals_section(
    valid_outcomes: list[dict[str, Any]],
    valid_preds: list[dict[str, Any]],
) -> dict[str, Any]:
    tp = fp = tn = fn = 0
    for row in valid_outcomes:
        net_ret = float(row["effective_net_ret_pct"])
        bucket = row["decision_bucket"]
        if bucket == "APPROVED":
            if net_ret > 0.0:
                tp += 1
            else:
                fp += 1
        elif bucket == "BLOCKED":
            if net_ret > 0.0:
                fn += 1
            else:
                tn += 1

    pred_fp = 0
    pred_fn = 0
    for pred in valid_preds:
        direction = str(pred.get("direction") or "").upper()
        if pred.get("abstain") or direction == "ABSTAIN":
            continue
        realized = float(pred["realized_outcome"])
        if direction == "UP" and realized <= 0.0:
            pred_fp += 1
        elif direction == "DOWN" and realized >= 0.0:
            pred_fn += 1

    total = tp + fp + tn + fn
    return {
        "sample_size": total,
        "true_positive_count": tp,
        "false_positive_count": fp,
        "true_negative_count": tn,
        "false_negative_count": fn,
        "false_positive_rate": round(fp / (fp + tn), 6) if (fp + tn) else None,
        "false_negative_rate": round(fn / (fn + tp), 6) if (fn + tp) else None,
        "precision": round(tp / (tp + fp), 6) if (tp + fp) else None,
        "recall": round(tp / (tp + fn), 6) if (tp + fn) else None,
        "prediction_false_positives": pred_fp,
        "prediction_false_negatives": pred_fn,
    }


def _regime_performance_section(
    valid_outcomes: list[dict[str, Any]],
    valid_preds: list[dict[str, Any]],
    regime_map: dict[str, str],
) -> dict[str, Any]:
    regimes: dict[str, dict[str, Any]] = {}

    def _bucket(name: str) -> dict[str, Any]:
        return regimes.setdefault(
            name,
            {
                "returns": [],
                "wins": 0,
                "losses": 0,
                "pred_hits": [],
                "pred_briers": [],
                "pred_count": 0,
            },
        )

    for row in valid_outcomes:
        explicit = str(row.get("regime") or "").strip().upper()
        cid = str(row.get("candidate_id") or "").strip()
        sym = str(row.get("symbol") or "").strip().upper()
        regime = explicit or regime_map.get(f"cand:{cid}") or regime_map.get(f"sym:{sym}") or "UNKNOWN"
        b = _bucket(regime)
        net_ret = float(row["effective_net_ret_pct"])
        b["returns"].append(net_ret)
        if net_ret > 0.0:
            b["wins"] += 1
        elif net_ret < 0.0:
            b["losses"] += 1

    for pred in valid_preds:
        regime = str(pred.get("regime") or "").strip().upper() or "UNKNOWN"
        b = _bucket(regime)
        b["pred_count"] += 1
        if pred.get("abstain") or str(pred.get("direction") or "").upper() == "ABSTAIN":
            continue
        hit = _direction_hit(pred.get("direction"), float(pred["realized_outcome"]))
        if hit is not None:
            b["pred_hits"].append(1.0 if hit else 0.0)
        brier = _safe_float(pred.get("brier_score"))
        if brier is not None:
            b["pred_briers"].append(brier)

    breakdown: dict[str, dict[str, Any]] = {}
    for name in sorted(regimes):
        data = regimes[name]
        n = len(data["returns"])
        breakdown[name] = {
            "sample_size": n,
            "wins": data["wins"],
            "losses": data["losses"],
            "win_rate": round(data["wins"] / n, 6) if n else None,
            "avg_net_return_pct": _mean(data["returns"]),
            "prediction_count": data["pred_count"],
            "prediction_accuracy": _mean(data["pred_hits"]),
            "mean_brier": _mean(data["pred_briers"]),
        }
    return {"by_regime": breakdown, "regime_count": len(breakdown)}


def _candidate_lessons_section(
    conn: sqlite3.Connection,
    strategy_section: dict[str, Any],
    missed_section: dict[str, Any],
    regime_section: dict[str, Any],
    *,
    min_lesson_sample: int,
) -> dict[str, Any]:
    proposals: list[dict[str, Any]] = []

    for item in strategy_section.get("by_strategy", []):
        sample = int(item["sample_size"])
        win_rate = item.get("win_rate")
        avg_ret = item.get("avg_net_return_pct")
        if sample <= 0 or avg_ret is None:
            continue
        if avg_ret < 0.0:
            proposals.append(
                {
                    "pattern_key": f"strategy_drag:{item['strategy']}:{item['horizon']}",
                    "category": "STRATEGY_CONDITIONS",
                    "sample_size": sample,
                    "min_lesson_sample": int(min_lesson_sample),
                    "meets_sample_threshold": sample >= int(min_lesson_sample),
                    "summary": (
                        f"Strategy {item['strategy']} ({item['horizon']}) averaged "
                        f"{avg_ret:.3f}% net return (win_rate={win_rate}, n={sample})."
                    ),
                    "validation_status": "PENDING_OOS_VALIDATION",
                    "auto_promote": False,
                    "authorizes_strategy": False,
                }
            )

    if int(missed_section.get("count", 0)) > 0:
        n_missed = int(missed_section["count"])
        avg_missed = missed_section.get("avg_missed_return_pct")
        proposals.append(
            {
                "pattern_key": "missed_positive_opportunities",
                "category": "MISSED_OPPORTUNITIES",
                "sample_size": n_missed,
                "min_lesson_sample": int(min_lesson_sample),
                "meets_sample_threshold": n_missed >= int(min_lesson_sample),
                "summary": (
                    f"{n_missed} blocked candidates realized positive net returns "
                    f"(avg={avg_missed}%)."
                ),
                "validation_status": "PENDING_OOS_VALIDATION",
                "auto_promote": False,
                "authorizes_strategy": False,
            }
        )

    for regime_name, rdata in regime_section.get("by_regime", {}).items():
        n_reg = int(rdata["sample_size"])
        avg_ret = rdata.get("avg_net_return_pct")
        if n_reg > 0 and avg_ret is not None and avg_ret < 0.0:
            proposals.append(
                {
                    "pattern_key": f"regime_headwind:{regime_name}",
                    "category": "REGIME_PERFORMANCE",
                    "sample_size": n_reg,
                    "min_lesson_sample": int(min_lesson_sample),
                    "meets_sample_threshold": n_reg >= int(min_lesson_sample),
                    "summary": (
                        f"Regime {regime_name} averaged {avg_ret:.3f}% net return across n={n_reg}."
                    ),
                    "validation_status": "PENDING_OOS_VALIDATION",
                    "auto_promote": False,
                    "authorizes_strategy": False,
                }
            )

    existing_counts = {"CANDIDATE": 0, "VALIDATED": 0, "ACTIVE": 0, "EXPIRED": 0, "RETIRED": 0}
    if _table_exists(conn, "learning_lessons"):
        for state, cnt in conn.execute(
            "SELECT state, COUNT(*) FROM learning_lessons GROUP BY state"
        ).fetchall():
            key = str(state or "").upper()
            if key in existing_counts:
                existing_counts[key] = int(cnt)

    return {
        "proposals": proposals,
        "proposal_count": len(proposals),
        "meets_sample_count": sum(1 for p in proposals if p["meets_sample_threshold"]),
        "min_lesson_sample": int(min_lesson_sample),
        "existing_counts": existing_counts,
        "validation_status": "PENDING_OOS_VALIDATION",
        "auto_promote": False,
    }


def _count_conflicts(conn: sqlite3.Connection) -> int:
    if not _table_exists(conn, "learning_task_results"):
        return 0
    row = conn.execute(
        """SELECT COUNT(*) FROM learning_task_results r
           WHERE r.conflict_detected = 1
             AND NOT (
                 r.task_type = 'CANDIDATE_LESSONS'
                 AND EXISTS (
                     SELECT 1 FROM learning_task_results ch
                     WHERE ch.task_type = 'CHALLENGE_LESSONS'
                       AND ch.conflict_detected = 1
                       AND COALESCE(ch.provider, '') = COALESCE(r.provider, '')
                       AND COALESCE(ch.challenger_provider, '') = COALESCE(r.challenger_provider, '')
                       AND ch.created_at = r.created_at
                 )
             )"""
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _challenge_lessons_section(
    conn: sqlite3.Connection,
    candidate_section: dict[str, Any],
    *,
    min_lesson_sample: int,
    min_total_signals: int,
    min_holdout_signals: int,
) -> dict[str, Any]:
    conflict_count = _count_conflicts(conn)
    return {
        "candidates_requiring_challenge": candidate_section.get("proposal_count", 0),
        "existing_conflicts": conflict_count,
        "min_lesson_sample": int(min_lesson_sample),
        "min_total_signals": int(min_total_signals),
        "min_holdout_signals": int(min_holdout_signals),
        "promotion_rule": "DETERMINISTIC_OOS_ONLY",
        "multi_llm_agreement_promotes": False,
    }


def _main_brain_recommendations_section(
    eval_section: dict[str, Any],
    strategy_section: dict[str, Any],
    missed_section: dict[str, Any],
    false_section: dict[str, Any],
    regime_section: dict[str, Any],
    *,
    min_lesson_sample: int,
) -> dict[str, Any]:
    recs: list[dict[str, Any]] = []

    fp_rate = false_section.get("false_positive_rate")
    if fp_rate is not None and fp_rate >= 0.5 and int(false_section.get("sample_size", 0)) >= min_lesson_sample:
        recs.append(
            {
                "id": "review_false_positive_filters",
                "note": (
                    f"{_UNTRUSTED_PREFIX}High false-positive rate ({fp_rate:.2%}, "
                    f"fp={false_section['false_positive_count']}); review entry gating offline."
                ),
                "evidence_count": int(false_section["sample_size"]),
                "auto_apply": False,
                "authorizes_strategy": False,
                "requires_oos_validation": True,
                "advisory_only": True,
            }
        )

    if int(missed_section.get("count", 0)) >= min_lesson_sample:
        recs.append(
            {
                "id": "review_blocked_winners",
                "note": (
                    f"{_UNTRUSTED_PREFIX}{missed_section['count']} blocked candidates had "
                    f"positive net return (avg={missed_section['avg_missed_return_pct']}%)."
                ),
                "evidence_count": int(missed_section["count"]),
                "auto_apply": False,
                "authorizes_strategy": False,
                "requires_oos_validation": True,
                "advisory_only": True,
            }
        )

    for item in strategy_section.get("by_strategy", []):
        avg_ret = item.get("avg_net_return_pct")
        n = int(item.get("sample_size", 0))
        if avg_ret is not None and avg_ret < 0.0 and n >= min_lesson_sample:
            recs.append(
                {
                    "id": f"monitor_strategy:{item['strategy']}:{item['horizon']}",
                    "note": (
                        f"{_UNTRUSTED_PREFIX}Strategy {item['strategy']} ({item['horizon']}) "
                        f"negative net avg {avg_ret:.3f}% over n={n}; candidate for offline review."
                    ),
                    "evidence_count": n,
                    "auto_apply": False,
                    "authorizes_strategy": False,
                    "requires_oos_validation": True,
                    "advisory_only": True,
                }
            )

    for regime_name, rdata in regime_section.get("by_regime", {}).items():
        avg_ret = rdata.get("avg_net_return_pct")
        n = int(rdata.get("sample_size", 0))
        if avg_ret is not None and avg_ret < 0.0 and n >= min_lesson_sample:
            recs.append(
                {
                    "id": f"regime_caution:{regime_name}",
                    "note": (
                        f"{_UNTRUSTED_PREFIX}Regime {regime_name} negative net avg "
                        f"{avg_ret:.3f}% over n={n}."
                    ),
                    "evidence_count": n,
                    "auto_apply": False,
                    "authorizes_strategy": False,
                    "requires_oos_validation": True,
                    "advisory_only": True,
                }
            )

    if not eval_section.get("calibration_ready"):
        recs.append(
            {
                "id": "calibration_sample_pending",
                "note": (
                    f"{_UNTRUSTED_PREFIX}Calibration withheld until scored non-abstain count "
                    f"reaches {eval_section['min_calibration_sample']} "
                    f"(current={eval_section['scored_non_abstain']})."
                ),
                "evidence_count": int(eval_section["scored_non_abstain"]),
                "auto_apply": False,
                "authorizes_strategy": False,
                "requires_oos_validation": True,
                "advisory_only": True,
            }
        )

    return {
        "recommendations": recs,
        "count": len(recs),
        "auto_apply": False,
        "authorizes_strategy": False,
        "advisory_only": True,
        "untrusted_prefix": _UNTRUSTED_PREFIX,
    }


def compute_deterministic_learning_bundle(
    conn: sqlite3.Connection,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute deterministic stats for all 8 task types without requiring AI."""
    ts = _resolve_ts(now_ts)
    day_ist = _ist_day(ts)
    settings = load_learning_settings(conn)

    raw_preds: list[dict[str, Any]] = []
    if _table_exists(conn, "learning_agent_predictions"):
        raw_preds = _rows_as_dicts(conn.execute("SELECT * FROM learning_agent_predictions"))
    valid_preds, pred_drops = filter_valid_predictions(raw_preds)

    raw_outcomes: list[dict[str, Any]] = []
    if _table_exists(conn, "candidate_outcomes"):
        raw_outcomes = _rows_as_dicts(conn.execute("SELECT * FROM candidate_outcomes"))
    valid_outcomes, outcome_drops = _filter_valid_outcomes(raw_outcomes)

    regime_map = _load_regime_map(conn, valid_preds)

    eval_section = _evaluate_predictions_section(
        valid_preds,
        pred_drops,
        min_calibration_sample=settings.min_calibration_sample,
    )
    strategy_section = _strategy_conditions_section(valid_outcomes)
    missed_section = _missed_opportunities_section(valid_outcomes)
    false_section = _false_signals_section(valid_outcomes, valid_preds)
    regime_section = _regime_performance_section(valid_outcomes, valid_preds, regime_map)
    candidate_section = _candidate_lessons_section(
        conn,
        strategy_section,
        missed_section,
        regime_section,
        min_lesson_sample=settings.min_lesson_sample,
    )
    challenge_section = _challenge_lessons_section(
        conn,
        candidate_section,
        min_lesson_sample=settings.min_lesson_sample,
        min_total_signals=settings.min_total_signals,
        min_holdout_signals=settings.min_holdout_signals,
    )
    recommendations_section = _main_brain_recommendations_section(
        eval_section,
        strategy_section,
        missed_section,
        false_section,
        regime_section,
        min_lesson_sample=settings.min_lesson_sample,
    )

    return {
        "generated_at": ts,
        "day_ist": day_ist,
        "thresholds": {
            "min_lesson_sample": int(settings.min_lesson_sample),
            "min_total_signals": int(settings.min_total_signals),
            "min_holdout_signals": int(settings.min_holdout_signals),
            "min_calibration_sample": int(settings.min_calibration_sample),
            "learning_ai_daily_calls": int(settings.learning_ai_daily_calls),
        },
        "drop_counts": {
            "predictions": pred_drops,
            "candidate_outcomes": outcome_drops,
        },
        "EVALUATE_PREDICTIONS": eval_section,
        "STRATEGY_CONDITIONS": strategy_section,
        "MISSED_OPPORTUNITIES": missed_section,
        "FALSE_SIGNALS": false_section,
        "REGIME_PERFORMANCE": regime_section,
        "CANDIDATE_LESSONS": candidate_section,
        "CHALLENGE_LESSONS": challenge_section,
        "MAIN_BRAIN_RECOMMENDATIONS": recommendations_section,
    }


def enqueue_learning_task(
    conn: sqlite3.Connection,
    task_type: str,
    payload: dict[str, Any],
    *,
    priority: int = 5,
    now_ts: float | None = None,
) -> tuple[str, bool]:
    """Enqueue a learning task, deduplicating by ``(task_type, evidence_hash)``."""
    if task_type not in TASK_TYPES:
        raise ValueError(f"Unknown learning task_type: {task_type!r}")
    ensure_distributed_learning_schema(conn)
    ts = _resolve_ts(now_ts)
    evidence_hash = compute_evidence_hash(task_type, payload)

    placeholders = ",".join("?" for _ in _DEDUPE_STATES)
    existing = conn.execute(
        f"""SELECT task_id FROM learning_task_queue
            WHERE task_type = ? AND evidence_hash = ? AND state IN ({placeholders})
            ORDER BY created_at DESC LIMIT 1""",
        (task_type, evidence_hash, *_DEDUPE_STATES),
    ).fetchone()
    if existing is not None:
        return str(existing[0]), False

    task_id = f"lt-{uuid4().hex[:16]}"
    conn.execute(
        """INSERT INTO learning_task_queue(
            task_id, task_type, evidence_hash, payload_json, priority, state,
            assigned_provider, assigned_model, attempts, created_at,
            started_at, finished_at, next_retry_at, error
        ) VALUES (?, ?, ?, ?, ?, 'PENDING', NULL, NULL, 0, ?, NULL, NULL, NULL, NULL)""",
        (
            task_id,
            task_type,
            evidence_hash,
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str),
            int(priority),
            ts,
        ),
    )
    return task_id, True


def recover_distributed_learning_queue(store, *, now_ts: float | None = None) -> int:
    """Reset orphaned RUNNING queue rows to PENDING without touching COMPLETED rows."""
    ts = _resolve_ts(now_ts)
    with store.connect() as conn:
        ensure_distributed_learning_schema(conn)
        _begin_immediate_if_needed(conn)
        cur = conn.execute(
            """UPDATE learning_task_queue
               SET state = 'PENDING',
                   assigned_provider = NULL,
                   assigned_model = NULL,
                   started_at = NULL,
                   next_retry_at = ?,
                   error = 'recovered_after_restart'
               WHERE state = 'RUNNING'""",
            (ts,),
        )
        return int(cur.rowcount or 0)


def _is_verified_free_entry(entry: dict[str, Any]) -> bool:
    """Belt-and-suspenders free-only validation for discovered provider dicts."""
    if not isinstance(entry, dict):
        return False
    provider = str(entry.get("provider") or "").strip().lower()
    model = str(entry.get("model") or "").strip()
    tier = str(entry.get("tier") or "").strip().lower()
    if not provider or not model:
        return False
    if tier != "free":
        return False
    if provider not in _ALLOWED_FREE_PROVIDERS:
        return False
    if "paid" in provider or "paid" in model.lower():
        return False
    if provider == "openrouter" and not model.lower().endswith(":free"):
        return False
    try:
        assert_free_provider_only(provider)
    except PermissionError:
        return False
    if "raw_profile" in entry and entry["raw_profile"] is not None:
        try:
            assert_verified_free_profile(entry["raw_profile"])
        except PermissionError:
            return False
    return True


def select_provider_for_task(
    eligible: list[dict[str, Any]],
    task_type: str,
    *,
    exclude_keys: set[tuple[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Select the best remaining verified free provider for ``task_type``.

    Balances remaining quota, reliability, latency, and capability (preferring
    ``complex`` models for challenge, candidate-lesson, and recommendation tasks).
    Excludes any ``(provider, model)`` tuple present in ``exclude_keys``.
    """
    excluded = {
        (str(p).strip().lower(), str(m).strip().lower())
        for p, m in (exclude_keys or set())
    }
    prefers_complex = task_type in _COMPLEX_TASK_TYPES

    scored: list[tuple[float, int, str, str, dict[str, Any]]] = []
    for entry in eligible:
        if not _is_verified_free_entry(entry):
            continue
        provider = str(entry.get("provider") or "").strip().lower()
        model = str(entry.get("model") or "").strip()
        if (provider, model.lower()) in excluded:
            continue
        remaining = _safe_int(entry.get("remaining_quota")) or 0
        if remaining <= 0:
            continue
        daily_cap = max(1, _safe_int(entry.get("daily_cap")) or remaining)
        quota_ratio = min(1.0, remaining / daily_cap)
        reliability = _safe_float(entry.get("reliability"))
        reliability = 0.75 if reliability is None else max(0.0, min(1.0, reliability))
        avg_lat = _safe_float(entry.get("avg_latency_ms"))
        latency_score = 0.5 if avg_lat is None else 1.0 / (1.0 + max(0.0, avg_lat) / 2000.0)
        routing_score = _safe_float(entry.get("routing_score"))
        routing_score = 0.5 if routing_score is None else max(0.0, min(1.0, routing_score))
        is_complex = bool(entry.get("complex"))

        if prefers_complex:
            capability_score = 1.0 if is_complex else 0.35
            total = (
                0.35 * capability_score
                + 0.25 * routing_score
                + 0.20 * reliability
                + 0.12 * quota_ratio
                + 0.08 * latency_score
            )
        else:
            capability_score = 0.85 if not is_complex else 0.70
            total = (
                0.30 * routing_score
                + 0.25 * quota_ratio
                + 0.20 * reliability
                + 0.15 * latency_score
                + 0.10 * capability_score
            )

        scored.append((total, remaining, provider, model, entry))

    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
    return scored[0][4]


def _normalize_verdict(result: dict[str, Any] | None) -> str:
    if not isinstance(result, dict):
        return ""
    verdict = str(result.get("verdict") or "").strip().upper()
    if verdict:
        return verdict
    findings = result.get("findings")
    if isinstance(findings, dict):
        for key in ("verdict", "status", "decision"):
            val = str(findings.get(key) or "").strip().upper()
            if val:
                return val
    return ""


def _detect_challenge_conflict(primary: dict[str, Any], challenge: dict[str, Any]) -> bool:
    ch_findings = challenge.get("findings")
    if isinstance(ch_findings, dict):
        if ch_findings.get("conflict") is True or ch_findings.get("disagree") is True:
            return True
        if ch_findings.get("agree") is False:
            return True

    v_primary = _normalize_verdict(primary)
    v_challenge = _normalize_verdict(challenge)
    if v_challenge in _DISAGREE_VERDICTS:
        return True
    if v_primary and v_challenge and v_primary != v_challenge:
        if (v_primary in _SUPPORT_VERDICTS and v_challenge in _DISAGREE_VERDICTS) or (
            v_primary in _DISAGREE_VERDICTS and v_challenge in _SUPPORT_VERDICTS
        ):
            return True
        return True
    return False


def _deterministic_oos_passed(conn: sqlite3.Connection, bundle: dict[str, Any]) -> bool:
    """True only when deterministic OOS sample & validation thresholds pass.

    Multi-LLM agreement is NEVER an input to this function.
    """
    thresholds = bundle.get("thresholds", {})
    min_lesson = int(thresholds.get("min_lesson_sample", 30))
    min_total = int(thresholds.get("min_total_signals", 300))
    min_holdout = int(thresholds.get("min_holdout_signals", 100))

    if not _table_exists(conn, "learning_validations"):
        return False
    row = conn.execute(
        """SELECT 1 FROM learning_validations
           WHERE outcome = 'ACCEPT_FOR_REVIEW'
             AND sample_total >= ?
             AND sample_holdout >= ?
           LIMIT 1""",
        (min_total, min_holdout),
    ).fetchone()
    if row is None:
        return False
    return int(bundle.get("CANDIDATE_LESSONS", {}).get("meets_sample_count", 0)) > 0 and min_lesson > 0


def _classify_invoke_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if "429" in msg or "rate limit" in msg or "rate_limit" in msg or "quota" in msg:
        return "RATE_LIMITED"
    if isinstance(exc, TimeoutError) or "timeout" in msg or "timed out" in msg:
        return "TIMEOUT"
    return "ERROR"


def _used_today_count(conn: sqlite3.Connection, day_ist: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM learning_provider_usage WHERE day_ist = ?",
        (day_ist,),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _store_task_result(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    task_type: str,
    evidence_hash: str,
    provider: str | None,
    model: str | None,
    deterministic_payload: dict[str, Any],
    ai_findings: Any,
    challenger_provider: str | None = None,
    challenger_model: str | None = None,
    challenge_payload: Any = None,
    conflict_detected: bool = False,
    validation_status: str = "PENDING_OOS_VALIDATION",
    prediction_id: str | None = None,
    lesson_id: int | None = None,
    now_ts: int,
) -> str:
    result_id = f"lr-{uuid4().hex[:16]}"
    conn.execute(
        """INSERT INTO learning_task_results(
            result_id, task_id, task_type, evidence_hash, provider, model,
            deterministic_json, ai_findings_json, challenger_provider, challenger_model,
            challenge_json, conflict_detected, validation_status, prediction_id,
            lesson_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            result_id,
            task_id,
            task_type,
            evidence_hash,
            provider,
            model,
            json.dumps(deterministic_payload, sort_keys=True, default=str),
            json.dumps(ai_findings, sort_keys=True, default=str) if ai_findings is not None else None,
            challenger_provider,
            challenger_model,
            json.dumps(challenge_payload, sort_keys=True, default=str) if challenge_payload is not None else None,
            1 if conflict_detected else 0,
            validation_status,
            prediction_id,
            lesson_id,
            int(now_ts),
        ),
    )
    return result_id


def run_distributed_learning_cycle(
    store,
    *,
    ai_invoke: Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]] | None = None,
    rate_buckets: Any = None,
    provider_daily_caps: dict[str, int] | None = None,
    now_ts: float | None = None,
    active_session_states: list[str] | None = None,
    max_concurrency: int = 4,
    bypass_scheduler_gate_for_test: bool = False,
    advisory_mode: bool = False,
    engine_busy: bool = False,
) -> dict[str, Any]:
    """Run one distributed learning cycle: deterministic core first, then free-only AI."""
    ts = _resolve_ts(now_ts)
    day_ist = _ist_day(ts)

    if not bypass_scheduler_gate_for_test:
        if advisory_mode:
            allowed, reason = can_run_advisory_learning_job(
                store,
                now_ts=ts,
                rate_buckets=rate_buckets,
                engine_busy=engine_busy,
            )
        else:
            allowed, reason = can_run_learning_job(
                store,
                now_ts=ts,
                active_session_states=active_session_states,
                rate_buckets=rate_buckets,
            )
        if not allowed:
            return {
                "ran": False,
                "reason": reason,
                "day_ist": day_ist,
                "deterministic_completed": 0,
                "ai_completed": 0,
                "ai_failed": 0,
                "queued_next_window": 0,
                "deduped": 0,
                "conflicts": 0,
                "challenge_ran": False,
                "results": {},
            }

    with store.connect() as conn:
        ensure_distributed_learning_schema(conn)
        settings = load_learning_settings(conn)
        bundle = compute_deterministic_learning_bundle(conn, now_ts=ts)
        discovery = discover_free_learning_providers(
            conn,
            rate_buckets=rate_buckets,
            provider_daily_caps=provider_daily_caps,
            now=ts,
        )
        eligible: list[dict[str, Any]] = [
            dict(p) for p in discovery.get("eligible", []) if _is_verified_free_entry(p)
        ]
        global_cap = int(settings.learning_ai_daily_calls)
        used_today = _used_today_count(conn, day_ist)
        sched_remaining = learning_quota_remaining(conn, now_ts=ts)
        total_free_remaining = int(discovery.get("summary", {}).get("total_remaining_quota") or 0)
        if global_cap <= 0:
            global_remaining = 0
        elif bool(getattr(settings, "use_full_verified_free_capacity", True)) and global_cap >= 100:
            # Maximize real verified free provider quota without exceeding any provider's actual daily limit.
            global_remaining = total_free_remaining
        else:
            # Honor explicit tighter operator cap (< 100) or when full-free mode is explicitly disabled.
            global_remaining = max(0, min(sched_remaining, global_cap - used_today, total_free_remaining))
        oos_passed = _deterministic_oos_passed(conn, bundle)

        tasks_to_run: list[dict[str, Any]] = []
        deduped_count = 0
        for task_type in _DISPATCHABLE_TASK_TYPES:
            payload = bundle[task_type]
            evidence_hash = compute_evidence_hash(task_type, payload)
            task_id, created = enqueue_learning_task(
                conn,
                task_type,
                payload,
                priority=_TASK_PRIORITIES.get(task_type, 5),
                now_ts=ts,
            )
            state_row = conn.execute(
                "SELECT state FROM learning_task_queue WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            current_state = str(state_row[0]) if state_row else "PENDING"
            if not created and current_state in ("COMPLETED", "RUNNING"):
                deduped_count += 1
                continue
            tasks_to_run.append(
                {
                    "task_id": task_id,
                    "task_type": task_type,
                    "evidence_hash": evidence_hash,
                    "payload": payload,
                }
            )

        # Process highest-priority continuous learning tasks first (lower numeric priority = higher urgency).
        tasks_to_run.sort(key=lambda item: (_TASK_PRIORITIES.get(item["task_type"], 9), item["task_type"]))
        if global_cap <= 0:
            deferral_reason = "LEARNING_AI_DISABLED"
        elif not eligible:
            deferral_reason = discovery.get("summary", {}).get("deferral_reason") or "NO_ELIGIBLE_FREE_PROVIDERS"
        elif ai_invoke is None:
            deferral_reason = "NO_AI_INVOKER"
        elif global_remaining <= 0:
            deferral_reason = "ALL_FREE_PROVIDERS_EXHAUSTED"
        else:
            deferral_reason = None

    deterministic_completed = 0
    ai_completed = 0
    ai_failed = 0
    queued_next_window = 0
    conflicts = 0
    challenge_ran = False
    results_summary: dict[str, dict[str, Any]] = {}

    if ai_invoke is None or not eligible or global_remaining <= 0:
        with store.connect() as conn:
            ensure_distributed_learning_schema(conn)
            for item in tasks_to_run:
                v_status = (
                    "OOS_THRESHOLD_MET"
                    if (item["task_type"] == "CANDIDATE_LESSONS" and oos_passed)
                    else (
                        "PENDING_OOS_VALIDATION"
                        if item["task_type"] in ("CANDIDATE_LESSONS", "MAIN_BRAIN_RECOMMENDATIONS")
                        else "DETERMINISTIC_ONLY"
                    )
                )
                result_id = _store_task_result(
                    conn,
                    task_id=item["task_id"],
                    task_type=item["task_type"],
                    evidence_hash=item["evidence_hash"],
                    provider=None,
                    model=None,
                    deterministic_payload=item["payload"],
                    ai_findings=None,
                    validation_status=v_status,
                    now_ts=ts,
                )
                conn.execute(
                    """UPDATE learning_task_queue
                       SET state = 'QUEUED_NEXT_WINDOW',
                           assigned_provider = NULL,
                           assigned_model = NULL,
                           error = ?
                       WHERE task_id = ?""",
                    (
                        deferral_reason or "deferred",
                        item["task_id"],
                    ),
                )
                deterministic_completed += 1
                queued_next_window += 1
                results_summary[item["task_type"]] = {
                    "task_id": item["task_id"],
                    "result_id": result_id,
                    "state": "QUEUED_NEXT_WINDOW",
                    "validation_status": v_status,
                }
            final_used = _used_today_count(conn, day_ist)
        return {
            "ran": True,
            "reason": (
                "DETERMINISTIC_ONLY_NO_INVOKER"
                if ai_invoke is None
                else (
                    "DETERMINISTIC_ONLY_NO_FREE_PROVIDERS"
                    if not eligible
                    else "DETERMINISTIC_ONLY_QUOTA_EXHAUSTED"
                )
            ),
            "deferral_reason": deferral_reason,
            "day_ist": day_ist,
            "global_daily_cap": global_cap,
            "used_today": final_used,
            "remaining_today": max(0, global_cap - final_used),
            "providers_eligible_count": len(eligible),
            "deterministic_completed": deterministic_completed,
            "ai_completed": 0,
            "ai_failed": 0,
            "queued_next_window": queued_next_window,
            "deduped": deduped_count,
            "conflicts": 0,
            "challenge_ran": False,
            "results": results_summary,
        }

    # Mark tasks RUNNING before parallel dispatch.
    with store.connect() as conn:
        for item in tasks_to_run:
            conn.execute(
                """UPDATE learning_task_queue
                   SET state = 'RUNNING', started_at = ?, attempts = attempts + 1, error = NULL
                   WHERE task_id = ?""",
                (ts, item["task_id"]),
            )

    quota_lock = threading.Lock()
    state_global = {"remaining": global_remaining}
    provider_pool: list[dict[str, Any]] = [dict(p) for p in eligible]

    def _reserve_provider(task_type: str, exclude_keys: set[tuple[str, str]]) -> dict[str, Any] | None:
        with quota_lock:
            if state_global["remaining"] <= 0:
                return None
            chosen = select_provider_for_task(
                provider_pool,
                task_type,
                exclude_keys=exclude_keys,
            )
            if chosen is None:
                return None
            state_global["remaining"] -= 1
            chosen["remaining_quota"] = max(0, (_safe_int(chosen.get("remaining_quota")) or 1) - 1)
            snap = dict(chosen)
            snap["quota_remaining_after"] = chosen["remaining_quota"]
            return snap

    def _mark_provider_exhausted(provider: str, model: str) -> None:
        pk = (provider.lower(), model.lower())
        with quota_lock:
            for p in provider_pool:
                if (
                    str(p.get("provider") or "").lower(),
                    str(p.get("model") or "").lower(),
                ) == pk:
                    p["remaining_quota"] = 0

    def _execute_task(item: dict[str, Any]) -> dict[str, Any]:
        tried: set[tuple[str, str]] = set()
        attempts: list[dict[str, Any]] = []
        last_error: str | None = None
        exhausted = False

        while True:
            chosen = _reserve_provider(item["task_type"], tried)
            if chosen is None:
                exhausted = True
                break
            prov = str(chosen["provider"]).strip().lower()
            model = str(chosen["model"]).strip()
            tried.add((prov, model.lower()))
            t0 = time.monotonic()
            try:
                assert_free_provider_only(prov)
                response = ai_invoke(chosen, item["task_type"], item["payload"])
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                if not isinstance(response, dict):
                    response = {"findings": response}
                latency_ms = _safe_float(response.get("latency_ms"))
                if latency_ms is None:
                    latency_ms = round(elapsed_ms, 2)
                tokens_in = _safe_int(response.get("tokens_in")) or 0
                tokens_out = _safe_int(response.get("tokens_out")) or 0
                attempts.append(
                    {
                        "provider": prov,
                        "model": model,
                        "status": "SUCCESS",
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                        "latency_ms": latency_ms,
                        "error": None,
                        "quota_remaining": chosen.get("quota_remaining_after"),
                    }
                )
                return {
                    "item": item,
                    "ok": True,
                    "exhausted": False,
                    "provider": prov,
                    "model": model,
                    "response": response,
                    "attempts": attempts,
                    "error": None,
                }
            except Exception as exc:
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                status = _classify_invoke_error(exc)
                err_text = f"{type(exc).__name__}: {exc}"
                last_error = err_text
                if status == "RATE_LIMITED":
                    _mark_provider_exhausted(prov, model)
                attempts.append(
                    {
                        "provider": prov,
                        "model": model,
                        "status": status,
                        "tokens_in": 0,
                        "tokens_out": 0,
                        "latency_ms": round(elapsed_ms, 2),
                        "error": err_text,
                        "quota_remaining": 0 if status == "RATE_LIMITED" else chosen.get("quota_remaining_after"),
                    }
                )

        return {
            "item": item,
            "ok": False,
            "exhausted": exhausted,
            "provider": attempts[-1]["provider"] if attempts else None,
            "model": attempts[-1]["model"] if attempts else None,
            "response": None,
            "attempts": attempts,
            "error": last_error or "no_free_providers_remaining",
        }

    workers = max(1, min(4, int(max_concurrency)))
    outcomes: list[dict[str, Any]] = []
    if tasks_to_run:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_execute_task, item) for item in tasks_to_run]
            for fut in as_completed(futures):
                outcomes.append(fut.result())

    # Persist all primary task results and usage records on the main thread.
    candidate_primary: dict[str, Any] | None = None
    candidate_result_id: str | None = None

    with store.connect() as conn:
        ensure_distributed_learning_schema(conn)
        for out in outcomes:
            item = out["item"]
            task_id = item["task_id"]
            task_type = item["task_type"]
            evidence_hash = item["evidence_hash"]
            deterministic_completed += 1

            for att in out["attempts"]:
                record_provider_usage(
                    conn,
                    provider=att["provider"],
                    model=att["model"],
                    status=att["status"],
                    task_id=task_id,
                    task_type=task_type,
                    tokens_in=att["tokens_in"],
                    tokens_out=att["tokens_out"],
                    latency_ms=att["latency_ms"],
                    error=att["error"],
                    quota_remaining=att["quota_remaining"],
                    now_ts=ts,
                )

            if out["ok"]:
                resp = out["response"] or {}
                ai_findings = resp.get("findings")
                # Never promote based on AI findings or multi-LLM agreement.
                v_status = "PENDING_OOS_VALIDATION"
                if task_type == "CANDIDATE_LESSONS" and oos_passed:
                    v_status = "OOS_THRESHOLD_MET"
                result_id = _store_task_result(
                    conn,
                    task_id=task_id,
                    task_type=task_type,
                    evidence_hash=evidence_hash,
                    provider=out["provider"],
                    model=out["model"],
                    deterministic_payload=item["payload"],
                    ai_findings=ai_findings,
                    validation_status=v_status,
                    prediction_id=resp.get("prediction_id"),
                    lesson_id=_safe_int(resp.get("lesson_id")),
                    now_ts=ts,
                )
                conn.execute(
                    """UPDATE learning_task_queue
                       SET state = 'COMPLETED',
                           assigned_provider = ?,
                           assigned_model = ?,
                           finished_at = ?,
                           error = NULL
                       WHERE task_id = ?""",
                    (out["provider"], out["model"], ts, task_id),
                )
                ai_completed += 1
                results_summary[task_type] = {
                    "task_id": task_id,
                    "result_id": result_id,
                    "state": "COMPLETED",
                    "provider": out["provider"],
                    "model": out["model"],
                    "validation_status": v_status,
                }
                if task_type == "CANDIDATE_LESSONS":
                    candidate_primary = out
                    candidate_result_id = result_id
            else:
                target_state = "QUEUED_NEXT_WINDOW" if out["exhausted"] else "FAILED"
                v_status = "PENDING_OOS_VALIDATION"
                result_id = _store_task_result(
                    conn,
                    task_id=task_id,
                    task_type=task_type,
                    evidence_hash=evidence_hash,
                    provider=out["provider"],
                    model=out["model"],
                    deterministic_payload=item["payload"],
                    ai_findings=None,
                    validation_status=v_status,
                    now_ts=ts,
                )
                conn.execute(
                    """UPDATE learning_task_queue
                       SET state = ?,
                           assigned_provider = ?,
                           assigned_model = ?,
                           finished_at = ?,
                           error = ?
                       WHERE task_id = ?""",
                    (
                        target_state,
                        out["provider"],
                        out["model"],
                        ts if target_state == "FAILED" else None,
                        out["error"],
                        task_id,
                    ),
                )
                ai_failed += 1
                if target_state == "QUEUED_NEXT_WINDOW":
                    queued_next_window += 1
                results_summary[task_type] = {
                    "task_id": task_id,
                    "result_id": result_id,
                    "state": target_state,
                    "provider": out["provider"],
                    "model": out["model"],
                    "error": out["error"],
                    "validation_status": v_status,
                }

    # Independent cross-provider challenge for CANDIDATE_LESSONS.
    if candidate_primary is not None and candidate_result_id is not None:
        primary_prov = str(candidate_primary["provider"]).strip().lower()
        primary_model = str(candidate_primary["model"]).strip()
        challenger = _reserve_provider(
            "CHALLENGE_LESSONS",
            {(primary_prov, primary_model.lower())},
        )
        if challenger is not None:
            ch_prov = str(challenger["provider"]).strip().lower()
            ch_model = str(challenger["model"]).strip()
            challenge_payload = {
                "deterministic": bundle["CHALLENGE_LESSONS"],
                "candidate_lessons": candidate_primary["item"]["payload"],
                "primary_provider": primary_prov,
                "primary_model": primary_model,
                "primary_findings": (candidate_primary["response"] or {}).get("findings"),
                "primary_verdict": _normalize_verdict(candidate_primary["response"]),
            }
            ch_evidence_hash = compute_evidence_hash("CHALLENGE_LESSONS", challenge_payload)
            with store.connect() as conn:
                ch_task_id, _ = enqueue_learning_task(
                    conn,
                    "CHALLENGE_LESSONS",
                    challenge_payload,
                    priority=_TASK_PRIORITIES["CHALLENGE_LESSONS"],
                    now_ts=ts,
                )
                conn.execute(
                    """UPDATE learning_task_queue
                       SET state = 'RUNNING', assigned_provider = ?, assigned_model = ?,
                           started_at = ?, attempts = attempts + 1
                       WHERE task_id = ?""",
                    (ch_prov, ch_model, ts, ch_task_id),
                )

            t0 = time.monotonic()
            try:
                assert_free_provider_only(ch_prov)
                ch_resp = ai_invoke(challenger, "CHALLENGE_LESSONS", challenge_payload)
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                if not isinstance(ch_resp, dict):
                    ch_resp = {"findings": ch_resp}
                ch_latency = _safe_float(ch_resp.get("latency_ms"))
                if ch_latency is None:
                    ch_latency = round(elapsed_ms, 2)
                ch_tokens_in = _safe_int(ch_resp.get("tokens_in")) or 0
                ch_tokens_out = _safe_int(ch_resp.get("tokens_out")) or 0
                conflict = _detect_challenge_conflict(candidate_primary["response"] or {}, ch_resp)
                # Multi-LLM agreement NEVER promotes; only deterministic OOS thresholds pass.
                ch_status = "OOS_THRESHOLD_MET" if oos_passed else "PENDING_OOS_VALIDATION"
                if conflict:
                    conflicts += 1
                challenge_ran = True

                with store.connect() as conn:
                    record_provider_usage(
                        conn,
                        provider=ch_prov,
                        model=ch_model,
                        status="SUCCESS",
                        task_id=ch_task_id,
                        task_type="CHALLENGE_LESSONS",
                        tokens_in=ch_tokens_in,
                        tokens_out=ch_tokens_out,
                        latency_ms=ch_latency,
                        quota_remaining=challenger.get("quota_remaining_after"),
                        validation_result=ch_status,
                        now_ts=ts,
                    )
                    ch_result_id = _store_task_result(
                        conn,
                        task_id=ch_task_id,
                        task_type="CHALLENGE_LESSONS",
                        evidence_hash=ch_evidence_hash,
                        provider=primary_prov,
                        model=primary_model,
                        deterministic_payload=bundle["CHALLENGE_LESSONS"],
                        ai_findings=(candidate_primary["response"] or {}).get("findings"),
                        challenger_provider=ch_prov,
                        challenger_model=ch_model,
                        challenge_payload=ch_resp.get("findings"),
                        conflict_detected=conflict,
                        validation_status=ch_status,
                        now_ts=ts,
                    )
                    conn.execute(
                        """UPDATE learning_task_results
                           SET challenger_provider = ?,
                               challenger_model = ?,
                               challenge_json = ?,
                               conflict_detected = ?,
                               validation_status = ?
                           WHERE result_id = ?""",
                        (
                            ch_prov,
                            ch_model,
                            json.dumps(ch_resp.get("findings"), sort_keys=True, default=str),
                            1 if conflict else 0,
                            ch_status,
                            candidate_result_id,
                        ),
                    )
                    conn.execute(
                        """UPDATE learning_task_queue
                           SET state = 'COMPLETED', finished_at = ?, error = NULL
                           WHERE task_id = ?""",
                        (ts, ch_task_id),
                    )
                ai_completed += 1
                results_summary["CHALLENGE_LESSONS"] = {
                    "task_id": ch_task_id,
                    "result_id": ch_result_id,
                    "state": "COMPLETED",
                    "provider": primary_prov,
                    "model": primary_model,
                    "challenger_provider": ch_prov,
                    "challenger_model": ch_model,
                    "conflict_detected": conflict,
                    "validation_status": ch_status,
                }
            except Exception as exc:
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                status = _classify_invoke_error(exc)
                err_text = f"{type(exc).__name__}: {exc}"
                with store.connect() as conn:
                    record_provider_usage(
                        conn,
                        provider=ch_prov,
                        model=ch_model,
                        status=status,
                        task_id=ch_task_id,
                        task_type="CHALLENGE_LESSONS",
                        tokens_in=0,
                        tokens_out=0,
                        latency_ms=round(elapsed_ms, 2),
                        error=err_text,
                        quota_remaining=0 if status == "RATE_LIMITED" else challenger.get("quota_remaining_after"),
                        now_ts=ts,
                    )
                    conn.execute(
                        """UPDATE learning_task_queue
                           SET state = ?, finished_at = ?, error = ?
                           WHERE task_id = ?""",
                        (
                            "QUEUED_NEXT_WINDOW" if status == "RATE_LIMITED" else "FAILED",
                            None if status == "RATE_LIMITED" else ts,
                            err_text,
                            ch_task_id,
                        ),
                    )
                ai_failed += 1

    with store.connect() as conn:
        final_used = _used_today_count(conn, day_ist)

    return {
        "ran": True,
        "reason": "COMPLETED",
        "day_ist": day_ist,
        "global_daily_cap": global_cap,
        "used_today": final_used,
        "remaining_today": max(0, global_cap - final_used),
        "providers_eligible_count": len(eligible),
        "deterministic_completed": deterministic_completed,
        "ai_completed": ai_completed,
        "ai_failed": ai_failed,
        "queued_next_window": queued_next_window,
        "deduped": deduped_count,
        "conflicts": conflicts,
        "challenge_ran": challenge_ran,
        "results": results_summary,
    }


def distributed_learning_metrics(
    conn: sqlite3.Connection,
    *,
    now_ts: float | None = None,
    rate_buckets: Any = None,
) -> dict[str, Any]:
    """Return operational metrics for the distributed learning engine."""
    ensure_distributed_learning_schema(conn)
    ts = _resolve_ts(now_ts)
    day_ist = _ist_day(ts)
    settings = load_learning_settings(conn)

    global_cap = int(settings.learning_ai_daily_calls)
    used_today = _used_today_count(conn, day_ist)
    usage = provider_usage_stats(conn, day_ist=day_ist)
    discovery = discover_free_learning_providers(conn, rate_buckets=rate_buckets, now=ts)
    disc_summary = discovery.get("summary") or {}
    total_free_rem = int(disc_summary.get("total_remaining_quota") or 0)
    use_full = bool(getattr(settings, "use_full_verified_free_capacity", True))
    if global_cap <= 0:
        remaining_today = 0
        eff_cap = 0
        deferral_reason = "LEARNING_AI_DISABLED"
    elif use_full:
        remaining_today = total_free_rem
        eff_cap = max(global_cap, int(disc_summary.get("total_daily_cap") or 0))
        deferral_reason = disc_summary.get("deferral_reason")
    else:
        remaining_today = max(0, min(global_cap - used_today, total_free_rem))
        eff_cap = global_cap
        deferral_reason = disc_summary.get("deferral_reason") or ("GLOBAL_LEARNING_CAP_REACHED" if used_today >= global_cap else None)

    queue_depth = {state: 0 for state in _QUEUE_STATES}
    for state, cnt in conn.execute(
        "SELECT state, COUNT(*) FROM learning_task_queue GROUP BY state"
    ).fetchall():
        key = str(state or "").upper()
        if key in queue_depth:
            queue_depth[key] = int(cnt)

    conflict_count = _count_conflicts(conn)

    lessons_promoted = 0
    lessons_pending_oos = 0
    if _table_exists(conn, "learning_lessons"):
        row_prom = conn.execute(
            "SELECT COUNT(*) FROM learning_lessons WHERE state IN ('VALIDATED', 'ACTIVE')"
        ).fetchone()
        lessons_promoted = int(row_prom[0] or 0) if row_prom else 0
        row_cand = conn.execute(
            "SELECT COUNT(*) FROM learning_lessons WHERE state = 'CANDIDATE'"
        ).fetchone()
        lessons_pending_oos += int(row_cand[0] or 0) if row_cand else 0

    row_res_pend = conn.execute(
        """SELECT COUNT(*) FROM learning_task_results
           WHERE task_type IN ('CANDIDATE_LESSONS', 'CHALLENGE_LESSONS')
             AND validation_status = 'PENDING_OOS_VALIDATION'"""
    ).fetchone()
    lessons_pending_oos += int(row_res_pend[0] or 0) if row_res_pend else 0

    return {
        "day_ist": day_ist,
        "global_daily_cap": global_cap,
        "effective_ai_capacity_today": eff_cap,
        "used_today": used_today,
        "remaining_today": remaining_today,
        "total_verified_free_remaining_quota": total_free_rem,
        "total_failed_calls_today": int(disc_summary.get("total_failed_today") or 0),
        "deferral_reason": deferral_reason,
        "provider_usage": usage,
        "providers_eligible_count": len(discovery.get("eligible", [])),
        "providers_rejected_count": len(discovery.get("rejected", [])),
        "providers_eligible": discovery.get("eligible", []),
        "providers_rejected": discovery.get("rejected", []),
        "queue_depth_by_state": queue_depth,
        "completed_tasks": queue_depth["COMPLETED"],
        "failed_tasks": queue_depth["FAILED"],
        "deduped_tasks": queue_depth["DEDUPED"],
        "conflict_count": conflict_count,
        "lessons_promoted_count": lessons_promoted,
        "lessons_pending_oos_count": lessons_pending_oos,
    }


def _prefix_untrusted(text: str) -> str:
    cleaned = " ".join(str(text or "").split())
    if cleaned.startswith(_UNTRUSTED_PREFIX):
        return cleaned
    return f"{_UNTRUSTED_PREFIX}{cleaned}"


def build_main_brain_learning_handoff(
    conn: sqlite3.Connection,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Build strictly untrusted, non-authorizing learning context for Main Brain."""
    ensure_distributed_learning_schema(conn)
    ts = _resolve_ts(now_ts)
    bundle = compute_deterministic_learning_bundle(conn, now_ts=ts)

    untrusted_notes: list[str] = []
    validated_lessons: list[dict[str, Any]] = []
    if _table_exists(conn, "learning_lessons"):
        rows = _rows_as_dicts(
            conn.execute(
                """SELECT id, state, horizon, pattern_key, sample_size, lesson_text,
                          data_source, symbol, expires_at, validated_at, activated_at
                   FROM learning_lessons
                   WHERE state IN ('VALIDATED', 'ACTIVE') AND expires_at > ?
                   ORDER BY COALESCE(activated_at, validated_at, created_at) DESC, id DESC
                   LIMIT 20""",
                (ts,),
            )
        )
        for row in rows:
            if is_excluded_source(row.get("data_source"), row.get("symbol")):
                continue
            txt = str(row.get("lesson_text") or "").strip()
            lid = int(row["id"])
            validated_lessons.append(
                {
                    "id": lid,
                    "state": str(row.get("state") or "VALIDATED"),
                    "horizon": row.get("horizon"),
                    "symbol": row.get("symbol"),
                    "pattern_key": row.get("pattern_key"),
                    "sample_size": int(row.get("sample_size") or 0),
                    "text": txt,
                    "label": f"[VALIDATED LESSON #{lid}] {txt}",
                    "expires_at": int(row.get("expires_at") or 0),
                    "auto_apply": False,
                    "authorizes_strategy": False,
                }
            )
            untrusted_notes.append(_prefix_untrusted(txt))

    for rec in bundle["MAIN_BRAIN_RECOMMENDATIONS"].get("recommendations", []):
        untrusted_notes.append(_prefix_untrusted(str(rec.get("note") or "")))

    pending_recommendations: list[dict[str, Any]] = []
    for rec in bundle["MAIN_BRAIN_RECOMMENDATIONS"].get("recommendations", []):
        pending_recommendations.append(
            {
                **rec,
                "note": _prefix_untrusted(str(rec.get("note") or "")),
                "auto_apply": False,
                "authorizes_strategy": False,
                "advisory_only": True,
                "requires_oos_validation": True,
            }
        )

    latest_results = _rows_as_dicts(
        conn.execute(
            """SELECT task_type, ai_findings_json, validation_status, conflict_detected
               FROM learning_task_results
               WHERE task_type IN ('CANDIDATE_LESSONS', 'MAIN_BRAIN_RECOMMENDATIONS')
               ORDER BY created_at DESC LIMIT 10"""
        )
    )
    for row in latest_results:
        findings = _parse_json_safe(row.get("ai_findings_json"), None)
        if isinstance(findings, str) and findings.strip():
            untrusted_notes.append(_prefix_untrusted(findings))
        elif isinstance(findings, dict):
            summary = findings.get("summary") or findings.get("note")
            if summary:
                untrusted_notes.append(_prefix_untrusted(str(summary)))

    # Deduplicate while preserving order.
    deduped_notes = list(dict.fromkeys(n for n in untrusted_notes if n.strip()))

    oos_validations: list[dict[str, Any]] = []
    if _table_exists(conn, "learning_validations"):
        oos_validations = _rows_as_dicts(
            conn.execute(
                """SELECT strategy_id, candidate_version, parent_version, outcome,
                          sample_total, sample_holdout, created_at
                   FROM learning_validations
                   ORDER BY id DESC LIMIT 20"""
            )
        )

    return {
        "generated_at": ts,
        "auto_apply": False,
        "authorizes_strategy": False,
        "validated_lessons": validated_lessons,
        "validated_lesson_count": len(validated_lessons),
        "untrusted_advisory_notes": deduped_notes,
        "unverified_advisory_count": len(pending_recommendations),
        "oos_strategy_metrics": {
            "strategy_conditions": bundle["STRATEGY_CONDITIONS"],
            "validations": oos_validations,
        },
        "regime_performance": bundle["REGIME_PERFORMANCE"],
        "pending_recommendations": pending_recommendations,
    }
