"""Chronological, next-open backtesting with a separate research ledger."""

from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.cash_equity_costs import (BrokeragePlan, NSE_2026, Product, adverse_price, affordable_shares,
                                       equity_charges, legacy_charges)
from backend.core import INSTRUMENTS
from backend.lifecycle import IST, paise
from backend.terminal import INTERVALS, candles

CENT = Decimal("0.01")
SPLIT_GAP_THRESHOLD = Decimal("0.35")


def rounded(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def detect_unadjusted_actions(bars: list["Candle"],
                              corporate_action_dates: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Flag split-like inter-bar price gaps or explicit corporate action dates without mutating fills."""
    action_dates = {item.strip() for item in corporate_action_dates if item.strip()} if corporate_action_dates else set()
    affected: set[str] = set()
    prev_close: Decimal | None = None
    for bar in bars:
        day_iso = datetime.fromtimestamp(bar.time, IST).date().isoformat()
        if prev_close is not None and prev_close > 0 and abs(bar.open / prev_close - 1) >= SPLIT_GAP_THRESHOLD:
            affected.add(day_iso)
        if day_iso in action_dates:
            affected.add(day_iso)
        prev_close = bar.close
    unadjusted_dates = sorted(affected)
    data_warnings = ["UNADJUSTED_WARNING"] if unadjusted_dates else []
    return data_warnings, unadjusted_dates


class Candle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    time: int = Field(ge=946684800, le=4102444800)
    open: Decimal = Field(ge=0.01, le=1_000_000)
    high: Decimal = Field(ge=0.01, le=1_000_000)
    low: Decimal = Field(ge=0.01, le=1_000_000)
    close: Decimal = Field(ge=0.01, le=1_000_000)

    @model_validator(mode="after")
    def validate_range(self):
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("OHLC prices must lie within the low–high range")
        return self


class BacktestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy: Literal["sma", "buy_hold"] = "sma"
    symbol: str = "INFY"
    interval: Literal["1m", "5m", "15m", "30m"] = "5m"
    capital: Decimal = Field(default=10000, ge=100, le=10_000_000, decimal_places=2)
    slippage_bps: int = Field(default=5, ge=0, le=200)
    spread_bps: int = Field(default=0, ge=0, le=200)
    impact_bps: int = Field(default=0, ge=0, le=200)
    product: Product = "delivery"
    session_window_minutes: int | None = Field(default=None, ge=15, le=375)
    fee_basis: Literal["current", "dated", "legacy"] = "current"
    brokerage_plan: BrokeragePlan = Field(default_factory=BrokeragePlan)
    bse_fee_per_crore: int | None = Field(default=None, ge=0, le=10_000)
    window: int = Field(default=10, ge=2, le=100)
    bars: list[Candle] | None = Field(default=None, min_length=3, max_length=5000)
    start: date | None = None
    end: date | None = None
    corporate_action_dates: list[str] | None = None


def dataset(request: BacktestRequest):
    if request.bars is not None:
        bars = request.bars
        source = "USER-SUPPLIED · UNVERIFIED"
    else:
        if request.symbol not in INSTRUMENTS or request.interval not in INTERVALS:
            raise ValueError("Unknown simulator instrument or interval")
        bars = [Candle(**{key: value for key, value in item.items() if key != "volume"})
                for item in candles(request.symbol, request.interval)]
        source = "SIMULATED"
    if any(later.time <= earlier.time for earlier, later in zip(bars, bars[1:])):
        raise ValueError("Candle timestamps must be unique and strictly increasing")
    if request.strategy == "sma" and len(bars) <= request.window:
        raise ValueError("The moving average requires more candles than its window")
    return bars, source


def run_backtest(request: BacktestRequest) -> dict:
    bars, source = dataset(request)
    day_for = lambda bar: datetime.fromtimestamp(bar.time, IST).date()
    if request.product == "intraday" and day_for(bars[0]) != day_for(bars[-1]):
        raise ValueError("An intraday replay must use bars from one IST trading date")
    if request.session_window_minutes is not None:
        if request.product != "intraday":
            raise ValueError("Session windows apply to intraday replays")
        limit = bars[0].time + request.session_window_minutes * 60
        bars = [bar for bar in bars if bar.time < limit]
        if len(bars) < 3 or request.strategy == "sma" and len(bars) <= request.window:
            raise ValueError("The replay window has too few bars for the selected strategy")
    capital = paise(request.capital)
    cash = peak = capital
    max_drawdown = Decimal(0)
    quantity = 0
    desired = 0
    fills, equity = [], []
    paid_dp_days = set()
    total_charges = 0
    total_friction = 0
    exchange = "BSE" if request.symbol.startswith("BSE:") else "NSE"

    def charge(bar, side, turnover):
        if request.fee_basis == "legacy":
            return legacy_charges(turnover)
        day = day_for(bar)
        return equity_charges(turnover, day=day if request.fee_basis == "dated" else NSE_2026,
                              product=request.product, side=side, exchange=exchange,
                              plan=request.brokerage_plan, bse_fee_per_crore=request.bse_fee_per_crore,
                              dp_due=day not in paid_dp_days)

    def fill_price(mark, side):
        return adverse_price(mark, side, spread_bps=request.spread_bps, slippage_bps=request.slippage_bps,
                             impact_bps=request.impact_bps)

    if request.fee_basis != "legacy":
        charge(bars[0], "BUY", 100)

    for index, bar in enumerate(bars):
        if request.product == "intraday" and index == len(bars) - 1:
            desired = 0
        side = "BUY" if desired and not quantity else "SELL" if not desired and quantity else None
        if side:
            mark = paise(bar.open)
            price = fill_price(mark, side)
            if side == "BUY":
                quantity = affordable_shares(cash, price, lambda turnover: charge(bar, side, turnover))
            if quantity:
                total = price * quantity
                fee = charge(bar, side, total)
                friction = abs(price - mark) * quantity
                cash += (total if side == "SELL" else -total) - fee.total
                total_charges += fee.total
                total_friction += friction
                fills.append({"time": bar.time, "side": side, "quantity": quantity, "price": price / 100,
                              "fee": fee.total / 100, "charges_paise": asdict(fee), "friction_paise": friction})
                if side == "SELL":
                    if request.product == "delivery" and fee.dp:
                        paid_dp_days.add(day_for(bar))
                    quantity = 0

        value = cash + paise(bar.close) * quantity
        peak = max(peak, value)
        max_drawdown = max(max_drawdown, Decimal(peak - value) / peak)
        equity.append({"time": bar.time, "value": value / 100})
        if request.strategy == "buy_hold":
            desired = 1
        elif index + 1 >= request.window:
            closes = [item.close for item in bars[index + 1 - request.window:index + 1]]
            desired = int(bar.close > sum(closes) / request.window)

    data_warnings, unadjusted_dates = detect_unadjusted_actions(bars, request.corporate_action_dates)
    estimated_liquidation = value
    if quantity:
        settle = fill_price(paise(bars[-1].close), "SELL") * quantity
        estimated_liquidation = cash + settle - charge(bars[-1], "SELL", settle).total
    return {
        "source": source,
        "strategy": request.strategy,
        "bars": len(bars),
        "starting_equity": capital / 100,
        "ending_equity": value / 100,
        "net_return_pct": (value - capital) * 100 / capital,
        "net_liquidation_equity": estimated_liquidation / 100,
        "gross_pnl_before_costs": (value - capital + total_charges + total_friction) / 100,
        "charges": total_charges / 100,
        "execution_friction": total_friction / 100,
        "fee_basis": request.fee_basis,
        "product": request.product,
        "window_minutes": request.session_window_minutes,
        "max_drawdown_pct": float(max_drawdown * 100),
        "open_quantity": quantity,
        "equity": equity,
        "fills": fills,
        "data_warnings": data_warnings,
        "unadjusted_dates": unadjusted_dates,
    }
