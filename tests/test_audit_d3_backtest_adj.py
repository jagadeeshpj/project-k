"""Tests for unadjusted split-like gap and corporate action warnings in backtest and walk-forward."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from backend.backtest import BacktestRequest, Candle, run_backtest
from backend.lifecycle import IST
from backend.walkforward import WalkForwardRequest, walk_forward


def _daily_bars(prices: list[tuple[Decimal | int, Decimal | int]], start_year: int = 2026) -> list[Candle]:
    start = datetime(start_year, 1, 1, 9, 15, tzinfo=IST)
    bars = []
    for index, (open_px, close_px) in enumerate(prices):
        op = Decimal(open_px)
        cl = Decimal(close_px)
        lo = min(op, cl)
        hi = max(op, cl)
        ts = int((start + timedelta(days=index)).timestamp())
        bars.append(Candle(time=ts, open=op, high=hi, low=lo, close=cl))
    return bars


def _iso_ist(ts: int) -> str:
    return datetime.fromtimestamp(ts, IST).date().isoformat()


def test_normal_bars_produce_empty_warnings():
    bars = _daily_bars([(100 + i, 101 + i) for i in range(15)])
    result = run_backtest(BacktestRequest(strategy="buy_hold", bars=bars, capital=10000, product="delivery"))
    assert result["data_warnings"] == []
    assert result["unadjusted_dates"] == []

    wf_bars = _daily_bars([(100 + (i % 20), 101 + (i % 20)) for i in range(160)])
    wf_result = walk_forward(wf_bars, WalkForwardRequest(min_trades=2))
    assert wf_result["data_warnings"] == []
    assert wf_result["unadjusted_dates"] == []


def test_split_like_gap_warns_without_mutating_fills():
    prices = [
        (1000, 1000),
        (1000, 1000),
        (1000, 1000),
        (500, 500),  # 2:1 split-like -50% overnight gap
        (500, 505),
    ]
    bars = _daily_bars(prices)
    gap_date = _iso_ist(bars[3].time)

    result = run_backtest(BacktestRequest(
        strategy="buy_hold",
        bars=bars,
        capital=10000,
        product="delivery",
        slippage_bps=0,
        spread_bps=0,
        impact_bps=0,
    ))
    assert result["data_warnings"] == ["UNADJUSTED_WARNING"]
    assert result["unadjusted_dates"] == [gap_date]

    # Fills must remain completely unadjusted at raw bar prices.
    assert len(result["fills"]) == 1
    buy_fill = result["fills"][0]
    assert buy_fill["side"] == "BUY"
    assert buy_fill["time"] == bars[1].time
    assert buy_fill["price"] == 1000.0
    qty = buy_fill["quantity"]
    expected_ending = 10000 - qty * 1000.0 - buy_fill["fee"] + qty * 505.0
    assert result["ending_equity"] == pytest.approx(expected_ending)


@pytest.mark.parametrize("open_after_100,should_warn", [
    (Decimal("66.00"), False),   # -34%
    (Decimal("65.00"), True),    # -35% boundary
    (Decimal("134.99"), False),  # +34.99%
    (Decimal("135.00"), True),   # +35% boundary
])
def test_gap_threshold_boundary(open_after_100, should_warn):
    bars = _daily_bars([(100, 100), (100, 100), (open_after_100, open_after_100), (open_after_100, open_after_100)])
    result = run_backtest(BacktestRequest(strategy="buy_hold", bars=bars, capital=5000, product="delivery"))
    if should_warn:
        assert result["data_warnings"] == ["UNADJUSTED_WARNING"]
        assert result["unadjusted_dates"] == [_iso_ist(bars[2].time)]
    else:
        assert result["data_warnings"] == []
        assert result["unadjusted_dates"] == []


def test_explicit_corporate_action_dates_triggers_warning():
    bars = _daily_bars([(100 + i, 101 + i) for i in range(10)])
    d2 = _iso_ist(bars[2].time)
    d6 = _iso_ist(bars[6].time)

    # Matching dates trigger warning and are returned sorted & unique.
    result = run_backtest(BacktestRequest(
        strategy="buy_hold",
        bars=bars,
        capital=10000,
        product="delivery",
        corporate_action_dates=[d6, d2, d6],
    ))
    assert result["data_warnings"] == ["UNADJUSTED_WARNING"]
    assert result["unadjusted_dates"] == sorted([d2, d6])

    # Non-matching corporate action dates outside bar range produce no warning.
    unrelated = run_backtest(BacktestRequest(
        strategy="buy_hold",
        bars=bars,
        capital=10000,
        product="delivery",
        corporate_action_dates=["2020-01-01"],
    ))
    assert unrelated["data_warnings"] == []
    assert unrelated["unadjusted_dates"] == []


def test_walk_forward_detects_split_like_gap_and_explicit_dates():
    prices = []
    for i in range(160):
        base = 1000 + (i % 30) - 10 if i < 80 else 500 + (i % 30) - 10
        prices.append((base, base))
    bars = _daily_bars(prices)
    gap_date = _iso_ist(bars[80].time)

    report = walk_forward(bars, WalkForwardRequest(min_trades=2))
    assert report["data_warnings"] == ["UNADJUSTED_WARNING"]
    assert report["unadjusted_dates"] == [gap_date]

    # Existing keys remain intact.
    for key in (
        "study", "development_through", "holdout_from", "folds",
        "champion", "challenger", "result", "reasons",
        "cost_source", "cost_assumptions", "provenance_limit",
    ):
        assert key in report

    # Explicit corporate action date on smooth series also triggers warning.
    smooth = _daily_bars([(100 + (i % 20), 101 + (i % 20)) for i in range(160)])
    ca_date = _iso_ist(smooth[50].time)
    ca_report = walk_forward(smooth, WalkForwardRequest(min_trades=2, corporate_action_dates=[ca_date]))
    assert ca_report["data_warnings"] == ["UNADJUSTED_WARNING"]
    assert ca_report["unadjusted_dates"] == [ca_date]
