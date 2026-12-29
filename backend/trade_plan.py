"""Review a paper entry and bind its approval to the exact ledger transaction."""

from dataclasses import asdict
from datetime import datetime, time as clock
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend import daily_loss
from backend.cash_equity_costs import paper_charges
from backend.lifecycle import IST, UNIVERSE_SYMBOL, active, day_key, guard_manual_order, paise, settings_of
from backend.setup_score import SetupRequest, collect_setup
from backend.upstox_routes import localhost_settings
from backend.intelligence import held as compliance_hold
from backend.rotation import cash_reserved


SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_trade_plans (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES trading_sessions(id), symbol TEXT NOT NULL,
    entry_paise INTEGER NOT NULL, stop_paise INTEGER NOT NULL, target_paise INTEGER NOT NULL,
    quantity INTEGER NOT NULL, reason TEXT NOT NULL, score INTEGER NOT NULL, created INTEGER NOT NULL,
    expires INTEGER NOT NULL, order_id INTEGER UNIQUE REFERENCES orders(id)
);
"""


class TradePlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    symbol: str = Field(min_length=1, max_length=54)
    exchange: Literal["NSE", "BSE"]
    side: Literal["BUY", "SELL"]
    entry_price: int = Field(gt=0, le=100_000_000)
    stop_price: int = Field(gt=0, le=100_000_000)
    target_price: int = Field(gt=0, le=100_000_000)
    quantity: int = Field(ge=1, le=10_000)
    trade_reason: str = Field(default="", max_length=1000)
    session_id: str = Field(min_length=1, max_length=36)


def money(value):
    return f"₹{Decimal(value) / 100:.2f}"


def price_economics(conn, terms, day, entry, stop, target, quantity, side="BUY"):
    other = "SELL" if side == "BUY" else "BUY"
    first = paper_charges(conn, terms, day, side, entry * quantity)
    at_stop = paper_charges(conn, terms, day, other, stop * quantity)
    at_target = paper_charges(conn, terms, day, other, target * quantity)
    gross_risk, gross_reward = abs(entry - stop) * quantity, abs(target - entry) * quantity
    risk = gross_risk + first.total + at_stop.total
    reward = gross_reward - first.total - at_target.total
    ratio = Decimal(reward) / risk if risk else Decimal(0)
    return first, at_target, gross_risk, gross_reward, risk, reward, ratio


def assess(conn, plan, symbol, tick, terms, setup, now, buy_cap, issuer=None):
    checks = []
    side = plan.side
    entry, stop, target, quantity = plan.entry_price, plan.stop_price, plan.target_price, plan.quantity
    day = day_key(now)
    session = active(conn)
    settings = settings_of(session) if session else None
    held = conn.execute("SELECT quantity FROM positions WHERE symbol=?", (symbol,)).fetchone()
    closing = side == "SELL" and held is not None
    def check(name, passed, blocking, detail, suggestion):
        checks.append({"number": len(checks) + 1, "name": name, "passed": bool(passed), "blocking": blocking,
                       "detail": detail, "fix_suggestion": suggestion if not passed else None})

    first, last, gross_risk, gross_reward, risk, reward, ratio = price_economics(conn, terms, day, entry, stop, target, quantity, side)
    stop_ok = stop < entry if side == "BUY" else stop > entry
    target_ok = target > entry if side == "BUY" else target < entry
    review_score = setup.get("score")
    volume = next((row for row in setup.get("conditions", []) if row["name"] == "Relative volume"), {})
    trend = next((row for row in setup.get("conditions", []) if row["name"] == "Stock daily trend"), {})
    check("Setup score", closing or review_score is not None and review_score >= 6, not closing,
          "Existing long exit" if closing else f"{review_score}/9" if review_score is not None else "A complete setup score is unavailable", "Wait for an eligible setup.")
    check("Risk / reward after charges", closing or ratio >= 2, not closing,
          f"{ratio.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}:1 · Net risk {money(risk)} · Net reward {money(reward)}", "Raise the cost-adjusted reward to at least twice the risk.")
    check("Stop direction", stop_ok, not closing, money(stop) + (" · Wider than 5%" if abs(entry-stop)*100 > 5*entry else ""), "Enter a stop below the buy price.")
    check("Target direction", target_ok, not closing, money(target), "Enter a target above the buy price.")
    check("Relative volume", volume.get("passed"), False, volume.get("detail", "Unavailable"), "Check the latest volume when available.")
    check("Daily trend", closing or trend.get("passed"), False, trend.get("detail", "Unavailable"), "Review stock trend evidence.")
    local = datetime.fromtimestamp(now, IST)
    check("Entry window", closing or local.time() < clock(14), not closing, local.strftime("%H:%M:%S IST"), "The new-entry checklist closes at 14:00 IST.")
    from backend.paper_execution import pending_reserved_paise

    cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
    cost = entry * quantity + first.total
    committed = conn.execute("SELECT COALESCE(SUM(cost_paise),0) FROM positions").fetchone()[0]
    reserved = cash_reserved(conn) + pending_reserved_paise(conn)
    session_cap = ((cash - reserved) if settings.capital_rupees is None
                   else settings.capital_rupees * 100 - committed - reserved) if settings else 0
    available = min(cash - reserved, buy_cap, session_cap) if settings else 0
    size_ok = quantity <= held[0] if closing else side == "BUY" and cost <= available and settings and risk <= settings.max_position_risk_rupees * 100
    check("Capital and position size", size_ok, True, f"Settlement {money(cost)} · Available {money(max(0, available))}", "Reduce quantity or review the active session caps.")
    loss = daily_loss.check_buy(conn, "paper", now, marks={symbol: entry}, record=False)  # display only: never records a breach
    used = max(0, -loss["total_paise"])
    check("Daily loss limit", closing or loss["ok"], not closing, f"Loss used {money(used)} (IST day, incl. charges) · Limit {money(loss['limit_paise'])}"
          + ("" if loss["ok"] or used >= loss["limit_paise"] else " · Breached earlier today"), "New buys resume on the next IST trading day.")
    check("Trade reason", len(plan.trade_reason) >= 10, not closing, "A buy requires at least 10 characters", "Record the reason for the entry.")
    problems = []
    try:
        guard_manual_order(conn, session, symbol, side, now)
        if session["id"] != plan.session_id:
            raise ValueError("The selected session is no longer active")
    except ValueError as error:
        problems.append(str(error))
    if not tick or tick.get("source") != "LIVE" or paise(tick["price"]) != entry or not -5 <= now - (tick.get("trade_time") or 0) <= 60:
        problems.append("A matching fresh exchange quote is required")
    if side == "SELL" and not closing:
        problems.append("Short selling is disabled")
    if side == "BUY":
        if held:
            problems.append("A protected manual entry requires a new position")
        if conn.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()[0] == "true":
            problems.append("Emergency stop is active")
        if compliance_hold(conn, symbol, issuer):
            problems.append("Corporate intelligence compliance hold pending review")
        if not terms:
            problems.append("Current cash-equity charge terms are unavailable")
    allowed = all(item["passed"] or not item["blocking"] for item in checks) and not problems
    turnover = entry * quantity
    costs = {**{key + "_paise": value for key, value in asdict(first).items()}, "trade_value_paise": turnover,
             "total_per_leg_paise": first.total, "round_trip_cost_paise": first.total + last.total,
             "breakeven_move_pct": str((Decimal(first.total + last.total) * 100 / turnover).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
             "gross_rr_ratio": str(Decimal(gross_reward) / gross_risk) if gross_risk else None,
             "adjusted_rr_ratio": str(ratio.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)), "session_type": terms.product if terms else "legacy"}
    return {"all_passed": allowed, "trade_allowed": allowed, "sell_type": "close_long" if closing else None, "checks": checks,
            "cost_breakdown": costs, "setup_score_result": setup, "blocking_reasons": problems}


def verified_plan(conn, identifier, session, symbol, price, quantity, now, terms):
    if not identifier:
        raise ValueError("Review and pass the pre-trade checklist before submitting a paper buy")
    row = conn.execute("SELECT * FROM paper_trade_plans WHERE id=?", (identifier,)).fetchone()
    if not row or row["order_id"] is not None or row["expires"] <= now or (row["session_id"], row["symbol"], row["entry_paise"], row["quantity"]) != (
            session["id"] if session else None, symbol, price, quantity):
        raise ValueError("The paper trade plan expired, was used, or no longer matches this order")
    _, _, _, _, risk, _, ratio = price_economics(conn, terms, day_key(now), price, row["stop_paise"], row["target_paise"], quantity)
    if datetime.fromtimestamp(now, IST).time() >= clock(14) or risk > settings_of(session).max_position_risk_rupees * 100 or ratio < 2:
        raise ValueError("The paper plan no longer meets entry time or cost-adjusted risk limits")
    return row


def trade_plan_router(current_store, market):
    router = APIRouter(prefix="/api/paper")

    @router.post("/validate-trade-plan")
    def validate(plan: TradePlan, request: Request):
        from backend.core import PAPER_BUY_CAP, paper_order_terms

        localhost_settings(request)
        base = plan.symbol.upper().removeprefix("BSE:") if plan.exchange == "BSE" else plan.symbol.upper()
        symbol = ("BSE:" if plan.exchange == "BSE" else "") + base
        if not UNIVERSE_SYMBOL.fullmatch(symbol) or plan.exchange == "NSE" and symbol.startswith("BSE:"):
            raise HTTPException(422, "Use a trading symbol for the selected exchange")
        store = current_store()
        tick = market.quote_snapshot()[0].get(symbol)
        instrument = None
        if plan.side == "BUY" and tick and tick.get("source") == "LIVE":
            instrument = market.fee_instrument(symbol, tick)
        setup = {"score": None, "verdict": "INSUFFICIENT_DATA", "conditions": []}
        if instrument:
            setup = collect_setup(market, store, SetupRequest(symbol=base, exchange=plan.exchange, side=plan.side,
                                  entry_price=plan.entry_price), symbol)
            tick = market.quote_snapshot()[0].get(symbol)
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = int(conn.execute("SELECT unixepoch()").fetchone()[0])
            terms = paper_order_terms(conn, symbol, instrument, managed=True, session=active(conn))
            report = assess(conn, plan, symbol, tick, terms, setup, now, PAPER_BUY_CAP * 100,
                            instrument.isin if instrument else None)
            if plan.side == "BUY" and instrument and report["trade_allowed"]:
                identifier = str(uuid4())
                conn.execute("""INSERT INTO paper_trade_plans(id,session_id,symbol,entry_paise,stop_paise,target_paise,quantity,reason,score,created,expires)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (identifier, plan.session_id, symbol, plan.entry_price, plan.stop_price, plan.target_price,
                                                        plan.quantity, plan.trade_reason, setup["score"], now, now + 45))
                report.update(plan_id=identifier, expires=now + 45)
        return report

    return router
