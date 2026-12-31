"""Main Brain dynamic strategy configuration and shared-risk allocation engine (v2).

Main Brain is the dynamic strategy configuration and central shared-risk allocation
decision-maker. Strategy risk figures are ceilings within ONE shared portfolio risk
budget — never additive capital allocations.

Hard safety invariants (NEVER weakened):
- REAL_ORDERS_PERMITTED remains False, live_execution_enabled remains false, Upstox
  read-only, manual execution boundary, Investor Gate, all 5 specialist approvals,
  independent deterministic Risk Guardian, session checks, and Emergency Stop stay intact.
- Main Brain CANNOT silently authorize any strategy (`authorized` changes always
  require explicit human approval via `approve_proposal`).
- `multibagger` is ALWAYS `research_only=True`, `authorized=False`, and `₹0` order risk;
  research ideas are never sent to the entry or order path.
- Strict asymmetry: negative OOS expectancy blocks risk increases and recommends
  temporary suspension (<= -0.20R or n >= 30 & <= -0.15R); short-term profits (OOS n < 30)
  NEVER relax risk limits, stops, min_score, or min_reward_risk.
- Confidence is calibrated strictly from historical recommendation/prediction accuracy,
  never self-reported LLM confidence.
- `SCHEMA_VERSION` stays 18; `main_brain_proposals` is created idempotently via
  `CREATE TABLE IF NOT EXISTS` for clean rollback compatibility.
"""
from __future__ import annotations

import json
import sqlite3
from math import isfinite
from time import time
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from backend import daily_loss, strategy_book
from backend.cash_equity_costs import Charges, paper_charges, stored_terms
from backend.learning.accountability import _infer_hit_binary, _is_abstain_row, compute_strategy_performance
from backend.learning.provenance import is_excluded_source, normalize_data_source
from backend.lifecycle import active as open_session, day_key, paise, settings_of
from backend.position_sizing import compute_dynamic_position_size
from backend.shortlist_types import HORIZONS
from backend.strategy_arbitration import arbitrate_same_symbol, rank_competing_opportunities
from backend.strategy_book import (
    Strategy,
    StrategyBook,
    canonical_horizon,
    display_name,
)
from backend.strategy_engines import evaluate_symbol_across_strategies

CONTROL_KEY = "main_brain_control"
BASELINE_EQUITY_RUPEES = 10_000
OOS_MIN_SAMPLE_FOR_RELAXATION = 30
HARD_MAX_TRADE_RISK_RUPEES = 250
HARD_MAX_AUTONOMOUS_POSITIONS = 3
MIN_CASH_FOR_NEW_ENTRY_RUPEES = 500
DEFAULT_STOP_GAP_BUFFER_PCT = 15.0
CLUSTER_CORRELATION_PENALTY_FACTOR = 0.35  # reflects pairwise rho ~= 0.70 within same sector
CLUSTER_SIZE_HAIRCUT = 0.65
MULTI_HORIZON_STRATEGIES = frozenset({"swing", "short_term", "long_term"})

ControlMode = Literal["main_brain_managed", "manual_override"]

SCHEMA = """CREATE TABLE IF NOT EXISTS main_brain_proposals (
  proposal_id TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  control_mode TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('PENDING_APPROVAL','APPLIED_SAFE_TIGHTENING','APPROVED','REJECTED','SUPERSEDED')),
  confidence REAL NOT NULL,
  explanation TEXT NOT NULL,
  inputs_json TEXT NOT NULL,
  current_config_json TEXT NOT NULL,
  recommended_config_json TEXT NOT NULL,
  auth_changes_json TEXT NOT NULL,
  safety_clamps_json TEXT NOT NULL,
  decided_at INTEGER,
  decision_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_main_brain_proposals_created ON main_brain_proposals(created_at DESC);"""

REGIME_FACTORS: dict[str, float] = {
    "TRENDING_BULL": 1.00,
    "NORMAL": 0.95,
    "VOLATILE_BULL": 0.75,
    "QUIET_CHOP": 0.65,
    "TRENDING_BEAR": 0.50,
    "BROAD_DECLINE": 0.45,
    "HIGH_VOL_STRESS": 0.35,
}

# Starting safety anchor parameters calibrated around ~Rs 10,000 equity (NOT fixed capital quotas).
# `capital_rupees` is ALWAYS None; `multibagger` is ALWAYS ₹0 order risk and research-only.
BASELINE_ANCHORS: dict[str, dict[str, Any]] = {
    "intraday": {
        "risk_per_trade_pct": 0.50,
        "max_positions": 1,
        "min_score": 65,
        "min_reward_risk": 1.5,
        "stop_pct": 2.0,
        "target_pct": 4.5,
        "min_hold_days": 0,
        "max_hold_days": 0,
        "entry_cutoff_hhmm": "14:00",
        "eval_interval_seconds": 60,
        "stop_policy": "fixed_pct",
        "exit_policy": "same_day_square_off",
        "max_position_exposure_pct": 15.0,
        "max_portfolio_exposure_pct": 45.0,
        "min_confidence": 0.65,
        "research_only": False,
    },
    "swing": {
        "risk_per_trade_pct": 1.00,
        "max_positions": 2,
        "min_score": 65,
        "min_reward_risk": 1.6,
        "stop_pct": 5.0,
        "target_pct": 10.0,
        "min_hold_days": 1,
        "max_hold_days": 30,
        "entry_cutoff_hhmm": "15:00",
        "eval_interval_seconds": 300,
        "stop_policy": "trailing",
        "exit_policy": "trailing_stop",
        "max_position_exposure_pct": 20.0,
        "max_portfolio_exposure_pct": 60.0,
        "min_confidence": 0.60,
        "research_only": False,
    },
    "short_term": {
        "risk_per_trade_pct": 1.00,
        "max_positions": 2,
        "min_score": 68,
        "min_reward_risk": 1.8,
        "stop_pct": 8.0,
        "target_pct": 16.0,
        "min_hold_days": 30,
        "max_hold_days": 365,
        "entry_cutoff_hhmm": None,
        "eval_interval_seconds": 3600,
        "stop_policy": "structure",
        "exit_policy": "multi_week_thesis",
        "max_position_exposure_pct": 20.0,
        "max_portfolio_exposure_pct": 70.0,
        "min_confidence": 0.60,
        "research_only": False,
    },
    "long_term": {
        "risk_per_trade_pct": 1.00,
        "max_positions": 1,
        "min_score": 72,
        "min_reward_risk": 2.0,
        "stop_pct": 12.0,
        "target_pct": 30.0,
        "min_hold_days": 365,
        "max_hold_days": 1095,
        "entry_cutoff_hhmm": None,
        "eval_interval_seconds": 86400,
        "stop_policy": "thesis",
        "exit_policy": "thesis_based",
        "max_position_exposure_pct": 25.0,
        "max_portfolio_exposure_pct": 80.0,
        "min_confidence": 0.65,
        "research_only": False,
    },
    "multibagger": {
        "risk_per_trade_pct": 0.0,
        "max_positions": 0,
        "min_score": 75,
        "min_reward_risk": 2.5,
        "stop_pct": 15.0,
        "target_pct": 45.0,
        "min_hold_days": 1095,
        "max_hold_days": 3650,
        "entry_cutoff_hhmm": None,
        "eval_interval_seconds": 86400,
        "stop_policy": "thesis",
        "exit_policy": "research_only",
        "max_position_exposure_pct": 10.0,
        "max_portfolio_exposure_pct": 25.0,
        "min_confidence": 0.70,
        "research_only": True,
    },
}


def ensure_main_brain_schema(conn: sqlite3.Connection) -> None:
    """Idempotently ensure additive main_brain_proposals table exists."""
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)


def _finite_float(val: Any, default: float) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and isfinite(val):
        return float(val)
    return default


