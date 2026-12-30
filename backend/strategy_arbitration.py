"""Multi-strategy opportunity arbitration (same-symbol deduplication & cross-symbol ranking).

Safety & quality invariants:
- Preserves every strategy's independent thesis for full transparency.
- Detects conflicting horizons (e.g. one enabled strategy signaling EXIT_CANDIDATE while
  another signals BUY_CANDIDATE) and fails closed with `verdict="CONFLICT"`, `allow_order=False`.
- Strictly prevents duplicate orders when a symbol is already held.
- Excludes DISABLED, INSUFFICIENT_DATA, BLOCKED, and speculative RESEARCH_IDEA signals from
  actionable BUY selection.
- Ranks competing opportunities purely by expected risk-adjusted opportunity quality,
  evidence freshness, liquidity, and portfolio diversification — ZERO rigid strategy % quotas.
"""
from __future__ import annotations

import json
import sqlite3
from time import time
from typing import Any

from backend.strategy_book import canonical_horizon, ensure_strategy_schema
from backend.strategy_engines import StrategySignal

_FRESHNESS_WEIGHT: dict[str, float] = {
    "FRESH": 1.0,
    "AGING": 0.75,
    "STALE": 0.0,
    "MISSING": 0.0,
}


def _opportunity_quality(sig: StrategySignal) -> float:
    rr = float(sig.reward_risk or 0.0)
    if rr <= 0:
        return 0.0
    fw = _FRESHNESS_WEIGHT.get(sig.evidence_freshness, 0.0)
    lw = max(0.1, min(1.0, float(sig.liquidity_score or 0.5)))
    # Expected risk-adjusted quality score: bounded R:R * confidence * freshness * liquidity
    return round(min(4.0, rr) * max(0.0, min(1.0, sig.confidence)) * fw * lw, 4)


