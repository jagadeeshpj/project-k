"""Audit C3 regression tests for Order Flow safety invariants and cost scaling."""

from __future__ import annotations

from datetime import date, datetime
from time import time

import pytest

from backend import order_flow_backtest as ofb
from backend import order_flow_engine as ofe
from backend import order_flow_ranking as ofr
from backend.cash_equity_costs import equity_charges
from backend.core import Store
from backend.lifecycle import IST, paise
from backend.order_flow_service import OrderFlowService

ALL_RANKING_MODES = ("strongest_flow", "best_setup", "momentum_flow")
FORBIDDEN_VERDICT_KEYS = {
    "verdict",
    "risk_verdict",
    "guardian_verdict",
    "risk_guardian",
    "risk_guardian_verdict",
    "specialist_verdict",
    "decision",
    "approved",
    "approval",
}
FORBIDDEN_VERDICT_VALUES = {"APPROVE", "APPROVED", "APPROVE_BUY", "BUY_APPROVED"}


def _walk_dict(obj, path="root"):
    """Yield (key, value, path) recursively for dicts/lists."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            cur = f"{path}.{k}"
            yield str(k), v, cur
            yield from _walk_dict(v, cur)
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            yield from _walk_dict(item, f"{path}[{i}]")


def _assert_no_approval_or_guardian_verdict(payload, *, context: str):
    for key, val, path in _walk_dict(payload):
        assert key.lower() not in FORBIDDEN_VERDICT_KEYS, (
            f"{context}: forbidden verdict key {key!r} at {path}"
        )
        if isinstance(val, str):
            assert val.strip().upper() not in FORBIDDEN_VERDICT_VALUES, (
                f"{context}: forbidden verdict value {val!r} at {path}"
            )


def _sample_rank_items(now: int) -> list[dict]:
    return [
        {
            "symbol": "BULL_STRONG",
            "direction": "BULL",
            "agree": 5,
            "available_checks": 5,
            "flow_strength": 96.0,
            "change_pct": 4.2,
            "rupee_flow_cr": 12.5,
            "data_source": "LIVE",
            "data_age_seconds": 1.0,
            "liquidity_score": 90.0,
            "as_of": now,
            "buy_eligible": True,  # attempt to spoof eligibility — must be overridden
            "best_ob": {
                "active": True,
                "side": "BULL",
                "status": "IN_ZONE",
                "distance_pct": 0.0,
                "quality_score": 95.0,
                "impulse_strength": 2.2,
            },
        },
        {
            "symbol": "BEAR_STRONG",
            "direction": "BEAR",
            "agree": 5,
            "available_checks": 5,
            "flow_strength": 91.0,
            "change_pct": -3.8,
            "rupee_flow_cr": -9.2,
            "data_source": "LIVE",
            "data_age_seconds": 2.0,
            "liquidity_score": 85.0,
            "as_of": now,
            "buy_eligible": True,
            "best_ob": {
                "active": True,
                "side": "BEAR",
                "status": "IN_ZONE",
                "distance_pct": 0.0,
                "quality_score": 92.0,
                "impulse_strength": 2.4,
            },
        },
        {
            "symbol": "NEUTRAL_ITEM",
            "direction": "NEUTRAL",
            "agree": 0,
            "available_checks": 5,
            "flow_strength": 10.0,
            "change_pct": 0.1,
            "data_source": "SIMULATED",
            "data_age_seconds": 0.0,
            "liquidity_score": 50.0,
            "as_of": now,
            "buy_eligible": True,
        },
        {
            "symbol": "STALE_EXCLUDED",
            "direction": "BULL",
            "agree": 5,
            "available_checks": 5,
            "flow_strength": 99.0,
            "change_pct": 5.0,
            "data_source": "LIVE",
            "data_age_seconds": 999.0,
            "liquidity_score": 95.0,
            "as_of": now - 999,
            "buy_eligible": True,
        },
    ]


@pytest.mark.parametrize("mode", ALL_RANKING_MODES)
@pytest.mark.parametrize("allow_historical", [True, False])
def test_rank_setups_always_sets_buy_eligible_false(mode, allow_historical):
    now = int(time())
    ranked = ofr.rank_setups(
        _sample_rank_items(now),
        mode=mode,
        allow_historical=allow_historical,
    )
    all_rows = [
        *ranked["bullish"],
        *ranked["bearish"],
        *ranked["neutral"],
        *ranked["excluded"],
    ]
    assert len(all_rows) == 4
    for row in all_rows:
        assert row["buy_eligible"] is False, (
            f"mode={mode} allow_historical={allow_historical} symbol={row['symbol']} "
            f"had buy_eligible={row['buy_eligible']!r}"
        )
    _assert_no_approval_or_guardian_verdict(ranked, context=f"rank_setups({mode})")


def test_order_flow_modules_never_emit_approve_or_risk_guardian_verdict(tmp_path):
    # 1. order_flow_engine
    tape = ofe.AggressorTape(min_samples=2)
    t0 = int(datetime(2026, 12, 18, 10, 0, tzinfo=IST).timestamp())
    tape.on_tick("INFY", {"price": 100.0, "volume": 1000, "trade_time": t0, "depth": ((99.5, 500, 100.5, 100),)})
    tape.on_tick("INFY", {"price": 100.5, "volume": 1500, "trade_time": t0 + 1, "depth": ((99.5, 500, 100.5, 100),)})
    tape.on_tick("INFY", {"price": 101.0, "volume": 2000, "trade_time": t0 + 2, "depth": ((100.0, 500, 101.0, 100),)})
    tape_snap = tape.snapshot("INFY")
    _assert_no_approval_or_guardian_verdict(tape_snap, context="AggressorTape.snapshot")

    imb = ofe.compute_order_book_imbalance(((100.0, 800, 100.5, 100),), ltp=100.2)
    _assert_no_approval_or_guardian_verdict(imb, context="compute_order_book_imbalance")

    vp = ofe.build_volume_profile(
        [{"time": t0, "open": 100.0, "high": 102.0, "low": 99.5, "close": 101.8, "volume": 5000}],
        tape_snapshot=tape_snap,
    )
    _assert_no_approval_or_guardian_verdict(vp, context="build_volume_profile")

    checks = ofe.evaluate_five_checks(
        ltp=105.0,
        vwap=100.0,
        poc=101.0,
        buy_pct=75.0,
        buy_pct_source="TAPE_QUOTE_RULE",
        cvd=50000.0,
        imbalance_pct=40.0,
    )
    _assert_no_approval_or_guardian_verdict(checks, context="evaluate_five_checks")

    scored = ofe.score_universe_flow(
        [
            {
                "symbol": "INFY",
                "buy_pct": 75.0,
                "rupee_flow_cr": 8.0,
                "imbalance_pct": 40.0,
                "vwap_pct": 5.0,
                "atr_pct": 1.2,
                "change_pct": 3.5,
                **checks,
            }
        ]
    )
    _assert_no_approval_or_guardian_verdict(scored, context="score_universe_flow")

    # 2. order_flow_service (fixture mode)
    store = Store(str(tmp_path / "of_audit_c3.db"))
    svc = OrderFlowService(lambda: store, None, lambda: True)
    for mode in ALL_RANKING_MODES:
        snap = svc.compute_universe_snapshot(mode=mode, force=(mode == ALL_RANKING_MODES[0]))
        assert snap["real_broker_order_available"] is False
        _assert_no_approval_or_guardian_verdict(snap, context=f"compute_universe_snapshot({mode})")
        for row in (*snap["bullish"], *snap["bearish"], *snap["neutral"], *snap["excluded"]):
            assert row["buy_eligible"] is False

    _assert_no_approval_or_guardian_verdict(svc.volume_profile_for("INFY"), context="volume_profile_for")
    _assert_no_approval_or_guardian_verdict(svc.order_blocks_view(), context="order_blocks_view")
    _assert_no_approval_or_guardian_verdict(svc.symbol_ai_evidence("INFY"), context="symbol_ai_evidence")
    _assert_no_approval_or_guardian_verdict(svc.edge_view(), context="edge_view")
    bt = svc.execute_backtest({"mode": "flow_only", "min_confluence": 3})
    _assert_no_approval_or_guardian_verdict(bt, context="execute_backtest")


def _expected_round_trip_cost_pct(
    price: float, *, day: date, product: str, slippage_bps: float, notional_rupees: float
) -> float:
    qty = max(1, int(notional_rupees // price))
    notional_paise = max(100, paise(price * qty))
    buy_c = equity_charges(notional_paise, day=day, product=product, side="BUY", exchange="NSE").total
    sell_c = equity_charges(
        notional_paise,
        day=day,
        product=product,
        side="SELL",
        exchange="NSE",
        dp_due=(product == "delivery"),
    ).total
    return 100.0 * (buy_c + sell_c) / notional_paise + 2.0 * (slippage_bps / 100.0)


@pytest.mark.parametrize("product", ["delivery", "intraday"])
@pytest.mark.parametrize("notional_rupees", [1000.0, 2500.0, 10000.0, 50000.0])
def test_round_trip_cost_pct_matches_equity_charges_on_actual_notional(product, notional_rupees):
    day = date(2026, 12, 18)
    price = 100.0
    slippage_bps = 5.0
    got = ofb._round_trip_cost_pct(
        price,
        day=day,
        product=product,
        slippage_bps=slippage_bps,
        notional_rupees=notional_rupees,
    )
    expected = _expected_round_trip_cost_pct(
        price,
        day=day,
        product=product,
        slippage_bps=slippage_bps,
        notional_rupees=notional_rupees,
    )
    assert got == pytest.approx(expected, abs=1e-9)


def test_round_trip_cost_pct_scales_flat_fee_drag_down_with_higher_notional():
    day = date(2026, 12, 18)
    price = 100.0
    slippage_bps = 5.0

    # Delivery has flat DP fee (Rs 20 + GST): higher notional => strictly lower % drag
    deliv_10sh = ofb._round_trip_cost_pct(price, day=day, product="delivery", slippage_bps=slippage_bps, notional_rupees=1000.0)
    deliv_default = ofb._round_trip_cost_pct(price, day=day, product="delivery", slippage_bps=slippage_bps)  # Rs 2500 (25 shares)
    deliv_10k = ofb._round_trip_cost_pct(price, day=day, product="delivery", slippage_bps=slippage_bps, notional_rupees=10000.0)

    assert deliv_default < deliv_10sh
    assert deliv_10k < deliv_default
    assert deliv_default == pytest.approx(
        _expected_round_trip_cost_pct(price, day=day, product="delivery", slippage_bps=slippage_bps, notional_rupees=2500.0),
        abs=1e-9,
    )

    # Intraday hits flat Rs 20 brokerage cap above Rs 20,000 notional
    intra_10sh = ofb._round_trip_cost_pct(price, day=day, product="intraday", slippage_bps=slippage_bps, notional_rupees=1000.0)
    intra_50k = ofb._round_trip_cost_pct(price, day=day, product="intraday", slippage_bps=slippage_bps, notional_rupees=50000.0)
    assert intra_50k < intra_10sh

    # High-priced stock floors qty to 1 share (actual notional = paise(4000 * 1))
    high_px = 4000.0
    got_high = ofb._round_trip_cost_pct(high_px, day=day, product="delivery", slippage_bps=slippage_bps, notional_rupees=2500.0)
    expected_high = _expected_round_trip_cost_pct(high_px, day=day, product="delivery", slippage_bps=slippage_bps, notional_rupees=4000.0)
    assert got_high == pytest.approx(expected_high, abs=1e-9)


def test_run_order_flow_backtest_passes_and_records_cost_notional_rupees():
    bars = []
    start = int(datetime(2026, 11, 2, 10, 0, tzinfo=IST).timestamp())
    for i in range(180):
        base = 100.0 + (i % 15) * 0.4 + (i // 15) * 0.05
        if i % 12 == 7:
            bars.append({"time": start + i * 300, "open": base + 0.3, "high": base + 0.5, "low": base - 0.5, "close": base - 0.3, "volume": 3000})
        elif i % 12 == 8:
            bars.append({"time": start + i * 300, "open": base - 0.2, "high": base + 2.8, "low": base - 0.3, "close": base + 2.6, "volume": 5000})
        else:
            bars.append({"time": start + i * 300, "open": base, "high": base + 0.6, "low": base - 0.4, "close": base + 0.1, "volume": 2000})

    bt_default = ofb.run_order_flow_backtest({"TEST100": bars}, mode="flow_only", min_confluence=3, product="delivery")
    bt_10sh = ofb.run_order_flow_backtest({"TEST100": bars}, mode="flow_only", min_confluence=3, product="delivery", notional_rupees=1000.0)
    bt_10k = ofb.run_order_flow_backtest({"TEST100": bars}, mode="flow_only", min_confluence=3, product="delivery", notional_rupees=10000.0)

    assert bt_default["params"]["cost_notional_rupees"] == 2500.0
    assert bt_10sh["params"]["cost_notional_rupees"] == 1000.0
    assert bt_10k["params"]["cost_notional_rupees"] == 10000.0
    assert bt_default["overall"]["sample_count"] > 0
    assert bt_10k["overall"]["total_cost_pct"] < bt_default["overall"]["total_cost_pct"] < bt_10sh["overall"]["total_cost_pct"]
