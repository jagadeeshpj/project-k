"""Read-only investment evidence built from the existing market-data credential."""

import asyncio
from calendar import monthrange
from datetime import date, datetime
import json
from math import isfinite
import re
from time import monotonic, time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from backend.activity import publish
from backend.intelligence import public_url
from backend.lifecycle import cached
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings


STATEMENTS = {
    "income-statement": "https://upstox.com/developer/api-documentation/get-income-statement/",
    "cash-flow": "https://upstox.com/developer/api-documentation/get-cash-flow/",
    "balance-sheet": "https://upstox.com/developer/api-documentation/get-balance-sheet/",
}
IPO_STAGES = ("upcoming", "open", "closed", "listed")


class IPOSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    refresh_minutes: int = Field(30, ge=15, le=1440)
    stage_pages: int = Field(2, ge=1, le=10)


class ScenarioInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    months: Literal[3, 6, 12, 36, 60, 120] = 36
    entry_pe: float = Field(ge=0.01, le=1000, allow_inf_nan=False)
    exit_pe: float = Field(ge=0.01, le=1000, allow_inf_nan=False)
    annual_eps_growth_pct: float = Field(gt=-100, le=200, allow_inf_nan=False)


def earnings_scenario(inputs):
    years = inputs.months / 12
    valuation_change = inputs.exit_pe / inputs.entry_pe
    projected_multiple = valuation_change * (1 + inputs.annual_eps_growth_pct / 100) ** years
    return {"price_multiple": round(projected_multiple, 4),
            "price_return_pct": round((projected_multiple - 1) * 100, 2),
            "annualized_price_return_pct": round((projected_multiple ** (1 / years) - 1) * 100, 2),
            "required_annual_eps_growth_pct": {str(target): round(((target / valuation_change) ** (1 / years) - 1) * 100, 2)
                                                for target in (2, 3, 5, 10)},
            "limitations": "Illustrative price-only calculation for positive earnings. It uses your EPS and valuation assumptions and excludes dividends, taxes and charges."}


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) else None


def ratio_values(items):
    ratios = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            name = str(item.get("name", "")).strip()
            value = number(item.get("company_value"))
            if value is not None and name.casefold() in {
                "p/e", "p/b", "roe", "roce", "dividend yield", "debt/equity", "ev/ebitda", "eps"
            }:
                ratios.append({"name": name, "company_value": value})
    return ratios[:12]


def reporting_period(value):
    try:
        month = datetime.strptime(value, "%b %Y").date()
        return month.replace(day=monthrange(month.year, month.month)[1]).isoformat()
    except (ValueError, TypeError):
        return None


def series(body, section, name, field="category"):
    for element in body.get(section) or []:
        if not isinstance(element, dict) or element.get(field) != name:
            continue
        result = {}
        for row in element.get("history") or []:
            if not isinstance(row, dict):
                continue
            period, value = reporting_period(row.get("period")), number(row.get("value"))
            if period and value is not None:
                result[period] = value
        return result
    return {}


def ratio(numerator, denominator, multiplier=100):
    return round(numerator / denominator * multiplier, 2) if numerator is not None and denominator and denominator > 0 else None


def growth(current, prior):
    change = ratio(current, prior)
    return round(change - 100, 2) if change is not None else None


def financial_series(statements, frequency):
    income = statements.get("income-statement", {})
    cash = statements.get("cash-flow", {})
    balance = statements.get("balance-sheet", {})
    revenue = series(income, "income_statement", "revenue")
    operating = series(income, "income_statement", "operating_profit")
    earnings = series(income, "income_statement", "net_profit")
    eps = series(income, "full_statement", "EPS - Diluted", "particular") if frequency == "yearly" else {}
    cashflow = series(cash, "cash_flow", "operating") if frequency == "yearly" else {}
    assets = {}
    for row in (balance.get("history") or []) if frequency == "yearly" else []:
        if isinstance(row, dict) and (period := reporting_period(row.get("period"))):
            assets[period] = (number(row.get("total_asset")), number(row.get("total_liability")))
    rows = []
    for period in sorted(set(revenue) | set(operating) | set(earnings) | set(assets) | set(cashflow), reverse=True):
        ending = date.fromisoformat(period)
        prior = ending.replace(year=ending.year - 1, day=monthrange(ending.year - 1, ending.month)[1]).isoformat()
        total_assets, total_liabilities = assets.get(period, (None, None))
        rows.append({"period_ending": period, "publication_at": None, "revenue_cr": revenue.get(period),
                     "operating_profit_cr": operating.get(period), "net_profit_cr": earnings.get(period),
                     "revenue_yoy_pct": growth(revenue.get(period), revenue.get(prior)),
                     "earnings_yoy_pct": growth(earnings.get(period), earnings.get(prior)),
                     "operating_margin_pct": ratio(operating.get(period), revenue.get(period)),
                     "net_margin_pct": ratio(earnings.get(period), revenue.get(period)),
                     "diluted_eps": eps.get(period), "diluted_eps_yoy_pct": growth(eps.get(period), eps.get(prior)),
                     "operating_cash_flow_cr": cashflow.get(period), "profit_to_cash_conversion_pct": ratio(cashflow.get(period), earnings.get(period)),
                     "total_assets_cr": total_assets, "total_liabilities_cr": total_liabilities})
    return rows


