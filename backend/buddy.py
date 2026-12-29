"""Conversational access to the existing market and research services."""

import asyncio
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from difflib import get_close_matches
import json
import re
from time import time
from typing import Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from backend.activity import publish
from backend.ai_providers import ProviderError, local_inference
from backend.engine import ROLES, engine_config, local_evidence_required
from backend.intelligence import detail as intelligence_detail, held, preferences as intelligence_settings, public_url, research_evidence
from backend.investment import financial_evidence
from backend.investor_routes import build_analysis
from backend.lifecycle import IST
from backend.market_board import board
from backend.research import instrument_search
from backend.research_state import ResearchSettings, begin
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings


SCHEMA = """
CREATE TABLE IF NOT EXISTS buddy_chats (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS buddy_turns (
    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES buddy_chats(id) ON DELETE CASCADE,
    question TEXT NOT NULL, mode TEXT NOT NULL, inputs TEXT NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL,
    expires INTEGER NOT NULL, completed INTEGER, result TEXT
);
CREATE INDEX IF NOT EXISTS buddy_chat_turns ON buddy_turns(chat_id,created);
CREATE INDEX IF NOT EXISTS buddy_pending ON buddy_turns(status,created);
CREATE TABLE IF NOT EXISTS buddy_events (
    id INTEGER PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES buddy_turns(id) ON DELETE CASCADE,
    stage TEXT NOT NULL, detail TEXT NOT NULL, payload TEXT, created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS buddy_event_order ON buddy_events(turn_id,id);
CREATE TABLE IF NOT EXISTS buddy_alerts (
    id TEXT PRIMARY KEY, symbol TEXT NOT NULL, kind TEXT NOT NULL, threshold REAL, created INTEGER NOT NULL,
    triggered INTEGER, cancelled INTEGER
);
CREATE INDEX IF NOT EXISTS buddy_alert_pending ON buddy_alerts(triggered,cancelled);
"""

TERMINAL = ("COMPLETE", "PARTIAL", "CLARIFY", "STOPPED", "INTERRUPTED", "FAILED")
SOURCE = "Upstox"
FUNDAMENTAL_URL = "https://upstox.com/developer/api-documentation/announcements/company-fundamentals-api/"
CANDLES_URL = "https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/"
HORIZONS = ("Intraday", "1–30 days", "1–12 months", "1–3 years", "3–5 years", "5–10 years")
OWNERSHIP = re.compile(r"\b(?:i\s+(?:have|own|hold|bought|purchased|am holding)|my\s+(?:holding|position))\b", re.I)
SHARES = re.compile(r"(?<![\d.])([1-9]\d{0,8}(?:,\d{2,3})*)\s+shares?\b", re.I)
COST = re.compile(r"\b(?:at|average(?: price)?(?: of)?|cost(?: basis)?(?: of)?)\s*(?:₹\s*|(?:INR|Rs\.?)\s*)?"
                  r"(\d{1,7}(?:,\d{2,3})*(?:\.\d{1,2})?)(?![\d%]|[.,]\d)", re.I)


