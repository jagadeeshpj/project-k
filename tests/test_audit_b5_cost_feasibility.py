from datetime import date
from decimal import Decimal

import pytest

from backend.cash_equity_costs import (
    BrokeragePlan,
    adverse_price,
    equity_charges,
    horizon_cost_feasibility,
)
from backend.strategy_book import DEFAULTS


def test_intraday_vs_delivery_product_and_fees():
    intraday = horizon_cost_feasibility(
        "intraday", 10_000, 250_000, 5, stop_pct=2.0, target_pct=5.0
    )
    delivery = horizon_cost_feasibility(
        "swing", 10_000, 250_000, 5, stop_pct=2.0, target_pct=5.0
    )
    assert intraday["product"] == "intraday"
    assert delivery["product"] == "delivery"
    assert delivery["buy_fee_paise"] > intraday["buy_fee_paise"]
    assert delivery["sell_fee_paise"] > intraday["sell_fee_paise"]
    assert delivery["round_trip_cost_pct"] > intraday["round_trip_cost_pct"]
    assert intraday["net_reward_risk"] > delivery["net_reward_risk"]
    assert intraday["feasible"] is True
    assert intraday["reason"] is None
    assert delivery["feasible"] is False
    assert delivery["reason"] == "COST_INFEASIBLE"


def test_ticket_size_500_vs_2500_vs_10000_delivery():
    swing = DEFAULTS["swing"]
    small = horizon_cost_feasibility(
        "swing", 10_000, 50_000, 5, stop_pct=swing.stop_pct, target_pct=swing.target_pct
    )
    medium = horizon_cost_feasibility(
        "swing", 10_000, 250_000, 5, stop_pct=swing.stop_pct, target_pct=swing.target_pct
    )
    large = horizon_cost_feasibility(
        "swing", 10_000, 1_000_000, 5, stop_pct=swing.stop_pct, target_pct=swing.target_pct
    )
    assert small["qty"] < medium["qty"] < large["qty"]
    assert small["round_trip_cost_pct"] > medium["round_trip_cost_pct"] > large["round_trip_cost_pct"]
    assert small["net_reward_risk"] < medium["net_reward_risk"] < large["net_reward_risk"]
    # Fixed delivery DP (₹20 + GST = ₹23.60) and 2.5% delivery brokerage cap overwhelm small swing tickets.
    assert small["feasible"] is False
    assert small["reason"] == "COST_INFEASIBLE"
    assert large["feasible"] is False
    assert large["reason"] == "COST_INFEASIBLE"

    # A wider delivery horizon (short_term 8%/16%) clears 1.5x at ₹10,000 / 5 bps.
    short_term = DEFAULTS["short_term"]
    st_large = horizon_cost_feasibility(
        "short_term", 10_000, 1_000_000, 5, stop_pct=short_term.stop_pct, target_pct=short_term.target_pct
    )
    assert st_large["feasible"] is True
    assert st_large["reason"] is None


def test_high_vs_low_spread_5_vs_50_bps():
    low = horizon_cost_feasibility(
        "intraday", 10_000, 1_000_000, 5, stop_pct=2.0, target_pct=4.5
    )
    high = horizon_cost_feasibility(
        "intraday", 10_000, 1_000_000, 50, stop_pct=2.0, target_pct=4.5
    )
    assert high["slip_impact_spread_paise"] > low["slip_impact_spread_paise"]
    assert high["round_trip_cost_pct"] > low["round_trip_cost_pct"]
    assert high["net_reward_risk"] < low["net_reward_risk"]
    assert low["feasible"] is True
    assert low["reason"] is None
    assert high["feasible"] is False
    assert high["reason"] == "COST_INFEASIBLE"

    # Default intraday (2%/4%) is already COST_INFEASIBLE at 5 bps under 5+5 bps slip/impact.
    default_intra = DEFAULTS["intraday"]
    di = horizon_cost_feasibility(
        "intraday", 10_000, 1_000_000, 5, stop_pct=default_intra.stop_pct, target_pct=default_intra.target_pct
    )
    assert di["feasible"] is False
    assert di["reason"] == "COST_INFEASIBLE"


def test_zero_affordable_shares_is_cost_infeasible():
    res = horizon_cost_feasibility(
        "swing", 100_000, 50_000, 10, stop_pct=5.0, target_pct=10.0
    )
    assert res["qty"] == 0
    assert res["feasible"] is False
    assert res["reason"] == "COST_INFEASIBLE"
    assert res["net_reward_risk"] == 0.0
    assert res["round_trip_cost_pct"] == 0.0


