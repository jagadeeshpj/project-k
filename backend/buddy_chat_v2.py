"""NEXUS Buddy Chat v2: ChatGPT/Gemini-style conversational equity research router.

Safety invariants:
- Strictly READ-ONLY research & paper-trading support (never places orders).
- Public market facts are shared with free/local models only — NEVER paid Gemini Slot #1,
  never credentials, tokens, or private internal fields.
- All BUY/WAIT/AVOID verdicts and ₹X return simulations are deterministic, transparent,
  and explicitly labeled as paper-trading research support (never guaranteed returns).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import random
import re
import sqlite3
from time import monotonic, time
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from backend import news_risk, news_store
from backend.ai_providers import ProviderError
from backend.ai_router import AIRouter
from backend.buddy_analysis import is_negative_event, is_positive_event
from backend.buddy_desk_metrics import DEFAULT_AMOUNT_INR, build_desk_telemetry
from backend.cash_equity_costs import NSE_2026, equity_charges, horizon_cost_feasibility
from backend.intelligence import events as intel_events, held, public_url
from backend.investment import financial_evidence
from backend.investor_gate import latest_verdict
from backend.lifecycle import paise
from backend.terminal import scanner_rows
from backend.trend_alignment import collect_alignment
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings

log = logging.getLogger(__name__)

CLAIM, CLAIM_SECONDS = "ANALYSING_V2", 120
DISCLAIMER = "Paper-trading research support only — not investment advice; cannot place orders."

V2_PROMPT = (
    "You are a Senior Institutional Prop-Desk Equity Analyst inside a paper-trading terminal. "
    "Answer directly in sentence 1 — NO robotic intros, NO 'Hey there', NO repeated footer disclaimers. "
    "Use ONLY the exact deterministic numbers from the supplied JSON (VWAP, Anchored VWAP, ORH/ORL, RVOL, ADX/+DI/-DI, "
    "ATR%, RS vs Nifty 50, PDH/PDL, trigger entry, hard stop, T1/T2, NSE charges, net R:R, and p10/p50/p90 EOD range). "
    "NEVER invent or alter any price, percentage, or ₹ figure, and do NOT redact numbers. "
    "Always deliver this crisp 4-part structure in clean markdown:\n"
    "1. **Desk Verdict:** Open directly with `{SYMBOL} — {BUY SETUP / WAIT FOR TRIGGER / AVOID}` and the one-line thesis.\n"
    "2. **Setup & Institutional Read:** Regime (`regime_label`), ADX/+DI/-DI, ATR%, RS vs Nifty 50, VWAP / Anchored VWAP, ORH/ORL, RVOL, PDH/PDL.\n"
    "3. **Bull vs Bear Stress Test:** Sharp bulleted bull case vs bear trap / fakeout risk (mentioning gate verdict, news catalysts/risks, exhaustion wick, chop, or short IPO history).\n"
    "4. **Actionable Paper Trade Plan & ₹X EOD Math:** Trigger entry rule, hard stop, T1, T2, net R:R, NSE round-trip charges, realistic p10/p50/p90 net ₹ EOD range (never guaranteed), and **What changes my mind**.\n"
    "Never promise guaranteed profits or claim to place orders."
)

# Exhaustive stopword set so conversational English never matches obscure NSE/BSE tickers (e.g. ANJALILA).
STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "best", "better", "bought", "buy", "by", "can", "chart", "check",
    "co", "company", "compare", "could", "current", "currently", "day", "days", "deep", "do", "does", "down",
    "end", "entry", "exit", "expect", "expected", "explain", "fall", "falls", "find", "for", "from", "fund",
    "gain", "gains", "gate", "get", "gets", "give", "good", "got", "growth", "has", "have", "health", "hello",
    "hey", "hi", "hold", "holding", "holdings", "how", "i", "if", "in", "india", "inr", "into", "invest",
    "invested", "investing", "investment", "is", "it", "its", "key", "k", "lakh", "lakhs", "last", "latest",
    "less", "like", "long", "loss", "losses", "make", "made", "market", "me", "more", "much", "muuch", "my", "news",
    "not", "now", "of", "ok", "on", "or", "our", "out", "over", "peer", "peers", "please", "portfolio", "price",
    "profit", "profits", "quick", "range", "return", "returns", "review", "risk", "risks", "rs", "rupee", "rupees",
    "same", "sell", "session", "share", "shares", "short", "should", "show", "since", "so", "some", "stock",
    "stocks", "stop", "summary", "target", "tell", "than", "that", "the", "their", "them", "these", "thesis",
    "this", "those", "to", "todaay", "today", "tomorrow", "top", "trade", "trend", "under", "up", "us", "value",
    "valuation", "verdict", "versus", "vs", "wait", "was", "we", "were", "what", "when", "where", "which", "who",
    "why", "will", "with", "worth", "would", "year", "years", "yes", "yesterday", "you", "your", "avoid",
})

# High-confidence NSE company-name / common alias table checked FIRST with strict word boundaries.
COMMON_ALIASES: dict[str, str] = {
    "tata power": "TATAPOWER",
    "tatapower": "TATAPOWER",
    "cupid": "CUPID",
    "itc": "ITC",
    "reliance industries": "RELIANCE",
    "reliance": "RELIANCE",
    "hdfc bank": "HDFCBANK",
    "hdfcbank": "HDFCBANK",
    "icici bank": "ICICIBANK",
    "icicibank": "ICICIBANK",
    "infosys": "INFY",
    "infy": "INFY",
    "tata consultancy": "TCS",
    "tcs": "TCS",
    "state bank of india": "SBIN",
    "state bank": "SBIN",
    "sbi": "SBIN",
    "larsen and toubro": "LT",
    "larsen": "LT",
    "tata motors": "TATAMOTORS",
    "tata steel": "TATASTEEL",
    "bajaj finance": "BAJFINANCE",
    "bajaj finserv": "BAJAJFINSV",
    "bharti airtel": "BHARTIARTL",
    "airtel": "BHARTIARTL",
    "wipro": "WIPRO",
    "hcl tech": "HCLTECH",
    "hcltech": "HCLTECH",
    "sun pharma": "SUNPHARMA",
    "kotak mahindra": "KOTAKBANK",
    "kotak bank": "KOTAKBANK",
    "kotak": "KOTAKBANK",
    "axis bank": "AXISBANK",
    "adani enterprises": "ADANIENT",
    "adani ports": "ADANIPORTS",
    "maruti suzuki": "MARUTI",
    "maruti": "MARUTI",
    "asian paints": "ASIANPAINT",
    "dr reddy": "DRREDDY",
    "dr reddys": "DRREDDY",
    "orient hotels": "ORIENTHOT",
    "orienthot": "ORIENTHOT",
    "qpower": "QPOWER",
    "quality power": "QPOWER",
    "mahindra": "M&M",
    "ntpc": "NTPC",
    "power grid": "POWERGRID",
    "ongc": "ONGC",
    "coal india": "COALINDIA",
    "titan": "TITAN",
    "hindustan unilever": "HINDUNILVR",
    "hul": "HINDUNILVR",
    "zomato": "ZOMATO",
    "eternal": "ETERNAL",
    "jio financial": "JIOFIN",
    "oyo": "PRISMOYO",
    "oravel": "PRISMOYO",
    "prismoyo": "PRISMOYO",
    "prism oyo": "PRISMOYO",
}

IntentType = Literal[
    "stock_analysis",
    "buy_or_not_verdict",
    "return_simulation",
    "stock_comparison",
    "portfolio_qa",
    "general_market_qa",
]


class AskV2(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    id: UUID
    question: str = Field(min_length=1, max_length=4000)
    symbol: str = Field("", max_length=54)
    open_data: bool = False


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9&]+", (text or "").casefold()))


def parse_investment_amount(question: str) -> float | None:
    """Parse INR amounts like '15k', '₹15,000', 'Rs 10000', '1.5 lakh', '1.5L'."""
    q = (question or "").replace(",", "")
    m = re.search(r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d+)?)\s*(lakhs?|lacs?)\b", q, re.I)
    if m:
        val = float(m.group(1)) * 100_000.0
        return val if 100.0 <= val <= 100_000_000.0 else None
    m = re.search(r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d+)?)\s*k\b", q, re.I)
    if m:
        val = float(m.group(1)) * 1_000.0
        return val if 100.0 <= val <= 100_000_000.0 else None
    m = re.search(r"(?:₹|rs\.?|inr)\s*(\d+(?:\.\d+)?)", q, re.I)
    if m:
        val = float(m.group(1))
        return val if 100.0 <= val <= 100_000_000.0 else None
    if re.search(r"\binvest\b|\bput\b|\bbuy\b", q, re.I):
        m = re.search(r"\b(\d{3,8}(?:\.\d+)?)\b", q)
        if m:
            val = float(m.group(1))
            if 100.0 <= val <= 100_000_000.0:
                return val
    return None


def classify_intent(question: str, *, has_symbol: bool = False) -> IntentType:
    q = (question or "").strip()
    if re.search(r"\b(compare|versus|\bvs\.?\b)\b", q, re.I):
        return "stock_comparison"
    if re.search(r"\b(my (?:paper )?portfolio|my holdings|my positions|cash utilization|open positions|exposure limits)\b", q, re.I):
        return "portfolio_qa"
    if parse_investment_amount(q) is not None and re.search(
        r"\b(invest|return|returns|profit|earn|end of the day|eod|how\s+mu+ch|what if|simulate|gain)\b", q, re.I
    ):
        return "return_simulation"
    if re.search(
        r"\b(buy or not|should i buy|can i buy|worth buying|good to buy|avoid or buy|buy\s*\?|verdict|entry|should i enter)\b", q, re.I
    ):
        return "buy_or_not_verdict"
    if re.search(r"\b(how\s+mu+ch.*eod|eod.*return|end of the day|how\s+mu+ch.*get)\b", q, re.I):
        return "return_simulation"
    if has_symbol or re.search(r"\b(tell me about|analyse|analyze|overview|financials|key risks|risks|catalysts|news)\b", q, re.I):
        return "stock_analysis" if has_symbol else "general_market_qa"
    return "general_market_qa"


def _catalog_index(catalog: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Build (exact_tickers, normalized_company_names) maps from catalog (preferring NSE over BSE)."""
    tickers: dict[str, str] = {}
    names: dict[str, str] = {}
    ordered = sorted(catalog.items(), key=lambda kv: (kv[0].startswith("BSE:"), kv[0]))
    for sym, entry in ordered:
        bare = sym.rpartition(":")[2].upper()
        if bare and bare.lower() not in STOPWORDS:
            tickers.setdefault(bare, sym)
        raw_name = _norm(str((entry or {}).get("name") or ""))
        clean = re.sub(r"(?: (?:limited|ltd|inc|private|pvt|company|co|corp|corporation))+$", "", raw_name).strip()
        if len(clean) >= 4 and clean not in STOPWORDS and not any(w in STOPWORDS for w in [clean]):
            names.setdefault(clean, sym)
    return tickers, names