def financial_evidence(store, market, config, isin, frequency="yearly"):
    statements, sources = {}, {}
    for endpoint, docs in STATEMENTS.items():
        if frequency == "quarterly" and endpoint != "income-statement":
            continue
        params = {"type": "consolidated", "fs": "true"}
        if endpoint == "income-statement":
            params["time_period"] = frequency
        key = f"upstox-annual-income-v1:{isin}" if endpoint == "income-statement" and frequency == "yearly" else f"financial:{isin}:{endpoint}:{frequency}"
        try:
            body = cached(store, key, lambda: market.get(config, f"/v2/fundamentals/{isin}/{endpoint}", params), 1800)
        except MarketError as error:
            sources[endpoint] = {"documentation": docs, "status": str(error)}
            continue
        if isinstance(body, dict) and str(body.get("units_in")).lower() == "crore":
            statements[endpoint] = body
        with store.connect() as conn:
            snapshot = conn.execute("SELECT expires FROM research_cache WHERE key=?", (key,)).fetchone()
        sources[endpoint] = {"documentation": docs, "status": "AVAILABLE" if endpoint in statements else "UNAVAILABLE",
                             "retrieved_at": snapshot[0] - 1800 if snapshot else None}
    return {"isin": isin, "frequency": frequency, "sources": sources, "rows": financial_series(statements, frequency),
            "limitations": "Reporting periods are supplied. Public filing dates and revision history are unverified. These statements are excluded from point-in-time historical tests."}


def ipo_record(raw):
    keys = ("id", "company_name", "name", "symbol", "isin", "status", "issue_type", "bidding_start_date", "bidding_end_date",
            "issue_size", "industry", "listing_exchange", "listing_date", "lot_size", "minimum_price", "maximum_price",
            "minimum_quantity", "cut_off_price", "listing_price", "total_subscription")
    record = {key: raw[key] for key in keys if isinstance(raw.get(key), (str, int, float))}
    record["company_name"] = record.get("company_name") or record.get("name") or record.get("symbol") or record.get("id")
    maximum, quantity = number(record.get("maximum_price")), number(record.get("minimum_quantity"))
    record["minimum_bid_at_cap"] = round(maximum * quantity, 2) if maximum and maximum > 0 and quantity and quantity > 0 else None
    record["prospectuses"] = {kind: url for kind in ("rhp_url", "drhp_url") if (url := public_url(raw.get(kind)))}
    timeline = raw.get("timeline")
    if isinstance(timeline, dict):
        record["timeline"] = {key: value for key, value in timeline.items() if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)}
    registrar = raw.get("registrar_info")
    if isinstance(registrar, dict):
        record["registrar"] = {"name": registrar.get("name"), "website": public_url(registrar.get("website"))}
    return record


def ipo_page(store, market, config, status, issue_type, page):
    params = {"status": status, "page_number": page, "records": 30}
    if issue_type:
        params["issue_type"] = issue_type

    def retrieve():
        records = market.get(config, "/v2/ipos", params)
        if not isinstance(records, list):
            raise MarketError("Unexpected Upstox IPO list", 502)
        return {"retrieved_at": int(time()), "rows": [ipo_record(row) for row in records if isinstance(row, dict) and row.get("id")]}

    return cached(store, f"upstox-ipos:{status}:{issue_type}:{page}", retrieve, 300)


def ipo_settings(store):
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='ipo_research_preferences'").fetchone()
    return IPOSettings.model_validate_json(row[0]) if row else IPOSettings()


