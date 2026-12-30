"""Central deterministic dynamic position-sizing engine (integer paise).

Replaces rigid fixed strategy capital-allocation percentages / buckets with
risk-based, exposure-aware, volatility-scaled, liquidity-constrained sizing.

Hard safety invariants:
- NEVER invents a missing stop-loss or risk estimate: returns INSUFFICIENT_DATA.
- Preserves available cash, max order value (PAPER_BUY_CAP), max position exposure,
  max portfolio exposure, correlated-position exposure, liquidity participation cap,
  exchange circuit restrictions, and daily loss headroom.
- Zero hardcoded strategy % buckets and zero hardcoded `available // 100` ratios.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any, Callable

from backend.cash_equity_costs import Charges, affordable_shares


@dataclass(frozen=True)
class DynamicSizingRequest:
    available_cash_paise: int
    portfolio_equity_paise: int
    existing_exposure_paise: int
    entry_paise: int
    stop_paise: int | None
    volume: int | None
    risk_per_trade_pct: float
    max_trade_risk_paise: int
    max_position_exposure_pct: float
    max_portfolio_exposure_pct: float
    session_max_risk_paise: int
    daily_loss_headroom_paise: int
    max_order_value_paise: int
    buy_fee_fn: Callable[[int], Charges]
    sell_fee_fn: Callable[[int], Charges]
    atr_pct: float | None = None
    adv_shares: int | None = None
    correlated_exposure_paise: int = 0
    max_correlated_exposure_pct: float = 30.0
    max_participation_rate: float = 0.001
    circuit_lower_paise: int | None = None
    circuit_upper_paise: int | None = None
    strategy_ceiling_paise: int | None = None
    hard_max_qty: int = 10_000


def _fail(status: str, reason: str, *, binding_constraint: str, caps_applied: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "sizing_method": "dynamic_risk_based",
        "quantity": 0,
        "reason": reason,
        "binding_constraint": binding_constraint,
        "caps_applied": caps_applied or {},
    }


def compute_dynamic_position_size(
    *,
    available_cash_paise: int,
    portfolio_equity_paise: int,
    existing_exposure_paise: int,
    entry_paise: int,
    stop_paise: int | None,
    volume: int | None,
    strategy_config: Any,
    session_max_risk_paise: int,
    daily_loss_headroom_paise: int,
    max_order_value_paise: int,
    buy_fee_fn: Callable[[int], Charges],
    sell_fee_fn: Callable[[int], Charges] | None = None,
    atr_pct: float | None = None,
    adv_shares: int | None = None,
    correlated_exposure_paise: int = 0,
    max_correlated_exposure_pct: float = 30.0,
    max_participation_rate: float = 0.001,
    circuit_lower_paise: int | None = None,
    circuit_upper_paise: int | None = None,
    strategy_ceiling_paise: int | None = None,
    hard_max_qty: int = 10_000,
    requested_quantity: int | None = None,
) -> dict[str, Any]:
    """Compute fee-inclusive dynamic share quantity using integer-paise math.

    Returns a dict with ``status`` in ``{"OK", "INSUFFICIENT_DATA", "BLOCKED"}``.
    """
    if sell_fee_fn is None:
        sell_fee_fn = buy_fee_fn

    if type(entry_paise) is not int or entry_paise <= 0:
        return _fail("INSUFFICIENT_DATA", "Valid positive entry price is required for position sizing",
                     binding_constraint="entry_price")
    if stop_paise is None or type(stop_paise) is not int or stop_paise <= 0 or stop_paise >= entry_paise:
        return _fail("INSUFFICIENT_DATA", "No valid protective stop for position sizing",
                     binding_constraint="stop_loss")
    if volume is None or type(volume) is not int or volume <= 0:
        return _fail("INSUFFICIENT_DATA", "Verified intraday volume is required for position sizing",
                     binding_constraint="volume")
    if (
        circuit_lower_paise is not None
        and circuit_upper_paise is not None
        and not (circuit_lower_paise < entry_paise < circuit_upper_paise)
    ):
        return _fail("BLOCKED", "Entry price is outside exchange circuit limits",
                     binding_constraint="circuit_limit")
    if available_cash_paise <= 0:
        return _fail("BLOCKED", "Insufficient available paper cash for position sizing",
                     binding_constraint="available_cash")
    if portfolio_equity_paise <= 0:
        return _fail("BLOCKED", "Portfolio equity must be positive for dynamic sizing",
                     binding_constraint="portfolio_equity")
    if daily_loss_headroom_paise <= 0:
        return _fail("BLOCKED", "One share exceeds the remaining daily loss headroom; new entries blocked",
                     binding_constraint="daily_loss")

    # Strategy parameters (read safely from Strategy model; when no strategy is attached,
    # session PAPER_BUY_CAP / cash / risk limits govern without synthetic 20%/60% caps).
    if strategy_config is not None:
        risk_pct = float(getattr(strategy_config, "risk_per_trade_pct", 1.0) or 1.0)
        max_trade_risk_rupees = int(getattr(strategy_config, "max_trade_risk_rupees", 250) or 250)
        max_pos_pct = float(getattr(strategy_config, "max_position_exposure_pct", 20.0) or 20.0)
        max_port_pct = float(getattr(strategy_config, "max_portfolio_exposure_pct", 60.0) or 60.0)
        research_only = bool(getattr(strategy_config, "research_only", False))
    else:
        risk_pct = 5.0
        max_trade_risk_rupees = 10_000_000
        max_pos_pct = 100.0
        max_port_pct = 100.0
        research_only = False
    if research_only:
        return _fail("BLOCKED", "Strategy is marked research-only and cannot size executable orders",
                     binding_constraint="research_only")

    # 1. Dynamic risk budget (no hardcoded available // 100 ratio)
    pct_risk_paise = max(0, int(portfolio_equity_paise * (risk_pct / 100.0)))
    strategy_risk_cap = min(pct_risk_paise, max_trade_risk_rupees * 100) if strategy_config is not None else session_max_risk_paise
    base_loss_budget = min(session_max_risk_paise, strategy_risk_cap, daily_loss_headroom_paise)

    # 2. Volatility scaling (smoothly reduces risk budget when ATR% > 3.0%)
    vol_factor = 1.0
    if atr_pct is not None and isinstance(atr_pct, (int, float)) and not isinstance(atr_pct, bool) and isfinite(atr_pct) and atr_pct > 3.0:
        vol_factor = max(0.35, min(1.0, 3.0 / float(atr_pct)))
    loss_budget_paise = int(base_loss_budget * vol_factor)

    # 3. Dynamic exposure & concentration caps (no rigid strategy allocation % bucket)
    pos_cap_paise = int(portfolio_equity_paise * (max_pos_pct / 100.0))
    port_cap_paise = max(0, int(portfolio_equity_paise * (max_port_pct / 100.0)) - max(0, existing_exposure_paise))
    corr_cap_paise = max(0, int(portfolio_equity_paise * (max_correlated_exposure_pct / 100.0)) - max(0, correlated_exposure_paise))

    cap_candidates: dict[str, int] = {
        "available_cash": available_cash_paise,
        "max_order_value": max_order_value_paise,
        "position_exposure": pos_cap_paise,
        "portfolio_exposure": port_cap_paise,
        "correlation": corr_cap_paise,
    }
    if strategy_ceiling_paise is not None:
        cap_candidates["strategy_ceiling"] = max(0, int(strategy_ceiling_paise))

    buying_power_paise = min(cap_candidates.values())
    bp_limiter = min(cap_candidates, key=lambda k: cap_candidates[k])

    # 4. Liquidity participation cap
    effective_volume = min(volume, adv_shares) if (adv_shares is not None and adv_shares > 0) else volume
    liquidity_cap_qty = min(max(0, int(effective_volume * max_participation_rate)), hard_max_qty)

    # 5. Fee-inclusive affordable shares under buying power & liquidity
    safe_cap = affordable_shares(buying_power_paise, entry_paise, buy_fee_fn, maximum=liquidity_cap_qty)

    distance = entry_paise - stop_paise

    def stop_fees(gross_risk_paise: int) -> Charges:
        units = gross_risk_paise // distance
        entry_fee = buy_fee_fn(units * entry_paise)
        exit_fee = sell_fee_fn(units * stop_paise)
        return Charges(legacy=entry_fee.total + exit_fee.total)

    risk_qty = affordable_shares(loss_budget_paise, distance, stop_fees, maximum=hard_max_qty)
    quantity = affordable_shares(loss_budget_paise, distance, stop_fees, maximum=safe_cap)

    caps_applied = {
        **cap_candidates,
        "buying_power_paise": buying_power_paise,
        "loss_budget_paise": loss_budget_paise,
        "base_loss_budget_paise": base_loss_budget,
        "session_max_risk_paise": session_max_risk_paise,
        "strategy_risk_cap_paise": strategy_risk_cap,
        "daily_loss_headroom_paise": daily_loss_headroom_paise,
        "volatility_factor": round(vol_factor, 3),
        "liquidity_cap_qty": liquidity_cap_qty,
        "bp_affordable_qty": safe_cap,
        "risk_affordable_qty": risk_qty,
    }

    if quantity < 1:
        if port_cap_paise <= 0:
            reason = "Max portfolio exposure limit reached"
            limiter = "portfolio_exposure"
        elif corr_cap_paise <= 0:
            reason = "Correlated sector exposure limit reached"
            limiter = "correlation"
        elif liquidity_cap_qty < 1:
            reason = "One share exceeds the verified liquidity participation limit"
            limiter = "liquidity"
        elif safe_cap < 1:
            reason = f"One share exceeds the remaining {bp_limiter.replace('_', ' ')} limit"
            limiter = bp_limiter
        else:
            reason = "One share exceeds the remaining capital, stop-risk or participation limit"
            limiter = "risk_budget" if loss_budget_paise <= daily_loss_headroom_paise else "daily_loss"
        return _fail("BLOCKED", reason, binding_constraint=limiter, caps_applied=caps_applied)

    if requested_quantity is not None:
        if not 1 <= requested_quantity <= quantity:
            return _fail(
                "BLOCKED",
                "Rotation quantities exceed independently calculated protection or capital limits",
                binding_constraint="requested_quantity",
                caps_applied=caps_applied,
            )
        quantity = requested_quantity

    # Determine which constraint actually bound the final share count
    if quantity == risk_qty and risk_qty < safe_cap:
        if loss_budget_paise == daily_loss_headroom_paise and daily_loss_headroom_paise < min(session_max_risk_paise, strategy_risk_cap):
            binding = "daily_loss"
        else:
            binding = "risk_budget"
    elif quantity == liquidity_cap_qty and liquidity_cap_qty <= safe_cap:
        binding = "liquidity"
    else:
        binding = bp_limiter

    settlement = entry_paise * quantity
    buy_fee = buy_fee_fn(settlement).total
    est_stop_loss = quantity * distance + stop_fees(quantity * distance).total
    return {
        "status": "OK",
        "sizing_method": "dynamic_risk_based",
        "entry_paise": entry_paise,
        "stop_paise": stop_paise,
        "stop_distance_paise": distance,
        "estimated_stop_loss_paise": est_stop_loss,
        "loss_budget_paise": loss_budget_paise,
        "quantity": quantity,
        "gross_paise": settlement,
        "settlement_paise": settlement + buy_fee,
        "buying_power_paise": buying_power_paise,
        "volatility_factor": round(vol_factor, 3),
        "liquidity_cap_qty": liquidity_cap_qty,
        "binding_constraint": binding,
        "caps_applied": caps_applied,
    }
