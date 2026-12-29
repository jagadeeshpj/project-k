"""P3 Critic: post-trade and post-signal structured review and activity journal.

Enforces strict data provenance (PAPER/SHADOW only), fail-closed Pydantic
validation on optional LLM hypotheses, standardized net R-multiples, slippage
delta tracking, and strictly separated PAPER vs SHADOW journal summaries.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.cash_equity_costs import compute_r_multiple
from backend.learning.provenance import (
    assert_learning_eligible,
    is_excluded_source,
)
from backend.learning.schema import ensure_learning_schema

_DEFAULT_HORIZON = "swing"


class CriticHypothesis(BaseModel):
    """A single evidence-cited hypothesis phrased as a hypothesis, not causation."""

    model_config = ConfigDict(extra="forbid")

    hypothesis: str = Field(min_length=5, max_length=300)
    evidence_ids: list[str] = Field(min_length=1, max_length=8)
    confidence: float = Field(0.0, ge=0.0, le=1.0)


class CriticLLMResponse(BaseModel):
    """Validated wrapper for optional LLM-generated critic hypotheses."""

    model_config = ConfigDict(extra="forbid")

    abstain: bool = False
    hypotheses: list[CriticHypothesis] = Field(default_factory=list, max_length=5)


def parse_critic_hypotheses(
    raw: str | None,
    valid_evidence_ids: set[str],
) -> list[dict[str, Any]]:
    """Parse and validate optional LLM critic JSON; fail closed to [] on any error.

    Returns [] on missing/empty input, malformed JSON, schema violation,
    abstention, or any reference to an evidence ID not in valid_evidence_ids.
    Never fabricates hypotheses.
    """
    if not raw or not isinstance(raw, str):
        return []
    text = raw.strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    try:
        parsed = CriticLLMResponse.model_validate(payload)
    except ValidationError:
        return []
    if parsed.abstain:
        return []
    if not parsed.hypotheses:
        return []
    allowed = {str(eid) for eid in (valid_evidence_ids or set())}
    for item in parsed.hypotheses:
        if any(eid not in allowed for eid in item.evidence_ids):
            return []
    return [item.model_dump() for item in parsed.hypotheses]


def _compute_slippage_delta(
    modeled_slippage_bps: float | None,
    realized_slippage_bps: float | None,
) -> float | None:
    if modeled_slippage_bps is None or realized_slippage_bps is None:
        return None
    return round(float(realized_slippage_bps) - float(modeled_slippage_bps), 4)


def _row_to_review(row: sqlite3.Row) -> dict[str, Any]:
    raw_hyp = row["hypotheses_json"]
    try:
        hypotheses = json.loads(raw_hyp) if raw_hyp else []
    except (json.JSONDecodeError, TypeError):
        hypotheses = []
    if not isinstance(hypotheses, list):
        hypotheses = []
    return {
        "id": row["id"],
        "ref_type": row["ref_type"],
        "ref_id": row["ref_id"],
        "decision_id": row["decision_id"],
        "symbol": row["symbol"],
        "horizon": row["horizon"],
        "net_pnl_paise": row["net_pnl_paise"],
        "net_r": row["net_r"],
        "mfe_pct": row["mfe_pct"],
        "mae_pct": row["mae_pct"],
        "hold_seconds": row["hold_seconds"],
        "exit_reason": row["exit_reason"],
        "regime": row["regime"],
        "modeled_slippage_bps": row["modeled_slippage_bps"],
        "realized_slippage_bps": row["realized_slippage_bps"],
        "slippage_delta_bps": row["slippage_delta_bps"],
        "evidence_hash": row["evidence_hash"],
        "hypotheses": hypotheses,
        "data_source": row["data_source"],
        "created_at": row["created_at"],
    }


def _upsert_critic_review(
    store: Any,
    *,
    ref_type: str,
    ref_id: str,
    decision_id: int | None,
    symbol: str,
    horizon: str,
    net_pnl_paise: int | None,
    net_r: float | None,
    mfe_pct: float | None,
    mae_pct: float | None,
    hold_seconds: int | None,
    exit_reason: str | None,
    regime: str | None,
    modeled_slippage_bps: float | None,
    realized_slippage_bps: float | None,
    slippage_delta_bps: float | None,
    evidence_hash: str | None,
    hypotheses: list[dict[str, Any]],
    data_source: str,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    now = int(time.time())
    hyp_json = json.dumps(hypotheses)
    clean_symbol = symbol.strip().upper()
    clean_horizon = (horizon or _DEFAULT_HORIZON).strip()

    def _write(c: sqlite3.Connection) -> dict[str, Any]:
        ensure_learning_schema(c)
        c.execute(
            """INSERT INTO learning_critic_reviews (
                ref_type, ref_id, decision_id, symbol, horizon,
                net_pnl_paise, net_r, mfe_pct, mae_pct, hold_seconds,
                exit_reason, regime, modeled_slippage_bps,
                realized_slippage_bps, slippage_delta_bps, evidence_hash,
                hypotheses_json, data_source, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ref_type, ref_id) DO UPDATE SET
                decision_id=COALESCE(excluded.decision_id, learning_critic_reviews.decision_id),
                symbol=excluded.symbol,
                horizon=excluded.horizon,
                net_pnl_paise=excluded.net_pnl_paise,
                net_r=excluded.net_r,
                mfe_pct=excluded.mfe_pct,
                mae_pct=excluded.mae_pct,
                hold_seconds=excluded.hold_seconds,
                exit_reason=excluded.exit_reason,
                regime=excluded.regime,
                modeled_slippage_bps=excluded.modeled_slippage_bps,
                realized_slippage_bps=excluded.realized_slippage_bps,
                slippage_delta_bps=excluded.slippage_delta_bps,
                evidence_hash=excluded.evidence_hash,
                hypotheses_json=excluded.hypotheses_json,
                data_source=excluded.data_source,
                created_at=excluded.created_at""",
            (
                ref_type,
                ref_id,
                decision_id,
                clean_symbol,
                clean_horizon,
                net_pnl_paise,
                net_r,
                mfe_pct,
                mae_pct,
                hold_seconds,
                exit_reason,
                regime,
                modeled_slippage_bps,
                realized_slippage_bps,
                slippage_delta_bps,
                evidence_hash,
                hyp_json,
                data_source,
                now,
            ),
        )
        store.audit(
            "learning_critic_recorded",
            {
                "ref_type": ref_type,
                "ref_id": ref_id,
                "symbol": clean_symbol,
                "horizon": clean_horizon,
                "data_source": data_source,
                "net_r": net_r,
                "slippage_delta_bps": slippage_delta_bps,
                "hypothesis_count": len(hypotheses),
            },
            conn=c,
        )
        row = c.execute(
            """SELECT * FROM learning_critic_reviews
               WHERE ref_type=? AND ref_id=?""",
            (ref_type, ref_id),
        ).fetchone()
        return _row_to_review(row)

    if conn is not None:
        return _write(conn)
    with store.connect() as c:
        return _write(c)


def review_closed_paper_trade(
    store: Any,
    *,
    order_id: int,
    symbol: str,
    horizon: str,
    net_pnl_paise: int,
    net_risk_paise: int | None,
    decision_id: int | None = None,
    mfe_pct: float | None = None,
    mae_pct: float | None = None,
    hold_seconds: int | None = None,
    exit_reason: str | None = None,
    regime: str | None = None,
    modeled_slippage_bps: float | None = None,
    realized_slippage_bps: float | None = None,
    evidence_hash: str | None = None,
    data_source: str = "PAPER",
    llm_raw_response: str | None = None,
    valid_evidence_ids: set[str] | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Record a post-trade critic review for a closed PAPER trade."""
    normalized_source = assert_learning_eligible(data_source, symbol)
    net_r = (
        compute_r_multiple(net_pnl_paise, net_risk_paise)
        if net_risk_paise is not None
        else None
    )
    slippage_delta_bps = _compute_slippage_delta(
        modeled_slippage_bps,
        realized_slippage_bps,
    )
    hypotheses = parse_critic_hypotheses(
        llm_raw_response,
        valid_evidence_ids or set(),
    )
    return _upsert_critic_review(
        store,
        ref_type="PAPER_TRADE",
        ref_id=str(order_id),
        decision_id=decision_id,
        symbol=symbol,
        horizon=horizon,
        net_pnl_paise=net_pnl_paise,
        net_r=net_r,
        mfe_pct=mfe_pct,
        mae_pct=mae_pct,
        hold_seconds=hold_seconds,
        exit_reason=exit_reason,
        regime=regime,
        modeled_slippage_bps=modeled_slippage_bps,
        realized_slippage_bps=realized_slippage_bps,
        slippage_delta_bps=slippage_delta_bps,
        evidence_hash=evidence_hash,
        hypotheses=hypotheses,
        data_source=normalized_source,
        conn=conn,
    )


