"""Order Flow + Order Block setup ranking with freshness and liquidity gates.

Three ranking modes:
1. strongest_flow  — clean institutional order flow (confluence + flow strength)
2. best_setup      — Flow (50%) + Aligned OB Quality/Proximity (30%) + Momentum/Timing (20%)
3. momentum_flow   — Momentum (40%) + Flow Strength (45%) + Liquidity (15%)

Never labels any preliminary ranking BUY ELIGIBLE.
"""

from __future__ import annotations

from datetime import datetime
from math import isfinite
from typing import Literal

from backend.lifecycle import IST

RankingMode = Literal["strongest_flow", "best_setup", "momentum_flow"]

ELIGIBILITY_NOTE = (
    "Preliminary order-flow signal only — NOT BUY ELIGIBLE. "
    "Requires unanimous 5-specialist consensus and independent Risk Guardian approval."
)


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def _ob_setup_pts(best_ob: dict | None, direction: str) -> tuple[float, list[str]]:
    """Score aligned active Order Block (0–30 pts). Penalizes wide/exhausted/opposing blocks."""
    if not best_ob or not best_ob.get("active"):
        return 0.0, ["no active aligned OB"]
    if direction in ("BULL", "BEAR") and best_ob.get("side") != direction:
        return 0.0, ["OB opposes flow direction"]

    status = best_ob.get("status")
    dist = float(best_ob.get("distance_pct") if best_ob.get("distance_pct") is not None else 99.0)
    qual = float(best_ob.get("quality_score") or 0.0)
    imp = float(best_ob.get("impulse_strength") or 0.0)

    # Quality (0..18) + Proximity/Status (0..12)
    q_pts = _clamp(qual / 100.0) * 18.0
    if status == "IN_ZONE" or dist == 0.0:
        p_pts = 12.0
    elif status == "RETESTED_HELD" and dist <= 0.5:
        p_pts = 10.5
    elif dist <= 0.5:
        p_pts = 9.0
    elif dist <= 1.0:
        p_pts = 6.5
    elif dist <= 1.5:
        p_pts = 4.0
    else:
        p_pts = 0.0

    notes = [f"{status} ({dist:.2f}% away, Q={qual:.0f})"]
    penalty = 0.0
    if imp >= 5.0:
        penalty = 5.0
        notes.append(f"exhausted impulse penalized ({imp:.1f}x)")
    return round(max(0.0, q_pts + p_pts - penalty), 2), notes


def _session_timing_pts(ts: float | None) -> float:
    if ts is None:
        return 5.0
    dt = datetime.fromtimestamp(ts, IST)
    mins = dt.hour * 60 + dt.minute
    if 10 * 60 <= mins <= 14 * 60 + 30:
        return 10.0
    if 9 * 60 + 15 <= mins < 10 * 60:
        return 6.0
    if 14 * 60 + 30 < mins <= 15 * 60 + 30:
        return 2.0
    return 5.0