def resolve_symbols_v2(
    question: str,
    explicit_symbol: str = "",
    previous_symbols: list[str] | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strict deterministic entity resolver. Never fuzzy-matches English words to obscure tickers."""
    prev = [s.strip().upper() for s in (previous_symbols or []) if s and s.strip()]
    cat = catalog or {}
    tickers, names = _catalog_index(cat)
    found: list[str] = []

    def _add(sym: str) -> None:
        s = sym.strip().upper()
        if s and s not in found:
            found.append(s)

    exp = (explicit_symbol or "").strip().upper()
    if exp and re.fullmatch(r"[A-Z0-9:&._-]{1,54}", exp):
        _add(exp)

    q_raw = question or ""
    # 1. Explicit exchange-qualified symbols (NSE:INFY, BSE:500209)
    for m in re.findall(r"\b(?:NSE|BSE):[A-Z0-9][A-Z0-9.&_-]*\b", q_raw.upper()):
        _add(m.removeprefix("NSE:"))

    # 2. Built-in high-confidence company/ticker alias table (longest phrase first)
    q_norm = _norm(q_raw)
    padded = f" {q_norm} "
    for alias in sorted(COMMON_ALIASES, key=len, reverse=True):
        if f" {alias} " in padded:
            target = COMMON_ALIASES[alias]
            if not cat or target in cat or target in tickers:
                _add(tickers.get(target, target))

    # 3. Exact uppercase or standalone ticker matches in catalog (length >= 3, non-stopword)
    if cat:
        tokens = [tok for tok in q_norm.split() if len(tok) >= 3 and tok not in STOPWORDS and not re.fullmatch(r"\d+[klm]?", tok)]
        for tok in tokens:
            up = tok.upper()
            if up in tickers:
                _add(tickers[up])
        if not found:
            # 4. Exact normalized full company name match (multi-word or >= 5 chars)
            for cname in sorted(names, key=len, reverse=True):
                if (len(cname) >= 5 or " " in cname) and f" {cname} " in padded:
                    _add(names[cname])
                    if len(found) >= 2:
                        break

    prelim_intent = classify_intent(q_raw, has_symbol=bool(found))
    # 5. Multi-turn context inheritance when question has no new symbol
    if not found and prev and prelim_intent in ("buy_or_not_verdict", "return_simulation", "stock_analysis", "general_market_qa"):
        is_followup = prelim_intent in ("buy_or_not_verdict", "return_simulation") or bool(
            re.search(r"\b(it|this|that|same|risks?|catalysts?|news|financials?|price|target|stop|trend|gate|buy|sell|hold|avoid|peer)\b", q_norm)
        )
        if is_followup:
            for s in prev[:2]:
                _add(s)
            prelim_intent = classify_intent(q_raw, has_symbol=True)

    needs_symbol = prelim_intent in ("buy_or_not_verdict", "return_simulation", "stock_analysis")
    if not found and needs_symbol:
        return {
            "symbols": [],
            "intent": prelim_intent,
            "inherited": False,
            "needs_clarification": True,
            "clarification": (
                "Which stock would you like me to check? Mention a symbol or company name "
                "(for example: `TATAPOWER`, `ITC`, `CUPID`, `RELIANCE`, or `INFY`)."
            ),
        }

    return {
        "symbols": found[:4],
        "intent": prelim_intent,
        "inherited": bool(not exp and prev and found and all(s in prev for s in found)),
        "needs_clarification": False,
        "clarification": None,
    }


def _resolve_instrument_keys(store, market, symbol: str) -> list[str]:
    """Collect candidate instrument_keys (including ISIN-based keys) for a symbol."""
    bare = symbol.rpartition(":")[2].upper()
    keys = [symbol, f"NSE_EQ|{bare}", f"BSE_EQ|{bare}"]
    if market is not None:
        try:
            entry = (getattr(market, "catalog", None) or {}).get(symbol) or (getattr(market, "catalog", None) or {}).get(bare)
            if isinstance(entry, dict) and entry.get("instrument_key") and entry["instrument_key"] not in keys:
                keys.insert(0, entry["instrument_key"])
        except Exception:
            pass
        try:
            cfg = load_settings(store).model_copy(update={"enabled": True})
            resolved = market.symbol_key(cfg, symbol)
            if resolved and resolved not in keys:
                keys.insert(0, resolved)
        except Exception:
            pass
    try:
        with store.connect() as conn:
            for (dk,) in conn.execute(
                "SELECT instrument_key FROM discovery_catalog WHERE symbol IN (?,?) AND instrument_key IS NOT NULL",
                (symbol, bare),
            ):
                if dk not in keys:
                    keys.append(dk)
    except Exception:
        pass
    return keys


def _on_demand_quote(store, market, fixture_mode, symbol: str) -> dict[str, Any] | None:
    """Live WS quote -> optional read-only Upstox LTP GET -> latest stored daily/5m candle -> historical_screen."""
    bare = symbol.rpartition(":")[2].upper()
    if fixture_mode():
        row = next((r for r in scanner_rows() if r["symbol"] in (symbol, bare)), None)
        if row and row.get("price") is not None:
            return {"state": "ok", "value": float(row["price"]), "change_pct": row.get("change_pct"),
                    "source": "SIMULATED fixture", "provenance": "V"}
        return None
    try:
        snap = market.quote_snapshot([symbol])[0].get(symbol)
        if snap and (snap.get("price") or snap.get("ltp")):
            return {"state": "ok", "value": float(snap.get("price") or snap.get("ltp")),
                    "change_pct": snap.get("change_pct"), "source": snap.get("source", "LIVE Upstox quote"),
                    "at": snap.get("trade_time"), "provenance": "V"}
    except Exception as exc:
        log.warning("buddy-v2 quote_snapshot failed for %s: %r", symbol, exc)
    # Optional single read-only REST LTP lookup when Upstox is connected
    try:
        if getattr(market, "connection", None) == "CONNECTED" and hasattr(market, "get") and hasattr(market, "symbol_key"):
            cfg = load_settings(store).model_copy(update={"enabled": True})
            key = market.symbol_key(cfg, symbol)
            data = market.get(cfg, "/v3/market-quote/ltp", {"instrument_key": key})
            if isinstance(data, dict) and data:
                item = next(iter(data.values()))
                ltp = item.get("last_price") if isinstance(item, dict) else None
                if ltp is not None and float(ltp) > 0:
                    return {"state": "ok", "value": float(ltp), "change_pct": None,
                            "source": "Live Upstox LTP (read-only)", "at": int(time()), "provenance": "V"}
    except Exception as exc:
        log.debug("buddy-v2 on-demand LTP unavailable for %s: %r", symbol, exc)
    # Fallback to stored daily or 5m candles (using ISIN-based instrument_keys!)
    keys = _resolve_instrument_keys(store, market, symbol)
    placeholders = ",".join("?" for _ in keys)
    try:
        with store.connect() as conn:
            for interval, label in (("1d", "Last close"), ("5m", "Last stored 5m bar")):
                rows = conn.execute(
                    f"""SELECT close, time, trade_date FROM candle_cache_bars
                        WHERE interval=? AND (instrument_key IN ({placeholders}) OR instrument_key LIKE ?)
                        ORDER BY time DESC LIMIT 2""",
                    (interval, *keys, f"%|{bare}"),
                ).fetchall()
                if rows and rows[0][0] is not None and float(rows[0][0]) > 0:
                    latest = float(rows[0][0])
                    chg = None
                    if interval == "1d" and len(rows) > 1 and rows[1][0] and float(rows[1][0]) > 0:
                        prev = float(rows[1][0])
                        chg = round((latest - prev) / prev * 100.0, 2)
                    src = f"{label} ({rows[0][2]})" if rows[0][2] else f"{label} (stored candle)"
                    return {"state": "ok", "value": latest, "change_pct": chg, "source": src, "at": rows[0][1], "provenance": "V"}
            hs = conn.execute(
                """SELECT metrics FROM historical_screen
                   WHERE (symbol=? OR symbol=?) AND metrics IS NOT NULL ORDER BY at DESC LIMIT 1""",
                (symbol, bare),
            ).fetchone()
            if hs and hs[0]:
                metrics = json.loads(hs[0])
                if metrics.get("close") is not None and float(metrics["close"]) > 0:
                    return {"state": "ok", "value": float(metrics["close"]), "change_pct": metrics.get("daily_change_pct"),
                            "source": f"Last close ({metrics.get('session_date') or 'stored screen'})",
                            "at": metrics.get("candle_time"), "provenance": "V"}
    except Exception as exc:
        log.warning("buddy-v2 stored close fallback failed for %s: %r", symbol, exc)
    return None


def _daily_closes(store, market, symbol: str, limit: int = 260) -> list[float]:
    bare = symbol.rpartition(":")[2].upper()
    keys = _resolve_instrument_keys(store, market, symbol)
    placeholders = ",".join("?" for _ in keys)
    try:
        with store.connect() as conn:
            rows = conn.execute(
                f"""SELECT close FROM candle_cache_bars
                    WHERE interval='1d' AND (instrument_key IN ({placeholders}) OR instrument_key LIKE ?) AND close > 0
                    ORDER BY time DESC LIMIT ?""",
                (*keys, f"%|{bare}", limit),
            ).fetchall()
        return [float(r[0]) for r in reversed(rows)]
    except Exception:
        return []


def _free_reasoning_rank(route) -> tuple[int, int, str]:
    """Rank strictly free/local routes by reasoning depth for prop-desk analysis."""
    provider = route.profile.provider.lower()
    model = route.profile.model.lower()
    if "flash-lite" in model or re.search(r"(?:^|[-_/:.])(8b|mini)(?:$|[-_/:.])", model):
        tier = 2
    elif ("gemini-3.5-flash" in model and "lite" not in model) or any(
        k in model for k in ("gpt-oss-120b", "llama-3.3-70b", "qwen3.8-27b", "deepseek", "70b")
    ):
        tier = 0
    elif any(k in model for k in ("gpt-oss-20b", "qwen", "local")) or provider in ("ollama", "compatible"):
        tier = 1
    else:
        tier = 1
    # Prefer cloud strong reasoning over slow local when both are Tier 0/1
    is_local = 1 if provider in ("ollama", "compatible") else 0
    return (tier, is_local, f"{provider}/{model}")


def compute_research_stance(analysis: dict[str, Any]) -> dict[str, Any]:
    """Deterministic Prop-Desk stance: BUY SETUP / WAIT FOR TRIGGER / AVOID (never places orders)."""
    price = analysis.get("price") or {}
    gate = analysis.get("gate") or {}
    trend = analysis.get("trend") or {}
    risks = analysis.get("risks") or []
    catalysts = analysis.get("catalysts") or []
    desk = analysis.get("desk_telemetry") or {}
    regime = desk.get("regime") or {}
    levels = desk.get("levels") or {}
    plan = desk.get("trade_plan") or {}
    blocked = bool(analysis.get("blocked"))
    why: list[str] = []
    blockers: list[str] = []
    bull_case: list[str] = []
    bear_trap: list[str] = []

    spot = float(price["value"]) if price.get("state") == "ok" and price.get("value") else None
    stop_pct, target_pct, min_rr = 2.0, 4.5, 1.5
    if plan.get("status") == "ok":
        trigger_entry = plan.get("trigger_entry")
        hard_stop = plan.get("hard_stop")
        target_1 = plan.get("target_1")
        target_2 = plan.get("target_2")
        net_rr = plan.get("net_rr_t1")
        invalidation = plan.get("invalidation_rule")
    else:
        trigger_entry = round(spot, 2) if spot else None
        hard_stop = round(spot * (1.0 - stop_pct / 100.0), 2) if spot else None
        target_1 = round(spot * (1.0 + target_pct / 100.0), 2) if spot else None
        target_2 = round(spot * (1.0 + (target_pct * 1.5) / 100.0), 2) if spot else None
        net_rr = None
        if spot:
            try:
                feas = horizon_cost_feasibility("intraday", paise(spot), 15_000 * 100, 10,
                                                stop_pct=stop_pct, target_pct=target_pct, min_reward_risk=min_rr)
                net_rr = round(float(feas["net_reward_risk"]), 2)
            except Exception:
                net_rr = None
        invalidation = (
            f"5m close below ₹{hard_stop:,.2f} (-{stop_pct:.1f}%) or a new critical risk/gate failure."
            if hard_stop is not None
            else "Re-evaluate once fresh quote and intraday bars are available."
        )

    critical_risks = [r for r in risks if r.get("tier") == "CONFIRMED_CRITICAL"]
    serious_risks = [r for r in risks if r.get("tier") == "SERIOUS_UNVERIFIED"]
    gate_verdict = gate.get("verdict") if gate.get("state") == "ok" else None
    trend_overall = trend.get("overall") if trend.get("state") == "ok" else None
    regime_label = regime.get("regime_label")
    vwap_state = levels.get("vwap_state")
    rvol = levels.get("rvol")
    rvol_state = levels.get("rvol_state")
    exhaustion = bool(levels.get("exhaustion_wick_flag"))
    rs_label = (regime.get("relative_strength_vs_nifty") or {}).get("rs_label")

    # Hard blockers -> AVOID
    hard_avoid_reasons: list[str] = []
    if blocked:
        hard_avoid_reasons.append("Issuer is on a manual compliance block; paper BUY refused.")
    if gate_verdict == "FAIL":
        hard_avoid_reasons.append("Investor gate is FAIL.")
    if critical_risks:
        hard_avoid_reasons.append(f"{len(critical_risks)} confirmed critical news risk(s) open.")
    if trend_overall == "AVOID_LONG":
        hard_avoid_reasons.append("Multi-timeframe trend alignment is AVOID_LONG.")
    if regime_label == "TRENDING_BEAR":
        hard_avoid_reasons.append("Regime is TRENDING_BEAR (-DI leads +DI).")

    # Wait / caution triggers -> downgrade naive BUY to WAIT FOR TRIGGER
    wait_reasons: list[str] = []
    if gate_verdict != "PASS":
        wait_reasons.append(f"Investor gate is {gate_verdict or 'not recorded yet'} (PASS required).")
    if spot is None:
        wait_reasons.append("No live quote or stored close available.")
    if regime_label in ("HIGH_VOL_STRESS", "QUIET_CHOP"):
        wait_reasons.append(f"Regime is {regime_label} — breakouts prone to whipsaw/failure.")
    if vwap_state == "below_vwap":
        wait_reasons.append("Trading below intraday VWAP — wait for reclaim.")
    if vwap_state == "extended_above":
        wait_reasons.append("Extended well above VWAP — chasing highs hurts R:R.")
    if rvol_state == "thin_drift" and rvol is not None:
        wait_reasons.append(f"Thin participation (RVOL {rvol:.2f}x < 0.70x).")
    if exhaustion:
        wait_reasons.append(levels.get("exhaustion_note") or "Upper exhaustion wick signals supply overhead.")
    if net_rr is not None and net_rr < min_rr:
        wait_reasons.append(f"Net R:R {net_rr:.2f} is below {min_rr:.2f} minimum after NSE charges.")
    if serious_risks:
        wait_reasons.append(f"{len(serious_risks)} serious unverified news risk(s) open.")
    if trend_overall in ("MIXED", None):
        wait_reasons.append(f"Trend alignment is {trend_overall or 'unavailable'}.")

    blockers = [*hard_avoid_reasons, *wait_reasons]

    if hard_avoid_reasons:
        verdict = "AVOID"
        confidence = "HIGH" if (blocked or critical_risks or gate_verdict == "FAIL") else "MEDIUM"
    elif not wait_reasons and spot is not None and trend_overall in ("HIGH_PROBABILITY_LONG", "POTENTIAL_ENTRY"):
        verdict = "BUY SETUP"
        confidence = "HIGH" if (rvol_state == "institutional_participation" and rs_label == "OUTPERFORMING") else "MEDIUM"
    else:
        verdict = "WAIT FOR TRIGGER"
        confidence = "LOW" if spot is None else "MEDIUM"

    # Bull case / Bear trap bullets for institutional stress test
    if spot is not None:
        why.append(f"Ref price ₹{spot:,.2f} ({price.get('source', 'stored')}).")
    if regime_label:
        adx_txt = f", ADX {regime['adx_14']:.1f}" if regime.get("adx_14") is not None else ""
        why.append(f"Regime: {regime_label}{adx_txt}, ATR% {regime.get('atr_pct_daily', '—')}%.")
    if vwap_state and vwap_state != "unavailable":
        why.append(f"VWAP ₹{levels['vwap']:,.2f} ({vwap_state}, {levels.get('vwap_dist_pct', 0):+.2f}%).")
    if rvol is not None:
        why.append(f"RVOL {rvol:.2f}x ({rvol_state}).")
    if rs_label and rs_label != "UNAVAILABLE":
        rs = regime["relative_strength_vs_nifty"]
        why.append(f"RS vs Nifty 50: {rs_label} (1D {rs.get('rs_1d_pct', '—')}%, 5D {rs.get('rs_5d_pct', '—')}%).")

    if vwap_state == "above_vwap":
        bull_case.append(f"Holding above intraday VWAP (₹{levels['vwap']:,.2f}) shows buyers in control.")
    if rvol_state == "institutional_participation" and rvol is not None:
        bull_case.append(f"Institutional-grade volume expansion ({rvol:.2f}x RVOL).")
    if rs_label == "OUTPERFORMING":
        bull_case.append("Outperforming Nifty 50 benchmark on excess return.")
    if levels.get("or_state") == "breakout_above_orh" and levels.get("orh") is not None:
        bull_case.append(f"Above 30m Opening Range High (₹{levels['orh']:,.2f}).")
    if gate_verdict == "PASS":
        bull_case.append("Deterministic Investor Gate: PASS.")
    if catalysts:
        bull_case.append(f"{len(catalysts)} positive news catalyst(s) in the last 7 days.")
    if not bull_case:
        bull_case.append("No confirmed institutional bull edge yet — requires trigger reclaim with volume.")

    bear_trap.extend(hard_avoid_reasons[:3])
    bear_trap.extend(wait_reasons[:4])
    if regime.get("ipo_short_history"):
        bear_trap.append(f"Short IPO history ({regime.get('daily_bars', 0)} daily bars) — structure levels are less proven.")
    if not bear_trap:
        bear_trap.append("Standard intraday stop-sweep risk if Nifty 50 reverses sharply.")

    if verdict == "AVOID":
        flip_condition = "Only reconsider after gate/risk blockers clear and price reclaims VWAP with TRENDING_BULL structure."
    elif trigger_entry is not None and verdict == "WAIT FOR TRIGGER":
        flip_condition = (
            f"Shifts to BUY SETUP if price triggers {plan.get('trigger_rule') or f'₹{trigger_entry:,.2f}'} "
            f"with RVOL ≥ 1.2x, Investor Gate PASS, and net R:R ≥ {min_rr:.2f}."
        )
    else:
        flip_condition = f"Downgrades to AVOID on {invalidation}"

    return {
        "verdict": verdict,
        "confidence": confidence,
        "entry_price": trigger_entry,
        "trigger_entry": trigger_entry,
        "stop_loss": hard_stop,
        "hard_stop": hard_stop,
        "target_price": target_1,
        "target_1": target_1,
        "target_2": target_2,
        "net_rr": net_rr,
        "invalidation": invalidation,
        "regime_label": regime_label,
        "vwap_state": vwap_state,
        "bull_case": bull_case[:4],
        "bear_trap": bear_trap[:4],
        "flip_condition": flip_condition,
        "why": why[:5],
        "blockers": blockers[:5],
        "research_only": True,
        "disclaimer": DISCLAIMER,
    }


def simulate_investment_v2(
    symbol: str,
    amount_inr: float,
    price: float | None,
    closes: list[float],
    *,
    seed: int = 42,
) -> dict[str, Any]:
    """Deterministic empirical bootstrap return simulation with real NSE intraday & delivery charges."""
    amt = float(amount_inr)
    if price is None or price <= 0:
        return {
            "status": "unavailable",
            "symbol": symbol,
            "amount_inr": round(amt, 2),
            "reason": "Price unavailable for cost and return simulation.",
            "disclaimer": "Uncertain statistical range — never guaranteed returns.",
        }
    qty = int(amt // price)
    if qty < 1:
        return {
            "status": "insufficient_amount",
            "symbol": symbol,
            "amount_inr": round(amt, 2),
            "price": round(price, 2),
            "reason": f"₹{amt:,.0f} is below 1 share price (₹{price:,.2f}).",
            "disclaimer": "Uncertain statistical range — never guaranteed returns.",
        }
    notional_paise = paise(qty * price)
    buy_intraday = equity_charges(notional_paise, day=NSE_2026, product="intraday", side="BUY", exchange="NSE").total
    sell_intraday = equity_charges(notional_paise, day=NSE_2026, product="intraday", side="SELL", exchange="NSE").total
    intraday_cost_inr = round((buy_intraday + sell_intraday) / 100.0, 2)
    buy_deliv = equity_charges(notional_paise, day=NSE_2026, product="delivery", side="BUY", exchange="NSE").total
    sell_deliv = equity_charges(notional_paise, day=NSE_2026, product="delivery", side="SELL", exchange="NSE", dp_due=True).total
    delivery_cost_inr = round((buy_deliv + sell_deliv) / 100.0, 2)

    valid_closes = [c for c in closes if c > 0 and math.isfinite(c)]
    rets = [(valid_closes[i] / valid_closes[i - 1]) - 1.0 for i in range(1, len(valid_closes))]
    if len(rets) < 20:
        return {
            "status": "insufficient_history",
            "symbol": symbol,
            "amount_inr": round(amt, 2),
            "invested_inr": round(qty * price, 2),
            "price": round(price, 2),
            "quantity": qty,
            "history_bars": len(valid_closes),
            "intraday_round_trip_cost_inr": intraday_cost_inr,
            "delivery_round_trip_cost_inr": delivery_cost_inr,
            "horizons": {},
            "note": (
                f"Only {len(valid_closes)} stored daily bars available (need at least 21 for empirical ranges). "
                f"Round-trip NSE intraday charges for {qty} shares (~₹{qty * price:,.2f}) are ~₹{intraday_cost_inr:.2f}."
            ),
            "disclaimer": "Intraday outcomes are highly uncertain and never guaranteed.",
        }

    rng = random.Random(seed)
    invested = qty * price
    horizons_out: dict[str, dict[str, Any]] = {}
    for label, days, cost_inr in (("1D", 1, intraday_cost_inr), ("5D", 5, delivery_cost_inr), ("3M", 63, delivery_cost_inr)):
        samples: list[float] = []
        for _ in range(400):
            prod = 1.0
            for _d in range(days):
                prod *= (1.0 + rng.choice(rets))
            net_pnl = invested * (prod - 1.0) - cost_inr
            samples.append(net_pnl)
        samples.sort()
        p10, p50, p90 = samples[int(0.10 * 399)], samples[int(0.50 * 399)], samples[int(0.90 * 399)]
        horizons_out[label] = {
            "bear_p10_inr": round(p10, 2),
            "base_p50_inr": round(p50, 2),
            "bull_p90_inr": round(p90, 2),
            "bear_p10_pct": round(100.0 * p10 / invested, 2),
            "base_p50_pct": round(100.0 * p50 / invested, 2),
            "bull_p90_pct": round(100.0 * p90 / invested, 2),
            "cost_inr": cost_inr,
        }
    return {
        "status": "ok",
        "symbol": symbol,
        "amount_inr": round(amt, 2),
        "invested_inr": round(invested, 2),
        "price": round(price, 2),
        "quantity": qty,
        "history_bars": len(valid_closes),
        "intraday_round_trip_cost_inr": intraday_cost_inr,
        "delivery_round_trip_cost_inr": delivery_cost_inr,
        "horizons": horizons_out,
        "disclaimer": "Empirical historical bootstrap ranges after NSE charges — intraday returns are uncertain and never guaranteed.",
    }


def _fallback_markdown(intent_name: str, question: str, analyses: list[dict[str, Any]], simulation: dict[str, Any] | None, clarification: str | None) -> str:
    if clarification:
        return clarification
    if intent_name == "general_market_qa" and not analyses:
        return (
            "Ask about any NSE/BSE ticker directly for a prop-desk read (`BUY SETUP` / `WAIT FOR TRIGGER` / `AVOID`), "
            "VWAP/ORH/RVOL levels, and net-of-cost ₹X EOD scenarios.\n\n"
            "Try: *\"Can I buy OYO today, how much will I get EOD?\"*, *\"Cupid buy or not\"*, or *\"Compare ITC vs Tata Power\"*."
        )
    parts: list[str] = []
    for a in analyses:
        st = a.get("stance") or {}
        p = a.get("price") or {}
        desk = a.get("desk_telemetry") or {}
        reg = desk.get("regime") or {}
        lvl = desk.get("levels") or {}
        plan = desk.get("trade_plan") or {}
        rs = reg.get("relative_strength_vs_nifty") or {}
        price_str = f"₹{p['value']:,.2f} ({p.get('source', 'stored')})" if p.get("state") == "ok" and p.get("value") else "price unavailable"
        chg_str = f" · {p['change_pct']:+.2f}%" if p.get("change_pct") is not None else ""

        # 1. Desk Verdict
        parts.append(f"**{a['symbol']} — {st.get('verdict', 'WAIT FOR TRIGGER')}** ({st.get('confidence', 'LOW')} confidence) · Ref {price_str}{chg_str}")

        # 2. Setup & Institutional Read
        read_lines = [
            f"- **Regime:** `{reg.get('regime_label', '—')}` · ADX `{reg.get('adx_14', '—')}` (+DI `{reg.get('plus_di', '—')}` / -DI `{reg.get('minus_di', '—')}`) · ATR% `{reg.get('atr_pct_daily', '—')}%`",
            f"- **RS vs Nifty 50:** `{rs.get('rs_label', 'UNAVAILABLE')}` (1D `{rs.get('rs_1d_pct', '—')}%`, 5D `{rs.get('rs_5d_pct', '—')}%`)",
            f"- **VWAP / Anchored VWAP:** Intraday `₹{lvl['vwap']:,.2f}` (`{lvl.get('vwap_state', '—')}`)" if lvl.get("vwap") else "- **VWAP:** unavailable",
            f"- **Opening Range (09:15–09:45):** ORH `₹{lvl['orh']:,.2f}` / ORL `₹{lvl['orl']:,.2f}` (`{lvl.get('or_state', '—')}`)" if lvl.get("orh") is not None else "- **Opening Range:** unavailable",
            f"- **Participation & Structure:** RVOL `{lvl['rvol']:.2f}x` (`{lvl.get('rvol_state', '—')}`)" if lvl.get("rvol") is not None else "- **Participation:** RVOL unavailable",
        ]
        if lvl.get("anchored_vwap") is not None:
            read_lines.append(f"- **Anchored VWAP ({lvl.get('anchored_vwap_type', '')}, {lvl.get('anchored_vwap_date', '')}):** `₹{lvl['anchored_vwap']:,.2f}`")
        if lvl.get("pdh") is not None and lvl.get("pdl") is not None:
            read_lines.append(f"- **PDH / PDL:** `₹{lvl['pdh']:,.2f}` / `₹{lvl['pdl']:,.2f}` · Nearest S/R: `₹{lvl.get('nearest_support', '—')}` / `₹{lvl.get('nearest_resistance', '—')}`")
        parts.append("### Setup & Institutional Read\n" + "\n".join(read_lines))

        # 3. Bull vs Bear Stress Test
        bull_md = "\n".join(f"- **Bull:** {b}" for b in (st.get("bull_case") or []))
        bear_md = "\n".join(f"- **Bear / Trap:** {b}" for b in (st.get("bear_trap") or []))
        parts.append("### Bull vs Bear Stress Test\n" + "\n".join(x for x in (bull_md, bear_md) if x))

        # 4. Actionable Paper Trade Plan & EOD Math
        plan_lines: list[str] = []
        if plan.get("status") == "ok":
            eod = plan.get("eod_range") or {}
            plan_lines.extend([
                f"- **Trigger Entry:** ₹{plan['trigger_entry']:,.2f} — {plan.get('trigger_rule', '')}",
                f"- **Hard Stop:** ₹{plan['hard_stop']:,.2f} (max risk ₹{plan['max_risk_inr']:,.2f} on {plan['quantity']} sh) · **T1:** ₹{plan['target_1']:,.2f} (net +₹{plan['net_t1_inr']:,.2f}, **{plan['net_rr_t1']:.2f}R**) · **T2:** ₹{plan['target_2']:,.2f} (net +₹{plan['net_t2_inr']:,.2f}, **{plan['net_rr_t2']:.2f}R**)",
                f"- **NSE Round-Trip Charges:** Intraday ₹{plan['intraday_round_trip_cost_inr']:.2f} · Delivery ₹{plan['delivery_round_trip_cost_inr']:.2f}",
            ])
            if eod:
                plan_lines.append(
                    f"- **₹{plan['amount_inr']:,.0f} EOD Range (`{eod.get('method', '')}`):** "
                    f"p10 ₹{eod['p10_inr']:+,.2f} ({eod['p10_pct']:+.2f}%) · p50 ₹{eod['p50_inr']:+,.2f} ({eod['p50_pct']:+.2f}%) · p90 ₹{eod['p90_inr']:+,.2f} ({eod['p90_pct']:+.2f}%)"
                )
        elif st.get("entry_price") is not None:
            plan_lines.append(
                f"- **Bracket:** Trigger ₹{st['entry_price']:,.2f} · Stop ₹{st['stop_loss']:,.2f} · Target ₹{st['target_price']:,.2f}"
            )
        if st.get("invalidation"):
            plan_lines.append(f"- **Invalidation:** {st['invalidation']}")
        if st.get("flip_condition"):
            plan_lines.append(f"- **What changes my mind:** {st['flip_condition']}")
        parts.append("### Actionable Paper Trade Plan & EOD Math\n" + "\n".join(plan_lines))
    if simulation and simulation.get("status") == "ok" and simulation.get("horizons"):
        h5 = simulation["horizons"]["5D"]
        h3m = simulation["horizons"]["3M"]
        parts.append(
            f"**Swing Horizon Context (₹{simulation['amount_inr']:,.0f}, {simulation['quantity']} sh delivery):** "
            f"5D p10–p90 ₹{h5['bear_p10_inr']:+,.2f} to ₹{h5['bull_p90_inr']:+,.2f} · "
            f"3M p10–p90 ₹{h3m['bear_p10_inr']:+,.2f} to ₹{h3m['bull_p90_inr']:+,.2f}"
        )
    return "\n\n".join(parts)


def _public_v2_context(intent_name: str, question: str, analyses: list[dict[str, Any]], simulation: dict[str, Any] | None, history: list[dict[str, str]]) -> dict[str, Any]:
    """Structured PUBLIC market facts only (zero credentials, zero private holdings/account fields)."""
    stock_facts = []
    for a in analyses:
        fin_rows = (a.get("financials") or {}).get("rows") or []
        stock_facts.append({
            "symbol": a["symbol"],
            "price": a.get("price"),
            "gate": {k: (a.get("gate") or {}).get(k) for k in ("state", "verdict", "data_state", "reasons")},
            "trend": {k: (a.get("trend") or {}).get(k) for k in ("state", "overall", "weekly", "daily", "hourly", "rsi_14_daily")},
            "desk_telemetry": a.get("desk_telemetry"),
            "financials_annual": fin_rows[:4],
            "catalysts": [{"title": c.get("title"), "publisher": c.get("publisher"), "verified": c.get("verified")} for c in (a.get("catalysts") or [])[:5]],
            "downside_risks": [r.get("text") for r in (a.get("downside_risks") or [])[:5]],
            "stance": a.get("stance"),
        })
    return {
        "intent": intent_name,
        "question": question[:1000],
        "stocks": stock_facts,
        "simulation": simulation,
        "recent_turns": history[-4:],
    }


def _followups(intent_name: str, symbols: list[str]) -> list[str]:
    if not symbols:
        return ["Tell me about Tata Power", "Cupid buy or not?", "If I invest ₹15,000 in ITC today"]
    sym = symbols[0]
    if intent_name == "return_simulation":
        return [f"Buy or not on {sym}?", f"Key risks for {sym}", f"Compare {sym} with peer"]
    if intent_name == "buy_or_not_verdict":
        return [f"If I invest ₹15,000 in {sym} today", f"Key risks for {sym}", f"Financials for {sym}"]
    return ["Buy or not?", "If I invest ₹15,000 today", "Key risks", "Compare with peer"]


def buddy_chat_v2_router(current_store, market, providers, fixture_mode, ai_router=None):
    router = APIRouter(prefix="/api/buddy-v2")
    ai_router = ai_router or AIRouter(providers)

    def _catalog(store) -> dict[str, Any]:
        try:
            with market.lock:
                snap = dict(market.catalog)
            if snap:
                return snap
        except Exception:
            pass
        try:
            cfg = load_settings(store)
            return market.instrument_catalog(cfg, all_exchanges=True)
        except Exception:
            pass
        with store.connect() as conn:
            try:
                return {r["symbol"]: dict(r) for r in conn.execute("SELECT instrument_key, symbol FROM discovery_catalog WHERE active=1")}
            except sqlite3.OperationalError:
                return {}

    def _thread_context(store, chat_id: str) -> tuple[list[str], list[dict[str, str]]]:
        with store.connect() as conn:
            rows = conn.execute(
                """SELECT question, result FROM buddy_turns
                   WHERE chat_id=? AND result IS NOT NULL AND status IN ('COMPLETE','PARTIAL','CLARIFY')
                   ORDER BY created DESC, rowid DESC LIMIT 6""",
                (chat_id,),
            ).fetchall()
        active_symbols: list[str] = []
        history: list[dict[str, str]] = []
        for r in rows:
            res = json.loads(r["result"])
            syms = res.get("symbols") or res.get("active_symbols") or []
            if not active_symbols and syms:
                active_symbols = list(syms)[:4]
            history.append({"q": str(r["question"])[:200], "a": str(res.get("markdown") or res.get("summary") or "")[:300]})
        history.reverse()
        return active_symbols, history

    def _assemble_v2(symbol: str, amount_inr: float = DEFAULT_AMOUNT_INR) -> dict[str, Any]:
        store = current_store()
        bare = symbol.rpartition(":")[2].upper()
        out: dict[str, Any] = {"symbol": symbol}
        q = _on_demand_quote(store, market, fixture_mode, symbol)
        out["price"] = q if q else {"state": "unavailable", "reason": "no quote or stored close available"}
        with store.connect() as conn:
            out["blocked"] = bool(held(conn, symbol))
            verdict = latest_verdict(conn, symbol)
        out["gate"] = (
            {
                "state": "ok",
                "verdict": verdict["verdict"],
                "data_state": verdict["data_state"],
                "reasons": json.loads(verdict["reasons"]),
                "warnings": json.loads(verdict["warnings"]),
                "evaluated_at": verdict["evaluated_at"],
                "provenance": "C",
            }
            if verdict
            else {"state": "unavailable", "reason": "no investor gate verdict recorded"}
        )
        try:
            data = collect_alignment(store, market, symbol)
            out["trend"] = {
                "state": "ok",
                "overall": data["overall"],
                "weekly": data["stock"]["weekly"]["state"],
                "daily": data["stock"]["daily"]["state"],
                "hourly": data["stock"]["hourly"]["state"],
                "rsi_14_daily": data["stock"]["rsi_14_daily"],
                "warnings": data["data_warnings"][:4],
                "provenance": "C",
            }
        except Exception as exc:
            log.debug("buddy-v2 trend unavailable for %s: %r", symbol, exc)
            out["trend"] = {"state": "unavailable", "reason": "trend data could not be loaded"}
        try:
            cfg = load_settings(store).model_copy(update={"enabled": True})
            isin = market.symbol_key(cfg, symbol).partition("|")[2]
            if not re.fullmatch(r"IN[A-Z0-9]{10}", isin):
                raise MarketError("not an eligible company ISIN", 422)
            fin = financial_evidence(store, market, cfg, isin, "yearly")
            out["financials"] = (
                {"state": "ok", "rows": fin["rows"][:6], "limitations": fin["limitations"], "provenance": "V"}
                if fin["rows"]
                else {"state": "unavailable", "reason": "no statements returned"}
            )
        except Exception as exc:
            log.debug("buddy-v2 financials unavailable for %s: %r", symbol, exc)
            out["financials"] = {"state": "unavailable", "reason": "financials data could not be loaded"}
        try:
            items = []
            for event in intel_events(store, symbol=symbol)[:8]:
                with store.connect() as conn:
                    links = [
                        {"source": r["source"], "title": r["title"], "url": public_url(r["original_url"]) or public_url(r["source_url"])}
                        for r in conn.execute("SELECT source,title,original_url,source_url FROM intel_evidence WHERE event_id=? LIMIT 3", (event["id"],))
                    ]
                items.append({
                    "title": event["title"],
                    "category": event["category"],
                    "published_at": event["published_at"],
                    "materiality": event["materiality"],
                    "links": [x for x in links if x["url"]],
                })
            out["intelligence"] = {"state": "ok", "events": items, "provenance": "V"}
        except Exception:
            out["intelligence"] = {"state": "unavailable", "reason": "intelligence unavailable"}
        try:
            stories = [{**x, "link": public_url(x["link"])} for x in news_store.symbol_news(store, symbol, hours=168, limit=10)]
            out["news"] = {"state": "ok", "stories": stories, "provenance": "V"}
            out["catalysts"] = [
                x for x in stories
                if (x.get("stance") == "positive" or is_positive_event(x.get("title", "")))
                and not is_negative_event(x.get("title", ""))
            ]
        except Exception:
            out["news"], out["catalysts"] = {"state": "unavailable", "reason": "news unavailable"}, []
        try:
            with news_store._conn(store) as conn:
                conn.executescript(news_risk.SCHEMA)
                out["risks"] = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id,tier,topic,source_class,story_id,opened_at,review_condition FROM news_risks "
                        "WHERE tier!='CLEARED' AND (symbol IN (?,?) OR isin IN "
                        "(SELECT isin FROM news_story_issuers WHERE symbol IN (?,?) AND isin IS NOT NULL)) "
                        "ORDER BY id DESC LIMIT 20",
                        (symbol, bare, symbol, bare),
                    )
                ]
        except Exception:
            out["risks"] = []
        # Sentiment-clean downside risks (NEVER includes positive headlines!)
        risk_lines: list[dict[str, str]] = []
        if out["blocked"]:
            risk_lines.append({"text": "Issuer is on a manual compliance block; paper BUY refused.", "provenance": "C"})
        for r in out["risks"]:
            risk_lines.append({
                "text": f"Open news risk {r['tier']}" + (f" ({r['topic']})" if r.get("topic") else "") + (f": {r['review_condition']}" if r.get("review_condition") else ""),
                "provenance": "C",
            })
        if out["news"]["state"] == "ok":
            for s in out["news"]["stories"]:
                if (s.get("stance") == "negative" or is_negative_event(s.get("title", ""))) and not is_positive_event(s.get("title", "")):
                    risk_lines.append({"text": f"Negative news: {s['title']}", "provenance": "V"})
        if out["intelligence"]["state"] == "ok":
            for e in out["intelligence"]["events"]:
                if e.get("materiality", 0) >= 3 and not is_positive_event(e.get("title", "")):
                    risk_lines.append({"text": f"Corporate event: {e['title']}", "provenance": "V"})
        if out["trend"]["state"] == "ok" and (out["trend"].get("rsi_14_daily") or 0) > 70:
            risk_lines.append({"text": f"Daily RSI {out['trend']['rsi_14_daily']:.1f} is overbought", "provenance": "C"})
        if out["price"]["state"] == "ok" and out["price"].get("change_pct") is not None and out["price"]["change_pct"] < -2:
            risk_lines.append({"text": f"Down {abs(out['price']['change_pct']):.2f}% on latest session", "provenance": "C"})
        if out["financials"]["state"] != "ok":
            risk_lines.append({"text": "Verified financial statements are unavailable.", "provenance": "C"})
        out["downside_risks"] = risk_lines
        out["reasons_to_buy"] = [
            {"text": w, "provenance": "C"} for w in (
                ([f"Investor gate PASS ({out['gate']['data_state']} data)"] if out["gate"]["state"] == "ok" and out["gate"]["verdict"] == "PASS" else [])
                + ([f"Trend alignment {out['trend']['overall']}"] if out["trend"]["state"] == "ok" and out["trend"]["overall"] in ("HIGH_PROBABILITY_LONG", "POTENTIAL_ENTRY") else [])
                + ([f"{len(out['catalysts'])} positive catalyst(s) on file"] if out["catalysts"] else [])
            )
        ]
        out["reasons_to_avoid"] = [
            {"text": w, "provenance": "C"} for w in (
                ([f"Investor gate {out['gate']['verdict']}"] if out["gate"]["state"] == "ok" and out["gate"]["verdict"] != "PASS" else [])
                + ([f"Trend alignment {out['trend']['overall']}"] if out["trend"]["state"] == "ok" and out["trend"]["overall"] in ("AVOID_LONG", "MIXED") else [])
            )
        ]
        out["entry_conditions"] = [
            {"text": "Investor gate must be PASS before any paper BUY.", "provenance": "C"},
            *(
                [{"text": f"Weekly {out['trend']['weekly']}, daily {out['trend']['daily']}.", "provenance": "C"}]
                if out["trend"]["state"] == "ok" else []
            ),
        ]
        try:
            spot_val = float(out["price"]["value"]) if out["price"].get("state") == "ok" and out["price"].get("value") else None
            out["desk_telemetry"] = build_desk_telemetry(
                store, market, fixture_mode, symbol, spot_val, amount_inr=amount_inr
            )
        except Exception as exc:
            log.debug("buddy-v2 desk_telemetry unavailable for %s: %r", symbol, exc)
            out["desk_telemetry"] = {}
        out["stance"] = compute_research_stance(out)
        out["generated_at"] = int(time())
        return out

    async def _narrate_v2(store, intent_name: str, question: str, analyses: list[dict[str, Any]], simulation: dict[str, Any] | None, history: list[dict[str, str]], clarification: str | None) -> dict[str, Any]:
        fallback = _fallback_markdown(intent_name, question, analyses, simulation, clarification)
        if clarification:
            return {"state": "deterministic", "label": "Buddy", "text": fallback}
        if store.setting("emergency_stop") == "true":
            return {"state": "unavailable", "label": "Buddy (Deterministic — Emergency Stop)", "reason": "Emergency Stop", "text": fallback}
        public = _public_v2_context(intent_name, question, analyses, simulation, history)
        size = len(json.dumps(public)) + 900
        # STRICTLY free/local models only — NEVER call paid Gemini Slot #1!
        ranked = ai_router.ranked(store, "Buddy", size, diagnostic=True, free_backup_only=True, external_inbound=size)
        free_routes = sorted(
            [r for r in ranked if r.profile.tier != "paid"],
            key=_free_reasoning_rank,
        )
        if not free_routes:
            return {"state": "unavailable", "label": "Buddy (Grounded data)", "reason": "No free/local AI model eligible", "text": fallback}
        last_exc: Exception | None = None
        for candidate in free_routes[:3]:
            only_id = f"{candidate.profile.provider}/{candidate.profile.model}"
            try:
                text, route = await ai_router.complete(
                    store, "Buddy", V2_PROMPT, public,
                    lambda raw: raw.strip(),
                    diagnostic=True, max_tokens=2048,
                    external=public, expect_json=False,
                    only=only_id,
                )
                clean_text = (text or "").strip()
                if not clean_text:
                    raise ValueError("Empty AI response")
                if analyses and len(clean_text) < 220 and clean_text[-1:] not in (".", "!", "?", ")", "*", "`"):
                    raise ValueError(f"Truncated AI response ({len(clean_text)} chars)")
                return {
                    "state": "ok",
                    "label": "AI (Free/Local)",
                    "provider": route["provider"],
                    "model": route["model"],
                    "tier": "free",
                    "text": clean_text,
                }
            except (ProviderError, OSError, ValueError) as exc:
                last_exc = exc
                log.warning("buddy-v2 free/local provider %s failed: %r", only_id, exc)
        log.warning("buddy-v2 all top-3 free/local providers failed: %r", last_exc)
        return {"state": "error", "label": "Buddy (Grounded fallback)", "reason": "AI provider unavailable", "text": fallback}

    def _claim(store, chat: str, body: AskV2) -> tuple[str, Any]:
        digest = hashlib.sha256(json.dumps([chat, body.question, body.symbol, "v2"]).encode()).hexdigest()
        now = int(time())
        with store.connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO buddy_turns VALUES(?,?,?,?,?,?,?,?,NULL,NULL)",
                    (str(body.id), chat, body.question, "v2", json.dumps({"symbols": [body.symbol] if body.symbol else [], "fingerprint": digest}), CLAIM, now, now + CLAIM_SECONDS),
                )
                return "own", None
            except sqlite3.IntegrityError:
                row = conn.execute("SELECT * FROM buddy_turns WHERE id=?", (str(body.id),)).fetchone()
            if not row or row["chat_id"] != chat or json.loads(row["inputs"]).get("fingerprint") != digest:
                raise HTTPException(409, "Request ID already used")
            if row["status"] != CLAIM:
                return "done", row
            if row["expires"] <= now and conn.execute(
                "UPDATE buddy_turns SET expires=? WHERE id=? AND status=? AND expires=?",
                (now + CLAIM_SECONDS, str(body.id), CLAIM, row["expires"]),
            ).rowcount:
                return "own", None
            return "busy", None

    @router.get("/chats/{chat}")
    def read_chat(chat: UUID, request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            header = conn.execute("SELECT * FROM buddy_chats WHERE id=?", (str(chat),)).fetchone()
            if not header:
                raise HTTPException(404, "Conversation unavailable")
            rows = conn.execute("SELECT * FROM buddy_turns WHERE chat_id=? ORDER BY created,rowid", (str(chat),)).fetchall()
        active_symbols, _ = _thread_context(store, str(chat))
        return {
            **dict(header),
            "active_symbols": active_symbols,
            "turns": [
                {
                    "id": r["id"],
                    "question": r["question"],
                    "mode": r["mode"],
                    "status": r["status"],
                    "created": r["created"],
                    "completed": r["completed"],
                    "result": json.loads(r["result"]) if r["result"] else None,
                }
                for r in rows
            ],
        }

    @router.post("/chats/{chat}/ask", status_code=201)
    async def ask(chat: UUID, body: AskV2, request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            if not conn.execute("SELECT 1 FROM buddy_chats WHERE id=?", (str(chat),)).fetchone():
                raise HTTPException(404, "Conversation unavailable")
        deadline = monotonic() + 60
        while (state := _claim(store, str(chat), body))[0] != "own":
            if state[0] == "done":
                return {"id": str(body.id), "status": state[1]["status"], "result": json.loads(state[1]["result"] or "null")}
            if monotonic() > deadline:
                return JSONResponse({"id": str(body.id), "status": CLAIM, "result": None}, status_code=202)
            await asyncio.sleep(0.1)
        try:
            prev_symbols, history = await run_in_threadpool(_thread_context, store, str(chat))
            cat = await run_in_threadpool(_catalog, store)
            resolved = resolve_symbols_v2(body.question, body.symbol, prev_symbols, cat)
            symbols = resolved["symbols"]
            intent_name = resolved["intent"]
            clarification = resolved["clarification"]

            amt = parse_investment_amount(body.question)
            desk_amt = amt if amt is not None else DEFAULT_AMOUNT_INR
            analyses = []
            if symbols:
                analyses = await asyncio.gather(*(run_in_threadpool(_assemble_v2, s, desk_amt) for s in symbols))
            simulation = None
            if amt is not None and analyses:
                primary = analyses[0]
                closes = await run_in_threadpool(_daily_closes, store, market, primary["symbol"])
                spot = primary["price"]["value"] if primary["price"].get("state") == "ok" else None
                simulation = simulate_investment_v2(primary["symbol"], amt, spot, closes)

            ai = await _narrate_v2(store, intent_name, body.question, list(analyses), simulation, history, clarification)
            primary_analysis = analyses[0] if analyses else None
            stance = primary_analysis["stance"] if primary_analysis else None
            md_text = ai.get("text") or _fallback_markdown(intent_name, body.question, list(analyses), simulation, clarification)
            result = {
                "version": "v2",
                "intent": intent_name,
                "symbols": symbols,
                "active_symbols": symbols or prev_symbols,
                "inherited_context": resolved["inherited"],
                "needs_clarification": resolved["needs_clarification"],
                "summary": md_text,
                "markdown": md_text,
                "ai": ai,
                "stance": stance,
                "simulation": simulation,
                "analysis": primary_analysis,
                "comparisons": list(analyses[1:]) if len(analyses) > 1 else [],
                "followups": _followups(intent_name, symbols or prev_symbols),
                "open_data": body.open_data,
                "disclaimer": DISCLAIMER,
            }
            status = "CLARIFY" if resolved["needs_clarification"] else ("COMPLETE" if ai["state"] == "ok" or not analyses else "PARTIAL")
        except BaseException:
            with store.connect() as conn:
                conn.execute("UPDATE buddy_turns SET status='FAILED',completed=unixepoch() WHERE id=? AND status=?", (str(body.id), CLAIM))
            raise
        with store.connect() as conn:
            conn.execute(
                "UPDATE buddy_turns SET status=?,completed=unixepoch(),result=? WHERE id=? AND status=?",
                (status, json.dumps(result), str(body.id), CLAIM),
            )
            conn.execute(
                "UPDATE buddy_chats SET updated=unixepoch(), title=CASE WHEN title='New research' THEN ? ELSE title END WHERE id=?",
                (body.question[:90], str(chat)),
            )
        return {"id": str(body.id), "status": status, "result": result}

    return router
