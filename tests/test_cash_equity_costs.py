from datetime import date, datetime
from decimal import Decimal
from time import time

import pytest

from backend.backtest import BacktestRequest, Candle, run_backtest
from backend.cash_equity_costs import (BrokeragePlan, EquityInstrument, NSE_2026, adverse_price, affordable_shares,
                                       contract_stt_increment, equity_charges, exchange_rates, target_envelope)
from tests.gate_helpers import seed_pass
from backend.core import Store, execute, snapshot
from backend.execution_trace import record_stage, timeline
from backend.lifecycle import IST, SessionSettings, active_session, authorize, enqueue, intraday_positions_to_close


@pytest.mark.parametrize("exchange,product,side,turnover,broker,with_dp", [
    ("NSE", "intraday", "BUY", 5000, 388, 388),
    ("NSE", "intraday", "SELL", 5000, 498, 498),
    ("NSE", "intraday", "SELL", 10000, 996, 996),
    ("NSE", "delivery", "BUY", 5000, 2954, 2954),
    ("NSE", "delivery", "SELL", 10000, 3398, 5758),
    ("BSE", "intraday", "BUY", 5000, 393, 393),
    ("BSE", "intraday", "SELL", 10000, 1004, 1004),
    ("BSE", "delivery", "BUY", 5000, 2959, 2959),
])
def test_fees_agree_with_sampled_upstox_account_estimator(exchange, product, side, turnover, broker, with_dp):
    # Upstox returned its authenticated estimates separately from DP on 6 Dec 2026.
    plan = BrokeragePlan(intraday_bps=Decimal(6))
    fields = {"day": NSE_2026, "exchange": exchange, "product": product, "side": side,
              "plan": plan, "bse_fee_per_crore": 375 if exchange == "BSE" else None}
    assert equity_charges(turnover * 100, **fields, dp_due=False).total == broker
    assert equity_charges(turnover * 100, **fields).total == with_dp


def test_dated_fees_partial_orders_and_settlement_stt():
    assert exchange_rates(date(2026, 2, 28), "NSE") == (297, 10)
    assert exchange_rates(NSE_2026, "NSE") == (307, 0)
    with pytest.raises(ValueError, match="earlier data"):
        exchange_rates(date(2023, 1, 1), "NSE")
    with pytest.raises(ValueError, match="BSE charges require"):
        exchange_rates(NSE_2026, "BSE")
    delivery = {"day": NSE_2026, "product": "delivery", "side": "SELL"}
    first = equity_charges(300_000, **delivery)
    rest = equity_charges(700_000, **delivery, dp_due=False, already_filled=300_000)
    full = equity_charges(1_000_000, **delivery)
    assert first.brokerage == full.brokerage == 2000 and rest.brokerage == 0
    assert first.dp == full.dp == 2000 and rest.dp == 0
    assert first.total + rest.total == full.total
    assert contract_stt_increment(0, 125) == 100
    assert contract_stt_increment(125, 125) == 200
    assert affordable_shares(500_000, 100_000, lambda gross: equity_charges(gross, **{**delivery, "side": "BUY"})) == 4
    assert adverse_price(10_000, "BUY", spread_bps=10, slippage_bps=5, impact_bps=5) == 10015


def test_account_plan_and_dp_accrual_stay_in_paper_ledger(tmp_path):
    store = Store(tmp_path / "costs.db")
    nse = EquityInstrument(exchange="NSE", isin="INE009A01021")
    bse = EquityInstrument(exchange="BSE", isin="INE009A01021", bse_fee_per_crore=375)
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 2, 500, instrument=nse)
    seed_pass(store, "BSE:INFY")
    execute(store, "BSE:INFY", "BUY", 1, 500, instrument=bse)
    execute(store, "INFY", "SELL", 1, 501)
    execute(store, "BSE:INFY", "SELL", 1, 501)
    execute(store, "INFY", "SELL", 1, 501)
    account = snapshot(Store(store.path), {})
    fees = [row["charges"] for row in account["orders"]]
    assert sum(line["dp"] for line in fees) == 2000
    assert sum(sum(line.values()) for line in fees) == account["total_fees_paise"]
    assert account["realized_before_charges_paise"] == 300
    assert account["realized_net_paise"] == 300 - account["total_fees_paise"]
    assert account["positions"] == []


