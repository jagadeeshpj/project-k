"""Read-only statistical scenarios: GET /api/forecast/{symbol}?horizon=5D|1M|3M|6M|1Y."""

import os
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Request

from backend.forecasting.engine import HORIZONS, LABEL, MIN_RETURNS, forecast
from backend.lifecycle import IST, UNIVERSE_SYMBOL
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings


def demo_bars(store, symbol):
    """Daily closes seeded by scripts/demo_seed.py (instrument_key DEMO_SIMULATED|SYMBOL), or None."""
    with store.connect() as conn:
        rows = conn.execute("SELECT trade_date,close FROM candle_cache_bars WHERE instrument_key=? AND interval='1d' ORDER BY time",
                            ("DEMO_SIMULATED|" + symbol,)).fetchall()
    return ([datetime.fromisoformat(r[0]).date() for r in rows], [r[1] for r in rows]) if rows else None


def forecast_router(current_store, market, fixture_mode=lambda: False):
    router = APIRouter(prefix="/api/forecast")

    @router.get("/{symbol}")
    def scenarios(request: Request, symbol: str, horizon: Literal["5D", "1M", "3M", "6M", "1Y"] = "3M"):
        localhost_settings(request)
        name = symbol.strip().upper()
        if not UNIVERSE_SYMBOL.fullmatch(name):
            raise HTTPException(422, "Use an eligible cash-equity symbol")
        unavailable = lambda why: {"symbol": name, "horizon": horizon, "horizon_days": HORIZONS[horizon], "status": "unavailable",
                                   "label": LABEL, "min_returns_required": MIN_RETURNS, "reason": why}
        if fixture_mode() and os.environ.get("NEXUS_DEMO_SEED") == "1":
            demo = demo_bars(current_store(), name)  # opt-in test dataset written by scripts/demo_seed.py; never real prices
            if demo:
                days, closes = demo
                return {**forecast(name, closes, days, horizon), "data_source": "DEMO_SIMULATED"} | {"label": "[DEMO SIMULATED DATA] " + LABEL}
        if fixture_mode():
            return unavailable("Fixture mode keeps only one simulated intraday session, no daily price history; scenarios need real stored history.")
        store = current_store()
        today = datetime.now(IST).date()
        try:
            bars = market.candles(load_settings(store), name, "1d",
                                  today - timedelta(days=1830), today - timedelta(days=1), store=store)
        except MarketError as error:  # includes "Upstox is disconnected": a GET must not force the connection on
            return unavailable(f"Daily history could not be read: {error}")
        rows = {}
        for bar in bars:  # one close per IST date, oldest first
            rows[datetime.fromtimestamp(bar["time"], IST).date()] = bar["close"]
        days = sorted(rows)
        try:
            return forecast(name, [rows[d] for d in days], days, horizon)
        except ValueError as error:  # non-positive or non-finite stored close
            return unavailable(f"Stored daily history is invalid: {error}")

    return router
