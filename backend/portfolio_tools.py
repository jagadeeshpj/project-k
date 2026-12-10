"""Read-only reporting and stress scenarios for the existing paper ledger."""

from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
import io
import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from backend.lifecycle import IST, paise, round_div
from backend.upstox_routes import localhost_settings

JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_order_rejections (
    intent_id TEXT PRIMARY KEY REFERENCES execution_intents(id), reason TEXT NOT NULL
);
"""


def fraction(value):
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def rupees(paise_amount):
    return fraction(Decimal(paise_amount) / 100) if paise_amount is not None else None


def safe_csv(value, field):
    if isinstance(value, str) and field in {"symbol", "trade_reason"} and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@dataclass
class JournalPosition:
    units: int = 0
    basis: int = 0
    fees: int = 0
    age_basis: int = 0
    strategy: str | None = None
    stop: int | None = None
    target: int | None = None
    score: int | None = None
    opened: datetime | None = None
    cumulative_net: int = 0


def journal(conn, first, last):
    # Include earlier buys when attributing the entry fees and age of a sale in the requested range.
    holdings = {}
    items = []
    for raw in conn.execute("""SELECT o.*,f.product,f.charges,p.stop_paise,p.target_paise,t.reason,t.score,
           CASE WHEN t.order_id IS NOT NULL THEN 'manual-checklist' WHEN p.order_id IS NOT NULL THEN 'verified-momentum' END AS strategy
        FROM orders o LEFT JOIN paper_fill_costs f ON f.order_id=o.id LEFT JOIN paper_entry_policies p ON p.order_id=o.id
        LEFT JOIN paper_trade_plans t ON t.order_id=o.id
        WHERE o.status='FILLED' AND o.trading_day<=? ORDER BY o.id""", (last.isoformat(),)):
        row = dict(raw)
        stamp = datetime.fromisoformat(row["created_at"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        stamp = stamp.astimezone(IST)
        key = row["symbol"]
        qty = row["quantity"]
        price = row["price_paise"]
        fee = row["fee_paise"]
        gross = price * qty
        charge = json.loads(row["charges"] or "{}")
        position = holdings.setdefault(key, JournalPosition())
        gross_pnl = net_pnl = duration = None
        closed_total = None
        if row["side"] == "BUY":
            if not position.units:
                position.opened = stamp
                position.strategy = row["strategy"]
                position.stop, position.target = row["stop_paise"], row["target_paise"]
                position.score = row["score"]
            position.units += qty
            position.basis += gross
            position.fees += fee
            position.age_basis += int(stamp.timestamp()) * qty
        elif qty <= position.units:
            sold_basis = round_div(position.basis * qty, position.units)
            sold_fees = round_div(position.fees * qty, position.units)
            sold_age = round_div(position.age_basis * qty, position.units)
            gross_pnl = gross - sold_basis
            net_pnl = gross_pnl - fee - sold_fees
            duration = fraction((Decimal(int(stamp.timestamp())) - Decimal(position.age_basis) / position.units) / 60)
            position.units -= qty
            position.basis -= sold_basis
            position.fees -= sold_fees
            position.age_basis -= sold_age
            position.cumulative_net += net_pnl
            if not position.units:
                closed_total = position.cumulative_net
                holdings.pop(key)
        if not first <= stamp.date() <= last:
            continue
        items.append({"date": stamp.date().isoformat(), "time_ist": stamp.strftime("%H:%M:%S"),
                      "symbol": key.removeprefix("BSE:"), "exchange": "BSE" if key.startswith("BSE:") else "NSE",
                      "side": row["side"], "quantity": qty, "price_rs": rupees(price), "gross_value_rs": rupees(gross),
                      "brokerage_paise": charge.get("brokerage"), "stt_paise": charge.get("stt"),
                      "other_charges_paise": fee - (charge.get("brokerage") or 0) - (charge.get("stt") or 0),
                      "net_value_rs": rupees(gross + fee if row["side"] == "BUY" else gross - fee),
                      "total_charges_paise": fee, "strategy": position.strategy, "product": row["product"], "session_id": row["session_id"],
                      "order_id": row["id"], "stop_price": rupees(position.stop), "target_price": rupees(position.target),
                      "trade_reason": row["reason"], "setup_score": position.score,
                      "entry_time_ist": position.opened.isoformat() if position.opened else None,
                      "closed_position_net_paise": closed_total,
                      "outcome": "WIN" if net_pnl is not None and net_pnl > 0 else "LOSS" if net_pnl is not None and net_pnl < 0
                      else "BREAKEVEN" if net_pnl == 0 else None, "holding_duration_minutes": duration,
                      "gross_pnl_paise": gross_pnl, "net_pnl_paise": net_pnl, "mfe_pct": None, "mae_pct": None, "rejection_reason": None,
                      "record_type": "FILL", "intent_id": None})
    return items


def rejected_attempts(conn, first, last):
    columns = ("date", "time_ist", "symbol", "exchange", "side", "quantity", "price_rs", "gross_value_rs",
               "brokerage_paise", "stt_paise", "other_charges_paise", "net_value_rs", "total_charges_paise", "strategy", "product",
               "session_id", "order_id", "stop_price", "target_price", "trade_reason", "setup_score", "entry_time_ist",
               "closed_position_net_paise", "outcome", "holding_duration_minutes", "gross_pnl_paise", "net_pnl_paise",
               "mfe_pct", "mae_pct", "rejection_reason", "record_type", "intent_id")
    rows = []
    start = datetime.combine(first, time.min, IST).timestamp()
    end = datetime.combine(last, time.max, IST).timestamp()
    for attempt in conn.execute("""SELECT i.*,r.reason FROM execution_intents i JOIN paper_order_rejections r ON r.intent_id=i.id
                                    WHERE i.state='REJECTED' AND i.created BETWEEN ? AND ?""", (start, end)):
        observed = datetime.fromtimestamp(attempt["created"], IST)
        symbol = attempt["symbol"]
        row = dict.fromkeys(columns)
        row.update(date=observed.date().isoformat(), time_ist=observed.strftime("%H:%M:%S"), symbol=symbol.removeprefix("BSE:"),
                   exchange="BSE" if symbol.startswith("BSE:") else "NSE", side=attempt["side"], quantity=attempt["quantity"],
                   price_rs=rupees(attempt["price_paise"]), session_id=attempt["session_id"], outcome="REJECTED",
                   record_type="REJECTED", rejection_reason=attempt["reason"], intent_id=attempt["id"])
        rows.append(row)
    return columns, rows


def performance(items):
    closed = [row for row in items if row["net_pnl_paise"] is not None]
    wins = [row["net_pnl_paise"] for row in closed if row["net_pnl_paise"] > 0]
    losses = [row["net_pnl_paise"] for row in closed if row["net_pnl_paise"] < 0]
    net = sum(row["net_pnl_paise"] for row in closed)
    return {"fills": len(items), "total_trades": len(closed), "winning_trades": len(wins), "losing_trades": len(losses),
            "breakeven_trades": len(closed) - len(wins) - len(losses),
            "gross_pnl_paise": sum(row["gross_pnl_paise"] for row in closed), "net_pnl_paise": net,
            "charges_paise": sum(row["total_charges_paise"] for row in items),
            "win_rate_pct": fraction(Decimal(100 * len(wins)) / len(closed)) if closed else None,
            "average_win_paise": round_div(sum(wins), len(wins)) if wins else None,
            "average_loss_paise": -round_div(-sum(losses), len(losses)) if losses else None,
            "expectancy_paise": fraction(Decimal(net) / len(closed)) if closed else None,
            "profit_factor": fraction(Decimal(sum(wins)) / -sum(losses)) if losses else None}


def position_analysis(rows, minimum):
    closed = [(row["closed_position_net_paise"], datetime.fromisoformat(row["entry_time_ist"]), row["setup_score"])
              for row in rows if row["closed_position_net_paise"] is not None]
    count = len(closed)
    total = sum(net for net, _, _ in closed)
    points = [time(9, 15), time(9, 30), time(11, 30), time(13), time(14), time(15), time(15, 30)]

    def bucket(label, values):
        enough = len(values) >= 3
        return {"window": label, "trades": len(values), "insufficient": not enough,
                "win_rate_pct": fraction(Decimal(sum(net > 0 for net in values) * 100) / len(values)) if enough else None,
                "average_net_paise": fraction(Decimal(sum(values)) / len(values)) if enough else None}

    def counterfactual(label, values):
        excluded = sum(values)
        return {"description": label, "entry_time_or_exit_time_used": "entry", "trades_excluded": len(values),
                "pnl_of_excluded_paise": excluded, "current_total_pnl_paise": total, "counterfactual_pnl_paise": total - excluded,
                "improvement_paise": -excluded, "charges_included": True}

    windows = [bucket(f"{first:%H:%M}–{last:%H:%M}", [net for net, entry, _ in closed if first <= entry.time() < last])
               for first, last in zip(points, points[1:])]
    scored = [(net, score) for net, _, score in closed if score is not None]
    enough_scores = len(scored) >= 10
    what_if = [counterfactual("Exclude entries from 14:00 IST", [net for net, entry, _ in closed if entry.time() >= time(14)])]
    if enough_scores:
        what_if.append(counterfactual("Exclude scored entries below seven", [net for net, score in scored if score < 7]))
    tier = "INSUFFICIENT" if count < minimum else "HIGH" if count >= 50 else "MEDIUM" if count >= 30 else "LOW"
    return {"trades_analyzed": count, "confidence": tier, "insufficient": count < minimum, "trades_needed": max(0, minimum - count),
            "by_time_of_day": windows,
            "by_setup_score": [bucket(label, [net for net, score in scored if lower <= score <= upper])
                               for label, lower, upper in [("0–4", -99, 4), ("5–6", 5, 6), ("7–9", 7, 9)]] if enough_scores else None,
            "mfe_data_available": False, "mae_data_available": False,
            "setup_score_data_available": enough_scores, "what_if": what_if if count >= minimum else []}


class StressScenario(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    scenario: Literal["nifty_drop_5", "nifty_drop_10", "nifty_drop_20", "sector_drop", "custom"]
    custom_pct: Decimal | None = Field(default=None, ge=-100, le=100, decimal_places=2)
    sector: str | None = Field(default=None, min_length=1, max_length=100)


def stress(conn, quotes, catalog, scenario, fixture=False):
    pct = {"nifty_drop_5": -5, "nifty_drop_10": -10, "nifty_drop_20": -20}.get(scenario.scenario)
    if pct is None:
        pct = scenario.custom_pct
    if pct is None or scenario.scenario == "sector_drop" and (not scenario.sector or pct > 0):
        raise ValueError("Enter a percentage move and, for a sector drop, a sector and non-positive percentage")
    pct = Decimal(pct)
    sectors = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
    cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
    rows = []
    warnings = []
    for position in conn.execute("SELECT symbol,quantity FROM positions ORDER BY symbol"):
        symbol, qty = position
        quote = quotes.get(symbol, {})
        key = catalog.get(symbol, {}).get("instrument_key")
        sector = sectors.get(key) or catalog.get(symbol, {}).get("sector")
        shock = pct
        if scenario.scenario == "sector_drop":
            shock = pct if sector and sector.casefold() == scenario.sector.casefold() else Decimal(0) if sector else None
        price = quote.get("price") if (quote.get("source") == "LIVE" or fixture) else None
        if price is None:
            warnings.append(f"{symbol} has no eligible current market mark.")
        if shock is None:
            warnings.append(f"{symbol} has no verified sector classification.")
        current = paise(price) * qty if price is not None else None
        stressed = int((Decimal(current) * (1 + shock / 100)).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if current is not None and shock is not None else None
        loss = current - stressed if stressed is not None else None
        rows.append({"symbol": symbol, "sector": sector, "current_value": current, "stressed_value": stressed,
                     "loss": loss, "loss_pct": fraction(Decimal(loss) * 100 / current) if loss is not None and current else None,
                     "market_at": quote.get("trade_time") if price is not None else None})
    current = cash + sum(row["current_value"] for row in rows) if all(row["current_value"] is not None for row in rows) else None
    stressed = cash + sum(row["stressed_value"] for row in rows) if all(row["stressed_value"] is not None for row in rows) else None
    loss = current - stressed if current is not None and stressed is not None else None
    return {"current_equity": current, "stressed_equity": stressed, "equity_loss": loss,
            "equity_loss_pct": fraction(Decimal(loss) * 100 / current) if loss is not None and current else None,
            "positions": rows, "cash_paise": cash, "data_warnings": warnings,
            "scenario_description": f"{scenario.sector if scenario.scenario == 'sector_drop' else 'Paper equity positions'} {pct:+.2f}%",
            "assumptions": "Illustrative beta of 1 for affected positions. Cash is held constant."}


def portfolio_router(current_store, market, fixture_mode):
    router = APIRouter(prefix="/api/portfolio")

    def dates(first, last):
        today = datetime.now(IST).date()
        first, last = first or today.replace(day=1), last or today
        if first > last or last > today or last - first > timedelta(days=3660):
            raise HTTPException(422, "Choose an ordered reporting range ending today or earlier, up to ten years")
        return first, last

    @router.get("/journal/export")
    def export(request: Request, format: Literal["csv", "json"] = "csv", start: date | None = Query(None, alias="from"),
               end: date | None = Query(None, alias="to")):
        localhost_settings(request)
        first, last = dates(start, end)
        with current_store().connect() as conn:
            conn.execute("BEGIN")
            fills = journal(conn, first, last)
            fields, rejected = rejected_attempts(conn, first, last)
        rows = sorted(fills + rejected, key=lambda row: (row["date"], row["time_ist"], row["order_id"] or 0))
        if format == "json":
            return rows
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(fields)
        for row in rows:
            writer.writerow([safe_csv(row[key], key) for key in fields])
        writer.writerow([])
        writer.writerow(["Summary", "Value"])
        writer.writerows(performance(fills).items())
        writer.writerow(["rejected_attempts", len(rejected)])
        return Response(buffer.getvalue(), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="nexus-journal-{last:%Y%m}.csv"', "Cache-Control": "no-store"})

    @router.post("/stress-test")
    def stress_test(body: StressScenario, request: Request):
        localhost_settings(request)
        fixture = fixture_mode()
        if fixture:
            from backend.core import INSTRUMENTS
            quotes = INSTRUMENTS
        else:
            quotes = market.quote_snapshot()[0]
        with market.lock:
            catalog = dict(market.catalog)
        with current_store().connect() as conn:
            try:
                return stress(conn, quotes, catalog, body, fixture)
            except ValueError as error:
                raise HTTPException(422, str(error)) from None

    @router.get("/performance-mirror")
    def mirror(request: Request, start: date | None = Query(None, alias="from"), end: date | None = Query(None, alias="to"),
               min_trades: int = Query(10, ge=10, le=1000)):
        localhost_settings(request)
        first, last = dates(start, end)
        with current_store().connect() as conn:
            rows = journal(conn, first, last)
        by_day = defaultdict(list)
        by_strategy = defaultdict(list)
        for row in rows:
            by_day[row["date"]].append(row)
            by_strategy[row["strategy"] or "Unclassified"].append(row)
        summary = performance(rows)
        analysis = position_analysis(rows, min_trades)
        return {"from": first, "to": last, "summary": summary, "last_fills": rows[-15:][::-1], **analysis,
                "by_day": {key: performance(day) for key, day in by_day.items()},
                "by_strategy": {key: performance(group) for key, group in by_strategy.items()},
                "data_warnings": [f"Close {analysis['trades_needed']} more positions to show historical what-if results."]
                if analysis["insufficient"] else []}

    return router