def _safe_json(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _with_gap_buffer(base_risk_paise: int, stop_gap_buffer_pct: float) -> int:
    if base_risk_paise <= 0:
        return 0
    return int(round(base_risk_paise * (1.0 + max(0.0, stop_gap_buffer_pct) / 100.0)))


def _lookup_sector_map(conn: sqlite3.Connection) -> dict[str, str]:
    """Map uppercase symbol -> sector using market_instruments + instrument_sectors if present."""
    out: dict[str, str] = {}
    try:
        rows = conn.execute(
            """SELECT UPPER(m.symbol), UPPER(s.sector)
               FROM market_instruments m
               JOIN instrument_sectors s ON s.instrument_key = m.instrument_key
               WHERE m.active = 1 AND s.sector IS NOT NULL AND s.sector != ''"""
        ).fetchall()
        for sym, sec in rows:
            if sym and sec and sym not in out:
                out[str(sym)] = str(sec)
    except sqlite3.OperationalError:
        pass
    return out


def detect_overlapping_exposure(
    open_positions: list[dict[str, Any]],
    proposed_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Detect same-symbol overlaps and same-sector clusters across Swing, Positional & Long-term.

    Avoids treating correlated positions as independent risks by computing a cluster penalty
    (`CLUSTER_CORRELATION_PENALTY_FACTOR * overlapping_risk`) for 2+ correlated positions.
    """
    all_items: list[dict[str, Any]] = []
    for p in open_positions or []:
        all_items.append({
            "symbol": str(p.get("symbol") or "").upper(),
            "horizon": canonical_horizon(p.get("horizon") or "unknown"),
            "sector": str(p.get("sector") or "UNKNOWN").upper(),
            "risk_paise": max(0, int(p.get("risk_paise") or 0)),
            "cost_paise": max(0, int(p.get("cost_paise") or 0)),
            "source": "open",
        })
    for p in proposed_entries or []:
        all_items.append({
            "symbol": str(p.get("symbol") or "").upper(),
            "horizon": canonical_horizon(p.get("horizon") or "unknown"),
            "sector": str(p.get("sector") or "UNKNOWN").upper(),
            "risk_paise": max(0, int(p.get("risk_paise") or 0)),
            "cost_paise": max(0, int(p.get("cost_paise") or 0)),
            "source": "proposed",
        })

    by_symbol: dict[str, list[dict[str, Any]]] = {}
    by_sector: dict[str, list[dict[str, Any]]] = {}
    for item in all_items:
        if item["symbol"]:
            by_symbol.setdefault(item["symbol"], []).append(item)
        if item["sector"] and item["sector"] != "UNKNOWN":
            by_sector.setdefault(item["sector"], []).append(item)

    overlapping_symbols: list[dict[str, Any]] = []
    for sym, items in sorted(by_symbol.items()):
        horizons = sorted({i["horizon"] for i in items})
        if len(items) > 1:
            overlapping_symbols.append({
                "symbol": sym,
                "horizons": horizons,
                "count": len(items),
                "total_risk_rupees": round(sum(i["risk_paise"] for i in items) / 100.0, 2),
                "cross_horizon": len(horizons) > 1,
            })

    sector_clusters: list[dict[str, Any]] = []
    multi_horizon_overlaps: list[dict[str, Any]] = []
    correlated_penalty_paise = 0
    warnings: list[str] = []

    for sec, items in sorted(by_sector.items()):
        if len(items) < 2:
            continue
        sorted_risks = sorted((i["risk_paise"] for i in items), reverse=True)
        overlap_risk_paise = sum(sorted_risks[1:])  # incremental correlated risk beyond largest leg
        penalty = int(round(overlap_risk_paise * CLUSTER_CORRELATION_PENALTY_FACTOR))
        correlated_penalty_paise += penalty
        horizons = sorted({i["horizon"] for i in items})
        mh_horizons = sorted(h for h in horizons if h in MULTI_HORIZON_STRATEGIES)
        entry = {
            "sector": sec,
            "symbols": sorted({i["symbol"] for i in items}),
            "horizons": horizons,
            "count": len(items),
            "combined_risk_rupees": round(sum(i["risk_paise"] for i in items) / 100.0, 2),
            "cluster_penalty_rupees": round(penalty / 100.0, 2),
        }
        sector_clusters.append(entry)
        if len(mh_horizons) >= 2:
            multi_horizon_overlaps.append({
                **entry,
                "multi_horizon_strategies": mh_horizons,
            })
            warnings.append(
                f"Correlated sector {sec} overlaps across {', '.join(display_name(h) for h in mh_horizons)} "
                f"({len(items)} positions; cluster penalty +Rs {penalty / 100.0:.2f})"
            )
        else:
            warnings.append(
                f"Correlated sector {sec} holds {len(items)} positions "
                f"(cluster penalty +Rs {penalty / 100.0:.2f})"
            )

    for ov in overlapping_symbols:
        if ov["cross_horizon"]:
            warnings.append(
                f"Symbol {ov['symbol']} overlaps across horizons: {', '.join(display_name(h) for h in ov['horizons'])}"
            )

    return {
        "overlapping_symbols": overlapping_symbols,
        "sector_clusters": sector_clusters,
        "multi_horizon_overlaps": multi_horizon_overlaps,
        "correlated_risk_penalty_paise": correlated_penalty_paise,
        "correlated_risk_penalty_rupees": round(correlated_penalty_paise / 100.0, 2),
        "warnings": warnings,
    }


def compute_calibrated_confidence(
    conn: sqlite3.Connection,
    inputs: dict[str, Any],
) -> dict[str, Any]:
    """Calibrate Main Brain confidence strictly from historical accuracy (never LLM self-report)."""
    pred_scored = 0
    pred_hits = 0
    probs: list[float] = []
    briers: list[float] = []
    try:
        rows = conn.execute(
            """SELECT direction, probability, abstain, realized_outcome, brier_score, scored_at, data_source
               FROM learning_agent_predictions
               WHERE scored_at IS NOT NULL"""
        ).fetchall()
        for r in rows:
            src = normalize_data_source(r[6])
            if is_excluded_source(src):
                continue
            row_d = {
                "direction": r[0],
                "probability": r[1],
                "abstain": r[2],
                "realized_outcome": r[3],
                "brier_score": r[4],
                "scored_at": r[5],
            }
            if _is_abstain_row(row_d):
                continue
            hit = _infer_hit_binary(row_d)
            if hit is not None:
                pred_scored += 1
                pred_hits += hit
            if r[1] is not None:
                probs.append(float(r[1]))
            if r[4] is not None:
                briers.append(float(r[4]))
    except sqlite3.OperationalError:
        pass

    pred_acc = (pred_hits / pred_scored) if pred_scored > 0 else None
    avg_prob = (sum(probs) / len(probs)) if probs else None
    avg_brier = (sum(briers) / len(briers)) if briers else None
    cal_gap = (avg_prob - pred_acc) if (avg_prob is not None and pred_acc is not None) else None

    # Aggregate OOS outcome stats across executable strategies
    perf_map = inputs.get("strategy_performance") or {}
    oos_n = 0
    oos_win_weighted = 0.0
    oos_exp_weighted = 0.0
    oos_exp_n = 0
    for hz in HORIZONS:
        if hz == "multibagger":
            continue
        hp = perf_map.get(hz) or {}
        n_h = int(hp.get("sample_count") or 0)
        if n_h > 0:
            oos_n += n_h
            if hp.get("win_rate") is not None:
                oos_win_weighted += float(hp["win_rate"]) * n_h
            if hp.get("expectancy") is not None:
                oos_exp_weighted += float(hp["expectancy"]) * n_h
                oos_exp_n += n_h

    oos_win_rate = (oos_win_weighted / oos_n) if oos_n > 0 else None
    oos_expectancy = (oos_exp_weighted / oos_exp_n) if oos_exp_n > 0 else None

    prior = 0.50
    source = "PRIOR_ONLY"
    sample_size = 0
    empirical_score = prior
    calibration_status = "INSUFFICIENT_SAMPLE"

    if pred_scored >= 20:
        source = "RESOLVED_PREDICTIONS"
        sample_size = pred_scored
        brier_term = (1.0 - min(1.0, avg_brier)) if avg_brier is not None else 0.50
        gap_penalty = abs(cal_gap) * 0.5 if cal_gap is not None else 0.0
        empirical_score = max(0.05, min(0.95, 0.60 * float(pred_acc) + 0.40 * brier_term - gap_penalty))
        calibration_status = "CALIBRATED" if pred_scored >= 50 else "EARLY_CALIBRATION"
    elif oos_n >= 20 and oos_win_rate is not None:
        source = "OOS_OUTCOMES"
        sample_size = oos_n
        exp_adj = max(-0.20, min(0.20, float(oos_expectancy) * 0.25)) if oos_expectancy is not None else 0.0
        empirical_score = max(0.05, min(0.95, float(oos_win_rate) + exp_adj))
        calibration_status = "CALIBRATED_OUTCOMES" if oos_n >= 50 else "EARLY_CALIBRATION"

    # Bayesian shrinkage toward conservative prior so small samples stay humble
    weight = sample_size / (sample_size + 100.0) if sample_size > 0 else 0.0
    calibrated = prior * (1.0 - weight) + empirical_score * weight

    # Negative OOS expectancy hard cap: never report high confidence when edge is negative
    if oos_n >= 15 and oos_expectancy is not None and oos_expectancy < 0.0:
        calibrated = min(calibrated, 0.45)
        calibration_status = "DEGRADED_NEGATIVE_EDGE"

    freshness = str(inputs.get("evidence_freshness") or "FRESH").upper()
    if freshness == "AGING":
        calibrated = min(calibrated, calibrated * 0.85)
    elif freshness in ("STALE", "MISSING"):
        calibrated = min(calibrated, 0.25)
        calibration_status = "STALE_EVIDENCE"

    if int(inputs.get("equity_paise") or 0) <= 0:
        calibrated = 0.10

    final_conf = round(max(0.05, min(0.95, calibrated)), 3)
    return {
        "calibrated_confidence": final_conf,
        "calibration_status": calibration_status,
        "source": source,
        "sample_size": sample_size,
        "empirical_accuracy": round(float(pred_acc), 4) if pred_acc is not None else None,
        "avg_brier": round(float(avg_brier), 4) if avg_brier is not None else None,
        "calibration_gap": round(float(cal_gap), 4) if cal_gap is not None else None,
        "oos_sample_size": oos_n,
        "oos_win_rate": round(float(oos_win_rate), 4) if oos_win_rate is not None else None,
        "oos_expectancy": round(float(oos_expectancy), 4) if oos_expectancy is not None else None,
        "shrinkage_weight": round(weight, 4),
        "llm_self_report_used": False,
        "formula_summary": (
            f"source={source}, n={sample_size}, w={weight:.3f}, prior=0.50, "
            f"empirical={empirical_score:.3f}, oos_E={oos_expectancy if oos_expectancy is not None else 'n/a'}, "
            f"freshness={freshness} -> {final_conf:.3f}"
        ),
    }


def get_control_state(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (CONTROL_KEY,)).fetchone()
    if not row:
        return {
            "mode": "main_brain_managed",
            "updated_at": None,
            "last_proposal_id": None,
            "updated_by": "default",
        }
    parsed = _safe_json(row[0], {})
    mode = parsed.get("mode") if parsed.get("mode") in ("main_brain_managed", "manual_override") else "main_brain_managed"
    return {
        "mode": mode,
        "updated_at": parsed.get("updated_at"),
        "last_proposal_id": parsed.get("last_proposal_id"),
        "updated_by": parsed.get("updated_by") or "operator",
    }


def set_control_mode(store, mode: ControlMode, *, reason: str = "operator", last_proposal_id: str | None = None) -> dict[str, Any]:
    if mode not in ("main_brain_managed", "manual_override"):
        raise ValueError(f"Unsupported control mode: {mode}")
    now = int(time())
    with store.connect() as conn:
        current = get_control_state(conn)
        state = {
            "mode": mode,
            "updated_at": now,
            "last_proposal_id": last_proposal_id if last_proposal_id is not None else current.get("last_proposal_id"),
            "updated_by": reason[:64],
        }
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (CONTROL_KEY, json.dumps(state)))
        store.audit("main_brain_mode_changed", state, conn)
    return state


def collect_main_brain_inputs(
    conn: sqlite3.Connection,
    *,
    market_regime: str | None = None,
    volatility_pct: float | None = None,
    atr_pct: float | None = None,
    spread_bps: float | None = None,
    liquidity_score: float | None = None,
    specialist_assessments: dict[str, Any] | None = None,
    evidence_freshness: str | None = None,
    daily_loss_limit_rupees: float | None = None,
    stop_gap_buffer_pct: float = DEFAULT_STOP_GAP_BUFFER_PCT,
    now: int | None = None,
) -> dict[str, Any]:
    """Gather live portfolio, open/pending stop-gap risk, correlation, regime, performance & learning inputs."""
    ts = int(time()) if now is None else int(now)
    day = day_key(ts)
    gap_pct = max(0.0, min(50.0, float(stop_gap_buffer_pct)))

    cash_row = conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()
    cash_paise = paise(cash_row[0]) if cash_row and cash_row[0] is not None else 0

    sector_map = _lookup_sector_map(conn)
    strat_book = strategy_book.load(conn)

    # Open positions (includes partial fills where qty > 0) with exact stop-gap risk accounting
    pos_rows = conn.execute(
        """SELECT p.symbol, p.quantity, p.cost_paise, s.horizon, m.stop
           FROM positions p
           LEFT JOIN paper_position_strategy s ON s.symbol = p.symbol
           LEFT JOIN managed_positions m ON m.symbol = p.symbol"""
    ).fetchall()
    open_positions: list[dict[str, Any]] = []
    committed_paise = 0
    open_risk_base_paise = 0
    for r in pos_rows:
        sym = str(r[0]).upper()
        qty = int(r[1] or 0)
        cost = int(r[2] or 0)
        hz = canonical_horizon(r[3]) if r[3] else "intraday"
        stop_val = r[4]
        committed_paise += cost
        if stop_val is not None and qty > 0 and float(stop_val) > 0:
            stop_p = paise(stop_val)
            base_risk = max(0, cost - qty * stop_p)
            stop_source = "managed_stop"
        else:
            fallback_pct = float(strat_book.strategies.get(hz, Strategy()).stop_pct)
            base_risk = int(round(cost * (fallback_pct / 100.0)))
            stop_source = f"fallback_stop_pct:{fallback_pct:.1f}%"
        stressed_risk = _with_gap_buffer(base_risk, gap_pct)
        open_risk_base_paise += stressed_risk
        open_positions.append({
            "symbol": sym,
            "quantity": qty,
            "cost_paise": cost,
            "horizon": hz,
            "sector": sector_map.get(sym, "UNKNOWN"),
            "stop": float(stop_val) if stop_val is not None else None,
            "base_risk_paise": base_risk,
            "risk_paise": stressed_risk,
            "stop_source": stop_source,
        })

    # Pending order risk (PENDING & PARTIALLY_FILLED BUY orders + pending rotations)
    pending_orders: list[dict[str, Any]] = []
    pending_order_risk_paise = 0
    reserved_paise = 0
    try:
        rows = conn.execute(
            """SELECT id, symbol, side, quantity, filled_quantity, remaining_quantity,
                      limit_price_paise, trigger_price_paise, stop_paise, reserved_paise, state
               FROM paper_pending_orders
               WHERE state IN ('PENDING', 'PARTIALLY_FILLED') AND side = 'BUY'"""
        ).fetchall()
        for r in rows:
            sym = str(r[1]).upper()
            rem_qty = max(0, int(r[5] or 0))
            lim_p = int(r[6] or 0) or int(r[7] or 0)
            stop_p = int(r[8] or 0) if r[8] is not None else 0
            res_p = max(0, int(r[9] or 0))
            reserved_paise += res_p
            if rem_qty > 0 and lim_p > 0:
                if 0 < stop_p < lim_p:
                    base_r = (lim_p - stop_p) * rem_qty
                    src = "order_stop"
                else:
                    base_r = int(round(lim_p * rem_qty * 0.05))
                    src = "fallback_5pct"
            else:
                base_r = int(round(res_p * 0.05))
                src = "reserved_fallback_5pct"
            stressed = _with_gap_buffer(base_r, gap_pct)
            pending_order_risk_paise += stressed
            pending_orders.append({
                "id": r[0],
                "symbol": sym,
                "state": r[10],
                "filled_quantity": int(r[4] or 0),
                "remaining_quantity": rem_qty,
                "reserved_paise": res_p,
                "base_risk_paise": base_r,
                "risk_paise": stressed,
                "stop_source": src,
                "sector": sector_map.get(sym, "UNKNOWN"),
            })
    except sqlite3.OperationalError:
        pass

    try:
        rows = conn.execute(
            """SELECT id, replacement_symbol, capital_sleeve, reserved_paise, status
               FROM paper_rotations
               WHERE status IN ('EXIT_RESERVED', 'PROCEEDS_RESERVED')"""
        ).fetchall()
        for r in rows:
            res_p = max(0, int(r[3] or 0))
            reserved_paise += res_p
            if res_p > 0:
                hz = canonical_horizon(r[2] or "intraday")
                fb_pct = float(strat_book.strategies.get(hz, Strategy()).stop_pct)
                base_r = int(round(res_p * (fb_pct / 100.0)))
                stressed = _with_gap_buffer(base_r, gap_pct)
                pending_order_risk_paise += stressed
                pending_orders.append({
                    "id": f"rot:{r[0]}",
                    "symbol": str(r[1]).upper(),
                    "state": r[4],
                    "filled_quantity": 0,
                    "remaining_quantity": 0,
                    "reserved_paise": res_p,
                    "base_risk_paise": base_r,
                    "risk_paise": stressed,
                    "stop_source": f"rotation_fallback:{fb_pct:.1f}%",
                    "sector": sector_map.get(str(r[1]).upper(), "UNKNOWN"),
                })
    except sqlite3.OperationalError:
        pass

    # Detect overlapping & correlated exposures across Swing, Positional, Long-term
    correlation_report = detect_overlapping_exposure(open_positions)
    allocated_risk_paise = open_risk_base_paise + correlation_report["correlated_risk_penalty_paise"]

    equity_paise = max(0, cash_paise + committed_paise)
    available_cash_paise = max(0, cash_paise - reserved_paise)

    # Daily P&L & loss limit headroom
    session = open_session(conn)
    if daily_loss_limit_rupees is None:
        if session is not None:
            try:
                daily_loss_limit_rupees = float(settings_of(session).max_daily_loss_rupees)
            except Exception:
                daily_loss_limit_rupees = 500.0
        else:
            daily_loss_limit_rupees = 500.0
    daily_loss_limit_paise = max(0, int(round(daily_loss_limit_rupees * 100)))

    try:
        pnl = daily_loss.daily_pnl(conn, "paper", day, None)
        realized_paise = int(pnl.get("realized") or 0)
        unrealized_paise = int(pnl.get("unrealized") or 0)
        total_day_pnl_paise = int(pnl.get("total") or 0)
    except Exception:
        realized_paise = unrealized_paise = total_day_pnl_paise = 0

    daily_headroom_paise = max(0, daily_loss_limit_paise + min(total_day_pnl_paise, 0))
    drawdown_pct = round(abs(min(0, total_day_pnl_paise)) / max(1, equity_paise) * 100.0, 2) if equity_paise > 0 else 0.0

    # Strategy-specific out-of-sample performance (strictly excludes synthetic/demo rows)
    perf = compute_strategy_performance(conn)

    # Validated/active non-expired advisory lessons
    active_lessons: list[dict[str, Any]] = []
    try:
        rows = conn.execute(
            """SELECT id, horizon, pattern_key, lesson_text, state, expires_at
               FROM learning_lessons
               WHERE state IN ('VALIDATED', 'ACTIVE') AND expires_at > ?
               ORDER BY id DESC LIMIT 20""",
            (ts,),
        ).fetchall()
        for r in rows:
            active_lessons.append({
                "id": r[0],
                "horizon": canonical_horizon(r[1]) if r[1] else None,
                "pattern_key": r[2],
                "lesson_text": r[3],
                "state": r[4],
                "expires_at": r[5],
            })
    except sqlite3.OperationalError:
        pass

    # Active cautionary auto-controls
    active_controls: list[dict[str, Any]] = []
    try:
        rows = conn.execute(
            """SELECT id, control_type, target_scope, multiplier, reason, expires_at
               FROM learning_controls
               WHERE active = 1 AND (expires_at IS NULL OR expires_at > ?)""",
            (ts,),
        ).fetchall()
        for r in rows:
            active_controls.append({
                "id": r[0],
                "control_type": r[1],
                "target_scope": r[2],
                "multiplier": r[3],
                "reason": r[4],
                "expires_at": r[5],
            })
    except sqlite3.OperationalError:
        pass

    # Market regime fallback from discovery_visits if not explicitly passed
    detected_regime = (market_regime or "").strip().upper()
    if not detected_regime:
        try:
            row = conn.execute(
                "SELECT regime FROM discovery_visits WHERE regime IS NOT NULL AND regime != '' ORDER BY ts DESC LIMIT 1"
            ).fetchone()
            detected_regime = str(row[0]).strip().upper() if row and row[0] else "NORMAL"
        except sqlite3.OperationalError:
            detected_regime = "NORMAL"
    if detected_regime not in REGIME_FACTORS:
        detected_regime = "NORMAL"

    estop_row = conn.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()
    emergency_stop = bool(estop_row and str(estop_row[0]).lower() == "true")

    from backend.learning.distributed_learning import build_main_brain_learning_handoff
    learning_handoff = build_main_brain_learning_handoff(conn, now_ts=ts)

    base_inputs: dict[str, Any] = {
        "timestamp": ts,
        "trading_day": day,
        "cash_paise": cash_paise,
        "reserved_paise": reserved_paise,
        "available_cash_paise": available_cash_paise,
        "committed_paise": committed_paise,
        "equity_paise": equity_paise,
        "open_positions": open_positions,
        "open_position_count": len(open_positions),
        "pending_orders": pending_orders,
        "open_risk_base_paise": open_risk_base_paise,
        "allocated_risk_paise": allocated_risk_paise,
        "pending_order_risk_paise": pending_order_risk_paise,
        "stop_gap_buffer_pct": gap_pct,
        "correlation_report": correlation_report,
        "daily_realized_pnl_paise": realized_paise,
        "daily_unrealized_pnl_paise": unrealized_paise,
        "daily_total_pnl_paise": total_day_pnl_paise,
        "daily_loss_limit_paise": daily_loss_limit_paise,
        "daily_loss_headroom_paise": daily_headroom_paise,
        "drawdown_pct": drawdown_pct,
        "market_regime": detected_regime,
        "volatility_pct": _finite_float(volatility_pct, 1.5),
        "atr_pct": _finite_float(atr_pct, 2.0),
        "spread_bps": _finite_float(spread_bps, 8.0),
        "liquidity_score": max(0.0, min(1.0, _finite_float(liquidity_score, 0.8))),
        "specialist_assessments": dict(specialist_assessments or {}),
        "evidence_freshness": (evidence_freshness or "FRESH").upper(),
        "strategy_performance": perf["strategies"],
        "active_lessons": active_lessons,
        "active_controls": active_controls,
        "emergency_stop": emergency_stop,
        "has_active_session": session is not None,
        "learning_handoff": learning_handoff,
    }
    base_inputs["confidence_calibration"] = compute_calibrated_confidence(conn, base_inputs)
    return base_inputs


def _evaluate_controls_multiplier(
    controls: list[dict[str, Any]],
    horizon: str,
) -> tuple[float, bool, list[str]]:
    """Apply asymmetric cautionary controls (only ever tightens)."""
    mult = 1.0
    blocked_by_control = False
    notes: list[str] = []
    for ctrl in controls:
        scope = str(ctrl.get("target_scope") or "").lower()
        matches = scope in ("", "global", "all", horizon) or (
            horizon == "short_term" and scope == "positional"
        )
        if not matches:
            continue
        ctype = str(ctrl.get("control_type") or "").upper()
        if ctype in ("COOLDOWN", "DOWNGRADE_TO_MONITOR"):
            blocked_by_control = True
            notes.append(f"{ctype} active ({ctrl.get('reason') or 'learning control'})")
        elif ctype == "REGIME_SIZE_CAP":
            raw_m = ctrl.get("multiplier")
            if isinstance(raw_m, (int, float)) and not isinstance(raw_m, bool) and 0.0 < float(raw_m) <= 1.0:
                mult = min(mult, float(raw_m))
                notes.append(f"REGIME_SIZE_CAP x{float(raw_m):.2f}")
    return mult, blocked_by_control, notes


def compute_recommendation(
    inputs: dict[str, Any],
    current_book: StrategyBook,
    *,
    proposed_entries_risk_paise: int = 0,
) -> dict[str, Any]:
    """Deterministically compute Main Brain's dynamic strategy configuration & shared risk ledger.

    - Strategy risk figures are ceilings within ONE shared risk budget — never additive.
    - Negative OOS expectancy blocks risk increases and recommends suspension when
      expectancy <= -0.20R (or n >= 30 and <= -0.15R).
    - Multibagger is ALWAYS research_only=True, authorized=False, and ₹0 order risk.
    - Confidence comes strictly from historical calibration (never self-reported LLM scores).
    """
    equity_rupees = inputs["equity_paise"] / 100.0
    available_cash_rupees = inputs["available_cash_paise"] / 100.0
    daily_limit_rupees = max(1.0, inputs["daily_loss_limit_paise"] / 100.0)
    daily_headroom_rupees = inputs["daily_loss_headroom_paise"] / 100.0
    allocated_risk_paise = max(0, int(inputs.get("allocated_risk_paise") or 0))
    pending_risk_paise = max(0, int(inputs.get("pending_order_risk_paise") or 0))
    proposed_risk_paise = max(0, int(proposed_entries_risk_paise))
    gap_pct = float(inputs.get("stop_gap_buffer_pct") if inputs.get("stop_gap_buffer_pct") is not None else DEFAULT_STOP_GAP_BUFFER_PCT)
    corr_report = inputs.get("correlation_report") or detect_overlapping_exposure(inputs.get("open_positions") or [])

    regime = str(inputs.get("market_regime") or "NORMAL").upper()
    regime_mult = REGIME_FACTORS.get(regime, 0.95)
    atr_pct = float(inputs.get("atr_pct") or 2.0)
    spread_bps = float(inputs.get("spread_bps") or 8.0)
    liquidity_score = float(inputs.get("liquidity_score") or 0.8)
    freshness = str(inputs.get("evidence_freshness") or "FRESH").upper()
    emergency_stop = bool(inputs.get("emergency_stop"))
    perf_map = inputs.get("strategy_performance") or {}
    controls = inputs.get("active_controls") or []
    lessons = inputs.get("active_lessons") or []
    specialist_info = inputs.get("specialist_assessments") or {}

    # Volatility / ATR tightening
    atr_mult = max(0.35, min(1.0, 3.0 / atr_pct)) if atr_pct > 3.0 else 1.0
    # Spread / Liquidity tightening
    spread_mult = max(0.40, min(1.0, 25.0 / spread_bps)) if spread_bps > 25.0 else 1.0
    liq_mult = 0.65 if liquidity_score < 0.5 else 1.0
    # Drawdown / Daily loss tightening
    headroom_ratio = max(0.0, min(1.0, daily_headroom_rupees / daily_limit_rupees))
    dd_mult = 1.0 if headroom_ratio >= 0.5 else max(0.0, headroom_ratio * 2.0)

    safety_clamps: list[str] = []
    if atr_pct > 3.0:
        safety_clamps.append(f"ATR_TIGHTENING (atr={atr_pct:.2f}% -> x{atr_mult:.2f})")
    if spread_bps > 25.0:
        safety_clamps.append(f"WIDE_SPREAD_TIGHTENING (spread={spread_bps:.1f}bps -> x{spread_mult:.2f})")
    if liquidity_score < 0.5:
        safety_clamps.append(f"LOW_LIQUIDITY_TIGHTENING (liq={liquidity_score:.2f} -> x{liq_mult:.2f})")
    if headroom_ratio < 0.5:
        safety_clamps.append(f"DAILY_LOSS_HEADROOM_TIGHTENING ({headroom_ratio * 100:.0f}% left -> x{dd_mult:.2f})")
    if emergency_stop:
        safety_clamps.append("EMERGENCY_STOP_ACTIVE")
    if available_cash_rupees < MIN_CASH_FOR_NEW_ENTRY_RUPEES:
        safety_clamps.append(f"INSUFFICIENT_AVAILABLE_CASH (Rs {available_cash_rupees:.2f} < Rs {MIN_CASH_FOR_NEW_ENTRY_RUPEES})")
    if freshness in ("STALE", "MISSING"):
        safety_clamps.append(f"STALE_OR_MISSING_EVIDENCE ({freshness})")
    for w in corr_report.get("warnings") or []:
        safety_clamps.append(f"CORRELATION_OVERLAP: {w}")

    # Shared dynamic portfolio risk budget
    shared_mult = round(regime_mult * atr_mult * spread_mult * liq_mult * dd_mult, 4)
    shared_portfolio_risk_pct = round(max(0.0, min(2.0, 2.0 * shared_mult)), 3)
    raw_equity_budget_paise = int(round(inputs["equity_paise"] * (shared_portfolio_risk_pct / 100.0)))
    shared_budget_paise = min(int(inputs["daily_loss_headroom_paise"]), raw_equity_budget_paise)
    remaining_risk_paise = max(0, shared_budget_paise - allocated_risk_paise - pending_risk_paise)
    risk_after_proposed_paise = allocated_risk_paise + pending_risk_paise + proposed_risk_paise
    remaining_after_proposed_paise = max(0, shared_budget_paise - risk_after_proposed_paise)

    if remaining_risk_paise <= 0 and shared_budget_paise >= 0:
        safety_clamps.append(
            f"SHARED_RISK_BUDGET_EXHAUSTED (allocated=Rs {allocated_risk_paise / 100:.2f} + "
            f"pending=Rs {pending_risk_paise / 100:.2f} >= budget=Rs {shared_budget_paise / 100:.2f})"
        )

    # Calibrated confidence (strictly from historical accuracy, never LLM self-report)
    cal = inputs.get("confidence_calibration")
    if not isinstance(cal, dict):
        cal = {
            "calibrated_confidence": 0.45 if any(
                int((perf_map.get(h) or {}).get("sample_count") or 0) >= 15
                and (perf_map.get(h) or {}).get("expectancy") is not None
                and float((perf_map.get(h) or {}).get("expectancy")) < 0
                for h in HORIZONS if h != "multibagger"
            ) else 0.50,
            "calibration_status": "INSUFFICIENT_SAMPLE",
            "source": "FALLBACK_PRIOR",
            "sample_size": 0,
            "empirical_accuracy": None,
            "avg_brier": None,
            "calibration_gap": None,
            "oos_sample_size": 0,
            "oos_win_rate": None,
            "oos_expectancy": None,
            "shrinkage_weight": 0.0,
            "llm_self_report_used": False,
            "formula_summary": "fallback prior 0.50 (no calibration data attached)",
        }
    confidence = float(cal["calibrated_confidence"])

    recommended_strategies: dict[str, dict[str, Any]] = {}
    auth_changes: list[dict[str, Any]] = []
    strategy_explanations: dict[str, str] = {}
    calculation_breakdown: dict[str, dict[str, Any]] = {}
    per_strategy_max_risk_rupees: dict[str, int] = {}
    any_loosening = False

    for hz in HORIZONS:
        anchor = dict(BASELINE_ANCHORS[hz])
        cur = current_book.strategies[hz]
        hz_perf = perf_map.get(hz) or {}
        n_oos = int(hz_perf.get("sample_count") or 0)
        expectancy = float(hz_perf["expectancy"]) if hz_perf.get("expectancy") is not None else None
        win_rate = hz_perf.get("win_rate")
        hz_lessons = [ls for ls in lessons if ls.get("horizon") in (None, hz)]
        ctrl_mult, ctrl_blocked, ctrl_notes = _evaluate_controls_multiplier(controls, hz)

        if hz == "multibagger":
            rec_cfg = Strategy(
                authorized=False,
                capital_rupees=None,
                max_positions=0,
                max_trade_risk_rupees=0,
                min_hold_days=anchor["min_hold_days"],
                max_hold_days=anchor["max_hold_days"],
                min_score=anchor["min_score"],
                min_reward_risk=anchor["min_reward_risk"],
                stop_pct=anchor["stop_pct"],
                target_pct=anchor["target_pct"],
                risk_per_trade_pct=0.0,
                max_position_exposure_pct=anchor["max_position_exposure_pct"],
                max_portfolio_exposure_pct=anchor["max_portfolio_exposure_pct"],
                min_confidence=anchor["min_confidence"],
                entry_cutoff_hhmm=None,
                max_quote_age_seconds=cur.max_quote_age_seconds,
                max_fundamental_age_days=cur.max_fundamental_age_days,
                eval_interval_seconds=anchor["eval_interval_seconds"],
                stop_policy="thesis",
                exit_policy="research_only",
                research_only=True,
                indicator_requirements=dict(cur.indicator_requirements),
                fundamental_requirements=dict(cur.fundamental_requirements),
                entry_rules=dict(cur.entry_rules),
                exit_rules=dict(cur.exit_rules),
            )
            recommended_strategies[hz] = rec_cfg.model_dump()
            per_strategy_max_risk_rupees[hz] = 0
            strategy_explanations[hz] = "Research-only by policy: ₹0 order risk; never enters the order path"
            calculation_breakdown[hz] = {
                "research_only": True,
                "final_max_trade_risk_rupees": 0,
                "final_risk_per_trade_pct": 0.0,
                "formula": "research_only=True -> executable_order_risk=Rs 0 (isolated from trading budget)",
            }
            if cur.authorized:
                auth_changes.append({
                    "horizon": hz,
                    "display_name": display_name(hz),
                    "from": cur.authorized,
                    "to": False,
                    "reason": strategy_explanations[hz],
                })
            continue

        # Executable strategies: strict asymmetry & OOS expectancy gating
        if n_oos < OOS_MIN_SAMPLE_FOR_RELAXATION and expectancy is not None and expectancy > 0:
            safety_clamps.append(f"{hz.upper()}:OOS_SAMPLE_BELOW_{OOS_MIN_SAMPLE_FOR_RELAXATION}_NO_RELAXATION (n={n_oos})")

        neg_oos_cap_applied = False
        suspension_recommended = False
        perf_mult = 1.0
        if n_oos >= 15 and expectancy is not None and expectancy < 0.0:
            neg_oos_cap_applied = True
            safety_clamps.append(f"{hz.upper()}:NEGATIVE_OOS_NO_RISK_INCREASE (E={expectancy:.2f}R, n={n_oos})")
            if expectancy <= -0.20 or (n_oos >= 30 and expectancy <= -0.15):
                perf_mult = 0.50
                suspension_recommended = True
                safety_clamps.append(f"{hz.upper()}:NEGATIVE_OOS_SUSPENSION_RECOMMENDED (E={expectancy:.2f}R, n={n_oos})")
            else:
                perf_mult = 0.50
                safety_clamps.append(f"{hz.upper()}:NEGATIVE_EXPECTANCY_TIGHTENING (E={expectancy:.2f}R, n={n_oos})")
        elif n_oos >= 10 and expectancy is not None and expectancy < 0.0:
            perf_mult = 0.65
            safety_clamps.append(f"{hz.upper()}:NEGATIVE_EXPECTANCY_TIGHTENING (E={expectancy:.2f}R, n={n_oos})")

        combined_mult = round(max(0.0, min(1.0, shared_mult * ctrl_mult * perf_mult)), 4)
        base_risk_pct = float(anchor["risk_per_trade_pct"])
        eff_risk_pct = round(max(0.10, min(base_risk_pct, base_risk_pct * (combined_mult if combined_mult > 0 else 0.15))), 3)
        raw_rupee_risk = int(round(equity_rupees * (eff_risk_pct / 100.0)))
        hard_cap_applied = raw_rupee_risk > HARD_MAX_TRADE_RISK_RUPEES
        dyn_risk_rupees = max(1, min(HARD_MAX_TRADE_RISK_RUPEES, raw_rupee_risk))

        # Hard rule: negative OOS expectancy NEVER increases risk above current saved ceiling
        cur_risk_rs = cur.max_trade_risk_rupees if cur.max_trade_risk_rupees >= 1 else dyn_risk_rupees
        if neg_oos_cap_applied:
            cap_rs = max(1, cur_risk_rs // 2) if suspension_recommended else cur_risk_rs
            dyn_risk_rupees = max(1, min(dyn_risk_rupees, cap_rs))
            if suspension_recommended:
                eff_risk_pct = round(max(0.10, min(eff_risk_pct, cur.risk_per_trade_pct * 0.5)), 3)
            else:
                eff_risk_pct = round(max(0.10, min(eff_risk_pct, cur.risk_per_trade_pct)), 3)

        # Ceiling also cannot exceed the total shared risk budget when positive
        if shared_budget_paise > 0:
            shared_budget_rs = max(1, int(shared_budget_paise // 100))
            dyn_risk_rupees = min(dyn_risk_rupees, shared_budget_rs)

        # Always keep percentage strictly consistent with the final rupee ceiling at current equity
        # (eliminates mismatches such as ₹250 / 0.95% on ₹50,000 equity -> 0.50%).
        eff_risk_pct = round((dyn_risk_rupees / max(equity_rupees, 1.0)) * 100.0, 3)

        # Dynamic score & R:R tighten in choppy/volatile/illiquid/negative-OOS regimes
        score_bump = 0
        rr_bump = 0.0
        if regime in ("QUIET_CHOP", "TRENDING_BEAR", "BROAD_DECLINE", "HIGH_VOL_STRESS"):
            score_bump += 8
            rr_bump += 0.3
        if atr_pct > 3.0:
            score_bump += 5
            rr_bump += 0.2
        if spread_bps > 25.0 or liquidity_score < 0.5:
            score_bump += 5
            rr_bump += 0.2
        if suspension_recommended:
            score_bump += 10
            rr_bump += 0.4
        elif perf_mult < 1.0:
            score_bump += 8
            rr_bump += 0.3

        rec_min_score = min(95, int(anchor["min_score"] + score_bump))
        rec_min_rr = round(min(4.0, max(1.5, float(anchor["min_reward_risk"]) + rr_bump)), 2)

        # Dynamic concurrent positions within autonomous cap
        base_pos = int(anchor["max_positions"])
        if hz == "long_term" and equity_rupees >= 25_000 and regime_mult >= 0.75:
            base_pos = min(HARD_MAX_AUTONOMOUS_POSITIONS, 2)
        if equity_rupees >= 50_000 and hz in ("swing", "short_term", "long_term") and regime_mult >= 0.90:
            base_pos = min(HARD_MAX_AUTONOMOUS_POSITIONS, base_pos + 1)

        cannot_enter = (
            emergency_stop
            or daily_headroom_rupees <= 0
            or remaining_risk_paise <= 0
            or available_cash_rupees < MIN_CASH_FOR_NEW_ENTRY_RUPEES
            or freshness in ("STALE", "MISSING")
            or ctrl_blocked
        )
        if suspension_recommended:
            rec_max_pos = 0
            rec_auth = False
            reason_parts = [
                f"TEMPORARY SUSPENSION recommended: negative OOS expectancy {expectancy:.2f}R (n={n_oos}, win={win_rate})",
                f"Risk ceiling capped at Rs {dyn_risk_rupees} (<= current Rs {cur.max_trade_risk_rupees}); never increased until validated recovery",
                f"Tightened min_score={rec_min_score}, min_R:R={rec_min_rr:.2f}",
            ]
        elif cannot_enter:
            rec_max_pos = 0
            rec_auth = False
            why = []
            if emergency_stop:
                why.append("Emergency Stop active")
            if daily_headroom_rupees <= 0:
                why.append("daily loss headroom exhausted")
            if remaining_risk_paise <= 0:
                why.append("shared risk budget exhausted")
            if available_cash_rupees < MIN_CASH_FOR_NEW_ENTRY_RUPEES:
                why.append(f"available cash Rs {available_cash_rupees:.0f} below minimum")
            if freshness in ("STALE", "MISSING"):
                why.append(f"evidence {freshness}")
            if ctrl_blocked:
                why.extend(ctrl_notes)
            reason_parts = [f"Paused recommendation ({'; '.join(why)})"]
        elif hz == "intraday" and (regime in ("HIGH_VOL_STRESS", "BROAD_DECLINE") or spread_bps > 30 or liquidity_score < 0.45):
            rec_auth = False
            rec_max_pos = 0
            reason_parts = [f"Intraday unfavorable in {regime} (spread={spread_bps:.1f}bps, liq={liquidity_score:.2f})"]
        elif hz == "swing" and regime in ("HIGH_VOL_STRESS", "TRENDING_BEAR"):
            rec_auth = False
            rec_max_pos = 0
            reason_parts = [f"Swing entries paused during {regime}"]
        elif hz == "short_term" and regime == "HIGH_VOL_STRESS":
            rec_auth = False
            rec_max_pos = 0
            reason_parts = ["Positional entries paused during HIGH_VOL_STRESS"]
        else:
            rec_max_pos = max(1, min(HARD_MAX_AUTONOMOUS_POSITIONS, base_pos))
            if regime in ("BROAD_DECLINE", "TRENDING_BEAR", "QUIET_CHOP"):
                rec_max_pos = 1
            spec_block = bool((specialist_info.get(hz) or {}).get("blocked"))
            rec_auth = not spec_block
            reason_parts = [
                f"Ceiling Rs {dyn_risk_rupees} ({eff_risk_pct:.2f}% at Rs {equity_rupees:,.0f} equity, {regime} x{combined_mult:.2f})",
                f"min_score={rec_min_score}, min_R:R={rec_min_rr:.2f}, max_pos={rec_max_pos}",
            ]
            if n_oos > 0:
                reason_parts.append(f"OOS n={n_oos}, win={win_rate}, E={expectancy}")
            if hz_lessons:
                reason_parts.append(f"{len(hz_lessons)} validated lesson(s)")
            if spec_block:
                reason_parts.append("specialist flagged risk")

        eval_interval = int(anchor["eval_interval_seconds"])
        if hz == "intraday" and atr_pct > 3.0:
            eval_interval = max(30, eval_interval // 2)

        rec_cfg = Strategy(
            authorized=rec_auth,
            capital_rupees=None,
            max_positions=rec_max_pos,
            max_trade_risk_rupees=dyn_risk_rupees,
            min_hold_days=anchor["min_hold_days"],
            max_hold_days=anchor["max_hold_days"],
            min_score=rec_min_score,
            min_reward_risk=rec_min_rr,
            stop_pct=anchor["stop_pct"],
            target_pct=anchor["target_pct"],
            risk_per_trade_pct=eff_risk_pct,
            max_position_exposure_pct=anchor["max_position_exposure_pct"],
            max_portfolio_exposure_pct=anchor["max_portfolio_exposure_pct"],
            min_confidence=min(0.90, round(anchor["min_confidence"] + (0.05 if regime in ("QUIET_CHOP", "HIGH_VOL_STRESS") else 0.0), 2)),
            entry_cutoff_hhmm=anchor["entry_cutoff_hhmm"],
            max_quote_age_seconds=cur.max_quote_age_seconds,
            max_fundamental_age_days=cur.max_fundamental_age_days,
            eval_interval_seconds=eval_interval,
            stop_policy=anchor["stop_policy"],
            exit_policy=anchor["exit_policy"],
            research_only=False,
            indicator_requirements=dict(cur.indicator_requirements),
            fundamental_requirements=dict(cur.fundamental_requirements),
            entry_rules=dict(cur.entry_rules),
            exit_rules=dict(cur.exit_rules),
        )
        recommended_strategies[hz] = rec_cfg.model_dump()
        per_strategy_max_risk_rupees[hz] = dyn_risk_rupees
        strategy_explanations[hz] = "; ".join(reason_parts)
        gross_rr_est = round(float(anchor["target_pct"]) / max(0.1, float(anchor["stop_pct"])), 3)
        est_net_rr_cap = round(gross_rr_est * 0.73, 3) if hz == "intraday" else round(gross_rr_est * 0.85, 3)
        rr_feasibility_note = (
            f"Warning: rec_min_R:R={rec_min_rr:.2f} exceeds approx net R:R ceiling {est_net_rr_cap:.2f} for "
            f"{anchor['stop_pct']}%/{anchor['target_pct']}% bracket after costs"
            if rec_min_rr > est_net_rr_cap else None
        )
        calculation_breakdown[hz] = {
            "research_only": False,
            "base_risk_pct": base_risk_pct,
            "regime_mult": regime_mult,
            "atr_mult": round(atr_mult, 4),
            "spread_mult": round(spread_mult, 4),
            "liq_mult": round(liq_mult, 4),
            "dd_mult": round(dd_mult, 4),
            "oos_perf_mult": perf_mult,
            "control_mult": round(ctrl_mult, 4),
            "combined_mult": combined_mult,
            "effective_risk_pct": eff_risk_pct,
            "raw_rupee_risk": raw_rupee_risk,
            "rr_feasibility_note": rr_feasibility_note,
            "current_rupee_risk": cur.max_trade_risk_rupees,
            "oos_sample_size": n_oos,
            "oos_win_rate": win_rate,
            "oos_expectancy": expectancy,
            "negative_oos_cap_applied": neg_oos_cap_applied,
            "suspension_recommended": suspension_recommended,
            "hard_cap_250_applied": hard_cap_applied,
            "final_max_trade_risk_rupees": dyn_risk_rupees,
            "formula": (
                f"base {base_risk_pct:.2f}% x regime({regime_mult:.2f}) x atr({atr_mult:.2f}) "
                f"x spread({spread_mult:.2f}) x liq({liq_mult:.2f}) x dd({dd_mult:.2f}) "
                f"x oos({perf_mult:.2f}) x ctrl({ctrl_mult:.2f}) = {eff_risk_pct:.3f}% "
                f"-> raw Rs {raw_rupee_risk} -> final ceiling Rs {dyn_risk_rupees}"
            ),
        }

        if rec_auth != cur.authorized:
            auth_changes.append({
                "horizon": hz,
                "display_name": display_name(hz),
                "from": cur.authorized,
                "to": rec_auth,
                "reason": strategy_explanations[hz],
            })
        if (
            rec_cfg.max_trade_risk_rupees > cur.max_trade_risk_rupees
            or rec_cfg.risk_per_trade_pct > cur.risk_per_trade_pct
            or rec_cfg.max_positions > cur.max_positions
            or rec_cfg.min_score < cur.min_score
            or rec_cfg.min_reward_risk < cur.min_reward_risk
        ):
            any_loosening = True

    requires_approval = bool(auth_changes or any_loosening)
    summary = (
        f"Regime {regime} (x{shared_mult:.2f}), equity Rs {equity_rupees:,.2f}, "
        f"available cash Rs {available_cash_rupees:,.2f}. "
        f"Shared risk budget Rs {shared_budget_paise / 100:,.2f} "
        f"(allocated Rs {allocated_risk_paise / 100:,.2f}, pending Rs {pending_risk_paise / 100:,.2f}, "
        f"remaining Rs {remaining_risk_paise / 100:,.2f}). "
        f"Calibrated confidence {confidence * 100:.1f}% ({cal['calibration_status']}). "
        f"Strategy ceilings are NOT additive. Multibagger: RESEARCH ONLY (Rs 0 order risk)."
    )
    budget_calculations = {
        "equity_rupees": round(equity_rupees, 2),
        "base_portfolio_risk_pct": 2.0,
        "regime_multiplier": regime_mult,
        "atr_multiplier": round(atr_mult, 4),
        "spread_multiplier": round(spread_mult, 4),
        "liquidity_multiplier": round(liq_mult, 4),
        "drawdown_multiplier": round(dd_mult, 4),
        "combined_multiplier": shared_mult,
        "effective_portfolio_risk_pct": shared_portfolio_risk_pct,
        "raw_equity_budget_rupees": round(raw_equity_budget_paise / 100.0, 2),
        "daily_loss_headroom_rupees": round(daily_headroom_rupees, 2),
        "stop_gap_buffer_pct": gap_pct,
        "correlated_risk_penalty_rupees": corr_report["correlated_risk_penalty_rupees"],
        "formula": (
            f"min(daily_headroom=Rs {daily_headroom_rupees:.2f}, "
            f"equity=Rs {equity_rupees:.2f} x 2.0% x {shared_mult:.3f}={shared_portfolio_risk_pct:.3f}%) "
            f"= Rs {shared_budget_paise / 100:.2f}"
        ),
    }
    return {
        "recommended_book": StrategyBook.model_validate({"strategies": recommended_strategies}).model_dump(),
        "auth_changes": auth_changes,
        "requires_user_approval": requires_approval,
        "confidence": confidence,
        "confidence_calibration": cal,
        "explanation": summary,
        "strategy_explanations": strategy_explanations,
        "calculation_breakdown": calculation_breakdown,
        "budget_calculations": budget_calculations,
        "correlation_report": corr_report,
        "safety_clamps": safety_clamps,
        "shared_risk_budget": {
            "equity_rupees": round(equity_rupees, 2),
            "available_cash_rupees": round(available_cash_rupees, 2),
            "daily_loss_headroom_rupees": round(daily_headroom_rupees, 2),
            "regime_multiplier": regime_mult,
            "combined_multiplier": shared_mult,
            "portfolio_risk_pct": shared_portfolio_risk_pct,
            "portfolio_risk_rupees": round(shared_budget_paise / 100.0, 2),
            "allocated_risk_rupees": round(allocated_risk_paise / 100.0, 2),
            "pending_order_risk_rupees": round(pending_risk_paise / 100.0, 2),
            "remaining_risk_rupees": round(remaining_risk_paise / 100.0, 2),
            "proposed_entries_risk_rupees": round(proposed_risk_paise / 100.0, 2),
            "risk_after_proposed_entries_rupees": round(risk_after_proposed_paise / 100.0, 2),
            "remaining_after_proposed_rupees": round(remaining_after_proposed_paise / 100.0, 2),
            "correlated_risk_penalty_rupees": corr_report["correlated_risk_penalty_rupees"],
            "stop_gap_buffer_pct": gap_pct,
            "per_strategy_max_risk_rupees": per_strategy_max_risk_rupees,
            "research_order_risk_rupees": 0.0,
            "research_only_strategies": ["multibagger"],
            "ceilings_not_additive": True,
        },
        "multibagger_policy": "RESEARCH_ONLY_NO_ORDER_PATH",
    }


def allocate_opportunities(
    conn: sqlite3.Connection,
    candidate_contexts: list[dict[str, Any]],
    inputs: dict[str, Any],
    book: StrategyBook,
    *,
    now_ist=None,
) -> dict[str, Any]:
    """Arbitrate, rank, and centrally enforce the shared risk budget across simultaneous entries.

    - Strategy risk figures are ceilings within ONE shared risk budget — never additive.
    - Applies stop-gap stress buffer (default 15%) and multi-horizon sector cluster penalty.
    - Multibagger / research-only ideas ALWAYS stay separated in `research_ideas` (₹0 order risk).
    - Overlapping same-symbol entries across horizons are blocked cleanly.
    """
    gap_pct = float(inputs.get("stop_gap_buffer_pct") if inputs.get("stop_gap_buffer_pct") is not None else DEFAULT_STOP_GAP_BUFFER_PCT)
    rec_snapshot = compute_recommendation(inputs, book)
    shared_budget_paise = int(round(rec_snapshot["shared_risk_budget"]["portfolio_risk_rupees"] * 100))
    allocated_risk_paise = max(0, int(inputs.get("allocated_risk_paise") or 0))
    pending_risk_paise = max(0, int(inputs.get("pending_order_risk_paise") or 0))
    remaining_shared_risk_paise = max(0, shared_budget_paise - allocated_risk_paise - pending_risk_paise)

    open_pos_list = list(inputs.get("open_positions") or [])
    open_pos_map = {str(p["symbol"]).upper(): canonical_horizon(p["horizon"]) for p in open_pos_list}
    research_ideas: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    eligible_pool: list[dict[str, Any]] = []

    for ctx in candidate_contexts:
        symbol = str(ctx.get("symbol") or "").upper()
        if not symbol:
            continue
        held_hz = {open_pos_map[symbol]} if symbol in open_pos_map else set()
        signals = evaluate_symbol_across_strategies(symbol, ctx, book, now_ist=now_ist, open_horizons=held_hz)
        arb = arbitrate_same_symbol(symbol, signals, open_positions=open_pos_map)
        research_ideas.extend(arb.get("research_ideas") or [])
        if arb["verdict"] == "CONFLICT":
            conflicts.append(arb)
            continue
        if not arb.get("allow_order") or not arb.get("winner"):
            continue
        winner_hz = arb["winner"]
        winner_sig = next((s for s in signals if s.horizon == winner_hz), None)
        if not winner_sig or winner_sig.speculative_only or winner_hz == "multibagger":
            continue
        if winner_sig.entry_price is None or winner_sig.stop_loss is None:
            continue
        eligible_pool.append({
            "symbol": symbol,
            "horizon": winner_hz,
            "sector": str(ctx.get("sector") or "UNKNOWN").upper(),
            "cost_paise": paise(winner_sig.entry_price),
            "net_rr": winner_sig.reward_risk or 0.0,
            "reward_risk": winner_sig.reward_risk or 0.0,
            "confidence": winner_sig.confidence,
            "evidence_freshness": winner_sig.evidence_freshness,
            "liquidity_score": winner_sig.liquidity_score,
            "entry_price": winner_sig.entry_price,
            "stop_loss": winner_sig.stop_loss,
            "volume": int((ctx.get("market_data") or {}).get("volume") or 0),
            "atr_pct": (ctx.get("market_data") or {}).get("atr_pct"),
            "thesis": winner_sig.thesis,
            "arbitration": arb,
        })

    ranked = rank_competing_opportunities(
        eligible_pool,
        available_cash_paise=inputs["available_cash_paise"],
        portfolio_equity_paise=inputs["equity_paise"],
        existing_positions=open_pos_list,
    )

    remaining_cash = int(inputs["available_cash_paise"])
    running_exposure = int(inputs["committed_paise"])
    remaining_daily_headroom = int(inputs["daily_loss_headroom_paise"])
    running_positions = list(open_pos_list)
    proposed_entries_risk_paise = 0
    day = inputs.get("trading_day") or day_key()
    allocations: list[dict[str, Any]] = []

    def _fallback_fee(gross_paise: int) -> Charges:
        return Charges(legacy=max(0, round(gross_paise * 0.0005)))

    for opp in ranked:
        hz = opp["horizon"]
        cfg = book.strategies[hz]
        if not cfg.authorized or cfg.research_only or hz == "multibagger":
            continue

        sym = opp["symbol"]
        sec = str(opp.get("sector") or "UNKNOWN").upper()
        # Reject overlapping same-symbol entry across any horizon
        if any(str(p.get("symbol") or "").upper() == sym for p in running_positions):
            allocations.append({
                "symbol": sym,
                "horizon": hz,
                "composite_rank_score": opp["composite_rank_score"],
                "sizing": {"status": "BLOCKED", "quantity": 0, "reason": f"Overlapping symbol {sym} already held", "binding_constraint": "OVERLAPPING_SYMBOL"},
                "thesis": opp["thesis"],
            })
            continue

        # Central shared risk ceiling & daily loss check
        if remaining_shared_risk_paise <= 0:
            allocations.append({
                "symbol": sym,
                "horizon": hz,
                "composite_rank_score": opp["composite_rank_score"],
                "sizing": {"status": "BLOCKED", "quantity": 0, "reason": "Shared portfolio risk budget exhausted", "binding_constraint": "shared_risk_budget"},
                "thesis": opp["thesis"],
            })
            continue
        if remaining_daily_headroom <= 0:
            allocations.append({
                "symbol": sym,
                "horizon": hz,
                "composite_rank_score": opp["composite_rank_score"],
                "sizing": {"status": "BLOCKED", "quantity": 0, "reason": "Daily loss headroom exhausted", "binding_constraint": "daily_loss"},
                "thesis": opp["thesis"],
            })
            continue

        # Multi-horizon / same-sector correlation haircut (never treat correlated holdings as independent)
        same_sector_existing = [p for p in running_positions if sec != "UNKNOWN" and str(p.get("sector") or "").upper() == sec]
        corr_haircut = CLUSTER_SIZE_HAIRCUT if same_sector_existing else 1.0
        effective_ceiling = int(cfg.max_trade_risk_rupees * 100 * corr_haircut)
        raw_budget = min(effective_ceiling, remaining_shared_risk_paise, remaining_daily_headroom)
        # De-rate budget by stop-gap buffer so even a stressed gap stop fits inside shared risk budget
        gap_factor = 1.0 + max(0.0, gap_pct) / 100.0
        gap_adjusted_budget = int(raw_budget / gap_factor)

        if gap_adjusted_budget <= 0:
            allocations.append({
                "symbol": sym,
                "horizon": hz,
                "composite_rank_score": opp["composite_rank_score"],
                "sizing": {"status": "BLOCKED", "quantity": 0, "reason": "Gap-adjusted shared risk budget exhausted", "binding_constraint": "shared_risk_budget"},
                "thesis": opp["thesis"],
            })
            continue

        terms = None
        try:
            terms = stored_terms(conn, sym)
        except Exception:
            terms = None
        buy_fee = (lambda g, t=terms: paper_charges(conn, t, day, "BUY", g)) if terms else _fallback_fee
        sell_fee = (lambda g, t=terms: paper_charges(conn, t, day, "SELL", g)) if terms else _fallback_fee

        sized = compute_dynamic_position_size(
            available_cash_paise=remaining_cash,
            portfolio_equity_paise=inputs["equity_paise"],
            existing_exposure_paise=running_exposure,
            entry_paise=paise(opp["entry_price"]),
            stop_paise=paise(opp["stop_loss"]),
            volume=opp["volume"] if opp["volume"] > 0 else None,
            strategy_config=cfg,
            session_max_risk_paise=gap_adjusted_budget,
            daily_loss_headroom_paise=gap_adjusted_budget,
            max_order_value_paise=max(0, remaining_cash),
            buy_fee_fn=buy_fee,
            sell_fee_fn=sell_fee,
            atr_pct=opp.get("atr_pct"),
            correlated_exposure_paise=sum(int(p.get("cost_paise") or 0) for p in same_sector_existing),
        )

        entry_gap_risk_paise = 0
        cluster_penalty_paise = 0
        if sized["status"] == "OK":
            base_stop_risk = int(sized["estimated_stop_loss_paise"])
            entry_gap_risk_paise = _with_gap_buffer(base_stop_risk, gap_pct)
            if same_sector_existing:
                cluster_penalty_paise = int(round(entry_gap_risk_paise * CLUSTER_CORRELATION_PENALTY_FACTOR))
            total_entry_risk = entry_gap_risk_paise + cluster_penalty_paise
            sized["gap_adjusted_stop_risk_paise"] = entry_gap_risk_paise
            sized["cluster_penalty_paise"] = cluster_penalty_paise
            sized["total_shared_risk_used_paise"] = total_entry_risk
            sized["stop_gap_buffer_pct"] = gap_pct
            sized["correlation_haircut"] = corr_haircut
            remaining_cash = max(0, remaining_cash - int(sized["settlement_paise"]))
            running_exposure += int(sized["gross_paise"])
            remaining_shared_risk_paise = max(0, remaining_shared_risk_paise - total_entry_risk)
            remaining_daily_headroom = max(0, remaining_daily_headroom - entry_gap_risk_paise)
            proposed_entries_risk_paise += total_entry_risk
            running_positions.append({
                "symbol": sym,
                "horizon": hz,
                "sector": sec,
                "cost_paise": int(sized["gross_paise"]),
                "risk_paise": entry_gap_risk_paise,
            })

        allocations.append({
            "symbol": sym,
            "horizon": hz,
            "sector": sec,
            "composite_rank_score": opp["composite_rank_score"],
            "sizing": sized,
            "thesis": opp["thesis"],
        })

    proposed_for_corr = [
        {"symbol": a["symbol"], "horizon": a["horizon"], "sector": a.get("sector", "UNKNOWN"),
         "cost_paise": int(a["sizing"].get("gross_paise") or 0), "risk_paise": int(a["sizing"].get("gap_adjusted_stop_risk_paise") or 0)}
        for a in allocations if a["sizing"]["status"] == "OK"
    ]
    final_corr = detect_overlapping_exposure(open_pos_list, proposed_for_corr)
    risk_after_paise = allocated_risk_paise + pending_risk_paise + proposed_entries_risk_paise

    return {
        "allocations": allocations,
        "conflicts": conflicts,
        "research_ideas": research_ideas,
        "remaining_cash_paise": remaining_cash,
        "remaining_daily_headroom_paise": remaining_daily_headroom,
        "risk_ledger": {
            "shared_risk_budget_rupees": round(shared_budget_paise / 100.0, 2),
            "allocated_risk_rupees": round(allocated_risk_paise / 100.0, 2),
            "pending_order_risk_rupees": round(pending_risk_paise / 100.0, 2),
            "remaining_risk_before_rupees": round(max(0, shared_budget_paise - allocated_risk_paise - pending_risk_paise) / 100.0, 2),
            "proposed_entries_risk_rupees": round(proposed_entries_risk_paise / 100.0, 2),
            "risk_after_proposed_entries_rupees": round(risk_after_paise / 100.0, 2),
            "remaining_risk_after_rupees": round(max(0, shared_budget_paise - risk_after_paise) / 100.0, 2),
            "research_order_risk_rupees": 0.0,
            "stop_gap_buffer_pct": gap_pct,
            "correlation_report": final_corr,
        },
    }


def _row_to_proposal(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    keys = (
        "proposal_id", "created_at", "control_mode", "status", "confidence",
        "explanation", "inputs_json", "current_config_json", "recommended_config_json",
        "auth_changes_json", "safety_clamps_json", "decided_at", "decision_reason",
    )
    d = {k: row[i] for i, k in enumerate(keys)}
    d["inputs"] = _safe_json(d.pop("inputs_json"), {})
    d["current_config"] = _safe_json(d.pop("current_config_json"), {})
    d["recommended_config"] = _safe_json(d.pop("recommended_config_json"), {})
    d["auth_changes"] = _safe_json(d.pop("auth_changes_json"), [])
    d["safety_clamps"] = _safe_json(d.pop("safety_clamps_json"), [])
    return d


def propose_and_record(store, *, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Generate a Main Brain recommendation, persist it, and never silently authorize strategies."""
    opts = overrides or {}
    now = int(time())
    with store.connect() as conn:
        ensure_main_brain_schema(conn)
        control = get_control_state(conn)
        current_book = strategy_book.load(conn)
        inputs = collect_main_brain_inputs(
            conn,
            market_regime=opts.get("market_regime"),
            volatility_pct=opts.get("volatility_pct"),
            atr_pct=opts.get("atr_pct"),
            spread_bps=opts.get("spread_bps"),
            liquidity_score=opts.get("liquidity_score"),
            specialist_assessments=opts.get("specialist_assessments"),
            evidence_freshness=opts.get("evidence_freshness"),
            daily_loss_limit_rupees=opts.get("daily_loss_limit_rupees"),
            now=now,
        )
        rec = compute_recommendation(inputs, current_book)

        conn.execute(
            "UPDATE main_brain_proposals SET status='SUPERSEDED', decided_at=?, decision_reason='superseded_by_newer' WHERE status='PENDING_APPROVAL'",
            (now,),
        )
        proposal_id = f"mb-{now}-{uuid4().hex[:8]}"
        status = "PENDING_APPROVAL" if rec["requires_user_approval"] else "APPLIED_SAFE_TIGHTENING"
        persisted_inputs = {
            **inputs,
            "calculation_breakdown": rec["calculation_breakdown"],
            "budget_calculations": rec["budget_calculations"],
        }
        conn.execute(
            """INSERT INTO main_brain_proposals
               (proposal_id, created_at, control_mode, status, confidence, explanation,
                inputs_json, current_config_json, recommended_config_json, auth_changes_json, safety_clamps_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                proposal_id,
                now,
                control["mode"],
                status,
                rec["confidence"],
                rec["explanation"],
                json.dumps(persisted_inputs),
                current_book.model_dump_json(),
                json.dumps(rec["recommended_book"]),
                json.dumps(rec["auth_changes"]),
                json.dumps(rec["safety_clamps"]),
            ),
        )
        new_ctrl = {**control, "last_proposal_id": proposal_id, "updated_at": now}
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (CONTROL_KEY, json.dumps(new_ctrl)))
        handoff = inputs.get("learning_handoff") or {}
        v_ids = [int(x["id"]) for x in (handoff.get("validated_lessons") or []) if isinstance(x, dict) and x.get("id") is not None]
        if v_ids or handoff.get("unverified_advisory_count"):
            try:
                from backend.learning.lessons import record_lesson_retrieval
                record_lesson_retrieval(
                    conn,
                    consumer="main_brain_proposal",
                    validated_lesson_ids=v_ids,
                    unverified_count=int(handoff.get("unverified_advisory_count") or 0),
                    now=now,
                )
            except Exception:
                pass
        store.audit(
            "main_brain_proposal_created",
            {
                "proposal_id": proposal_id,
                "status": status,
                "mode": control["mode"],
                "confidence": rec["confidence"],
                "calibration_status": rec["confidence_calibration"]["calibration_status"],
                "auth_changes_count": len(rec["auth_changes"]),
                "safety_clamps": rec["safety_clamps"],
            },
            conn,
        )
    return {
        "proposal_id": proposal_id,
        "status": status,
        "created_at": now,
        "control_mode": control["mode"],
        "inputs": inputs,
        "current_config": current_book.model_dump(),
        "recommendation": rec,
    }


def approve_proposal(store, proposal_id: str, *, reason: str = "operator_approved") -> dict[str, Any]:
    """Explicit human approval of a Main Brain proposal. Multibagger ALWAYS stays research-only (₹0 risk)."""
    now = int(time())
    with store.connect() as conn:
        ensure_main_brain_schema(conn)
        row = conn.execute(
            """SELECT proposal_id, created_at, control_mode, status, confidence, explanation,
                      inputs_json, current_config_json, recommended_config_json, auth_changes_json,
                      safety_clamps_json, decided_at, decision_reason
               FROM main_brain_proposals WHERE proposal_id=?""",
            (proposal_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Proposal not found: {proposal_id}")
        prop = _row_to_proposal(row)
        if prop["status"] not in ("PENDING_APPROVAL", "APPLIED_SAFE_TIGHTENING"):
            raise ValueError(f"Proposal {proposal_id} is not pending approval (status={prop['status']})")
        rec_raw = dict(prop["recommended_config"])
        if "strategies" in rec_raw and "multibagger" in rec_raw["strategies"]:
            rec_raw["strategies"]["multibagger"] = {
                **rec_raw["strategies"]["multibagger"],
                "authorized": False,
                "research_only": True,
                "exit_policy": "research_only",
                "max_positions": 0,
                "max_trade_risk_rupees": 0,
                "risk_per_trade_pct": 0.0,
            }
        for hz in HORIZONS:
            if hz in rec_raw.get("strategies", {}):
                rec_raw["strategies"][hz]["capital_rupees"] = None
        approved_book = StrategyBook.model_validate(rec_raw)
        conn.execute(
            "UPDATE main_brain_proposals SET status='APPROVED', decided_at=?, decision_reason=? WHERE proposal_id=?",
            (now, reason[:200], proposal_id),
        )
    strategy_book.save(store, approved_book, reason=f"main_brain_approved:{proposal_id}")
    store.audit("main_brain_proposal_approved", {"proposal_id": proposal_id, "reason": reason})
    return {"proposal_id": proposal_id, "status": "APPROVED", "book": approved_book.model_dump()}


def reject_proposal(store, proposal_id: str, *, reason: str = "operator_rejected") -> dict[str, Any]:
    """Reject a pending Main Brain proposal; current strategy configuration stays untouched."""
    now = int(time())
    with store.connect() as conn:
        ensure_main_brain_schema(conn)
        row = conn.execute("SELECT status FROM main_brain_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
        if not row:
            raise ValueError(f"Proposal not found: {proposal_id}")
        if row[0] not in ("PENDING_APPROVAL", "APPLIED_SAFE_TIGHTENING"):
            raise ValueError(f"Proposal {proposal_id} cannot be rejected (status={row[0]})")
        conn.execute(
            "UPDATE main_brain_proposals SET status='REJECTED', decided_at=?, decision_reason=? WHERE proposal_id=?",
            (now, reason[:200], proposal_id),
        )
        store.audit("main_brain_proposal_rejected", {"proposal_id": proposal_id, "reason": reason}, conn)
    return {"proposal_id": proposal_id, "status": "REJECTED", "reason": reason}


def restore_to_main_brain(store, *, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Switch back to Main Brain managed mode safely (NEVER silently authorizes any strategy)."""
    set_control_mode(store, "main_brain_managed", reason="restore_to_main_brain")
    proposal = propose_and_record(store, overrides=overrides)
    with store.connect() as conn:
        current_book = strategy_book.load(conn)
    synced_strats: dict[str, Any] = {}
    rec_strats = proposal["recommendation"]["recommended_book"]["strategies"]
    for hz in HORIZONS:
        cur = current_book.strategies[hz]
        rec = rec_strats[hz]
        if hz == "multibagger":
            synced_strats[hz] = {
                **rec,
                "authorized": False,
                "research_only": True,
                "max_positions": 0,
                "max_trade_risk_rupees": 0,
                "risk_per_trade_pct": 0.0,
                "capital_rupees": None,
            }
        else:
            synced_strats[hz] = {
                **rec,
                "authorized": cur.authorized,
                "research_only": False,
                "capital_rupees": None,
            }
    safe_book = StrategyBook.model_validate({"strategies": synced_strats})
    strategy_book.save(store, safe_book, reason=f"restore_main_brain:{proposal['proposal_id']}")
    return {
        "mode": "main_brain_managed",
        "current_config": safe_book.model_dump(),
        "proposal": proposal,
    }


def list_proposals(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    ensure_main_brain_schema(conn)
    rows = conn.execute(
        """SELECT proposal_id, created_at, control_mode, status, confidence, explanation,
                  inputs_json, current_config_json, recommended_config_json, auth_changes_json,
                  safety_clamps_json, decided_at, decision_reason
           FROM main_brain_proposals
           ORDER BY created_at DESC, rowid DESC
           LIMIT ?""",
        (max(1, min(100, int(limit))),),
    ).fetchall()
    return [_row_to_proposal(r) for r in rows]


def build_state_payload(conn: sqlite3.Connection) -> dict[str, Any]:
    ensure_main_brain_schema(conn)
    control = get_control_state(conn)
    current_book = strategy_book.load(conn)
    inputs = collect_main_brain_inputs(conn)
    live_rec = compute_recommendation(inputs, current_book)
    history = list_proposals(conn, limit=10)
    pending = next((p for p in history if p["status"] == "PENDING_APPROVAL"), None)
    last_prop = history[0] if history else None
    return {
        "control": control,
        "current_config": current_book.model_dump(),
        "recommended_config": live_rec["recommended_book"],
        "shared_risk_budget": live_rec["shared_risk_budget"],
        "confidence": live_rec["confidence"],
        "confidence_calibration": live_rec["confidence_calibration"],
        "explanation": live_rec["explanation"],
        "strategy_explanations": live_rec["strategy_explanations"],
        "calculation_breakdown": live_rec["calculation_breakdown"],
        "budget_calculations": live_rec["budget_calculations"],
        "correlation_report": live_rec["correlation_report"],
        "auth_changes": live_rec["auth_changes"],
        "requires_user_approval": live_rec["requires_user_approval"],
        "safety_clamps": live_rec["safety_clamps"],
        "multibagger_policy": live_rec["multibagger_policy"],
        "learning_handoff": inputs["learning_handoff"],
        "last_updated": last_prop["created_at"] if last_prop else inputs["timestamp"],
        "pending_approval": pending,
        "inputs_summary": {
            "market_regime": inputs["market_regime"],
            "equity_rupees": round(inputs["equity_paise"] / 100.0, 2),
            "available_cash_rupees": round(inputs["available_cash_paise"] / 100.0, 2),
            "committed_rupees": round(inputs["committed_paise"] / 100.0, 2),
            "open_position_count": inputs["open_position_count"],
            "pending_orders_count": len(inputs.get("pending_orders") or []),
            "daily_realized_pnl_rupees": round(inputs["daily_realized_pnl_paise"] / 100.0, 2),
            "daily_unrealized_pnl_rupees": round(inputs["daily_unrealized_pnl_paise"] / 100.0, 2),
            "daily_loss_headroom_rupees": round(inputs["daily_loss_headroom_paise"] / 100.0, 2),
            "atr_pct": inputs["atr_pct"],
            "spread_bps": inputs["spread_bps"],
            "liquidity_score": inputs["liquidity_score"],
            "stop_gap_buffer_pct": inputs["stop_gap_buffer_pct"],
            "evidence_freshness": inputs["evidence_freshness"],
            "active_lessons_count": len(inputs["active_lessons"]),
            "active_controls_count": len(inputs["active_controls"]),
            "emergency_stop": inputs["emergency_stop"],
        },
        "display_names": {hz: display_name(hz) for hz in HORIZONS},
        "current_effective_risk_pct": {
            hz: (
                0.0
                if hz == "multibagger"
                else round(
                    (
                        float(current_book.strategies[hz].max_trade_risk_rupees or 0)
                        / max(inputs["equity_paise"] / 100.0, 1.0)
                    )
                    * 100.0,
                    3,
                )
            )
            for hz in HORIZONS
        },
    }


class _ModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: ControlMode
    reason: str = Field("operator", max_length=64)


class _RecommendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market_regime: str | None = None
    volatility_pct: float | None = Field(None, ge=0.0, le=100.0)
    atr_pct: float | None = Field(None, gt=0.0, le=100.0)
    spread_bps: float | None = Field(None, ge=0.0, le=1000.0)
    liquidity_score: float | None = Field(None, ge=0.0, le=1.0)
    evidence_freshness: str | None = None
    daily_loss_limit_rupees: float | None = Field(None, gt=0.0, le=10_000_000.0)


class _DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field("operator", max_length=200)


def main_brain_router(current_store, localhost_settings) -> APIRouter:
    router = APIRouter(prefix="/api/main-brain")

    @router.get("/state")
    def get_state(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return build_state_payload(conn)

    @router.post("/recommend")
    async def post_recommend(request: Request):
        localhost_settings(request)
        try:
            raw = await request.body()
            body = _RecommendBody.model_validate_json(raw) if raw.strip() else _RecommendBody()
        except Exception as error:
            raise HTTPException(422, str(error)[:240]) from error
        overrides = {k: v for k, v in body.model_dump().items() if v is not None}
        await run_in_threadpool(propose_and_record, current_store(), overrides=overrides)
        with current_store().connect() as conn:
            return build_state_payload(conn)

    @router.post("/proposals/{proposal_id}/approve")
    async def post_approve(proposal_id: str, request: Request):
        localhost_settings(request)
        try:
            raw = await request.body()
            body = _DecisionBody.model_validate_json(raw) if raw.strip() else _DecisionBody(reason="operator_approved")
        except Exception as error:
            raise HTTPException(422, str(error)[:240]) from error
        try:
            return await run_in_threadpool(approve_proposal, current_store(), proposal_id, reason=body.reason)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @router.post("/proposals/{proposal_id}/reject")
    async def post_reject(proposal_id: str, request: Request):
        localhost_settings(request)
        try:
            raw = await request.body()
            body = _DecisionBody.model_validate_json(raw) if raw.strip() else _DecisionBody(reason="operator_rejected")
        except Exception as error:
            raise HTTPException(422, str(error)[:240]) from error
        try:
            return await run_in_threadpool(reject_proposal, current_store(), proposal_id, reason=body.reason)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @router.put("/mode")
    async def put_mode(body: _ModeBody, request: Request):
        localhost_settings(request)
        return await run_in_threadpool(set_control_mode, current_store(), body.mode, reason=body.reason)

    @router.post("/restore")
    async def post_restore(request: Request):
        localhost_settings(request)
        await run_in_threadpool(restore_to_main_brain, current_store())
        with current_store().connect() as conn:
            return build_state_payload(conn)

    @router.get("/history")
    def get_history(request: Request, limit: int = 20):
        localhost_settings(request)
        with current_store().connect() as conn:
            return {"history": list_proposals(conn, limit=limit)}

    return router