def test_automatic_winddown_cannot_reclassify_or_sell_delivery(tmp_path):
    store = Store(tmp_path / "horizon.db")
    nse = EquityInstrument(exchange="NSE", isin="INE009A01021")
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 150, instrument=nse)
    session = authorize(store, SessionSettings(mode="paper", manual_buy=True, end_policy="close_intraday"), int(time()) + 3600)
    execute(store, "INFY", "BUY", 1, 150, instrument=nse, require_manual_authorization=True)
    tcs = EquityInstrument(exchange="NSE", isin="INE467B01029")
    seed_pass(store, "TCS", "c-tcs")  # seed: test bypasses engine evaluation
    execute(store, "TCS", "BUY", 1, 100, "c-tcs", instrument=tcs, issuer="INE000TEST01", managed=(98, 104), session_id=session)
    with store.connect() as conn:
        assert intraday_positions_to_close(conn, active_session(store)) == {"TCS"}
        terms = conn.execute("SELECT symbol,origin,terms->>'product' FROM paper_position_terms ORDER BY symbol").fetchall()
        assert [tuple(row) for row in terms] == [("INFY", "MANUAL", "delivery"), ("TCS", "AGENT", "intraday")]


@pytest.mark.parametrize("capital", [5000, 10000])
def test_backtest_uses_next_open_and_counts_costs_once(capital):
    start = int(datetime(2026, 12, 3, 9, 15, tzinfo=IST).timestamp())
    bars = [Candle(time=start + 300 * index, open=100 + index, low=100 + index, close=105 + index, high=105 + index)
            for index in range(5)]
    request = BacktestRequest(strategy="buy_hold", bars=bars, capital=capital, product="intraday", slippage_bps=5,
                              spread_bps=10, impact_bps=5)
    result = run_backtest(request)
    buy, sell = result["fills"]
    assert buy["time"] == bars[1].time and sell["time"] == bars[-1].time
    assert result["open_quantity"] == 0 and result["charges"] > 0 and result["execution_friction"] > 0
    assert result["ending_equity"] == pytest.approx(capital + result["gross_pnl_before_costs"] - result["charges"] - result["execution_friction"])
    assert result["net_liquidation_equity"] == result["ending_equity"]


def test_pre_ai_admission_keeps_cash_when_target_cannot_cover_costs():
    fees = lambda side, turnover: equity_charges(turnover, day=NSE_2026, product="delivery", side=side)
    blocked = target_envelope(500_000, 200_000, 201_000, 40, fees)
    permitted = target_envelope(500_000, 200_000, 208_000, 10, fees)
    assert blocked["conclusion"] == "WAIT" and blocked["net_target_scenario_paise"] < 0
    assert permitted["conclusion"] == "REVIEW" and permitted["quantity"] == 2


def test_replay_ignores_future_bars_outside_its_authorized_window():
    start = int(datetime(2026, 12, 3, 9, 15, tzinfo=IST).timestamp())
    bars = [Candle(time=start + 300 * index, open=100 + index, low=100 + index, close=102 + index, high=102 + index)
            for index in range(26)]
    model = BacktestRequest(strategy="buy_hold", bars=bars, capital=5000, product="intraday", session_window_minutes=120)
    expected = run_backtest(model)
    next_bar = Candle(time=bars[24].time, open=5000, low=5000, close=5000, high=5000)
    alternative = run_backtest(model.model_copy(update={"bars": [*bars[:24], next_bar, bars[25]]}))
    assert expected == alternative and expected["bars"] == 24


def test_stale_execution_observation_is_rejected_inside_transaction(tmp_path):
    store = Store(tmp_path / "stale.db")
    authorize(store, SessionSettings(mode="paper", manual_buy=True), int(time()) + 3600)
    seed_pass(store, "INFY")
    with pytest.raises(ValueError, match="expired before the paper order"):
        execute(store, "INFY", "BUY", 1, 150, require_manual_authorization=True, quote_observed_at=time() - 75)
    assert snapshot(store, {})["positions"] == [] and snapshot(store, {})["cash"] == 10_000


def test_price_bridge_measures_elapsed_time_and_missing_quotes_without_duplication(tmp_path):
    store = Store(tmp_path / "trace.db")
    start = int(time())
    session = authorize(store, SessionSettings(mode="paper"), start + 3600)
    enqueue(store, active_session(store), {"symbol": "INFY", "price": 100, "bid": 99.8, "ask": 100.2,
            "trade_time": start - 1, "source": "REST_OBSERVED", "retrieved_at": start, "ranked_at": start + .025})
    with store.connect() as conn:
        identifier = conn.execute("SELECT id FROM opportunity_records WHERE session_id=?", (session,)).fetchone()[0]
        record_stage(conn, identifier, "RESEARCH_START", recorded_at=start + 1)
        record_stage(conn, identifier, "CONSENSUS", {"price": 101, "trade_time": start + 2, "source": "LIVE"}, recorded_at=start + 3)
        record_stage(conn, identifier, "CONSENSUS", {"price": 250}, recorded_at=start + 10)
        view = timeline(conn, identifier)
    assert view[0]["stage"] == "DISCOVERY" and view[0]["spread_paise"] == 40
    assert view[-1]["stage"] == "CONSENSUS" and view[-1]["elapsed_ms"] == 2000
    assert view[-1]["price_paise"] == 10100 and view[-1]["observed_price_change_paise"] is None
