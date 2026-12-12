"""Three-timeframe research based on completed bars and a separate Nifty benchmark."""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Request

from backend.lifecycle import IST, UNIVERSE_SYMBOL
from backend.setup_score import completed_weeks, rsi14
from backend.upstox import load_settings
from backend.upstox_routes import localhost_settings


def direction(bars, period):
    result = {"state": "INSUFFICIENT_DATA", "samples": len(bars), "ma": None, "close": None,
              "observed_at": None, "required": period + 2}
    if len(bars) < period + 2:
        return result
    values = [Decimal(str(item["close"])) for item in bars[-period-2:]]
    averages = [sum(values[shift:shift+period]) / period for shift in range(3)]
    close, average = values[-1], averages[-1]
    rising, falling = averages[0] < averages[1] < average, averages[0] > averages[1] > average
    state = "SIDEWAYS"
    if abs(close - average) > average * Decimal(".005"):
        if rising:
            state = "UPTREND" if close > average else "PULLBACK"
        elif falling and close < average:
            state = "DOWNTREND"
    return {**result, "state": state, "ma": float(average.quantize(Decimal(".0001"))), "close": float(close),
            "observed_at": bars[-1]["time"]}


def verdict(weekly, daily, closing):
    if closing:
        return "CLOSING_POSITION", "CLOSE"
    if "DOWNTREND" in (weekly, daily):
        return "AVOID_LONG", "WAIT"
    if "INSUFFICIENT_DATA" in (weekly, daily):
        return "INSUFFICIENT_DATA", "WAIT"
    if weekly == daily == "UPTREND":
        return "HIGH_PROBABILITY_LONG", "LONG"
    if weekly == "UPTREND" and daily == "PULLBACK":
        return "POTENTIAL_ENTRY", "WAIT"
    return "MIXED", "WAIT"


def collect_alignment(store, market, symbol, side="BUY", *, now=None):
    now = now or datetime.now(IST)
    began = now.date()
    prior = began - timedelta(days=1)
    config = load_settings(store).model_copy(update={"enabled": True})
    warnings = []

    def history(key, resolution, first=None, last=None):
        try:
            return market.candles(config, key, resolution, first, last, store=store)
        except Exception as error:  # any history failure (provider, network guard, catalog) means "unavailable", never a 500
            warnings.append(f"{key} {resolution} · {error}")
            return []

    def view(key):
        daily = [bar for bar in history(key, "1d", began - timedelta(days=180), prior)
                 if datetime.fromtimestamp(bar["time"], IST).date() < began]
        older = history(key, "1h", began - timedelta(days=16), prior)
        current = history(key, "1h")
        hours = {bar["time"]: bar for bar in older + current if bar["time"] + 3600 <= now.timestamp()}
        parts = {"weekly": direction(completed_weeks(daily, now), 20), "daily": direction(daily, 50),
                 "hourly": direction([hours[stamp] for stamp in sorted(hours)], 20)}
        for name, value in parts.items():
            if value["state"] == "INSUFFICIENT_DATA":
                warnings.append(f"{key} {name} · {value['required']} completed bars are needed to measure the SMA and its slope.")
        rsi = rsi14([Decimal(str(bar["close"])) for bar in daily])
        return {**parts, "rsi_14_daily": float(rsi) if rsi is not None else None}

    with store.connect() as conn:
        if side == "SELL" and not conn.execute("SELECT 1 FROM positions WHERE symbol=?", (symbol,)).fetchone():
            raise HTTPException(409, "Short selling not enabled for this session")
        sectors = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
    with market.lock:
        catalog = {ticker: row.get("sector") or sectors.get(row.get("instrument_key")) for ticker, row in market.catalog.items()}
    sector = catalog.get(symbol)
    quotes = market.quote_snapshot()[0]
    changes = [Decimal(str(row["change_pct"])) for ticker, row in quotes.items()
               if sector and catalog.get(ticker) == sector and row.get("source") == "LIVE" and row.get("change_pct") is not None]
    warnings.append("Sector trends require a verified historical breadth series. The current sector return uses classified fresh quotes.")
    stock, nifty = view(symbol), view("NIFTY 50")
    outcome, suggested = verdict(stock["weekly"]["state"], stock["daily"]["state"], side == "SELL")
    return {"symbol": symbol, "exchange": "BSE" if symbol.startswith("BSE:") else "NSE", "side": side,
            "sell_type": "close_long" if side == "SELL" else None, "stock": stock, "nifty": nifty,
            "sector": {"name": sector, "weekly": {"state": "INSUFFICIENT_DATA"}, "daily": {"state": "INSUFFICIENT_DATA"},
                       "hourly": {"state": "INSUFFICIENT_DATA"}, "avg_return_today_pct": float(sum(changes) / len(changes)) if changes else None,
                       "samples": len(changes)},
            "overall": outcome, "trade_direction_suggested": suggested, "calculated_at": now.isoformat(), "data_warnings": warnings}


def trend_router(current_store, market):
    router = APIRouter(prefix="/api/scanner")

    @router.get("/trend-alignment")
    def alignment(request: Request, symbol: str, exchange: Literal["NSE", "BSE"] = "NSE",
                  side: Literal["BUY", "SELL"] = "BUY"):
        localhost_settings(request)
        name = symbol.strip().upper()
        if not UNIVERSE_SYMBOL.fullmatch(name) or name.startswith("BSE:") and exchange != "BSE":
            raise HTTPException(422, "Use an eligible cash-equity symbol for the selected exchange")
        if exchange == "BSE" and not name.startswith("BSE:"):
            name = "BSE:" + name
        return collect_alignment(current_store(), market, name, side)

    return router
