"""NEXUS Buddy structured analysis: assembles existing data (gate, trend, financials, intelligence) into one JSON,
and records an AI-written narrative as a normal Buddy turn. The AI never supplies figures: it is shown the
assembled facts, told not to state prices, and any currency amount in its reply is redacted."""
import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from time import monotonic, time
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from backend import news_risk, news_store
from backend.ai_providers import ProviderError
from backend.ai_router import AIRouter
from backend.intelligence import events as intel_events, held, public_url
from backend.investment import financial_evidence
from backend.investor_gate import latest_verdict
from backend.terminal import scanner_rows
from backend.trend_alignment import collect_alignment
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings

log = logging.getLogger(__name__)
SYMBOL = re.compile(r"[A-Z0-9:&._-]{1,54}")
# ponytail: redacts every number >=2 digits (or after a currency mark); single digits like "3 risks" survive.
NUMBER = re.compile(r"(?:₹|Rs\.?|INR|\$)\s*\d[\d,]*(?:\.\d+)?|\d[\d,]*\d(?:\.\d+)?|\d+\.\d+", re.I)
REDACTED = "[number removed \u2014 see data panel]"
PROMPT = ("You are NEXUS Buddy, a cautious equity research assistant for a paper-trading terminal. Use ONLY the JSON facts "
          "provided. Never state, estimate or invent any price, target, or monetary figure; refer to data sections by name instead. "
          "Explain in plain prose the case for and against, key risks and what to watch. If a section is unavailable, say so. "
          "This is research support, not advice, and cannot place trades.")
# A claim row is inserted before any provider I/O. The Buddy chat worker only picks QUEUED/RUNNING (buddy.py), so this status is
# invisible to it. Recovery: a claim whose `expires` has passed (owner crashed) is taken over by the next identical (same id +
# payload) ask; a different payload for that id is always 409. Nothing else sweeps stale claims.
CLAIM, CLAIM_SECONDS = "ANALYSING", 180
INTENTS = (("risks", r"risk|downside|danger|red flag|concern"), ("valuation", r"valu|expensive|cheap|overpriced|\bpe\b|multiple"),
           ("growth", r"growth|revenue|earnings|profit|margin"), ("news", r"news|headline|announce|event|catalyst"))