def rank_setups(
    items: list[dict],
    *,
    mode: RankingMode = "best_setup",
    max_quote_age_seconds: float = 120.0,
    min_liquidity_score: float = 0.0,
    allow_historical: bool = True,
) -> dict:
    """Apply freshness & liquidity gates, compute mode scores, and return split Bull/Bear lists."""
    eligible: list[dict] = []
    excluded: list[dict] = []

    for raw in items:
        item = dict(raw)
        gate_reasons: list[str] = []
        src = str(item.get("data_source") or "UNAVAILABLE")
        age = item.get("data_age_seconds")
        liq = float(item.get("liquidity_score") or 0.0)

        # Freshness gate
        if src == "UNAVAILABLE":
            gate_reasons.append("No price/bar data available")
        elif not allow_historical and src not in ("LIVE", "LIVE_TAPE", "SIMULATED"):
            gate_reasons.append(f"Non-live source ({src}) rejected in strict live mode")
        elif src == "LIVE" and age is not None and age > max_quote_age_seconds:
            gate_reasons.append(f"Stale live quote ({age:.0f}s > {max_quote_age_seconds:.0f}s)")

        # Liquidity gate (only enforced when book liquidity data is supplied or explicitly requested > 0)
        if min_liquidity_score > 0 and item.get("imbalance_source") != "UNAVAILABLE" and liq < min_liquidity_score:
            gate_reasons.append(f"Low liquidity score ({liq:.1f} < {min_liquidity_score:.1f})")

        item["gates_passed"] = not gate_reasons
        item["gate_reasons"] = gate_reasons
        item["buy_eligible"] = False
        item["eligibility_note"] = ELIGIBILITY_NOTE

        if gate_reasons:
            excluded.append(item)
            continue

        flow = float(item.get("flow_strength") or 0.0)
        chg = abs(float(item.get("change_pct") or 0.0)) if item.get("change_pct") is not None else 0.0
        direction = item.get("direction", "NEUTRAL")
        best_ob = item.get("best_ob")
        ob_pts, ob_notes = _ob_setup_pts(best_ob, direction)
        mom_pts = round(_clamp(chg / 5.0) * 10.0, 2)
        timing_pts = _session_timing_pts(item.get("as_of"))

        if mode == "strongest_flow":
            score = round(flow, 1)
            breakdown = {"flow_pts": round(flow, 2), "ob_pts": 0.0, "momentum_pts": 0.0, "timing_pts": 0.0}
        elif mode == "momentum_flow":
            mom40 = round(_clamp(chg / 5.0) * 40.0, 2)
            flow45 = round(_clamp(flow / 100.0) * 45.0, 2)
            liq15 = round(_clamp(liq / 100.0) * 15.0, 2)
            score = round(mom40 + flow45 + liq15, 1)
            breakdown = {"flow_pts": flow45, "ob_pts": 0.0, "momentum_pts": mom40, "liquidity_pts": liq15}
        else:
            # best_setup: Flow (50%) + Aligned OB (30%) + Momentum (10%) + Timing (10%)
            flow50 = round(_clamp(flow / 100.0) * 50.0, 2)
            score = round(flow50 + ob_pts + mom_pts + timing_pts, 1)
            breakdown = {"flow_pts": flow50, "ob_pts": ob_pts, "momentum_pts": mom_pts, "timing_pts": timing_pts}

        item["setup_score"] = score
        item["score_breakdown"] = breakdown
        item["rank_mode"] = mode
        item["rank_explanation"] = "; ".join(ob_notes)
        eligible.append(item)

    def sort_key(x: dict):
        if mode == "strongest_flow":
            return (x.get("agree", 0), x.get("flow_strength", 0.0), abs(x.get("rupee_flow_cr") or 0.0))
        if mode == "momentum_flow":
            return (x.get("setup_score", 0.0), abs(x.get("change_pct") or 0.0), x.get("flow_strength", 0.0))
        return (x.get("setup_score", 0.0), x.get("agree", 0), x.get("flow_strength", 0.0))

    bullish = sorted([x for x in eligible if x.get("direction") == "BULL"], key=sort_key, reverse=True)
    bearish = sorted([x for x in eligible if x.get("direction") == "BEAR"], key=sort_key, reverse=True)
    neutral = sorted([x for x in eligible if x.get("direction") == "NEUTRAL"], key=lambda x: x.get("setup_score", 0.0), reverse=True)

    return {
        "mode": mode,
        "bullish": bullish,
        "bearish": bearish,
        "neutral": neutral,
        "excluded": excluded,
        "counts": {
            "total": len(items),
            "eligible": len(eligible),
            "bullish": len(bullish),
            "bearish": len(bearish),
            "neutral": len(neutral),
            "excluded": len(excluded),
        },
        "eligibility_note": ELIGIBILITY_NOTE,
    }