class Ask(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    id: UUID
    question: str = Field(min_length=1, max_length=4000)
    mode: Literal["auto", "quick", "smart", "deep"] = "auto"
    symbols: list[str] = Field(default_factory=list, max_length=4)


class ChatName(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    title: str = Field("New research", min_length=1, max_length=90)


class Alert(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    symbol: str = Field(max_length=54)
    kind: Literal["above", "below", "announcement", "earnings"]
    threshold: float | None = Field(None, gt=0, le=1_000_000, allow_inf_nan=False)


def normalized(text):
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


def position_input(question):
    shares = SHARES.search(question)
    if not shares or not OWNERSHIP.search(question):
        return None
    quantity = int(shares[1].replace(",", ""))
    cost = COST.search(question, shares.end())
    basis = Decimal(cost[1].replace(",", "")) if cost else None
    return {"quantity": quantity, "average": str(basis) if basis and basis <= 10_000_000 else None}


def position_value(position, mark):
    quantity = position["quantity"]
    average = Decimal(position["average"]) if position.get("average") else None
    value = Decimal(str(mark["price"])) * quantity if mark["price"] is not None else None
    invested = average * quantity if average else None
    pnl = value - invested if value is not None and invested else None
    exact = lambda amount: str(amount.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)) if amount is not None else None
    return {**position, "invested": exact(invested), "value": exact(value), "pnl": exact(pnl),
            "return_pct": exact(100 * pnl / invested) if pnl is not None else None}


def symbols_for(question, explicit, previous, universe):
    if explicit:
        found = [value.strip().upper().removeprefix("NSE:") for value in explicit]
        unknown = [value for value in found if value not in universe]
        return list(dict.fromkeys(found)) if not unknown else [], [], unknown
    venue_symbol = r"\b(?:NSE|BSE):[A-Z0-9](?:[A-Z0-9.&_-]*[A-Z0-9&])?"
    qualified = re.findall(venue_symbol, question.upper())
    direct, _, invalid = symbols_for(question, qualified, previous, universe) if qualified else ([], [], [])
    search = normalized(re.sub(venue_symbol, "", question, flags=re.I))
    haystack = f" {search} "
    venues = set(re.findall(r"\b(nse|bse)\b", search))
    ignore = {"buy", "sell", "hold", "stock", "stocks", "bank", "power", "india", "compare", "market", "profit", "profits",
              "risk", "risks", "fund", "long", "short", "now", "good", "health", "what", "when", "where", "which", "years",
              "year", "value", "about", "falls", "better", "how", "can", "for", "why", "shares", "share", "invest", "invested",
              "investing", "investment", "price", "average", "holding", "holdings", "tell", "please", "have", "analyze",
              "analyse", "review", "research", "nse", "bse", "bought", "company", "latest", "currently", "today", "todaay",
              "tomorrow", "yesterday", "end", "day", "days", "much", "will", "get", "gets", "got", "return", "returns",
              "money", "rupees", "rupee", "inr", "give", "make", "made", "from", "with", "this", "that", "these", "those",
              "into", "over", "under", "should", "would", "could", "worth", "not", "yes", "and", "the", "are", "was",
              "were", "your", "you", "our", "all", "any", "some", "more", "less", "best", "top", "gain", "gains", "loss",
              "losses", "expect", "expected", "target", "stop", "entry", "exit", "avoid", "wait", "verdict", "check",
              "show", "explain", "summary", "news", "chart", "trend", "gate", "peer", "vs", "versus"}
    matches = {}
    for symbol, entry in universe.items():
        ticker = normalized(str(entry.get("trading_symbol") or symbol.removeprefix("BSE:")))
        name = normalized(str(entry.get("name") or ""))
        name = re.sub(r"(?: (?:limited|ltd|inc|private|pvt|company|co|corp|corporation))+$", "", name)
        for alias in (ticker, name):
            if len(alias) >= 3 and alias not in ignore and f" {alias} " in haystack:
                matches.setdefault(alias, []).append(symbol)
    resolved, options = direct, []
    for alias in sorted(matches, key=lambda value: (-len(value), value)):
        if any(alias != longer and f" {alias} " in f" {longer} " for longer in matches):
            continue
        choices = list(dict.fromkeys(matches[alias]))
        if len(venues) == 1 and not qualified:
            exchange = next(iter(venues))
            choices = [symbol for symbol in choices if symbol.startswith("BSE:") == (exchange == "bse")]
        if len(choices) == 1:
            resolved.extend(choices)
        elif any(symbol in choices for symbol in previous):
            resolved.extend(symbol for symbol in previous if symbol in choices)
        elif (len(choices) > 1 and all("|" in universe[symbol].get("instrument_key", "") for symbol in choices)
              and len({universe[symbol]["instrument_key"].split("|", 1)[1] for symbol in choices}) == 1):
            resolved.append(min(choices, key=lambda symbol: symbol.startswith("BSE:")))
        else:
            options.extend(choices)
    if resolved or options:
        return list(dict.fromkeys(resolved))[:4], list(dict.fromkeys(options))[:16], invalid
    if invalid:
        return [], [], invalid
    names = [word for word in search.split() if len(word) >= 3 and any(char.isalpha() for char in word)
             and not re.fullmatch(r"\d+[klm]?", word) and word not in ignore]
    if names and (not position_input(question) or re.search(r"\bshares?\s+of\b", question, re.I)):
        # Do not run fuzzy substring search on long conversational questions (prevents 'today'/'invest' -> ANJALILA)
        if len(names) <= 3:
            choices = instrument_search(universe, " ".join(names))
            if choices["total"]:
                return [], [item["symbol"] for item in choices["rows"][:8]], []
            if len(names) == 1:
                tickers = [symbol for symbol in universe if not symbol.startswith("BSE:")]
                nearest = get_close_matches(names[0].upper(), tickers, n=3, cutoff=.83)
                if nearest:
                    return [], nearest, []
    contextual = bool(position_input(question)) or re.search(r"\b(it|this|same|that|earlier|previous|since|thesis|horizon|years|days|profit|risk)\b", search)
    if previous and contextual and not re.search(r"\bshares?\s+of\b", question, re.I):
        choices = [symbol for symbol in previous if symbol in universe]
        if position_input(question) and len(choices) > 1:
            return [], choices, []
        return choices, [], []
    return [], [], []


def intent(question):
    if re.search(r"\b(my (?:paper )?portfolio|portfolio health|my holdings|paper positions|broker holdings)\b", question, re.I):
        return "portfolio"
    if re.search(r"\b(?:scenario|compound|what if|what could)\b", question, re.I) and re.search(r"\d\s*%", question):
        return "scenario"
    if re.search(r"\b(opportunities|undervalued companies|multibagger companies|which stocks|find stocks|market leaders|watch tomorrow)\b", question, re.I):
        return "market"
    return "company"


def depth(question, choice):
    if choice != "auto":
        return choice
    if position_input(question) or intent(question) in {"scenario", "portfolio"} or re.search(r"\b(quick|last price|latest price)\b", question, re.I):
        return "quick"
    if re.search(r"\bmy (?:unrealized )?(?:profit|loss|return|p&l|position)\b", question, re.I):
        return "quick"
    if re.search(r"\b(deep|forensic|valuation|cash flow|five.years?|10 years|annual report)\b", question, re.I):
        return "deep"
    return "smart"


def scenario(question):
    question = question.replace("−", "-")
    capital = re.search(r"(?:₹|(?:INR|Rs\.?)\s*)([\d,]+(?:\.\d+)?)", question, re.I)
    years = re.search(r"\b(\d{1,2}|one|two|three|four|five|ten)\s*[- ]?years?\b", question, re.I)
    rates = [Decimal(match) for match in re.findall(r"(-?\d{1,3}(?:\.\d+)?)\s*%", question)[:6]]
    names = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ten": 10}
    duration = (names.get(years[1].lower()) or (int(years[1]) if years[1].isdigit() else 0)) if years else 0
    principal = Decimal(capital[1].replace(",", "")) if capital else Decimal(0)
    if not 0 < principal <= 100_000_000 or not 1 <= duration <= 50 or not rates or any(rate < -100 or rate > 100 for rate in rates):
        return {"summary": "Provide an INR amount, a holding period in years and the annual return assumptions to calculate the scenario."}
    return {"summary": "Hypothetical compound growth before taxes, fees and inflation.",
            "scenario": [{"capital": str(principal), "years": duration, "annual_rate": str(rate),
                          "value": str((principal * (1 + rate / 100) ** duration).quantize(Decimal(".01")))} for rate in rates]}


def event(conn, identifier, stage, detail, payload=None):
    conn.execute("INSERT INTO buddy_events(turn_id,stage,detail,payload,created) VALUES(?,?,?,?,unixepoch())",
                 (identifier, stage, detail, json.dumps(payload) if payload is not None else None))


def turn_view(row):
    return {key: row[key] for key in ("id", "question", "mode", "status", "created", "completed")} | {
        "result": json.loads(row["result"]) if row["result"] else None}


class Buddy:
    def __init__(self, market, research):
        self.market, self.research = market, research
        self.tasks = {}
        self.wake = asyncio.Event()
        self.last_alert = 0

    def recover(self, store):
        with store.connect() as conn:
            conn.execute("""UPDATE buddy_turns SET status='INTERRUPTED',completed=unixepoch()
                            WHERE status='RUNNING'""")

    def record(self, store, identifier, stage, detail, payload=None):
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM buddy_turns WHERE id=?", (identifier,)).fetchone()
            if row and row[0] == "RUNNING":
                event(conn, identifier, stage, detail, payload)

    def finish(self, store, identifier, status, result):
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            saved = conn.execute("""UPDATE buddy_turns SET status=?,result=?,completed=unixepoch()
                WHERE id=? AND status='RUNNING' RETURNING chat_id""", (status, json.dumps(result), identifier)).fetchone()
            if saved:
                conn.execute("UPDATE buddy_chats SET updated=unixepoch() WHERE id=?", (saved["chat_id"],))
                event(conn, identifier, "finished", status)
                store.audit("buddy_research_finished", {"turn": identifier, "state": status, "intent": result.get("intent")}, conn)

    def catalog(self, store):
        config = load_settings(store)
        try:
            return self.market.instrument_catalog(config, all_exchanges=True)
        except MarketError:
            with self.market.lock:
                snapshot = dict(self.market.catalog)
            if snapshot:
                return snapshot
            with store.connect() as conn:
                return {row["symbol"]: dict(row) for row in conn.execute(
                    "SELECT instrument_key,symbol FROM discovery_catalog WHERE active=1")}

    def previous(self, store, turn):
        with store.connect() as conn:
            prior = conn.execute("""SELECT result FROM buddy_turns WHERE chat_id=? AND id<>? AND result IS NOT NULL
                AND status IN ('COMPLETE','PARTIAL') AND json_extract(result,'$.intent')='company'
                AND rowid<(SELECT rowid FROM buddy_turns WHERE id=?)
                ORDER BY rowid DESC LIMIT 1""", (turn["chat_id"], turn["id"], turn["id"])).fetchone()
        return json.loads(prior["result"]) if prior else {}

    def market_context(self):
        now = datetime.now(IST)
        with self.market.lock:
            exchange = {key.removesuffix("_EQ"): value for key, value in self.market.segments.items() if key in {"NSE_EQ", "BSE_EQ"}}
        if "NORMAL_OPEN" in exchange.values():
            label = "Regular trading session"
        elif "PRE_OPEN_START" in exchange.values():
            label = "Exchange pre-open"
        elif now.weekday() >= 5:
            label = "Weekend calendar"
        elif exchange:
            label = "Regular session closed"
        else:
            label = "Exchange status unavailable"
        return {"label": label, "exchange": exchange, "checked_at": int(now.timestamp())}

    def company_card(self, store, symbol, listing, preferred_run=None):
        key = listing["instrument_key"]
        with store.connect() as conn:
            blocked = held(conn, symbol, key.partition("|")[2])
            result = conn.execute("""SELECT s.metrics, f.state, f.reports, f.evidence, f.completed, f.run_id
                FROM historical_screen s LEFT JOIN historical_findings f USING(run_id,symbol)
                WHERE s.instrument_key=? AND s.metrics IS NOT NULL AND s.at IS NOT NULL
                ORDER BY s.run_id IS NOT ? ,s.at DESC,f.completed DESC LIMIT 1""", (key, preferred_run)).fetchone()
            candles = [dict(row) for row in conn.execute("""SELECT time, close FROM candle_cache_bars
                WHERE instrument_key=? AND interval='1d' ORDER BY time DESC LIMIT 80""", (key,))]
        events = [] if blocked else research_evidence(store, symbol, intelligence_settings(store))
        sources = []
        for group in events:
            try:
                evidence = intelligence_detail(store, group["id"])["evidence"]
            except (TypeError, KeyError):
                evidence = []
            for item in group["items"]:
                match = next((record for record in evidence if record["verified"] and record["source"] == item["source"]
                              and record["title"] == item["title"] and record["published_at"] == item["published_at"]), {})
                sources.append({**item, "category": group["category"], "conflict": group["conflict"],
                                "retrieved_at": match.get("retrieved_at"),
                                "url": public_url(match.get("original_url") or match.get("source_url"))})
        metrics = json.loads(result["metrics"]) if result and not blocked else {}
        findings = json.loads(result["evidence"] or "{}") if result and not blocked else {}
        tick = self.market.quote_snapshot()[0].get(symbol, {})
        if tick.get("source") == "LIVE":
            mark = {"price": tick["price"], "at": tick["trade_time"], "source": "Live Upstox trade"}
        elif metrics.get("close") and metrics.get("session_date"):
            mark = {"price": metrics["close"], "at": metrics.get("candle_time"), "date": metrics["session_date"], "source": "Completed daily observation"}
        elif candles:
            mark = {"price": candles[0]["close"], "at": candles[0]["time"], "source": "Stored daily candle"}
        else:
            mark = {"price": None, "at": None, "source": "Unavailable"}
        technical = {name: metrics[name] for name in ("return_pct", "daily_change_pct", "rsi_14", "sma_20", "relative_volume",
                     "bar_volatility_pct", "median_daily_turnover", "return_126_sessions_pct") if metrics.get(name) is not None}
        fundamentals = findings.get("fundamental") or {}
        reports = json.loads(result["reports"] or "[]") if result and not blocked else []
        risks = []
        if blocked:
            risks.append("An information compliance hold blocks the investment assessment.")
        if mark["source"] != "Live Upstox trade":
            risks.append("No fresh streaming price is available for execution review.")
        if any(item.get("conflict") for item in events):
            risks.append("Public evidence contains a recorded disagreement.")
        trend = technical.get("return_pct")
        assessment = "Watchlist" if trend is not None and not blocked else "Insufficient evidence"
        investor = None if blocked else build_analysis(store, key)  # research_cache only, no Upstox call
        card = {"symbol": symbol, "name": listing.get("name") or symbol, "mark": mark, "technical": technical,
                "fundamentals": fundamentals.get("ratios", []), "financials": fundamentals.get("reported_financials"),
                "events": sources[:8], "candles": [] if blocked else list(reversed(candles)), "risks": risks, "blocked": blocked,
                "verdict": assessment, "confidence": "Provisional" if technical and fundamentals and not any(item.get("conflict") for item in events)
                else "Limited evidence", "reports": reports,
                "review_at": result["completed"] if result and any(report["state"] != "INCOMPLETE" for report in reports) else None,
                "evidence_run": result["run_id"] if result and not blocked else None,
                "horizons": [{"horizon": frame, "assessment": assessment if frame == "1–30 days" else "Insufficient evidence"}
                             for frame in HORIZONS],
                "bull": f"Observed 20-session return was positive ({trend:.2f}%)." if trend is not None and trend > 0 else None,
                "bear": f"Observed 20-session return was negative ({trend:.2f}%)." if trend is not None and trend < 0 else None,
                "sources": [{"name": "Daily histories", "url": CANDLES_URL, "date": metrics.get("session_date"), "kind": metrics.get("source")}] if technical else []}
        if investor:
            analysis = investor["analysis"]
            card["investor"] = {"red_flags": analysis["red_flags"],
                                "ownership_trend": {name: item["trend"] for name, item in analysis["ownership"]["series"].items()}}
        return card

    def portfolio(self, store, question):
        from backend.core import snapshot
        from backend.portfolio_tools import StressScenario, stress

        if "broker holdings" in question.lower():
            settings = load_settings(store)
            with store.connect() as conn:
                saved = conn.execute("SELECT * FROM broker_holdings_snapshots WHERE dataset='holdings'").fetchone()
            if not settings.enabled or not settings.static_ip_registered or not saved:
                return {"summary": "No authorized saved broker holdings are available. Paper holdings remain separate."}
            return {"summary": "Saved read-only broker holdings. Snapshot prices can be stale.",
                    "holdings": json.loads(saved["payload"]), "holding_source": "Saved Upstox account snapshot",
                    "holdings_at": saved["last_success"], "workspace": "#holdings"}
        if "my holdings" in question.lower() and "paper" not in question.lower():
            with store.connect() as conn:
                rows = [dict(row) for row in conn.execute("SELECT symbol,quantity,average_paise FROM recorded_holdings ORDER BY symbol")]
            return {"summary": f"{len(rows)} locally recorded holdings. This view is separate from paper and broker accounts.",
                    "holdings": rows, "workspace": "#holdings"}
        quotes = self.market.quote_snapshot()[0]
        portfolio = snapshot(store, quotes)
        value = portfolio["market_value"]
        with self.market.lock:
            catalog = dict(self.market.catalog)
        with store.connect() as conn:
            sectors = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
        rows = [{"symbol": row["symbol"], "quantity": row["quantity"], "average": row["average_price"],
                 "mark": row["mark"], "at": quotes.get(row["symbol"], {}).get("trade_time") if row["mark"] is not None else None,
                 "allocation": round(row["quantity"] * row["mark"] / value * 100, 2)
                 if value and row["mark"] is not None else None} for row in portfolio["positions"]]
        exposure = {}
        for row in rows:
            issuer = catalog.get(row["symbol"], {})
            row["sector"] = sectors.get(issuer.get("instrument_key")) or issuer.get("sector")
            if row["allocation"] is not None:
                sector = row["sector"] or "Unclassified"
                exposure[sector] = round(exposure.get(sector, 0) + row["allocation"], 2)
        result = {"summary": f"Paper portfolio has {len(rows)} open positions.", "portfolio": {
            "cash": portfolio["cash"], "equity": portfolio["equity"], "positions": rows,
            "available_cash_paise": portfolio["available_cash_paise"], "realized_net_paise": portfolio["realized_net_paise"],
            "unrealized_before_costs": round(sum(row["quantity"] * (row["mark"] - row["average"]) for row in rows), 2)
            if value is not None else None, "sector_weights": exposure}, "workspace": "#portfolio"}
        shock = re.search(r"(?<![\d.])([+−-]?\d{1,3}(?:\.\d{1,2})?)\s*%", question)
        if shock and re.search(r"\b(stress|shock|scenario|falls?|drops?|declines?|rises?|gains?)\b", question, re.I):
            pct = Decimal(shock[1].replace("−", "-"))
            if not shock[1].startswith("+") and re.search(r"\b(fall|falls|drop|drops|decline|declines)\b", question, re.I):
                pct = -abs(pct)
            if abs(pct) <= 100:
                with store.connect() as conn:
                    result["stress"] = stress(conn, quotes, catalog, StressScenario(scenario="custom", custom_pct=pct))
            else:
                result["notes"] = ["Specify a hypothetical move between -100% and +100%."]
        return result

    async def specialists_available(self, store):
        engine = self.research.engine
        policy = engine_config(store)
        routes = [route for role in ROLES for route in engine.router.ranked(
            store, role, 1400, local_only=local_evidence_required(policy, role, independent=True),
            free_backup_only=policy.research_cloud_backup)]
        local = {}
        for route in routes:
            profile = route.profile
            if local_inference(profile.provider, route.config):
                local[profile.provider] = route.config
            elif engine.providers.secret(profile.provider).path.is_file():
                return True
        for name, config in local.items():
            try:
                async with asyncio.timeout(1.5):
                    models = await engine.providers.models(name, config)
            except (ProviderError, TimeoutError):
                continue
            if any(route.profile.provider == name and route.profile.model in models for route in routes):
                return True
        return False

    async def work(self, store, turn):
        identifier, question = turn["id"], turn["question"]
        turn["mode"] = depth(question, turn["mode"])
        inputs = json.loads(turn["inputs"])
        operation = intent(question)
        previous = await run_in_threadpool(self.previous, store, turn)
        entered = position_input(question)
        if operation == "scenario":
            result = scenario(question)
        elif operation == "portfolio":
            result = await run_in_threadpool(self.portfolio, store, question)
        elif operation == "market":
            self.record(store, identifier, "screening", "Reading the persisted deterministic market ranking")
            long_horizon = bool(re.search(r"undervalued|multibagger|long.term", question, re.I))
            ranked = await run_in_threadpool(board, store, self.market, "long_term" if long_horizon else "preliminary", "", "BOTH", 0, 12)
            result = {"summary": f"{len(ranked['rows'])} observed candidates in the current ranking.",
                      "shortlist": ranked["rows"], "coverage": ranked["coverage"], "workspace": "#scanner"}
            if long_horizon:
                result["notes"] = ["The historical shortlist needs independent valuation and business-quality review before an investment thesis can be formed."]
            if not ranked["rows"] and turn["mode"] != "quick":
                try:
                    await run_in_threadpool(self.market.token, load_settings(store).model_copy(update={"enabled": True}))
                    job = await run_in_threadpool(begin, store, ResearchSettings(
                        mode="long_term" if long_horizon else "historical_screen", ai_calls=0))
                except (MarketError, ValueError, AttributeError):
                    result.setdefault("notes", []).append("No qualifying cached ranking or authorized historical feed is available.")
                else:
                    self.research.wake.set()
                    result.setdefault("notes", []).append("A deterministic market research job was queued. Coverage will appear as results are committed.")
                    result["workspace"] = "/?research=" + job + "#market-research"
        else:
            self.record(store, identifier, "resolving", "Resolving the question against the official NSE and BSE catalog")
            universe = await run_in_threadpool(self.catalog, store)
            names, matches, unknown = await run_in_threadpool(symbols_for, question, inputs["symbols"], previous.get("symbols", []), universe)
            if matches or unknown or not names:
                options = [{"symbol": symbol, "name": universe[symbol].get("name", symbol)} for symbol in matches]
                self.finish(store, identifier, "CLARIFY", {"intent": operation, "summary":
                    "Select the intended exchange listing." if options else "No instrument resolved. Enter its company name or exchange-qualified symbol.",
                    "options": options, "resolved": names, "unknown": unknown})
                return
            self.record(store, identifier, "cache", "Reading recorded market evidence, corporate intelligence and prior research")
            cards = await asyncio.gather(*(run_in_threadpool(self.company_card, store, symbol, universe[symbol]) for symbol in names))
            for card in cards:
                self.record(store, identifier, "finding", f"Recorded evidence for {card['symbol']}", card)
            settings = load_settings(store).model_copy(update={"enabled": True})
            jobs = {}
            notes = []
            if not entered and turn["mode"] != "quick" and any(not card["blocked"] and
                    (turn["mode"] == "deep" or not card["review_at"] or time() - card["review_at"] > 900) for card in cards):
                try:
                    await run_in_threadpool(self.market.token, settings)
                except (MarketError, AttributeError):
                    notes.append("Upstox credentials were unavailable. The report uses existing evidence.")
                else:
                    if await self.specialists_available(store):
                        for card in cards:
                            if not card["blocked"] and (turn["mode"] == "deep" or not card["review_at"] or time() - card["review_at"] > 900):
                                try:
                                    jobs[card["symbol"]] = await run_in_threadpool(begin, store, ResearchSettings(
                                        mode="individual", symbols=[card["symbol"]], minutes=5, ai_calls=12 if turn["mode"] == "deep" else 10,
                                        shortlist=1, performance_profile="balanced"))
                                except ValueError as error:
                                    notes.append(str(error))
                    else:
                        notes.append("No eligible AI model is available for this evidence. This report uses recorded market and company data.")
                    if jobs:
                        self.research.wake.set()
                        self.record(store, identifier, "specialists", "Submitted focused research to the existing Main Brain queue",
                                    {"jobs": jobs})
            if jobs:
                cards, extra = await self.monitor(store, turn, cards, jobs, universe)
                notes.extend(extra)
            if turn["mode"] == "deep" and jobs:
                for card in cards:
                    if card["blocked"]:
                        continue
                    key = universe[card["symbol"]]["instrument_key"].partition("|")[2]
                    self.record(store, identifier, "financials", f"Checking reported financial statements for {card['symbol']}")
                    try:
                        annual, quarterly = await asyncio.gather(*(run_in_threadpool(financial_evidence, store, self.market, settings, key, interval)
                                                                  for interval in ("yearly", "quarterly")))
                        card["financials"] = {"annual": annual, "quarterly": quarterly}
                        card["sources"].append({"name": "Upstox consolidated financial statements", "url": FUNDAMENTAL_URL, "at": int(time())})
                    except MarketError:
                        notes.append(f"Verified statements were unavailable for {card['symbol']}.")
            if previous.get("cards") and re.search(r"\b(change|changed|earlier|previous|since|thesis)\b", question, re.I):
                earlier = {card["symbol"]: card for card in previous["cards"]}
                for card in cards:
                    old = earlier.get(card["symbol"])
                    if not old:
                        continue
                    before, after = old["mark"]["price"], card["mark"]["price"]
                    if before is not None and after is not None and before != after:
                        notes.append(f"{card['symbol']} reference price changed from ₹{before:.2f} to ₹{after:.2f}.")
                    previously_seen = {(item["title"], item.get("published_at")) for item in old["events"]}
                    new_events = [item["title"] for item in card["events"] if (item["title"], item.get("published_at")) not in previously_seen]
                    if new_events:
                        notes.append(f"{card['symbol']} has {len(new_events)} new public evidence items in the current report.")
            result = {"summary": f"Research assessment for {', '.join(names)}.", "symbols": names, "cards": cards,
                      "notes": notes, "review_jobs": jobs, "workspace": "/?symbol=" + quote(names[0], safe="") + "#market-research"}
            if len(cards) == 1 and not cards[0]["blocked"]:
                card = cards[0]
                prior_position = previous.get("position") or {}
                position = entered or (prior_position if prior_position.get("symbol") == card["symbol"] else None)
                if position:
                    result["position"] = position_value({"symbol": card["symbol"], "quantity": position["quantity"],
                                                         "average": position["average"]}, card["mark"])
                if run := jobs.get(card["symbol"]) or card["evidence_run"]:
                    result["workspace"] = "/?research=" + quote(run, safe="") + "&symbol=" + quote(card["symbol"], safe="") + "#market-research"
        result["intent"] = operation
        result["depth"] = turn["mode"]
        if operation in {"company", "market"}:
            result["market"] = self.market_context()
        partial = any(card["mark"]["price"] is None for card in result.get("cards", [])) or bool(result.get("notes"))
        partial = partial or operation == "market" and not result["shortlist"]
        self.finish(store, identifier, "PARTIAL" if partial else "COMPLETE", result)

    async def monitor(self, store, turn, cards, jobs, universe):
        end = time() + (180 if turn["mode"] == "deep" else 65)
        last = None
        terminal = {"COMPLETED", "FAILED", "PARTIAL", "BLOCKED", "STOPPED", "INTERRUPTED", "EXPIRED", "CANCELLED"}
        matched = []
        output = {card["symbol"]: card for card in cards}
        finished = set()
        while time() < end:
            with store.connect() as conn:
                matched = [dict(row) for row in conn.execute("""SELECT id,state,error FROM research_runs
                    WHERE id IN (SELECT value FROM json_each(?))""", (json.dumps(list(jobs.values())),))]
            active = [{"task": key, "symbol": value} for key, value in self.research.engine.active.copy().items()
                      if any(key.startswith(f"research:{identifier}:") for identifier in jobs.values())]
            update = (matched, active)
            if update != last:
                self.record(store, turn["id"], "research", "Focused research status", {"runs": matched, "agents": active})
                last = update
            for row in matched:
                if row["state"] not in terminal or row["id"] in finished:
                    continue
                finished.add(row["id"])
                symbol = next(symbol for symbol, identifier in jobs.items() if identifier == row["id"])
                card = await run_in_threadpool(self.company_card, store, symbol, universe[symbol], row["id"])
                output[symbol] = card
                self.record(store, turn["id"], "finding", f"Updated evidence for {symbol}", card)
            if len(finished) >= len(jobs):
                break
            await asyncio.sleep(1)
        notes = [f"{name} focused research is {row['state'].lower()}." for name, identifier in jobs.items()
                 for row in matched if row["id"] == identifier and row["state"] != "COMPLETED"]
        if len(finished) < len(jobs):
            notes.append("Some specialist results were still pending when the report was assembled. Open the existing research workspace for their status.")
        return list(output.values()), notes

    async def worker(self, store, shutdown):
        try:
            while not shutdown.is_set():
                self.wake.clear()  # clear before scanning so a wake set during the scan is not lost
                if time() - self.last_alert >= 5:
                    self.last_alert = time()
                    await run_in_threadpool(self.check_alerts, store)
                running, busy = set(), None
                with store.connect() as conn:
                    # Idle: a plain read takes no write lock. Work is announced through self.wake.
                    busy = conn.execute("SELECT 1 FROM buddy_turns WHERE status IN ('QUEUED','RUNNING') LIMIT 1").fetchone()
                    if busy:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute("""UPDATE buddy_turns SET status='INTERRUPTED',completed=unixepoch()
                            WHERE status IN ('QUEUED','RUNNING') AND expires<=unixepoch()""")
                        running = {row[0] for row in conn.execute("SELECT id FROM buddy_turns WHERE status='RUNNING'")}
                        queued = conn.execute("SELECT * FROM buddy_turns WHERE status='QUEUED' ORDER BY created,rowid LIMIT 1").fetchone()
                        if queued and len(self.tasks) < 2:
                            conn.execute("UPDATE buddy_turns SET status='RUNNING' WHERE id=?", (queued["id"],))
                            self.tasks[queued["id"]] = asyncio.create_task(self.work(store, dict(queued)))
                            running.add(queued["id"])
                for identifier, task in tuple(self.tasks.items()):
                    if task.done():
                        self.tasks.pop(identifier)
                        if not task.cancelled() and task.exception():
                            self.finish(store, identifier, "FAILED", {"summary": "Research stopped before the report could be assembled."})
                    elif identifier not in running:
                        task.cancel()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=1 if busy or self.tasks else 5)
                except TimeoutError:
                    pass
        finally:
            for task in self.tasks.values():
                task.cancel()
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
            self.tasks.clear()

    def check_alerts(self, store):
        with store.connect() as conn:
            pending = conn.execute("""SELECT * FROM buddy_alerts WHERE triggered IS NULL AND cancelled IS NULL
                                   ORDER BY created LIMIT 50""").fetchall()
        if not pending:
            return
        quotes = self.market.quote_snapshot()[0]
        for alert in pending:
            stamp, explanation = None, None
            tick = quotes.get(alert["symbol"])
            if alert["kind"] in {"above", "below"} and tick and tick.get("source") == "LIVE" and tick.get("trade_time", 0) >= alert["created"]:
                value = tick["price"]
                threshold = alert["threshold"]
                crossed = value >= threshold if alert["kind"] == "above" else value <= threshold
                if crossed:
                    stamp = int(tick["trade_time"])
                    explanation = f"{alert['symbol']} observed at ₹{value:.2f} ({alert['kind']} ₹{threshold:.2f})."
            elif alert["kind"] in {"earnings", "announcement"}:
                group = "results" if alert["kind"] == "earnings" else "announcement"
                for item in research_evidence(store, alert["symbol"], intelligence_settings(store)):
                    observed = max((source["published_at"] for source in item["items"]), default=0)
                    if item["category"] == group and observed >= alert["created"] and not item["conflict"]:
                        stamp = observed
                        explanation = f"{alert['symbol']} · verified {group} evidence was recorded."
                        break
            if stamp:
                with store.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if held(conn, alert["symbol"], (tick or {}).get("instrument_key", "").partition("|")[2]):
                        continue
                    if conn.execute("""UPDATE buddy_alerts SET triggered=? WHERE id=? AND triggered IS NULL AND cancelled IS NULL""",
                                    (stamp, alert["id"])).rowcount:
                        publish(conn, "BUDDY_ALERT", "research", 1, explanation,
                                {"symbol": alert["symbol"], "kind": alert["kind"], "observed_at": stamp}, dedupe="buddy-alert:" + alert["id"])


def buddy_router(service, current_store):
    router = APIRouter(prefix="/api/buddy")

    @router.get("/chats")
    def chats(request: Request, q: str = Query("", max_length=90)):
        localhost_settings(request)
        with current_store().connect() as conn:
            return [dict(row) for row in conn.execute("""SELECT c.id,c.title,c.updated FROM buddy_chats c WHERE
                instr(lower(c.title),lower(?)) OR EXISTS(SELECT 1 FROM buddy_turns t WHERE t.chat_id=c.id AND instr(lower(t.question),lower(?)))
                ORDER BY c.updated DESC,c.rowid DESC LIMIT 100""", (q, q))]

    @router.post("/chats", status_code=201)
    def create(body: ChatName, request: Request):
        localhost_settings(request)
        identifier = str(uuid4())
        with current_store().connect() as conn:
            conn.execute("INSERT INTO buddy_chats VALUES(?,?,unixepoch(),unixepoch())", (identifier, body.title))
        return {"id": identifier, "title": body.title}

    @router.get("/chats/{chat}")
    def read(chat: UUID, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            header = conn.execute("SELECT * FROM buddy_chats WHERE id=?", (str(chat),)).fetchone()
            if not header:
                raise HTTPException(404, "Conversation unavailable")
            rows = conn.execute("SELECT * FROM buddy_turns WHERE chat_id=? ORDER BY created,rowid", (str(chat),)).fetchall()
            return {**dict(header), "turns": [turn_view(row) for row in rows]}

    @router.put("/chats/{chat}")
    def rename(chat: UUID, body: ChatName, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            if not conn.execute("UPDATE buddy_chats SET title=?,updated=unixepoch() WHERE id=?", (body.title, str(chat))).rowcount:
                raise HTTPException(404, "Conversation unavailable")
        return {"title": body.title}

    @router.delete("/chats/{chat}")
    def delete(chat: UUID, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            if not conn.execute("DELETE FROM buddy_chats WHERE id=?", (str(chat),)).rowcount:
                raise HTTPException(404, "Conversation unavailable")
        return {"deleted": True}

    @router.post("/chats/{chat}/turns", status_code=202)
    async def ask(chat: UUID, body: Ask, request: Request):
        localhost_settings(request)
        identifier = str(body.id)
        with current_store().connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            header = conn.execute("SELECT id FROM buddy_chats WHERE id=?", (str(chat),)).fetchone()
            if not header:
                raise HTTPException(404, "Conversation unavailable")
            payload = json.dumps({"symbols": body.symbols})
            prior = conn.execute("SELECT * FROM buddy_turns WHERE id=?", (identifier,)).fetchone()
            if prior:
                if (prior["chat_id"], prior["question"], prior["mode"], prior["inputs"]) != (str(chat), body.question, body.mode, payload):
                    raise HTTPException(409, "Request ID already used")
                return {"id": identifier}
            if conn.execute("SELECT COUNT(*) FROM buddy_turns WHERE status IN ('QUEUED','RUNNING')").fetchone()[0] >= 8:
                raise HTTPException(409, "Research queue is full")
            conn.execute("""INSERT INTO buddy_turns VALUES(?,?,?,?,?,'QUEUED',unixepoch(),unixepoch()+600,NULL,NULL)""",
                         (identifier, str(chat), body.question, body.mode, payload))
            conn.execute("""UPDATE buddy_chats SET updated=unixepoch(), title=CASE WHEN title='New research' THEN ? ELSE title END
                         WHERE id=?""", (body.question[:90], str(chat)))
            event(conn, identifier, "queued", "Research request queued")
        service.wake.set()
        return {"id": identifier}

    @router.post("/turns/{identifier}/stop")
    async def stop(identifier: UUID, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            conn.execute("UPDATE buddy_turns SET status='STOPPED',completed=unixepoch() WHERE id=? AND status IN ('QUEUED','RUNNING')",
                         (str(identifier),))
        service.wake.set()
        return {"stopped": True}

    @router.get("/alerts")
    def alerts(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM buddy_alerts ORDER BY created DESC,rowid DESC LIMIT 50")]

    @router.post("/alerts", status_code=201)
    def add_alert(body: Alert, request: Request):
        localhost_settings(request)
        if (body.kind in {"above", "below"}) != (body.threshold is not None):
            raise HTTPException(422, "A price alert requires a positive threshold")
        store = current_store()
        symbol = body.symbol.upper()
        service.market.symbol_key(load_settings(store), symbol)
        identifier = str(uuid4())
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT COUNT(*) FROM buddy_alerts WHERE triggered IS NULL AND cancelled IS NULL").fetchone()[0] >= 50:
                raise HTTPException(409, "The active alert limit was reached")
            conn.execute("INSERT INTO buddy_alerts VALUES(?,?,?,?,unixepoch(),NULL,NULL)", (identifier, symbol, body.kind, body.threshold))
        return {"id": identifier}

    @router.delete("/alerts/{identifier}")
    def cancel_alert(identifier: UUID, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            conn.execute("UPDATE buddy_alerts SET cancelled=unixepoch() WHERE id=? AND triggered IS NULL AND cancelled IS NULL", (str(identifier),))
        return {"cancelled": True}

    @router.get("/turns/{identifier}/events")
    async def stream(identifier: UUID, request: Request, after: int = Query(0, ge=0)):
        localhost_settings(request)
        resume = request.headers.get("Last-Event-ID", "")
        if resume.isascii() and resume.isdecimal() and len(resume) <= 18:
            after = max(after, int(resume))
        def read_since(cursor):
            with current_store().connect() as conn:
                item = conn.execute("SELECT * FROM buddy_turns WHERE id=?", (str(identifier),)).fetchone()
                rows = [dict(row) for row in conn.execute("SELECT * FROM buddy_events WHERE turn_id=? AND id>? ORDER BY id",
                                                          (str(identifier), cursor))]
                return item, rows

        async def frames():
            cursor = after
            while not await request.is_disconnected():
                item, rows = await run_in_threadpool(read_since, cursor)
                for row in rows:
                    cursor = row["id"]
                    row["payload"] = json.loads(row["payload"]) if row["payload"] else None
                    yield f"id: {cursor}\ndata: " + json.dumps(row) + "\n\n"
                if not item or item["status"] in TERMINAL:
                    yield "event: result\ndata: " + json.dumps(turn_view(item) if item else None) + "\n\n"
                    return
                await asyncio.sleep(.5)
        return StreamingResponse(frames(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    return router
