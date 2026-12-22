"""FastAPI routes for Order Flow + Order Block Intelligence.

Strictly read-only market analytics + alert acknowledgement + local backtesting.
Zero broker order endpoints.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.upstox_routes import localhost_settings


class BacktestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["ob_only", "flow_only", "combined"] = "combined"
    min_confluence: int = Field(default=4, ge=1, le=5)
    timeframe: Literal["3m", "5m", "15m", "1h", "1d"] = "5m"
    max_block_age_bars: int = Field(default=20, ge=1, le=100)
    vwap_filter: Literal["aligned", "opposing", "all"] = "all"
    session_window: Literal["10:00-14:30", "all"] = "all"
    stop_rule: Literal["atr50", "zone25"] = "atr50"
    target_r: float = Field(default=1.5, ge=0.5, le=5.0)
    slippage_bps: float = Field(default=5.0, ge=0.0, le=50.0)
    product: Literal["intraday", "delivery"] = "intraday"
    symbols: list[str] | None = Field(default=None, max_length=30)


def order_flow_router(service) -> APIRouter:
    router = APIRouter(prefix="/api/order-flow")

    @router.get("/market-flow")
    def market_flow(
        request: Request,
        mode: Literal["strongest_flow", "best_setup", "momentum_flow"] = "best_setup",
        interval: Literal["3m", "5m", "15m", "1h", "1d"] = "5m",
        allow_historical: bool = True,
    ):
        localhost_settings(request)
        return service.compute_universe_snapshot(mode=mode, interval=interval, allow_historical=allow_historical)

    @router.post("/refresh")
    def refresh(
        request: Request,
        mode: Literal["strongest_flow", "best_setup", "momentum_flow"] = "best_setup",
        interval: Literal["3m", "5m", "15m", "1h", "1d"] = "5m",
    ):
        localhost_settings(request)
        return service.compute_universe_snapshot(mode=mode, interval=interval, force=True, allow_historical=True)

    @router.get("/order-blocks")
    def order_blocks(request: Request, interval: Literal["3m", "5m", "15m", "1h", "1d"] = "5m"):
        localhost_settings(request)
        return service.order_blocks_view(interval=interval)

    @router.get("/volume-profile/{symbol}")
    def volume_profile(
        symbol: str,
        request: Request,
        interval: Literal["3m", "5m", "15m", "1h", "1d"] = "5m",
    ):
        localhost_settings(request)
        sym = symbol.strip().upper()
        if not sym or len(sym) > 54:
            raise HTTPException(422, "Invalid symbol")
        return service.volume_profile_for(sym, interval=interval)

    @router.get("/alerts")
    def get_alerts(request: Request, unacked_only: bool = False, limit: int = Query(80, ge=1, le=200)):
        localhost_settings(request)
        return service.alerts_view(unacked_only=unacked_only, limit=limit)

    @router.post("/alerts/{alert_id}/ack")
    def ack_alert(alert_id: str, request: Request):
        localhost_settings(request)
        row = service.ack_alert(alert_id)
        if row is None:
            raise HTTPException(404, "Alert not found")
        return row

    @router.get("/edge")
    def edge(request: Request, days: int = Query(30, ge=1, le=365)):
        localhost_settings(request)
        return service.edge_view(days=days)

    @router.get("/backtests")
    def backtests(request: Request):
        localhost_settings(request)
        return {"backtests": service.edge_view()["backtests"]}

    @router.post("/backtest")
    def run_bt(body: BacktestRequest, request: Request):
        localhost_settings(request)
        return service.execute_backtest(body.model_dump())

    return router