def review_shadow_candidate(
    store: Any,
    *,
    candidate_id: str,
    symbol: str,
    horizon: str,
    decision_id: int | None = None,
    net_r: float | None = None,
    mfe_pct: float | None = None,
    mae_pct: float | None = None,
    hold_seconds: int | None = None,
    exit_reason: str | None = None,
    regime: str | None = None,
    evidence_hash: str | None = None,
    data_source: str = "SHADOW",
    llm_raw_response: str | None = None,
    valid_evidence_ids: set[str] | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Record a post-signal critic review for a SHADOW candidate."""
    normalized_source = assert_learning_eligible(data_source, symbol)
    hypotheses = parse_critic_hypotheses(
        llm_raw_response,
        valid_evidence_ids or set(),
    )
    return _upsert_critic_review(
        store,
        ref_type="SHADOW_CANDIDATE",
        ref_id=str(candidate_id),
        decision_id=decision_id,
        symbol=symbol,
        horizon=horizon,
        net_pnl_paise=None,
        net_r=net_r,
        mfe_pct=mfe_pct,
        mae_pct=mae_pct,
        hold_seconds=hold_seconds,
        exit_reason=exit_reason,
        regime=regime,
        modeled_slippage_bps=None,
        realized_slippage_bps=None,
        slippage_delta_bps=None,
        evidence_hash=evidence_hash,
        hypotheses=hypotheses,
        data_source=normalized_source,
        conn=conn,
    )


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def critic_from_candidate_outcomes(store: Any, *, limit: int = 200) -> dict[str, int]:
    """Scan eligible rows in candidate_outcomes and create missing critic reviews.

    Skips synthetic, fixture, legacy, test, mock, demo, and non-PAPER/SHADOW rows.
    """
    created = 0
    skipped_ineligible = 0
    with store.connect() as conn:
        ensure_learning_schema(conn)
        if not _table_exists(conn, "candidate_outcomes"):
            return {
                "created": 0,
                "skipped_ineligible": 0,
                "total_reviewed": 0,
            }
        cols = _column_names(conn, "candidate_outcomes")
        optional_cols = (
            "order_id",
            "decision_id",
            "horizon",
            "mfe_pct",
            "mae_pct",
            "net_pnl_paise",
            "net_risk_paise",
            "r_multiple",
        )
        select_cols = ["candidate_id", "symbol", "data_source"]
        for col in optional_cols:
            if col in cols:
                select_cols.append(col)
        sql = (
            f"SELECT {', '.join(select_cols)} FROM candidate_outcomes "
            "ORDER BY id DESC LIMIT ?"
        )
        rows = conn.execute(sql, (max(1, int(limit)),)).fetchall()

        existing = {
            (row["ref_type"], row["ref_id"])
            for row in conn.execute(
                "SELECT ref_type, ref_id FROM learning_critic_reviews"
            ).fetchall()
        }

        for row in rows:
            raw_source = row["data_source"]
            symbol = row["symbol"]
            if is_excluded_source(raw_source, symbol):
                skipped_ineligible += 1
                continue
            normalized = assert_learning_eligible(raw_source, symbol)
            row_keys = set(row.keys())
            order_id = row["order_id"] if "order_id" in row_keys else None
            decision_id = row["decision_id"] if "decision_id" in row_keys else None
            horizon = (row["horizon"] if "horizon" in row_keys else None) or _DEFAULT_HORIZON
            mfe_pct = row["mfe_pct"] if "mfe_pct" in row_keys else None
            mae_pct = row["mae_pct"] if "mae_pct" in row_keys else None
            net_pnl_paise = row["net_pnl_paise"] if "net_pnl_paise" in row_keys else None
            net_risk_paise = row["net_risk_paise"] if "net_risk_paise" in row_keys else None
            r_multiple = row["r_multiple"] if "r_multiple" in row_keys else None

            if normalized == "PAPER" and order_id is not None and net_pnl_paise is not None:
                key = ("PAPER_TRADE", str(order_id))
                if key in existing:
                    continue
                review_closed_paper_trade(
                    store,
                    order_id=int(order_id),
                    symbol=symbol,
                    horizon=horizon,
                    net_pnl_paise=int(net_pnl_paise),
                    net_risk_paise=int(net_risk_paise) if net_risk_paise is not None else None,
                    decision_id=int(decision_id) if decision_id is not None else None,
                    mfe_pct=mfe_pct,
                    mae_pct=mae_pct,
                    data_source=normalized,
                    conn=conn,
                )
                existing.add(key)
                created += 1
            else:
                ref_id = str(row["candidate_id"])
                key = ("SHADOW_CANDIDATE", ref_id)
                if key in existing:
                    continue
                review_shadow_candidate(
                    store,
                    candidate_id=ref_id,
                    symbol=symbol,
                    horizon=horizon,
                    decision_id=int(decision_id) if decision_id is not None else None,
                    net_r=r_multiple,
                    mfe_pct=mfe_pct,
                    mae_pct=mae_pct,
                    data_source=normalized,
                    conn=conn,
                )
                existing.add(key)
                created += 1

        total_reviewed = conn.execute(
            "SELECT COUNT(*) FROM learning_critic_reviews"
        ).fetchone()[0]

    return {
        "created": created,
        "skipped_ineligible": skipped_ineligible,
        "total_reviewed": int(total_reviewed),
    }


def _summarize_reviews(items: list[dict[str, Any]]) -> dict[str, Any]:
    r_values = [item["net_r"] for item in items if item["net_r"] is not None]
    slip_values = [
        item["slippage_delta_bps"]
        for item in items
        if item["slippage_delta_bps"] is not None
    ]
    return {
        "count": len(items),
        "avg_net_r": round(sum(r_values) / len(r_values), 4) if r_values else None,
        "avg_slippage_delta_bps": (
            round(sum(slip_values) / len(slip_values), 4) if slip_values else None
        ),
    }


def get_activity_journal(
    conn: sqlite3.Connection,
    *,
    data_source: str | None = None,
    symbol: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Return strictly separated PAPER trades and SHADOW candidates with per-source stats.

    Never mixes PAPER and SHADOW metrics in one aggregated figure.
    """
    ensure_learning_schema(conn)
    clauses: list[str] = []
    params: list[Any] = []
    if data_source is not None:
        clauses.append("UPPER(data_source)=?")
        params.append(data_source.strip().upper())
    if symbol is not None:
        clauses.append("UPPER(symbol)=?")
        params.append(symbol.strip().upper())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT * FROM learning_critic_reviews {where} "
        "ORDER BY created_at DESC, id DESC LIMIT ?"
    )
    params.append(max(1, int(limit)))
    rows = conn.execute(sql, tuple(params)).fetchall()

    paper_trades: list[dict[str, Any]] = []
    shadow_candidates: list[dict[str, Any]] = []
    for row in rows:
        review = _row_to_review(row)
        if is_excluded_source(review["data_source"], review["symbol"]):
            continue
        if review["ref_type"] == "PAPER_TRADE" and review["data_source"] == "PAPER":
            paper_trades.append(review)
        elif review["ref_type"] == "SHADOW_CANDIDATE":
            shadow_candidates.append(review)

    return {
        "paper_trades": paper_trades,
        "shadow_candidates": shadow_candidates,
        "summary": {
            "PAPER": _summarize_reviews(paper_trades),
            "SHADOW": _summarize_reviews(shadow_candidates),
        },
    }