class AnalyseAsk(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    id: UUID
    question: str = Field(min_length=1, max_length=4000)
    symbol: str = Field("", max_length=54)


def unavailable(reason):
    return {"state": "unavailable", "reason": str(reason) or "unavailable"}


def failed(error, section):
    log.warning("buddy-analysis %s failed: %r", section, error)
    return unavailable(f"{section} data could not be loaded")


_POS_TERMS = re.compile(
    r"\b(dividend|bullish|breakout|buyback|order win|wins? (?:contract|order)|contract award|upgrade|rally|surge|"
    r"record (?:profit|revenue|high)|outperform|expansion|darling|darlings|beat(?:s|ing)? estimate|strong quarter|bonus issue)\b",
    re.I,
)
_NEG_TERMS = re.compile(
    r"\b(fraud|probe|penalty|sebi|default|loss|downgrade|resign|resignation|lawsuit|pledge|warning|slump|fall|falls|"
    r"decline|risk|ban|fine|fined|raid|insolvency|bankruptcy|recall|delay|miss|investigation|alleged|notice|litigation)\b",
    re.I,
)


def is_positive_event(title: str) -> bool:
    """True when an event title is clearly positive/bullish without negative risk keywords."""
    text = str(title or "")
    return bool(_POS_TERMS.search(text)) and not bool(_NEG_TERMS.search(text))


def is_negative_event(title: str) -> bool:
    """True when an event title contains explicit downside/risk language."""
    return bool(_NEG_TERMS.search(str(title or "")))


def _stored_close_fallback(store, symbol: str, market=None) -> dict | None:
    """Fall back to latest stored candle close (or historical_screen close) when live quote is absent."""
    bare = symbol.rpartition(":")[2].upper()
    keys = [symbol, f"NSE_EQ|{bare}", f"BSE_EQ|{bare}"]
    if market is not None:
        try:
            cfg = load_settings(store).model_copy(update={"enabled": True})
            resolved = market.symbol_key(cfg, symbol)
            if resolved:
                keys.insert(0, resolved)
        except Exception:
            pass
    try:
        with store.connect() as conn:
            try:
                for (dk,) in conn.execute(
                    "SELECT instrument_key FROM discovery_catalog WHERE symbol IN (?,?) AND instrument_key IS NOT NULL",
                    (symbol, bare),
                ):
                    if dk not in keys:
                        keys.append(dk)
            except Exception:
                pass
            if market is not None and hasattr(market, "catalog"):
                entry = (market.catalog or {}).get(symbol) or (market.catalog or {}).get(bare)
                if isinstance(entry, dict) and entry.get("instrument_key") and entry["instrument_key"] not in keys:
                    keys.insert(0, entry["instrument_key"])
            placeholders = ",".join("?" for _ in keys)
            rows = conn.execute(
                f"""SELECT close, time, trade_date FROM candle_cache_bars
                    WHERE interval='1d' AND (instrument_key IN ({placeholders}) OR instrument_key LIKE ?)
                    ORDER BY time DESC LIMIT 2""",
                (*keys, f"%|{bare}"),
            ).fetchall()
            if rows and rows[0][0] is not None and float(rows[0][0]) > 0:
                latest = float(rows[0][0])
                chg = None
                if len(rows) > 1 and rows[1][0] is not None and float(rows[1][0]) > 0:
                    prev = float(rows[1][0])
                    chg = round((latest - prev) / prev * 100.0, 2)
                return {
                    "value": latest,
                    "change_pct": chg,
                    "source": f"Last close ({rows[0][2]})" if rows[0][2] else "Last close (stored daily candle)",
                    "at": rows[0][1],
                }
            hs = conn.execute(
                """SELECT metrics FROM historical_screen
                   WHERE (symbol=? OR symbol=?) AND metrics IS NOT NULL
                   ORDER BY at DESC LIMIT 1""",
                (symbol, bare),
            ).fetchone()
            if hs and hs[0]:
                metrics = json.loads(hs[0])
                close = metrics.get("close")
                if close is not None and float(close) > 0:
                    return {
                        "value": float(close),
                        "change_pct": metrics.get("daily_change_pct"),
                        "source": f"Last close ({metrics.get('session_date') or 'stored screen'})",
                        "at": metrics.get("candle_time"),
                    }
    except Exception as error:
        log.warning("buddy-analysis stored close fallback failed for %s: %r", symbol, error)
    return None


def derive(sections):
    """Rule-based, computed ("C") lists from the real sections; nothing here comes from an LLM."""
    buy, avoid, entry, risk = [], [], [], []
    gate, trend, price, intel = (sections[k] for k in ("gate", "trend", "price", "intelligence"))
    if gate["state"] == "ok":
        if gate["verdict"] == "PASS":
            buy.append(f"Investor gate PASS ({gate['data_state']} data)")
        else:
            avoid.append(f"Investor gate {gate['verdict']}: " + ("; ".join(gate["reasons"]) or "no reason recorded"))
            entry.append("Investor gate must be PASS before any paper BUY; the backend enforces this")
    else:
        entry.append("No investor gate verdict recorded yet; a paper BUY stays blocked until one passes")
    if trend["state"] == "ok":
        if trend["overall"] in ("HIGH_PROBABILITY_LONG", "POTENTIAL_ENTRY"):
            buy.append(f"Trend alignment {trend['overall']}")
        elif trend["overall"] in ("AVOID_LONG", "MIXED"):
            avoid.append(f"Trend alignment {trend['overall']}")
        entry.append(f"Weekly {trend['weekly']}, daily {trend['daily']}: a long entry needs weekly and daily uptrend, or a daily pullback in a weekly uptrend")
        if trend["rsi_14_daily"] is not None and trend["rsi_14_daily"] > 70:
            risk.append(f"Daily RSI {trend['rsi_14_daily']:.1f} is overbought")
    if price["state"] == "ok" and price.get("change_pct") is not None and price["change_pct"] < -2:
        risk.append(f"Down {abs(price['change_pct']):.2f}% on the latest session")
    if intel["state"] == "ok":
        risk.extend(
            f"Corporate event: {e['title']}"
            for e in intel["events"]
            if e["materiality"] >= 3 and not is_positive_event(e.get("title", ""))
        )
        if not intel["events"]:
            risk.append("No corporate intelligence events on file; absence of evidence is not safety")
    if sections["financials"]["state"] != "ok":
        risk.append("Verified financial statements are unavailable, so valuation and earnings quality are unassessed")
    risk.extend(f"Open news risk {r['tier']}" + (f" ({r['topic']})" if r["topic"] else "") + (": " + r["review_condition"] if r["review_condition"] else "")
                for r in sections.get("risks") or [])
    tag = lambda items: [{"text": t, "provenance": "C"} for t in items]
    return {"reasons_to_buy": tag(buy), "reasons_to_avoid": tag(avoid), "entry_conditions": tag(entry), "downside_risks": tag(risk)}


def intent(question):
    """Local classification into a fixed whitelist; the only thing a cloud model learns about the question."""
    return next((name for name, pattern in INTENTS if re.search(pattern, question, re.I)), "overview")


def fingerprint(chat, question, symbol):
    return hashlib.sha256(json.dumps([str(chat), question, symbol]).encode()).hexdigest()


def cloud_facts(data):
    """Non-local models get public-source sections only, never headlines or event titles (news also feeds intelligence events):
    publisher domain, date, class and category; risks as tier and topic. Price/quote, trend (candles), financials (Upstox
    fundamentals) and gate verdicts (source not proven public) are withheld, as is anything portfolio-related (blocked flag)."""
    news, intel = data.get("news") or {}, data.get("intelligence") or {}
    stories = [{"publisher_domain": urlsplit(x.get("link") or "").hostname or "", "date": time_iso(x.get("published_at")),
                "item_class": x["item_class"], "category": x["category"], "verified": x["verified"]} for x in news.get("stories") or []]
    events = [{"category": e["category"], "date": time_iso(e["published_at"]), "materiality": e["materiality"],
               "publisher_domain": next((urlsplit(l["url"]).hostname for l in e["links"]), "")} for e in intel.get("events") or []]
    risks = [{k: r[k] for k in ("tier", "topic", "source_class", "opened_at")} for r in data.get("risks") or []]
    intel = {**intel, "events": events} if "events" in intel else intel
    return {"news": {**news, "stories": stories}, "intelligence": intel, "risks": risks,
            "withheld": "price, trend, gate, financial and portfolio sections are not shared with this model"}


def time_iso(t):
    from datetime import UTC, datetime
    return datetime.fromtimestamp(t, UTC).date().isoformat() if isinstance(t, int) and t > 0 else ""


def buddy_analysis_router(current_store, market, providers, fixture_mode, ai_router=None):
    router = APIRouter(prefix="/api/buddy-analysis")
    ai_router = ai_router or AIRouter(providers)  # ponytail: app.py should pass its shared AIRouter so local gating shares slots

    def assemble(symbol):
        store = current_store()
        out = {}
        try:
            if fixture_mode():
                row = next((r for r in scanner_rows() if r["symbol"] == symbol), None)
                quote = row and {"value": row["price"], "change_pct": row["change_pct"], "source": "SIMULATED fixture"}
            else:
                row = market.quote_snapshot([symbol])[0].get(symbol)
                quote = row and {"value": row.get("price") or row.get("ltp"), "change_pct": row.get("change_pct"), "source": row.get("source", "LIVE")}
                if not quote or quote.get("value") is None:
                    quote = _stored_close_fallback(store, symbol, market)
            out["price"] = {"state": "ok", **quote, "provenance": "V"} if quote and quote.get("value") is not None else unavailable("no quote or stored close for this symbol")
        except Exception as error:
            out["price"] = failed(error, "price")
        with store.connect() as conn:
            out["blocked"] = bool(held(conn, symbol))
            verdict = latest_verdict(conn, symbol)
        out["gate"] = {"state": "ok", "verdict": verdict["verdict"], "data_state": verdict["data_state"],
                       "reasons": json.loads(verdict["reasons"]), "warnings": json.loads(verdict["warnings"]),
                       "evaluated_at": verdict["evaluated_at"], "provenance": "C"} if verdict else unavailable("no investor gate verdict recorded")
        try:
            data = collect_alignment(store, market, symbol)
            out["trend"] = {"state": "ok", "overall": data["overall"], "weekly": data["stock"]["weekly"]["state"],
                            "daily": data["stock"]["daily"]["state"], "hourly": data["stock"]["hourly"]["state"],
                            "rsi_14_daily": data["stock"]["rsi_14_daily"], "warnings": data["data_warnings"][:4], "provenance": "C"}
        except Exception as error:
            out["trend"] = failed(error, "trend")
        try:
            config = load_settings(store).model_copy(update={"enabled": True})
            isin = market.symbol_key(config, symbol).partition("|")[2]
            if not re.fullmatch(r"IN[A-Z0-9]{10}", isin):
                raise MarketError("not an eligible company ISIN", 422)
            fin = financial_evidence(store, market, config, isin, "yearly")
            out["financials"] = {"state": "ok", "rows": fin["rows"][:6], "limitations": fin["limitations"], "provenance": "V"} if fin["rows"] \
                else unavailable("no statements returned: " + "; ".join(f"{k} {v['status']}" for k, v in fin["sources"].items()))
        except Exception as error:
            out["financials"] = failed(error, "financials")
        try:
            items = []
            for event in intel_events(store, symbol=symbol)[:8]:
                with store.connect() as conn:
                    links = [{"source": r["source"], "title": r["title"], "url": public_url(r["original_url"]) or public_url(r["source_url"])}
                             for r in conn.execute("SELECT source,title,original_url,source_url FROM intel_evidence WHERE event_id=? LIMIT 3", (event["id"],))]
                items.append({"title": event["title"], "category": event["category"], "published_at": event["published_at"],
                              "materiality": event["materiality"], "links": [x for x in links if x["url"]]})
            out["intelligence"] = {"state": "ok", "events": items, "provenance": "V"}
        except Exception as error:
            out["intelligence"] = failed(error, "intelligence")
        try:
            stories = [{**x, "link": public_url(x["link"])} for x in news_store.symbol_news(store, symbol, hours=168, limit=10)]
            out["news"] = {"state": "ok", "stories": stories, "provenance": "V"}
            out["catalysts"] = [x for x in stories if (x.get("stance") == "positive" or is_positive_event(x.get("title", ""))) and not is_negative_event(x.get("title", ""))]
        except Exception as error:
            out["news"], out["catalysts"] = failed(error, "news"), []
        try:
            bare = symbol.rpartition(":")[2]
            with news_store._conn(store) as conn:
                conn.executescript(news_risk.SCHEMA)
                out["risks"] = [dict(r) for r in conn.execute(
                    "SELECT id,tier,topic,source_class,story_id,opened_at,review_condition FROM news_risks WHERE tier!='CLEARED' AND (symbol IN (?,?) "
                    "OR isin IN (SELECT isin FROM news_story_issuers WHERE symbol IN (?,?) AND isin IS NOT NULL)) ORDER BY id DESC LIMIT 20",
                    (symbol, bare, symbol, bare))]
        except Exception as error:
            failed(error, "news risks")
            out["risks"] = []
        return {"symbol": symbol, "generated_at": int(time()), **out, **derive(out)}

    def check(symbol):
        symbol = symbol.strip().upper()
        if not SYMBOL.fullmatch(symbol):
            raise HTTPException(422, "Enter an exchange symbol")
        return symbol

    @router.get("/{symbol}")
    async def analysis(symbol: str, request: Request):
        localhost_settings(request)
        return await run_in_threadpool(assemble, check(symbol))

    def claim(store, chat, body, symbol):
        """Returns ("own", None), ("done", row) or ("busy", None); 409 for the same id with another payload."""
        digest = fingerprint(chat, body.question, symbol)
        now = int(time())
        with store.connect() as conn:
            try:
                conn.execute("INSERT INTO buddy_turns VALUES(?,?,?,?,?,?,?,?,NULL,NULL)", (str(body.id), str(chat), body.question, "smart",
                             json.dumps({"symbols": [symbol] if symbol else [], "fingerprint": digest}), CLAIM, now, now + CLAIM_SECONDS))
                return "own", None
            except sqlite3.IntegrityError:
                row = conn.execute("SELECT * FROM buddy_turns WHERE id=?", (str(body.id),)).fetchone()
            if not row or row["chat_id"] != str(chat) or json.loads(row["inputs"]).get("fingerprint") != digest:
                raise HTTPException(409, "Request ID already used")
            if row["status"] != CLAIM:
                return "done", row
            if row["expires"] <= now and conn.execute("UPDATE buddy_turns SET expires=? WHERE id=? AND status=? AND expires=?",
                                                     (now + CLAIM_SECONDS, str(body.id), CLAIM, row["expires"])).rowcount:
                return "own", None
            return "busy", None

    def conclude(store, ident, status, result):
        with store.connect() as conn:
            conn.execute("UPDATE buddy_turns SET status=?,completed=unixepoch(),result=? WHERE id=? AND status=?",
                         (status, json.dumps(result) if result else None, str(ident), CLAIM))

    async def narrate(store, symbol, question, data):
        ai = {"state": "unavailable", "label": "AI"}
        if store.setting("emergency_stop") == "true":
            return {**ai, "reason": "Emergency Stop"}
        payload = {"symbol": symbol, "question": question, "facts": data}  # local models only
        public = {"symbol": symbol, "intent": intent(question), "facts": cloud_facts(data) if data else {}}
        size = len(json.dumps(payload)) + 700
        rejections = []
        if not ai_router.ranked(store, "Buddy", size, diagnostic=True, rejections=rejections, external_inbound=len(json.dumps(public)) + 700):
            log.info("buddy-analysis no eligible model: %s", rejections[:3])
            return {**ai, "reason": "No eligible AI model. Register a free or local model in AI Router."}
        from backend.ai_providers import is_free_only_enforced
        try:
            if (not is_free_only_enforced(store)
                    and hasattr(ai_router.providers, "main_agent_paid_complete")
                    and ai_router.providers.key_count(store, "gemini", tier="paid") > 0):
                paid = await ai_router.providers.main_agent_paid_complete(
                    store, PROMPT, public, max_tokens=700, model="gemini-3.5-flash",
                    timeout=12, expect_json=False, agent="Buddy",
                )
                if paid and paid[0].strip():
                    text, meta = paid
                    return {"state": "ok", "label": "AI (Paid Main Agent)", "provider": "gemini",
                            "model": meta["model"], "tier": "paid", "text": NUMBER.sub(REDACTED, text)}
            text, route = await ai_router.complete(store, "Buddy", PROMPT, payload, lambda raw: raw.strip(), diagnostic=True,
                                                   max_tokens=700, external=public, expect_json=False)
            return {"state": "ok", "label": "AI", "provider": route["provider"], "model": route["model"], "text": NUMBER.sub(REDACTED, text)}
        except (ProviderError, OSError, ValueError) as error:
            log.warning("buddy-analysis provider failed: %r", error)
            return {**ai, "state": "error", "reason": "The AI provider failed"}

    @router.post("/chats/{chat}/ask", status_code=201)
    async def ask(chat: UUID, body: AnalyseAsk, request: Request):
        localhost_settings(request)
        store = current_store()
        symbol = check(body.symbol) if body.symbol else ""
        with store.connect() as conn:
            if not conn.execute("SELECT 1 FROM buddy_chats WHERE id=?", (str(chat),)).fetchone():
                raise HTTPException(404, "Conversation unavailable")
        deadline = monotonic() + 60
        while (state := claim(store, chat, body, symbol))[0] != "own":
            if state[0] == "done":
                return {"id": str(body.id), "status": state[1]["status"], "result": json.loads(state[1]["result"] or "null")}
            if monotonic() > deadline:
                return JSONResponse({"id": str(body.id), "status": CLAIM, "result": None}, status_code=202)
            await asyncio.sleep(.1)
        try:
            data = await run_in_threadpool(assemble, symbol) if symbol else None
            ai = await narrate(store, symbol, body.question, data)
        except BaseException:
            conclude(store, body.id, "FAILED", None)
            raise
        result = {"summary": ai.get("text") or f"AI answer unavailable: {ai['reason']}", "ai": ai, "analysis": data,
                  "symbols": [symbol] if symbol else []}
        status = "COMPLETE" if ai["state"] == "ok" else "PARTIAL" if data else "FAILED"
        conclude(store, body.id, status, result)
        with store.connect() as conn:
            conn.execute("UPDATE buddy_chats SET updated=unixepoch(), title=CASE WHEN title='New research' THEN ? ELSE title END WHERE id=?",
                         (body.question[:90], str(chat)))
        return {"id": str(body.id), "status": status, "result": result}

    return router
