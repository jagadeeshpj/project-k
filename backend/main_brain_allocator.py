"""Main Brain dynamic strategy configuration and shared-risk allocation engine.

Main Brain becomes the dynamic strategy configuration and allocation decision-maker
so operators do NOT need to enter fixed strategy capital amounts, arbitrary rupee
risk numbers, or static strategy allocations.

Hard safety invariants (NEVER weakened):
- REAL_ORDERS_PERMITTED remains False, live_execution_enabled remains false, Upstox read-only,
  manual execution boundary, Investor Gate, all 5 specialist approvals, independent
  deterministic Risk Guardian, session checks, and Emergency Stop are unchanged.
- Main Brain CANNOT silently authorize any strategy (`authorized` changes always
  require explicit human approval via `approve_proposal`).
- `multibagger` is ALWAYS `research_only=True` and `authorized=False` by default;
  research ideas are never sent to the entry or order path.
- Strict asymmetry: short-term profits or small samples (OOS n < 30) NEVER relax
  risk limits, stops, min_score, or min_reward_risk.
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
from backend.learning.accountability import compute_strategy_performance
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
# `capital_rupees` is ALWAYS None in Main Brain recommendations; rupee risk scales dynamically with equity.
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
        "risk_per_trade_pct": 0.50,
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
    now: int | None = None,
) -> dict[str, Any]:
    """Gather all live portfolio, regime, volatility, performance, and learning inputs."""
    ts = int(time()) if now is None else int(now)
    day = day_key(ts)

    cash_row = conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()
    cash_paise = paise(cash_row[0]) if cash_row and cash_row[0] is not None else 0

    pos_rows = conn.execute(
        """SELECT p.symbol, p.quantity, p.cost_paise, s.horizon
           FROM positions p
           LEFT JOIN paper_position_strategy s ON s.symbol = p.symbol"""
    ).fetchall()
    open_positions: list[dict[str, Any]] = []
    committed_paise = 0
    for r in pos_rows:
        cost = int(r[2] or 0)
        committed_paise += cost
        open_positions.append({
            "symbol": r[0],
            "quantity": int(r[1] or 0),
            "cost_paise": cost,
            "horizon": canonical_horizon(r[3]) if r[3] else "unknown",
        })

    # Reserved cash (rotations + pending manual orders)
    reserved_paise = 0
    try:
        from backend.rotation import cash_reserved
        reserved_paise += int(cash_reserved(conn) or 0)
    except Exception:
        pass
    try:
        from backend.paper_execution import pending_reserved_paise
        reserved_paise += int(pending_reserved_paise(conn) or 0)
    except Exception:
        pass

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

    return {
        "timestamp": ts,
        "trading_day": day,
        "cash_paise": cash_paise,
        "reserved_paise": reserved_paise,
        "available_cash_paise": available_cash_paise,
        "committed_paise": committed_paise,
        "equity_paise": equity_paise,
        "open_positions": open_positions,
        "open_position_count": len(open_positions),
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
        "learning_handoff": learning_handoff,
        "emergency_stop": emergency_stop,
        "has_active_session": session is not None,
    }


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
) -> dict[str, Any]:
    """Deterministically compute Main Brain's dynamic strategy configuration & shared risk budget.

    Never relaxes risk limits on short-term profits (requires OOS n >= 30) and never sets
    fixed per-strategy capital_rupees buckets. Multibagger is always research_only=True.
    """
    equity_rupees = inputs["equity_paise"] / 100.0
    available_cash_rupees = inputs["available_cash_paise"] / 100.0
    daily_limit_rupees = max(1.0, inputs["daily_loss_limit_paise"] / 100.0)
    daily_headroom_rupees = inputs["daily_loss_headroom_paise"] / 100.0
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

    # Shared dynamic portfolio risk budget (recalculated purely from live equity & safety multipliers)
    shared_mult = round(regime_mult * atr_mult * spread_mult * liq_mult * dd_mult, 4)
    shared_portfolio_risk_pct = round(max(0.0, min(2.0, 2.0 * shared_mult)), 3)
    shared_portfolio_risk_rupees = round(
        min(daily_headroom_rupees, equity_rupees * (shared_portfolio_risk_pct / 100.0)),
        2,
    )

    recommended_strategies: dict[str, dict[str, Any]] = {}
    auth_changes: list[dict[str, Any]] = []
    strategy_explanations: dict[str, str] = {}
    any_loosening = False

    # Confidence reflects data freshness, sample size, and stability of market regime
    conf = 0.80
    if freshness == "AGING":
        conf -= 0.15
    elif freshness in ("STALE", "MISSING"):
        conf -= 0.35
    if regime in ("HIGH_VOL_STRESS", "BROAD_DECLINE"):
        conf -= 0.10
    if equity_rupees <= 0:
        conf = 0.10
    if any(isinstance(v, dict) and v.get("sample_count", 0) >= OOS_MIN_SAMPLE_FOR_RELAXATION for v in perf_map.values()):
        conf += 0.08
    confidence = round(max(0.10, min(0.95, conf)), 3)

    for hz in HORIZONS:
        anchor = dict(BASELINE_ANCHORS[hz])
        cur = current_book.strategies[hz]
        hz_perf = perf_map.get(hz) or {}
        n_oos = int(hz_perf.get("sample_count") or 0)
        expectancy = hz_perf.get("expectancy")
        win_rate = hz_perf.get("win_rate")
        hz_lessons = [ls for ls in lessons if ls.get("horizon") in (None, hz)]
        ctrl_mult, ctrl_blocked, ctrl_notes = _evaluate_controls_multiplier(controls, hz)

        # Strict asymmetry: short-term gains (OOS n < 30) NEVER relax risk limits, stops, or thresholds
        if n_oos < OOS_MIN_SAMPLE_FOR_RELAXATION and expectancy is not None and float(expectancy) > 0:
            safety_clamps.append(f"{hz.upper()}:OOS_SAMPLE_BELOW_{OOS_MIN_SAMPLE_FOR_RELAXATION}_NO_RELAXATION (n={n_oos})")

        # Apply validated negative OOS performance tightening
        perf_mult = 1.0
        if n_oos >= 10 and expectancy is not None and float(expectancy) < 0:
            perf_mult = 0.65
            safety_clamps.append(f"{hz.upper()}:NEGATIVE_EXPECTANCY_TIGHTENING (E={float(expectancy):.2f}, n={n_oos})")

        hz_mult = max(0.0, min(1.0, shared_mult * ctrl_mult * perf_mult))

        # Dynamic rupee risk budget scales smoothly with live equity, bounded by hard safety cap (Rs 250)
        eff_risk_pct = round(max(0.15, min(anchor["risk_per_trade_pct"], anchor["risk_per_trade_pct"] * (hz_mult if hz_mult > 0 else 0.15))), 3)
        dyn_risk_rupees = max(1, min(HARD_MAX_TRADE_RISK_RUPEES, int(round(equity_rupees * (eff_risk_pct / 100.0)))))

        # Dynamic score & R:R tighten in choppy/volatile/illiquid regimes, never relax below baseline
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
        if perf_mult < 1.0:
            score_bump += 5
            rr_bump += 0.2

        rec_min_score = min(95, int(anchor["min_score"] + score_bump))
        rec_min_rr = round(min(4.0, max(1.5, float(anchor["min_reward_risk"]) + rr_bump)), 2)

        # Dynamic concurrent positions scale cleanly with equity & cash while respecting autonomous cap
        base_pos = int(anchor["max_positions"])
        if hz == "long_term" and equity_rupees >= 25_000 and regime_mult >= 0.75:
            base_pos = min(HARD_MAX_AUTONOMOUS_POSITIONS, 2)
        if equity_rupees >= 50_000 and hz in ("swing", "short_term", "long_term") and regime_mult >= 0.90:
            base_pos = min(HARD_MAX_AUTONOMOUS_POSITIONS, base_pos + 1)

        if hz == "multibagger":
            rec_max_pos = 0
            rec_auth = False
            rec_research_only = True
            reason_parts = ["Research-only by policy: Main Brain generates/monitors ideas without order-path access"]
        else:
            rec_research_only = False
            cannot_enter = (
                emergency_stop
                or daily_headroom_rupees <= 0
                or available_cash_rupees < MIN_CASH_FOR_NEW_ENTRY_RUPEES
                or freshness in ("STALE", "MISSING")
                or ctrl_blocked
            )
            if cannot_enter:
                rec_max_pos = 0
                rec_auth = False
                why = []
                if emergency_stop:
                    why.append("Emergency Stop active")
                if daily_headroom_rupees <= 0:
                    why.append("daily loss headroom exhausted")
                if available_cash_rupees < MIN_CASH_FOR_NEW_ENTRY_RUPEES:
                    why.append(f"available cash Rs {available_cash_rupees:.0f} below minimum")
                if freshness in ("STALE", "MISSING"):
                    why.append(f"evidence {freshness}")
                if ctrl_blocked:
                    why.extend(ctrl_notes)
                reason_parts = [f"Paused recommendation ({'; '.join(why)})"]
            else:
                # Regime-specific suitability
                if hz == "intraday" and (regime in ("HIGH_VOL_STRESS", "BROAD_DECLINE") or spread_bps > 30 or liquidity_score < 0.45):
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
                    # Require non-negative specialist/OOS evidence before recommending authorization
                    spec_block = bool((specialist_info.get(hz) or {}).get("blocked"))
                    oos_poor = n_oos >= 15 and expectancy is not None and float(expectancy) < -0.25
                    rec_auth = not spec_block and not oos_poor
                    reason_parts = [
                        f"Dynamic risk {eff_risk_pct:.2f}% (Rs {dyn_risk_rupees} at Rs {equity_rupees:,.0f} equity, {regime} x{shared_mult:.2f})",
                        f"min_score={rec_min_score}, min_R:R={rec_min_rr:.2f}, max_pos={rec_max_pos}",
                    ]
                    if n_oos > 0:
                        reason_parts.append(f"OOS n={n_oos}, win={win_rate}, E={expectancy}")
                    if hz_lessons:
                        reason_parts.append(f"{len(hz_lessons)} validated lesson(s)")
                    if spec_block:
                        reason_parts.append("specialist flagged risk")
                    if oos_poor:
                        reason_parts.append("negative OOS expectancy")

        # Tighten evaluation interval slightly during volatile regimes for intraday
        eval_interval = int(anchor["eval_interval_seconds"])
        if hz == "intraday" and atr_pct > 3.0:
            eval_interval = max(30, eval_interval // 2)

        # Build valid Strategy dict (capital_rupees ALWAYS None — zero fixed strategy bucket)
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
            research_only=rec_research_only,
            indicator_requirements=dict(cur.indicator_requirements),
            fundamental_requirements=dict(cur.fundamental_requirements),
            entry_rules=dict(cur.entry_rules),
            exit_rules=dict(cur.exit_rules),
        )
        recommended_strategies[hz] = rec_cfg.model_dump()
        strategy_explanations[hz] = "; ".join(reason_parts)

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
        f"Regime {regime} (mult x{shared_mult:.2f}), equity Rs {equity_rupees:,.2f}, "
        f"available cash Rs {available_cash_rupees:,.2f}, daily loss headroom Rs {daily_headroom_rupees:,.2f}. "
        f"Shared portfolio risk budget: Rs {shared_portfolio_risk_rupees:,.2f} ({shared_portfolio_risk_pct:.2f}%). "
        f"Authorization changes requested: {len(auth_changes)}. Multibagger remains RESEARCH_ONLY."
    )
    return {
        "recommended_book": StrategyBook.model_validate({"strategies": recommended_strategies}).model_dump(),
        "auth_changes": auth_changes,
        "requires_user_approval": requires_approval,
        "confidence": confidence,
        "explanation": summary,
        "strategy_explanations": strategy_explanations,
        "safety_clamps": safety_clamps,
        "shared_risk_budget": {
            "equity_rupees": round(equity_rupees, 2),
            "available_cash_rupees": round(available_cash_rupees, 2),
            "daily_loss_headroom_rupees": round(daily_headroom_rupees, 2),
            "regime_multiplier": regime_mult,
            "combined_multiplier": shared_mult,
            "portfolio_risk_pct": shared_portfolio_risk_pct,
            "portfolio_risk_rupees": shared_portfolio_risk_rupees,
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
    """Arbitrate, rank, and independently size competing opportunities from the shared risk budget.

    - Multibagger / research-only ideas are strictly separated into `research_ideas` and NEVER allocated.
    - Conflicting horizons on the same symbol return `CONFLICT` and are blocked from allocation.
    - Remaining eligible candidates are ranked strictly by risk-adjusted quality, freshness,
      liquidity, and diversification (ZERO fixed strategy % ratios).
    """
    open_pos_map = {p["symbol"]: p["horizon"] for p in inputs.get("open_positions") or []}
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
        # Preliminary 1-share cost used only for cap-eligibility precheck before independent sizing
        eligible_pool.append({
            "symbol": symbol,
            "horizon": winner_hz,
            "sector": ctx.get("sector") or "UNKNOWN",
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
        existing_positions=inputs.get("open_positions") or [],
    )

    remaining_cash = int(inputs["available_cash_paise"])
    running_exposure = int(inputs["committed_paise"])
    remaining_daily_headroom = int(inputs["daily_loss_headroom_paise"])
    day = inputs.get("trading_day") or day_key()
    allocations: list[dict[str, Any]] = []

    def _fallback_fee(gross_paise: int) -> Charges:
        return Charges(legacy=max(0, round(gross_paise * 0.0005)))

    for opp in ranked:
        hz = opp["horizon"]
        cfg = book.strategies[hz]
        if not cfg.authorized or cfg.research_only or hz == "multibagger":
            continue
        terms = None
        try:
            terms = stored_terms(conn, opp["symbol"])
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
            session_max_risk_paise=cfg.max_trade_risk_rupees * 100,
            daily_loss_headroom_paise=remaining_daily_headroom,
            max_order_value_paise=max(0, remaining_cash),
            buy_fee_fn=buy_fee,
            sell_fee_fn=sell_fee,
            atr_pct=opp.get("atr_pct"),
        )
        allocations.append({
            "symbol": opp["symbol"],
            "horizon": hz,
            "composite_rank_score": opp["composite_rank_score"],
            "sizing": sized,
            "thesis": opp["thesis"],
        })
        if sized["status"] == "OK":
            remaining_cash = max(0, remaining_cash - int(sized["settlement_paise"]))
            running_exposure += int(sized["gross_paise"])
            remaining_daily_headroom = max(0, remaining_daily_headroom - int(sized["estimated_stop_loss_paise"]))

    return {
        "allocations": allocations,
        "conflicts": conflicts,
        "research_ideas": research_ideas,
        "remaining_cash_paise": remaining_cash,
        "remaining_daily_headroom_paise": remaining_daily_headroom,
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

        # Supersede any prior pending proposal
        conn.execute(
            "UPDATE main_brain_proposals SET status='SUPERSEDED', decided_at=?, decision_reason='superseded_by_newer' WHERE status='PENDING_APPROVAL'",
            (now,),
        )
        proposal_id = f"mb-{now}-{uuid4().hex[:8]}"
        status = "PENDING_APPROVAL" if rec["requires_user_approval"] else "APPLIED_SAFE_TIGHTENING"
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
                json.dumps(inputs),
                current_book.model_dump_json(),
                json.dumps(rec["recommended_book"]),
                json.dumps(rec["auth_changes"]),
                json.dumps(rec["safety_clamps"]),
            ),
        )
        new_ctrl = {**control, "last_proposal_id": proposal_id, "updated_at": now}
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (CONTROL_KEY, json.dumps(new_ctrl)))
        store.audit(
            "main_brain_proposal_created",
            {
                "proposal_id": proposal_id,
                "status": status,
                "mode": control["mode"],
                "confidence": rec["confidence"],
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
    """Explicit human approval of a Main Brain proposal. Multibagger ALWAYS stays research-only."""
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
        # Hard safety enforcement: multibagger NEVER enters order path via Main Brain approval
        if "strategies" in rec_raw and "multibagger" in rec_raw["strategies"]:
            rec_raw["strategies"]["multibagger"] = {
                **rec_raw["strategies"]["multibagger"],
                "authorized": False,
                "research_only": True,
                "exit_policy": "research_only",
            }
        # Hard safety enforcement: capital_rupees stays None (no rigid strategy bucket)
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
    # Apply only non-authorizing safe parameters while preserving current `authorized` booleans verbatim
    with store.connect() as conn:
        current_book = strategy_book.load(conn)
    synced_strats: dict[str, Any] = {}
    rec_strats = proposal["recommendation"]["recommended_book"]["strategies"]
    for hz in HORIZONS:
        cur = current_book.strategies[hz]
        rec = rec_strats[hz]
        synced_strats[hz] = {
            **rec,
            # Preserve authorization verbatim: never silently authorize!
            "authorized": cur.authorized if hz != "multibagger" else False,
            "research_only": True if hz == "multibagger" else False,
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
        "explanation": live_rec["explanation"],
        "strategy_explanations": live_rec["strategy_explanations"],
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
            "daily_realized_pnl_rupees": round(inputs["daily_realized_pnl_paise"] / 100.0, 2),
            "daily_unrealized_pnl_rupees": round(inputs["daily_unrealized_pnl_paise"] / 100.0, 2),
            "daily_loss_headroom_rupees": round(inputs["daily_loss_headroom_paise"] / 100.0, 2),
            "atr_pct": inputs["atr_pct"],
            "spread_bps": inputs["spread_bps"],
            "liquidity_score": inputs["liquidity_score"],
            "evidence_freshness": inputs["evidence_freshness"],
            "active_lessons_count": len(inputs["active_lessons"]),
            "active_controls_count": len(inputs["active_controls"]),
            "emergency_stop": inputs["emergency_stop"],
        },
        "display_names": {hz: display_name(hz) for hz in HORIZONS},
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
