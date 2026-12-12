"""Real broker dry-run. Builds and gates an order payload; nothing here performs I/O or transmits an order."""
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from backend import real_confirm
from backend.lifecycle import paise
from backend.real_risk import validate_real
from backend.trading_mode import RealTradingLocked, check, static_checks


APPROVAL_MAX_AGE_SECONDS = 90  # same window rotation.approval applies to its evidence


def approvals(conn, symbol):
    """Same rule as rotation.approval (shared helper) plus a freshness window on the decision."""
    from backend.rotation import specialists_approved

    name = "Five-specialist approval"
    row = conn.execute("SELECT id,action,reports,created_at FROM decisions WHERE symbol=? ORDER BY id DESC LIMIT 1", (symbol,)).fetchone()
    if not row:
        return check(name, False, f"No specialist decision on record for {symbol}")
    try:
        reports = json.loads(row["reports"])
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"])).total_seconds()
        ok = row["action"] == "BUY" and isinstance(reports, list) and specialists_approved(reports)
    except (ValueError, TypeError, KeyError, AttributeError):
        return check(name, False, f"Decision {row['id']} is malformed or has no valid timestamp")
    if ok and not -5 <= age <= APPROVAL_MAX_AGE_SECONDS:
        return check(name, False, f"Decision {row['id']} is stale ({int(age)}s old; limit {APPROVAL_MAX_AGE_SECONDS}s)")
    return check(name, ok, f"Decision {row['id']}: " + ("all five specialists approved" if ok else f"not unanimously approved, action {row['action']}"))


def gate(conn, symbol, side):
    from backend.investor_gate import require_investor_gate

    try:
        require_investor_gate(conn, symbol, side, protective=False, autonomous=False, now=int(conn.execute("SELECT unixepoch()").fetchone()[0]))
    except ValueError as error:
        return check("Investor gate", False, str(error))
    return check("Investor gate", True, "Passed" if side == "BUY" else "SELL orders are not gated")


def risk(conn, symbol, side, qty, price):
    """Real-ledger risk engine (real cash/positions only, never paper)."""
    try:
        result = validate_real(conn, symbol, side, qty, paise(price), record=False)  # a preview never stores a breach
        ok, detail = result["ok"], "; ".join(result["reasons"]) or "Within real-ledger risk limits"
    except Exception as error:  # malformed input must report blocked, not crash
        ok, detail = False, f"Risk validation error: {error}"
    return check("Independent risk validation", ok, detail)


def preview_order(conn, symbol, side, qty, price, plan_id) -> dict:
    symbol = symbol.strip().upper() if isinstance(symbol, str) else symbol
    checks = static_checks(conn) + [approvals(conn, symbol), gate(conn, symbol, side), risk(conn, symbol, side, qty, price)]
    plan = conn.execute("SELECT 1 FROM paper_trade_plans WHERE id=? AND symbol=?", (plan_id, symbol)).fetchone() if plan_id else None
    checks.append(check("Trade plan", plan, "Reviewed trade plan found" if plan else "No reviewed trade plan matches this order"))
    checks.append(check("Explicit per-order confirmation", False,
                        "One-time confirmation token (60 s, bound to this preview) is required; it cannot be redeemed while Real Trading is locked"))
    try:
        confirmation = {"required": True, "ttl_seconds": real_confirm.TTL_SECONDS,
                        "digest": real_confirm.digest({"symbol": symbol, "side": side, "qty": qty, "price": price, "plan_id": plan_id})}
    except Exception:
        confirmation = {"required": True, "ttl_seconds": real_confirm.TTL_SECONDS, "digest": None}
    try:
        from backend import broker_config
        product = broker_config.status(conn).get("product")
    except Exception:
        product = None
    payload = {"symbol": symbol, "transaction_type": side, "quantity": qty, "price": price, "order_type": "LIMIT",
               "product": product, "validity": "DAY", "tag": plan_id}
    return {"dry_run": True, "transmitted": False, "can_place": False, "blocked": True,
            "blocked_by": [c["name"] for c in checks if not c["ok"]], "payload": payload, "checks": checks,
            "confirmation": confirmation}


def place_order(*args, **kwargs):
    # raised first: no confirmation token is consumed and no I/O happens while locked
    raise RealTradingLocked("Real Trading is locked: no order can be placed")


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(min_length=1, max_length=80)
    side: Literal["BUY", "SELL"]
    qty: int = Field(gt=0, le=10_000)
    price: float = Field(gt=0, allow_inf_nan=False)
    plan_id: str | None = Field(None, max_length=80)


def real_orders_router(current_store) -> APIRouter:
    from backend.upstox_routes import localhost_settings

    router = APIRouter(prefix="/api/real-orders")

    @router.post("/preview")
    def preview(body: PreviewRequest, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            result = preview_order(conn, body.symbol, body.side, body.qty, body.price, body.plan_id)
            token = real_confirm.issue(conn, {**body.model_dump(), "symbol": result["payload"]["symbol"]})
        return {"preview": result, "confirmation": token}

    return router