def test_min_reward_risk_floor_and_override():
    # Floor cannot drop below 1.5 even if a caller passes a lower value.
    at_floor = horizon_cost_feasibility(
        "swing", 10_000, 50_000, 5, stop_pct=5.0, target_pct=10.0, min_reward_risk=1.0
    )
    assert at_floor["min_reward_risk"] == 1.5
    assert at_floor["feasible"] is False
    assert at_floor["reason"] == "COST_INFEASIBLE"

    # Raising min_reward_risk above the net R:R flips feasible to False with COST_INFEASIBLE.
    strict = horizon_cost_feasibility(
        "intraday", 10_000, 1_000_000, 5, stop_pct=2.0, target_pct=4.0, min_reward_risk=2.0
    )
    assert strict["min_reward_risk"] == 2.0
    assert strict["net_reward_risk"] < 2.0
    assert strict["feasible"] is False
    assert strict["reason"] == "COST_INFEASIBLE"


def test_exact_arithmetic_matches_adverse_price_and_equity_charges():
    price = 10_000
    budget = 500_000
    spread = 15
    slip = 5
    impact = 5
    plan = BrokeragePlan(intraday_bps=Decimal(6))
    day = "2026-12-27"
    res = horizon_cost_feasibility(
        "intraday",
        price,
        budget,
        spread,
        stop_pct=2.0,
        target_pct=4.0,
        plan=plan,
        slippage_bps=slip,
        impact_bps=impact,
        day=day,
    )
    entry_fill = adverse_price(price, "BUY", spread_bps=spread, slippage_bps=slip, impact_bps=impact)
    stop_fill = adverse_price(9_800, "SELL", spread_bps=spread, slippage_bps=slip, impact_bps=impact)
    target_fill = adverse_price(10_400, "SELL", spread_bps=spread, slippage_bps=slip, impact_bps=impact)
    qty = res["qty"]
    buy_fee = equity_charges(qty * entry_fill, day=date.fromisoformat(day), product="intraday", side="BUY", plan=plan).total
    sell_fee = equity_charges(qty * target_fill, day=date.fromisoformat(day), product="intraday", side="SELL", plan=plan).total
    stop_fee = equity_charges(qty * stop_fill, day=date.fromisoformat(day), product="intraday", side="SELL", plan=plan).total
    friction = qty * ((entry_fill - price) + (10_400 - target_fill))

    assert res["entry_fill_paise"] == entry_fill
    assert res["stop_fill_paise"] == stop_fill
    assert res["target_fill_paise"] == target_fill
    assert res["buy_fee_paise"] == buy_fee
    assert res["sell_fee_paise"] == sell_fee
    assert res["stop_sell_fee_paise"] == stop_fee
    assert res["slip_impact_spread_paise"] == friction
    assert res["round_trip_cost_paise"] == buy_fee + sell_fee + friction
    assert res["round_trip_cost_pct"] == pytest.approx(
        (buy_fee + sell_fee + friction) / (qty * price) * 100, abs=1e-4
    )
    assert res["net_risk_paise"] == (entry_fill - stop_fill) * qty + buy_fee + stop_fee
    assert res["net_reward_paise"] == (target_fill - entry_fill) * qty - buy_fee - sell_fee
    assert res["net_reward_risk"] == pytest.approx(res["net_reward_paise"] / res["net_risk_paise"])
    assert res["reason"] == (None if res["feasible"] else "COST_INFEASIBLE")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"price_paise": 0, "budget_paise": 100_000, "spread_bps": 5, "stop_pct": 2.0, "target_pct": 4.0},
        {"price_paise": 10_000, "budget_paise": -1, "spread_bps": 5, "stop_pct": 2.0, "target_pct": 4.0},
        {"price_paise": 10_000, "budget_paise": 100_000, "spread_bps": 5, "stop_pct": 0.0, "target_pct": 4.0},
        {"price_paise": 10_000, "budget_paise": 100_000, "spread_bps": 5, "stop_pct": 100.0, "target_pct": 4.0},
        {"price_paise": 10_000, "budget_paise": 100_000, "spread_bps": 5, "stop_pct": 2.0, "target_pct": 0.0},
    ],
)
def test_invalid_inputs_raise_value_error(kwargs):
    with pytest.raises(ValueError):
        horizon_cost_feasibility("intraday", **kwargs)
