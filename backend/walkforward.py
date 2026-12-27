"""Chronological shadow validation for fixed SMA strategy versions."""

from datetime import date, datetime
from decimal import Decimal
import json
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.backtest import Candle, detect_unadjusted_actions, rounded
from backend.cash_equity_costs import BrokeragePlan, NSE_2026, UPSTOX_TARIFF, adverse_price, affordable_shares, brokerage_for, equity_charges
from backend.lifecycle import IST, paise
from backend.upstox import load_settings
from backend.upstox_routes import localhost_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_evaluations (
    id TEXT PRIMARY KEY, created INTEGER NOT NULL, symbol TEXT NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_entry_policies (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id), stop_paise INTEGER NOT NULL, target_paise INTEGER NOT NULL
);
"""

WINDOWS = (10, 20, 40)
CHAMPION = 20


class WalkForwardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field("INFY", min_length=1, max_length=50)
    start: date | None = None
    end: date | None = None
    bars: list[Candle] | None = Field(None, min_length=150, max_length=5000)
    capital: Decimal = Field(Decimal(10000), ge=1000, le=10_000_000, decimal_places=2)
    spread_bps: int = Field(10, ge=0, le=200)
    slippage_bps: int = Field(5, ge=0, le=200)
    broker: BrokeragePlan = Field(default_factory=BrokeragePlan)
    use_dated_exchange_rates: bool = False
    min_trades: int = Field(8, ge=2, le=300)
    min_regimes: int = Field(2, ge=1, le=3)
    max_drawdown_pct: int = Field(12, ge=1, le=70)
    corporate_action_dates: list[str] | None = None


def estimated_delivery_charges(turnover, sell):
    return Decimal(equity_charges(paise(turnover), day=NSE_2026, product="delivery", side="SELL" if sell else "BUY").total) / 100


def simulate(bars, start, stop, window, config):
    capital = cash = peak = config.capital
    max_drawdown = Decimal(0)
    quantity = 0
    entry = Decimal(0)
    regimes = set()
    gains = []
    fees = Decimal(0)
    paid_dp_days = set()
    for index in range(start, stop):
        bar = bars[index]
        day = datetime.fromtimestamp(bar.time, IST).date()
        tariff_day = day if config.use_dated_exchange_rates else NSE_2026
        previous = bars[max(0, index-window):index]
        breakout = len(previous) == window and previous[-1].close > sum(item.close for item in previous) / window
        desired = breakout and index < stop-1
        if desired and not quantity:
            mark = paise(bar.open)
            price_paise = adverse_price(mark, "BUY", spread_bps=config.spread_bps, slippage_bps=config.slippage_bps)
            def buy_charge(gross):
                return equity_charges(gross, day=tariff_day, product="delivery", side="BUY", plan=config.broker)
            quantity = affordable_shares(paise(cash), price_paise, buy_charge)
            if quantity:
                gross = price_paise * quantity
                charge = Decimal(buy_charge(gross).total) / 100
                fees += charge
                entry = Decimal(gross) / 100 + charge
                cash -= entry
                direction = previous[-1].close / previous[0].close - 1
                regimes.add("UP" if direction > Decimal(".02") else "DOWN" if direction < Decimal("-.02") else "RANGE")
        elif not desired and quantity:
            gross = adverse_price(paise(bar.open), "SELL", spread_bps=config.spread_bps, slippage_bps=config.slippage_bps) * quantity
            proceeds = Decimal(gross) / 100
            costs = equity_charges(gross, day=tariff_day, product="delivery", side="SELL", plan=config.broker,
                                   dp_due=day not in paid_dp_days)
            charge = Decimal(costs.total) / 100
            if costs.dp:
                paid_dp_days.add(day)
            fees += charge
            cash += proceeds - charge
            gains.append(proceeds - charge - entry)
            quantity = 0
        equity = cash + bar.close * quantity
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)
    return {"window": window, "net_return_pct": round(float((cash / capital - 1) * 100), 4),
            "trades": len(gains), "drawdown_pct": round(float(max_drawdown), 4), "charges": float(fees),
            "expectancy": float(rounded(sum(gains) / len(gains))) if gains else None, "regimes": sorted(regimes),
            "from": bars[start].time, "through": bars[stop-1].time}


def walk_forward(bars, config):
    if len(bars) < 150 or any(right.time <= left.time for left, right in zip(bars, bars[1:])):
        raise ValueError("Provide at least 150 unique chronological NSE daily bars")
    development_end = len(bars) // 2
    holdout_start = len(bars) * 4 // 5
    folds = []
    scores = {window: [] for window in WINDOWS}
    for index in range(3):
        start = development_end + (holdout_start - development_end) * index // 3
        stop = development_end + (holdout_start - development_end) * (index + 1) // 3
        trained = [simulate(bars, 40, start, window, config) for window in WINDOWS]
        nominee = max(trained, key=lambda result: (result["net_return_pct"], -result["drawdown_pct"]))["window"]
        validation = {str(window): simulate(bars, start, stop, window, config) for window in WINDOWS}
        for window in WINDOWS:
            scores[window].append(validation[str(window)]["net_return_pct"])
        folds.append({"training_ends": bars[start-1].time, "training_nominee": nominee, "validation": validation})
    challenger = max((window for window in WINDOWS if window != CHAMPION), key=lambda window: sum(scores[window]))
    validation_passes = sum(score > 0 for score in scores[challenger])
    holdout = simulate(bars, holdout_start, len(bars), challenger, config)
    champion = simulate(bars, holdout_start, len(bars), CHAMPION, config)
    fails = []
    if holdout["trades"] < config.min_trades:
        fails.append("Out-of-sample trade sample was too small")
    if len(holdout["regimes"]) < config.min_regimes:
        fails.append("Out-of-sample regime coverage was too narrow")
    if not holdout["expectancy"] or holdout["expectancy"] <= 0 or validation_passes < 2:
        fails.append("Net expectancy or validation stability was insufficient")
    if holdout["drawdown_pct"] > config.max_drawdown_pct or holdout["net_return_pct"] <= champion["net_return_pct"]:
        fails.append("Drawdown or benchmark comparison failed")
    data_warnings, unadjusted_dates = detect_unadjusted_actions(bars, config.corporate_action_dates)
    return {"study": "SMA cash-equity shadow evaluation", "development_through": bars[development_end-1].time,
            "holdout_from": bars[holdout_start].time, "folds": folds, "champion": champion, "challenger": holdout,
            "result": "SHADOW_REJECTED" if fails else "SHADOW_ELIGIBLE_FOR_REVIEW", "reasons": fails,
            "cost_source": UPSTOX_TARIFF,
            "cost_assumptions": ("Dated NSE exchange rates" if config.use_dated_exchange_rates else "Current NSE tariff normalization")
                                + ", configured delivery brokerage, spread, slippage and next-open fills",
            "provenance_limit": "Single-instrument study. Point-in-time universe and delisting history still need verification.",
            "data_warnings": data_warnings, "unadjusted_dates": unadjusted_dates}


def strategy_router(current_store, market):
    router = APIRouter(prefix="/api/strategies")

    @router.post("/walk-forward")
    def evaluate(config: WalkForwardRequest, request: Request):
        localhost_settings(request)
        if config.symbol.startswith("BSE:"):
            raise HTTPException(422, "This study supports the current NSE delivery charge schedule")
        store = current_store()
        if "broker" not in config.model_fields_set:
            with store.connect() as conn:
                config = config.model_copy(update={"broker": brokerage_for(conn)})
        if config.bars is None:
            if not config.start or not config.end:
                raise HTTPException(422, "Choose a historical date range")
            confirmed = market.candles(load_settings(store).model_copy(update={"enabled": True}), config.symbol,
                                       "1d", config.start, config.end, store=store)
            bars = [Candle(**{key: value for key, value in item.items() if key != "volume"}) for item in confirmed]
            source = "UPSTOX HISTORICAL"
        else:
            bars, source = config.bars, "USER-SUPPLIED DATA"
        try:
            result = walk_forward(bars, config)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        identifier = str(uuid4())
        result.update(id=identifier, source=source, symbol=config.symbol)
        store_settings = config.model_dump(mode="json", exclude={"bars"})
        result["settings"] = store_settings
        with store.connect() as conn:
            conn.execute("INSERT INTO strategy_evaluations VALUES(?,unixepoch(),?,?)", (identifier, config.symbol, json.dumps(result)))
        return result

    @router.get("/walk-forward")
    def history(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return [json.loads(row[0]) for row in conn.execute("SELECT result FROM strategy_evaluations ORDER BY created DESC,rowid DESC LIMIT 12")]

    return router