def refresh_ipo_catalog(store, market, config, settings):
    observed, stages, errors = {}, {}, {}
    for stage in IPO_STAGES:
        stages[stage] = {"observations": 0, "pages": 0, "complete": False}
        try:
            for page in range(1, settings.stage_pages + 1):
                result = ipo_page(store, market, config, stage, None, page)
                rows = result["rows"]
                observed.update((row["id"], row) for row in rows if row.get("status") == stage)
                stages[stage]["observations"] += len(rows)
                stages[stage]["pages"] += 1
                if len(rows) < 30:
                    stages[stage]["complete"] = True
                    break
        except MarketError as error:
            errors[stage] = str(error)
            if error.status in (401, 403, 429):
                break
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute("SELECT value FROM settings WHERE key='ipo_research_snapshot'").fetchone()
        before = json.loads(previous[0]) if previous else {}
        known = before.get("observed", {})
        tracked = len(known)
        now = int(time())
        for slug, record in observed.items():
            stage = record["status"]
            last = known.get(slug)
            known[slug] = {"stage": stage, "seen": now}
            if tracked and stage in {"open", "upcoming"} and (not last or last["stage"] != stage):
                publish(conn, "IPO_DISCOVERED", "research", 1, f"Upstox reports {record['company_name']} as {stage}.",
                        {"stage": stage}, dedupe=f"ipo:{slug}:{stage}")
        known = {slug: value for slug, value in known.items() if now - value["seen"] < 90 * 86400}
        state = {"checked_at": now, "stages": stages, "errors": errors, "unique_observations": len(observed), "observed": known}
        conn.execute("INSERT OR REPLACE INTO settings VALUES('ipo_research_snapshot',?)", (json.dumps(state),))
    return state


async def ipo_worker(store, market, shutdown):
    last_run = float("-inf")
    previous = None
    while not shutdown.is_set():
        config = await run_in_threadpool(load_settings, store)
        # Disconnected market data is the common idle state: stop after one read instead of three.
        settings = await run_in_threadpool(ipo_settings, store) if config.enabled else previous
        if not config.enabled or not settings.enabled or await run_in_threadpool(store.setting, "shutdown_prepared") == "true":
            last_run = float("-inf")
        elif settings != previous or monotonic() - last_run >= settings.refresh_minutes * 60:
            last_run = monotonic()
            await run_in_threadpool(refresh_ipo_catalog, store, market, config, settings)
        previous = settings
        try:
            await asyncio.wait_for(shutdown.wait(), 15)
        except TimeoutError:
            pass


def investment_router(market, current_store):
    router = APIRouter(prefix="/api/investment")

    @router.get("/settings")
    def investment_settings(request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key='ipo_research_snapshot'").fetchone()
        report = json.loads(row[0]) if row else {}
        report.pop("observed", None)
        return {"settings": ipo_settings(store), "report": report}

    @router.put("/settings")
    def save_investment_settings(settings: IPOSettings, request: Request):
        localhost_settings(request)
        store = current_store()
        store.set_setting("ipo_research_preferences", settings.model_dump_json())
        store.audit("investment_settings_updated", settings.model_dump(), actor="user")
        return {"settings": settings}

    @router.post("/earnings-scenario")
    def scenario(inputs: ScenarioInputs, request: Request):
        localhost_settings(request)
        return earnings_scenario(inputs)

    @router.get("/financials/{symbol}")
    def statements(symbol: str, request: Request, frequency: Literal["yearly", "quarterly"] = "yearly"):
        localhost_settings(request)
        store = current_store()
        config = load_settings(store).model_copy(update={"enabled": True})
        if not re.fullmatch(r"[A-Z0-9:&._-]{1,54}", symbol.upper()):
            raise HTTPException(422, "Enter an exchange symbol")
        try:
            isin = market.symbol_key(config, symbol.upper()).partition("|")[2]
        except MarketError as error:
            raise HTTPException(error.status, str(error)) from None
        if not re.fullmatch(r"IN[A-Z0-9]{10}", isin):
            raise HTTPException(422, "Financial statements require an eligible company ISIN")
        return financial_evidence(store, market, config, isin, frequency)

    @router.get("/ipos")
    def ipos(request: Request, status: Literal["upcoming", "open", "closed", "listed"] = "upcoming",
             issue_type: Literal["regular", "sme"] | None = None, page: int = Query(1, ge=1, le=100)):
        localhost_settings(request)
        store = current_store()
        config = load_settings(store).model_copy(update={"enabled": True})
        try:
            return ipo_page(store, market, config, status, issue_type, page)
        except MarketError as error:
            raise HTTPException(error.status, str(error)) from None

    @router.get("/ipos/{slug}")
    def ipo(slug: str, request: Request):
        localhost_settings(request)
        if not re.fullmatch(r"[a-z0-9-]{1,120}", slug):
            raise HTTPException(422, "Invalid IPO reference")
        store = current_store()
        config = load_settings(store).model_copy(update={"enabled": True})

        def retrieve():
            body = market.get(config, f"/v2/ipos/{slug}")
            if not isinstance(body, dict) or body.get("id") != slug:
                raise MarketError("Unexpected Upstox IPO details", 502)
            return {"retrieved_at": int(time()), "record": ipo_record(body)}

        try:
            return cached(store, f"upstox-ipo:{slug}", retrieve, 300)
        except MarketError as error:
            raise HTTPException(error.status, str(error)) from None

    return router
