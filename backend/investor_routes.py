"""Localhost investor analysis API. Network use is limited to the two Task 4 cache keys via lifecycle.cached."""
import json
import re
from datetime import datetime
from time import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from backend.intelligence import held
from backend.investment import financial_evidence, financial_series
from backend.investor_analysis import earnings_view, investor_summary, ownership_view, red_flags, tag_news
from backend.investor_gate import GateSettings, latest_verdict, load_gate_settings, save_gate_settings
from backend.lifecycle import IST, cached
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings

FIN_KEY, FIN_TTL = "financial:{}:income-statement:quarterly", 1800
HOLD_KEY, HOLD_TTL = "shareholding:{}", 21600


def _cache_row(store, key):
    with store.connect() as conn:
        row = conn.execute("SELECT body,expires FROM research_cache WHERE key=? AND expires>?", (key, int(time()))).fetchone()
    return (json.loads(row["body"]), row["expires"]) if row else (None, None)


def _news(store, instrument_key):
    # ponytail: news is read from the existing engine cache only, no new Upstox call
    body, _ = _cache_row(store, f"upstox-news-v2:{instrument_key}")
    articles = [{"title": a.get("heading"), "published_at": a.get("published_time"), "summary": a.get("summary"),
                 "ref": a.get("article_link")} for a in body if isinstance(a, dict) and a.get("heading")] if isinstance(body, list) else []
    return tag_news(articles)


def build_analysis(store, instrument_key, *, fetch=None):
    """fetch=None reads the cache only (Buddy); otherwise fetch(isin) -> (statement body, holdings body, issues)."""
    isin = instrument_key.partition("|")[2]
    stale = load_gate_settings(store).stale_after_days
    today = datetime.now(IST).date()
    sources = {}
    if fetch is None:
        statements, fin_exp = _cache_row(store, FIN_KEY.format(isin))
        holdings, hold_exp = _cache_row(store, HOLD_KEY.format(isin))
        if statements is None and holdings is None:
            return None
    else:
        statements, holdings, fin_exp, hold_exp, sources = fetch(isin)
    rows = financial_series({"income-statement": statements}, "quarterly") if isinstance(statements, dict) and (
        str(statements.get("units_in", "")).lower() == "crore") else []
    earnings = earnings_view(rows, today, stale, fin_exp and fin_exp - FIN_TTL)
    ownership = ownership_view(holdings, hold_exp and hold_exp - HOLD_TTL)
    if fetch is not None:
        if sources.get("shareholding") == "AVAILABLE" and not ownership["available"]:
            sources["shareholding"] = "UNAVAILABLE"
        sources["income_statement_retrieved_at"] = earnings["source_retrieved_at"]
        sources["shareholding_retrieved_at"] = ownership["source_retrieved_at"]
    news = _news(store, instrument_key)
    flags = red_flags(earnings, ownership, news)
    return {"analysis": {"earnings": earnings, "ownership": ownership, "news": news, "red_flags": flags,
                         "summary": investor_summary(earnings, ownership, news, flags)}, "sources": sources}


def investor_router(market, current_store, fixture_mode):
    router = APIRouter(prefix="/api")

    def load(store, symbol, instrument_key, config):
        def fetch(isin):
            sources = {}
            fin = financial_evidence(store, market, config, isin, "quarterly")
            statements, fin_exp = _cache_row(store, FIN_KEY.format(isin))
            sources["income_statement"] = fin["sources"].get("income-statement", {}).get("status", "UNAVAILABLE")
            try:
                holdings = cached(store, HOLD_KEY.format(isin), lambda: market.get(config, f"/v2/fundamentals/{isin}/share-holdings"), HOLD_TTL)
                sources["shareholding"] = "AVAILABLE"
            except MarketError as error:
                holdings, sources["shareholding"] = None, str(error)
            _, hold_exp = _cache_row(store, HOLD_KEY.format(isin))
            return statements, holdings, fin_exp, hold_exp, sources
        return build_analysis(store, instrument_key, fetch=fetch)

    @router.get("/investor-analysis/{symbol}")
    def analysis(symbol: str, request: Request):
        localhost_settings(request)
        symbol = symbol.upper()
        if not re.fullmatch(r"[A-Z0-9:&._-]{1,54}", symbol):
            raise HTTPException(422, "Enter an exchange symbol")
        store = current_store()
        body = {"symbol": symbol, "issuer": None, "blocked": False, "investor_analysis": None, "gate": None, "sources": {}}
        if fixture_mode():
            body["sources"] = {"status": "unavailable", "reason": "fixture mode makes no Upstox calls"}
            with store.connect() as conn:
                body["blocked"] = held(conn, symbol)
        else:
            config = load_settings(store).model_copy(update={"enabled": True})
            try:
                key = market.symbol_key(config, symbol)
            except MarketError as error:
                raise HTTPException(error.status, str(error)) from None
            isin = key.partition("|")[2]
            if not re.fullmatch(r"IN[A-Z0-9]{10}", isin):
                body["sources"] = {"status": "unavailable", "reason": "not an eligible company ISIN"}
            else:
                body["issuer"] = isin
                with store.connect() as conn:
                    body["blocked"] = held(conn, symbol, isin)
                if not body["blocked"]:
                    built = load(store, symbol, key, config)
                    body["investor_analysis"], body["sources"] = built["analysis"], built["sources"]
        if not body["blocked"]:
            with store.connect() as conn:
                row = latest_verdict(conn, symbol)
            if row:
                body["gate"] = {"verdict": row["verdict"], "data_state": row["data_state"], "threshold_days": row["threshold_days"],
                                "reasons": json.loads(row["reasons"]), "warnings": json.loads(row["warnings"]),
                                "reporting_period_end": row["reporting_period_end"], "publication_at": row["publication_at"],
                                "evaluated_at": row["evaluated_at"], "expires_at": row["expires_at"]}
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @router.get("/investor-gate/settings")
    def get_settings(request: Request):
        localhost_settings(request)
        return load_gate_settings(current_store())

    @router.put("/investor-gate/settings")
    async def put_settings(request: Request):
        localhost_settings(request)
        try:
            settings = GateSettings.model_validate(await request.json())
        except (ValidationError, ValueError) as error:
            raise HTTPException(422, "stale_after_days must be an integer from 30 to 365") from error
        await run_in_threadpool(save_gate_settings, current_store(), settings)
        return settings

    return router