def arbitrate_same_symbol(
    symbol: str,
    signals: list[StrategySignal],
    *,
    open_positions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Deduplicate signals for one symbol, detect horizon conflicts, and pick best eligible strategy."""
    sym = symbol.upper()
    held_map = {str(k).upper(): canonical_horizon(v) for k, v in (open_positions or {}).items()}
    theses = {
        s.horizon: {
            "display_name": s.display_name,
            "action": s.action,
            "direction": s.direction,
            "confidence": s.confidence,
            "reward_risk": s.reward_risk,
            "thesis": s.thesis,
            "speculative_only": s.speculative_only,
            "reasons": list(s.reasons),
        }
        for s in signals
    }
    research_ideas = [s.to_dict() for s in signals if s.action == "RESEARCH_IDEA" or s.speculative_only]

    eligible_buys = [
        s for s in signals
        if s.enabled and not s.speculative_only and s.action == "BUY_CANDIDATE"
    ]
    exits = [s for s in signals if s.enabled and s.action == "EXIT_CANDIDATE"]

    # Conflict check: opposing enabled horizons on the same symbol
    if eligible_buys and exits:
        exit_names = ", ".join(sorted(s.display_name for s in exits))
        buy_names = ", ".join(sorted(s.display_name for s in eligible_buys))
        return {
            "symbol": sym,
            "verdict": "CONFLICT",
            "winner": None,
            "allow_order": False,
            "reason": f"Conflicting horizons: BUY ({buy_names}) vs EXIT ({exit_names})",
            "candidate_horizons": sorted(s.horizon for s in eligible_buys),
            "conflicting_horizons": sorted(s.horizon for s in exits),
            "theses_by_strategy": theses,
            "research_ideas": research_ideas,
        }

    # Already held: block duplicate BUY orders, preserve existing horizon thesis
    if sym in held_map:
        held_hz = held_map[sym]
        if exits:
            return {
                "symbol": sym,
                "verdict": "EXIT_REVIEW",
                "winner": exits[0].horizon,
                "allow_order": False,
                "reason": f"Held under {held_hz}; exit signal raised by {', '.join(s.display_name for s in exits)}",
                "candidate_horizons": [held_hz],
                "conflicting_horizons": sorted(s.horizon for s in exits if s.horizon != held_hz),
                "theses_by_strategy": theses,
                "research_ideas": research_ideas,
            }
        return {
            "symbol": sym,
            "verdict": "ALREADY_HELD",
            "winner": held_hz,
            "allow_order": False,
            "reason": f"Duplicate entry prevented: {sym} already held under {held_hz}",
            "candidate_horizons": sorted(s.horizon for s in eligible_buys),
            "conflicting_horizons": [],
            "theses_by_strategy": theses,
            "research_ideas": research_ideas,
        }

    if not eligible_buys:
        if exits:
            return {
                "symbol": sym,
                "verdict": "EXIT_ONLY",
                "winner": exits[0].horizon,
                "allow_order": False,
                "reason": f"No eligible BUY; exit signal from {exits[0].display_name}",
                "candidate_horizons": [],
                "conflicting_horizons": [],
                "theses_by_strategy": theses,
                "research_ideas": research_ideas,
            }
        return {
            "symbol": sym,
            "verdict": "RESEARCH_ONLY" if research_ideas else "NO_ELIGIBLE_STRATEGY",
            "winner": None,
            "allow_order": False,
            "reason": (
                "Speculative research idea only; not an executable trade candidate"
                if research_ideas
                else "No enabled strategy produced an eligible BUY_CANDIDATE"
            ),
            "candidate_horizons": [],
            "conflicting_horizons": [],
            "theses_by_strategy": theses,
            "research_ideas": research_ideas,
        }

    ranked = sorted(
        eligible_buys,
        key=lambda s: (-_opportunity_quality(s), -s.confidence, -(s.reward_risk or 0.0), s.horizon),
    )
    winner = ranked[0]
    return {
        "symbol": sym,
        "verdict": "SELECTED",
        "winner": winner.horizon,
        "winner_display_name": winner.display_name,
        "winner_score": _opportunity_quality(winner),
        "allow_order": True,
        "reason": (
            f"Selected {winner.display_name} (quality={_opportunity_quality(winner):.3f})"
            + (f" over {len(ranked) - 1} other eligible horizon(s)" if len(ranked) > 1 else "")
        ),
        "candidate_horizons": [s.horizon for s in ranked],
        "conflicting_horizons": [],
        "theses_by_strategy": theses,
        "research_ideas": research_ideas,
    }


def record_arbitration(conn: sqlite3.Connection, result: dict[str, Any]) -> None:
    """Persist an arbitration outcome into strategy_arbitration_log (additive audit record)."""
    ensure_strategy_schema(conn)
    conn.execute(
        """INSERT INTO strategy_arbitration_log
           (ts, symbol, winner_horizon, verdict, candidate_horizons_json, reason, details_json)
           VALUES (?,?,?,?,?,?,?)""",
        (
            int(time()),
            str(result.get("symbol") or "").upper(),
            result.get("winner"),
            str(result.get("verdict") or "UNKNOWN"),
            json.dumps(result.get("candidate_horizons") or []),
            str(result.get("reason") or "")[:400],
            json.dumps({
                "allow_order": bool(result.get("allow_order")),
                "winner_score": result.get("winner_score"),
                "conflicting_horizons": result.get("conflicting_horizons") or [],
            }),
        ),
    )


def rank_competing_opportunities(
    opportunities: list[dict[str, Any]],
    *,
    available_cash_paise: int,
    portfolio_equity_paise: int,
    existing_positions: list[dict[str, Any]] | None = None,
    max_sector_pct: float = 30.0,
    max_portfolio_exposure_pct: float = 60.0,
) -> list[dict[str, Any]]:
    """Rank competing cross-symbol opportunities across all strategies.

    Ranked strictly by expected risk-adjusted opportunity quality (net R:R * confidence),
    evidence freshness, liquidity, and portfolio diversification — ZERO predetermined strategy %.
    """
    existing = existing_positions or []
    existing_exposure = sum(int(p.get("cost_paise") or 0) for p in existing)
    sector_exposure: dict[str, int] = {}
    held_symbols: set[str] = set()
    for p in existing:
        sym = str(p.get("symbol") or "").upper()
        if sym:
            held_symbols.add(sym)
        sec = str(p.get("sector") or "UNKNOWN").upper()
        sector_exposure[sec] = sector_exposure.get(sec, 0) + int(p.get("cost_paise") or 0)

    port_limit_paise = int(max(0, portfolio_equity_paise) * (max_portfolio_exposure_pct / 100.0))
    sector_limit_paise = int(max(0, portfolio_equity_paise) * (max_sector_pct / 100.0))

    ranked: list[dict[str, Any]] = []
    for opp in opportunities:
        sym = str(opp.get("symbol") or "").upper()
        if not sym or sym in held_symbols:
            continue
        if opp.get("speculative_only") or opp.get("action") in ("DISABLED", "RESEARCH_IDEA", "BLOCKED", "INSUFFICIENT_DATA"):
            continue
        cost_paise = int(opp.get("cost_paise") or 0)
        if available_cash_paise <= 0 or cost_paise <= 0 or cost_paise > available_cash_paise:
            continue
        if existing_exposure + cost_paise > port_limit_paise:
            continue
        sec = str(opp.get("sector") or "UNKNOWN").upper()
        if sector_exposure.get(sec, 0) + cost_paise > sector_limit_paise:
            continue

        net_rr = float(opp.get("net_rr") or opp.get("reward_risk") or 0.0)
        conf = max(0.0, min(1.0, float(opp.get("confidence") or 0.0)))
        freshness = str(opp.get("evidence_freshness") or "FRESH").upper()
        fw = _FRESHNESS_WEIGHT.get(freshness, 0.0)
        if fw <= 0.0 or net_rr <= 0.0:
            continue
        liq = max(0.1, min(1.0, float(opp.get("liquidity_score") or 0.5)))
        # Diversification bonus favors sectors with lower existing weight (zero strategy-% bias)
        current_sec_share = (sector_exposure.get(sec, 0) / max(1, portfolio_equity_paise))
        div_factor = round(max(0.5, 1.0 - current_sec_share), 3)
        composite = round(min(4.0, net_rr) * conf * fw * liq * div_factor, 4)

        ranked.append({
            **opp,
            "symbol": sym,
            "horizon": canonical_horizon(opp.get("horizon") or opp.get("strategy") or "intraday"),
            "composite_rank_score": composite,
            "diversification_factor": div_factor,
            "sector_exposure_after_pct": round((sector_exposure.get(sec, 0) + cost_paise) / max(1, portfolio_equity_paise) * 100.0, 2),
        })

    return sorted(ranked, key=lambda x: (-x["composite_rank_score"], -float(x.get("confidence") or 0.0), x["symbol"]))
