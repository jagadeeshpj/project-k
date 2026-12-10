"""Local portfolio records and explicitly requested, read-only broker snapshots."""

import csv
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from io import StringIO
import json
from threading import Lock
from time import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from backend.lifecycle import UNIVERSE_SYMBOL, paise
from backend.upstox import MarketError, load_settings, market_day
from backend.upstox_routes import localhost_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS recorded_holdings (
    symbol TEXT PRIMARY KEY, company TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity > 0),
    average_paise INTEGER NOT NULL CHECK(average_paise > 0), acquired_on TEXT, thesis TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('MANUAL','CSV')), updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS broker_holdings_snapshots (
    dataset TEXT PRIMARY KEY, payload TEXT NOT NULL, last_success INTEGER NOT NULL, scope TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broker_holdings_sync (
    dataset TEXT PRIMARY KEY, attempted INTEGER NOT NULL, state TEXT NOT NULL, message TEXT
);
"""

Dataset = Literal["holdings", "positions", "funds", "orders", "trades"]
PATHS = {"holdings": "/v2/portfolio/long-term-holdings", "positions": "/v2/portfolio/short-term-positions",
         "funds": "/v3/user/get-funds-and-margin", "orders": "/v2/order/retrieve-all",
         "trades": "/v2/charges/historical-trades"}
CSV_FIELDS = {"symbol", "company", "quantity", "average_price", "acquired_on", "thesis"}


class Holding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    symbol: str = Field(max_length=54)
    company: str = Field(default="", max_length=150)
    quantity: int = Field(ge=1, le=10_000_000)
    average_price: Decimal = Field(ge=Decimal("0.01"), le=10_000_000, decimal_places=2)
    acquired_on: date | None = None
    thesis: str = Field(default="", max_length=4000)

    @field_validator("symbol")
    @classmethod
    def exchange_symbol(cls, value):
        symbol = value.upper().removeprefix("NSE:")
        if not UNIVERSE_SYMBOL.fullmatch(symbol):
            raise ValueError("Enter a valid NSE or BSE symbol")
        return symbol

    @field_validator("acquired_on")
    @classmethod
    def purchase_date(cls, value):
        if value and value > market_day():
            raise ValueError("The purchase date must be today or earlier")
        return value


class HoldingsCSV(BaseModel):
    model_config = ConfigDict(extra="forbid")
    csv: str = Field(min_length=1, max_length=384_000)


def parse_csv(content):
    reader = csv.DictReader(StringIO(content.removeprefix("\ufeff")), strict=True)
    try:
        names = reader.fieldnames or []
        if len(names) != len(set(names)) or not {"symbol", "quantity", "average_price"} <= set(names) <= CSV_FIELDS:
            raise ValueError("CSV requires symbol, quantity and average_price. Optional columns are company, acquired_on and thesis.")
        rows = {}
        for line, raw in enumerate(reader, 2):
            if line > 501:
                raise ValueError("Import up to 500 holdings per file")
            if None in raw or any(value is None for value in raw.values()):
                raise ValueError(f"Check the CSV column count on row {line}")
            if not raw.get("acquired_on"):
                raw.pop("acquired_on", None)
            try:
                holding = Holding.model_validate(raw)
            except ValidationError:
                raise ValueError(f"Invalid holding on CSV row {line}") from None
            if holding.symbol in rows:
                raise ValueError(f"Duplicate exchange symbol on CSV row {line}")
            rows[holding.symbol] = holding
    except csv.Error:
        raise ValueError("CSV could not be parsed. Check the column count and quotation marks.") from None
    if not rows:
        raise ValueError("The CSV contains no holding records")
    return list(rows.values())


def save_holdings(store, rows, source):
    now = int(time())
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("""INSERT INTO recorded_holdings VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
            company=excluded.company,quantity=excluded.quantity,average_paise=excluded.average_paise,
            acquired_on=excluded.acquired_on,thesis=excluded.thesis,source=excluded.source,updated=excluded.updated""",
            [(row.symbol, row.company, row.quantity, paise(row.average_price),
              row.acquired_on.isoformat() if row.acquired_on else None, row.thesis, source, now)
             for row in rows])
        store.audit("holdings_updated", {"source": source, "count": len(rows)}, conn)


def amount(value):
    try:
        result = Decimal(str(value))
        return paise(result) if result.is_finite() and abs(result) < 1_000_000_000_000 else None
    except (ValueError, InvalidOperation):
        return None


def broker_projection(dataset, payload):
    if dataset == "funds":
        available = payload.get("available_to_trade") if isinstance(payload, dict) else None
        if not isinstance(available, dict) or amount(available.get("total")) is None:
            raise MarketError("Upstox returned unrecognized account balances", 502)
        cash = available.get("cash_available_to_trade")
        pledge = available.get("pledge_available_to_trade")
        return [{"total_paise": amount(available["total"]),
                 "cash_paise": amount(cash.get("total")) if isinstance(cash, dict) else None,
                 "pledge_paise": amount(pledge.get("total")) if isinstance(pledge, dict) else None}]
    if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
        raise MarketError("Upstox returned an unrecognized account snapshot", 502)
    rows = []
    for item in payload:
        exchange = str(item.get("exchange") or "")[:20]
        symbol = str(item.get("trading_symbol") or item.get("tradingsymbol") or item.get("symbol") or "")[:64]
        quantity = item.get("quantity")
        if not symbol or type(quantity) is not int:
            raise MarketError("Upstox returned an account row without an instrument or quantity", 502)
        row = {"exchange": exchange, "symbol": symbol, "quantity": quantity}
        if dataset in {"holdings", "positions"}:
            row.update(company=str(item.get("company_name") or "")[:150], product=str(item.get("product") or "")[:20],
                       average_paise=amount(item.get("average_price")), realized_paise=amount(item.get("realised")),
                       snapshot_mark_paise=amount(item.get("last_price")))
        elif dataset == "orders":
            row.update(side=str(item.get("transaction_type") or "")[:20], status=str(item.get("status") or "")[:40],
                       timestamp=str(item.get("order_timestamp") or "")[:40], price_paise=amount(item.get("average_price")))
        else:
            row.update(side=str(item.get("transaction_type") or "")[:20], timestamp=str(item.get("trade_date") or "")[:40],
                       price_paise=amount(item.get("price")))
        rows.append(row)
    return rows


def holding_values(rows, market):
    quotes, _ = market.quote_snapshot()
    values = []
    for row in rows:
        tick = quotes.get(row["symbol"], {})
        price = amount(tick.get("price"))
        has_mark = price is not None and price > 0 and tick.get("source") in {"LIVE", "STALE"}
        cost = row["quantity"] * row["average_paise"]
        value = row["quantity"] * price if has_mark else None
        values.append({**row, "invested_paise": cost, "mark_paise": price if has_mark else None,
                       "price_at": tick.get("trade_time") if has_mark else None,
                       "price_source": tick["source"] if has_mark else None,
                       "value_paise": value, "unrealized_paise": value - cost if has_mark else None,
                       "return_pct": round(100 * (value - cost) / cost, 2) if has_mark else None,
                       "holding_days": (market_day() - date.fromisoformat(row["acquired_on"])).days if row["acquired_on"] else None})
    total = sum(row["value_paise"] for row in values) if all(row["value_paise"] is not None for row in values) else None
    return {"rows": [{**row, "weight_pct": round(100 * row["value_paise"] / total, 2) if total else None} for row in values],
            "invested_paise": sum(row["invested_paise"] for row in values), "value_paise": total,
            "marked": sum(row["value_paise"] is not None for row in values)}


def account_generation(conn):
    row = conn.execute("SELECT value FROM settings WHERE key='upstox_account_generation'").fetchone()
    return row[0] if row else None


def holdings_router(market, current_store):
    router = APIRouter(prefix="/api/holdings")
    refresh_lock = Lock()

    def response(data):
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    def broker_state(store, dataset, settings):
        with store.connect() as conn:
            attempt = conn.execute("SELECT * FROM broker_holdings_sync WHERE dataset=?", (dataset,)).fetchone()
            snapshot = conn.execute("SELECT * FROM broker_holdings_snapshots WHERE dataset=?", (dataset,)).fetchone()
        status = "DISCONNECTED" if not settings.enabled else "STATIC_IP_REQUIRED" if not settings.static_ip_registered else (
            attempt["state"] if attempt else "NOT_SYNCED")
        return {"status": status, "message": attempt["message"] if attempt and status == "FAILED" else None,
                "attempted": attempt["attempted"] if attempt else None,
                "last_success": snapshot["last_success"] if snapshot else None,
                "scope": json.loads(snapshot["scope"]) if snapshot else {},
                "rows": json.loads(snapshot["payload"]) if snapshot else None}

    @router.get("")
    def view(request: Request, dataset: Dataset = "holdings"):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            records = [dict(row) for row in conn.execute("SELECT * FROM recorded_holdings ORDER BY symbol")]
        return response({"recorded": holding_values(records, market),
                         "broker": broker_state(store, dataset, load_settings(store))})

    @router.put("/recorded")
    def put(request: Request, holding: Holding):
        localhost_settings(request)
        save_holdings(current_store(), [holding], "MANUAL")
        return response({"saved": 1})

    @router.post("/recorded/import")
    def upload(request: Request, body: HoldingsCSV):
        localhost_settings(request)
        try:
            rows = parse_csv(body.csv)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        save_holdings(current_store(), rows, "CSV")
        return response({"saved": len(rows)})

    @router.delete("/recorded/{symbol}")
    def delete(request: Request, symbol: str):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            if not conn.execute("DELETE FROM recorded_holdings WHERE symbol=?", (symbol,)).rowcount:
                raise HTTPException(404, "Recorded holding was already removed")
            store.audit("holding_removed", {}, conn)
        return response({"removed": True})

    @router.post("/broker/{dataset}/refresh")
    def refresh(dataset: Dataset, request: Request, start: date | None = None, end: date | None = None,
                page: int = Query(1, ge=1, le=1000)):
        localhost_settings(request)
        store = current_store()
        settings = load_settings(store)
        if not settings.static_ip_registered:
            raise HTTPException(403, "Account access requires a registered static IP in Upstox settings")
        if not settings.enabled:
            raise HTTPException(409, "Connect the saved Upstox credential before refreshing account data")
        scope = {}
        params = None
        if dataset == "trades":
            end = end or market_day()
            start = start or end - timedelta(days=30)
            if not start <= end <= market_day() or (end - start).days > 365:
                raise HTTPException(422, "Enter a valid history range of up to 365 days ending today or earlier")
            scope = {"start_date": start.isoformat(), "end_date": end.isoformat(), "page_number": page,
                     "segment": "EQ", "page_size": 50}
            params = scope
        if not refresh_lock.acquire(blocking=False):
            raise HTTPException(409, "An account refresh is already running")
        try:
            with store.connect() as conn:
                generation = account_generation(conn)
            error = None
            try:
                rows = broker_projection(dataset, market.get(settings, PATHS[dataset], params))
            except MarketError as exc:
                error = str(exc)
            now = int(time())
            with store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if generation != account_generation(conn):
                    raise HTTPException(409, "The Upstox credential changed. Refresh again to use the current account.")
                if error is not None:
                    conn.execute("INSERT OR REPLACE INTO broker_holdings_sync VALUES(?,?,'FAILED',?)",
                                 (dataset, now, error))
                else:
                    conn.execute("INSERT OR REPLACE INTO broker_holdings_sync VALUES(?,?,'SYNCED',NULL)", (dataset, now))
                    conn.execute("INSERT OR REPLACE INTO broker_holdings_snapshots VALUES(?,?,?,?)",
                                 (dataset, json.dumps(rows), now, json.dumps(scope)))
            return response(broker_state(store, dataset, load_settings(store)))
        finally:
            refresh_lock.release()

    return router
