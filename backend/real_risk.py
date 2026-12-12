"""Real-ledger risk engine. Reads only the real ledger (via backend.real_ledger) and the `real_risk_limits` setting;
never paper cash or paper positions. All arithmetic in integer paise. Validation only: nothing here places an order."""
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend import daily_loss, real_ledger

KEY = "real_risk_limits"


class RealRiskLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_order_rupees: int = Field(10_000, ge=0, le=10_000_000)
    max_daily_loss_rupees: int = Field(2_000, ge=1, le=10_000_000)
    max_open_positions: int = Field(3, ge=0, le=100)
    max_position_pct_of_capital: int = Field(10, ge=0, le=100)
    max_orders_per_day: int = Field(5, ge=0, le=1000)


def load(conn) -> RealRiskLimits:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()
    if not row:
        return RealRiskLimits()
    return RealRiskLimits.model_validate({**RealRiskLimits().model_dump(), **json.loads(row[0])})  # corrupt row raises: caller blocks


def validate_real(conn, symbol, side, qty, price_paise, *, protective=False, record=True) -> dict:
    """record=False (previews) evaluates the daily loss limit without ever persisting a breach."""
    reasons = []
    try:
        lim = load(conn)
    except (ValueError, TypeError, ValidationError):
        return {"ok": False, "reasons": ["Real risk limits setting is corrupt"], "limits": {}}
    limits = {"max_order_paise": lim.max_order_rupees * 100, "max_daily_loss_paise": lim.max_daily_loss_rupees * 100,
              "max_open_positions": lim.max_open_positions, "max_position_pct_of_capital": lim.max_position_pct_of_capital,
              "max_orders_per_day": lim.max_orders_per_day}
    if not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 80:
        reasons.append("Invalid symbol")
    if side not in ("BUY", "SELL"):
        reasons.append("Invalid side")
    if type(qty) is not int or not 0 < qty <= 10_000:
        reasons.append("Quantity must be an integer between 1 and 10,000")
    if type(price_paise) is not int or price_paise <= 0:
        reasons.append("Price must be a positive integer number of paise")
    if reasons:
        return {"ok": False, "reasons": reasons, "limits": limits}
    symbol = symbol.strip().upper()
    held = real_ledger.positions(conn)
    now = datetime.now(timezone.utc).timestamp()
    stats = real_ledger.day_stats(conn, daily_loss.ist_day(now))
    cash = real_ledger.cash_paise(conn)
    value = qty * price_paise
    limits.update(cash_paise=cash, orders_today=stats["orders"], open_positions=len(held))
    if protective and side != "SELL":
        reasons.append("Protective flag only applies to exits")
    if side == "SELL" and qty > held.get(symbol, {}).get("quantity", 0):
        reasons.append("Cannot sell more than the held real quantity")
    if not protective:  # protective exits may pass exposure limits, never the held-quantity rule above
        if value > limits["max_order_paise"]:
            reasons.append("Order value exceeds the real per-order limit")
        if stats["orders"] >= lim.max_orders_per_day:
            reasons.append("Maximum real orders today reached")
    if side == "BUY" and not protective:
        if value > cash:
            reasons.append("Insufficient real cash")
        # held shares are marked independently, never at this order's limit price (which only sizes the new order)
        marks_for_holdings = getattr(daily_loss, "marks_for_holdings", None)
        marks, missing = marks_for_holdings(conn, "real", now) if marks_for_holdings else ({}, sorted(held))  # fail closed
        if missing:
            reasons.append("Market mark unavailable for held real shares: " + ", ".join(missing))
        verdict = daily_loss.check_buy(conn, "real", now, marks=marks, record=record and not missing)
        limits["day_pnl_paise"] = verdict["total_paise"]
        if not verdict["ok"]:
            reasons.append(verdict["reason"])
        if symbol not in held and len(held) >= lim.max_open_positions:
            reasons.append("Maximum real open positions reached")
        capital = cash + sum(p["quantity"] * p["average_price_paise"] for p in held.values())
        post = (held.get(symbol, {}).get("quantity", 0) + qty) * price_paise
        if capital <= 0 or post * 100 > lim.max_position_pct_of_capital * capital:
            reasons.append(f"Position would exceed {lim.max_position_pct_of_capital}% of capital")
    return {"ok": not reasons, "reasons": reasons, "limits": limits}


def real_risk_router(current_store) -> APIRouter:
    from backend.upstox_routes import localhost_settings

    router = APIRouter(prefix="/api/real-risk-limits")

    @router.get("")
    def get(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return load(conn).model_dump()

    @router.put("")
    def put(body: RealRiskLimits, request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (KEY, body.model_dump_json()))
            store.audit("real_risk_limits_updated", body.model_dump(), conn)
        return body.model_dump()

    return router
