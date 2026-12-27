"""Stage 3 detail dossier (DS 7.5): deterministic checks from cached or local evidence only. No network, no orders.

A dossier is a screen, not the execution gate: it can only block or pass a candidate to research. The mandatory
investor gate, 5 specialist approvals and news risk blocks are unchanged and re-checked later.
"""
import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass, field
from math import floor, log
from typing import Callable

from backend.shortlist_rank import score as rank_score
from backend.shortlist_triggers import EvidenceParts, fingerprint

SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_dossiers(
  symbol TEXT, horizon TEXT, computed_at INT, fingerprint TEXT, passes INT, score REAL, checks TEXT, blockers TEXT,
  sources TEXT, PRIMARY KEY(symbol, horizon));
"""
NEEDS_FUNDAMENTALS = ("long_term", "multibagger")
MIN_FUNDAMENTAL_COVERAGE = 0.50
_ABSENT = {"financials": lambda isin: None, "events": lambda symbol, isin: [], "news": lambda symbol: [],
           "risk_block": lambda symbol, isin: None, "red_flags": lambda isin: [], "gate": lambda symbol, isin: [],
           "setup": lambda symbol: None, "analysis": lambda isin: None}


@dataclass
class EvidenceSources:
    financials: Callable = _ABSENT["financials"]
    events: Callable = _ABSENT["events"]
    news: Callable = _ABSENT["news"]
    risk_block: Callable = _ABSENT["risk_block"]
    red_flags: Callable = _ABSENT["red_flags"]
    gate: Callable = _ABSENT["gate"]
    setup: Callable = _ABSENT["setup"]
    analysis: Callable = _ABSENT["analysis"]
    stale_after_days: int = 135


@dataclass
class Dossier:
    symbol: str
    horizon: str
    passes: bool
    status: str  # PASS | BLOCKED | INCOMPLETE
    score: float | None
    checks: dict
    blockers: list
    sources: dict
    parts: EvidenceParts
    fingerprint: str
    computed_at: int = 0
    factor_coverage: float = 1.0
    ai_eligible: bool = True


def init(conn) -> None:
    conn.executescript(SCHEMA)


def _fundamentals(rows):
    """Map cached yearly income rows (financial_series is newest-first) to the keys rank.score reads."""
    rows = [r for r in rows or [] if isinstance(r, dict)]
    if not rows:
        return None
    last = max(rows, key=lambda r: r.get("period_ending") or "")
    liab, assets = last.get("total_liabilities_cr"), last.get("total_assets_cr")
    equity = assets - liab if assets is not None and liab is not None else None
    return {"periods": len(rows), "revenue_growth": last.get("revenue_yoy_pct"), "earnings_growth": last.get("earnings_yoy_pct"),
            "debt_equity": liab / equity if equity and equity > 0 else None, "roe": None, "ownership_signal": None}


def _gate_status(gate) -> str | None:
    """Issuer-wide verdict summary for evidence fingerprinting (severity order, independent of row id)."""
    verdicts = sorted({str(g.get("verdict") or "") for g in gate or [] if isinstance(g, dict) and g.get("verdict")})
    if not verdicts:
        return None
    for sev in ("HOLD", "INSUFFICIENT_DATA", "PASS"):
        if sev in verdicts:
            return sev
    return ",".join(verdicts)


def _store_rows(store, sql, args=()):
    try:
        with store.connect() as conn:
            return [tuple(r) for r in conn.execute(sql, args).fetchall()]
    except sqlite3.OperationalError:  # table not created yet: no evidence
        return []


FINANCIALS_KEY = "upstox-annual-income-v1:"


def cached_financial_isins(store, isins) -> set:
    """One query for which ISINs have a live annual-income cache row; the rest have no fundamentals (None) without a
    per-ISIN connection. A Stage-2 batch helper for default_sources only."""
    import time
    rows = _store_rows(store, "SELECT substr(key, ?) FROM research_cache WHERE expires>? AND key IN "
                              "(SELECT ? || value FROM json_each(?))",
                       (len(FINANCIALS_KEY) + 1, int(time.time()), FINANCIALS_KEY, json.dumps(sorted(isins))))
    return {r[0] for r in rows}


def default_sources(store) -> EvidenceSources:
    """Cache and local DB reads only. Never refreshes, never touches the network."""
    from backend.intelligence import canonical_symbol
    from backend.investment import financial_series
    from backend.investor_gate import latest_verdict, load_gate_settings
    from backend.investor_routes import _cache_row, build_analysis

    try:
        stale_days = load_gate_settings(store).stale_after_days
    except sqlite3.OperationalError:
        stale_days = 135

    def issuer_symbols(symbol, isin):
        out = {symbol.upper()}
        if isin:
            out |= {r[0] for r in _store_rows(store, "SELECT DISTINCT symbol FROM investor_gate_verdicts WHERE issuer=?", (isin,))}
        return sorted(out)

    def financials(isin):
        if not isin:
            return None
        try:
            body, _ = _cache_row(store, FINANCIALS_KEY + isin)
        except sqlite3.OperationalError:
            return None
        if not isinstance(body, dict) or str(body.get("units_in", "")).lower() != "crore":
            return None
        return _fundamentals(financial_series({"income-statement": body}, "yearly"))

    def events(symbol, isin):
        names = [canonical_symbol(s) for s in issuer_symbols(symbol, isin)]
        rows = _store_rows(store, "SELECT id,symbol,category,materiality FROM intel_events WHERE symbol IN "
                                  "(SELECT value FROM json_each(?)) ORDER BY id", (json.dumps(names),))
        return [dict(zip(("id", "symbol", "category", "materiality"), r)) for r in rows]

    def news(symbol):
        from backend.news_store import symbol_news
        try:  # issuer-scoped through news_item_issuers; stored items only, never a fetch
            return symbol_news(store, symbol, hours=72)
        except sqlite3.Error:
            return []

    def risk_block(symbol, isin):
        rows = _store_rows(store, "SELECT reason FROM intel_holds WHERE cleared_at IS NULL AND issuer IN (?,?) LIMIT 1",
                           (canonical_symbol(symbol), isin or canonical_symbol(symbol)))
        if rows:
            return {"source": "intel_hold", "reason": rows[0][0]}
        from backend.news_risk import blocking
        try:  # issuer-wide: CONFIRMED_CRITICAL and unverified holds on the ISIN block every venue
            with store.connect() as conn:
                risk = blocking(conn, symbol, isin)
        except sqlite3.Error:
            risk = None
        if not risk:
            return None
        return {"source": "news_risk", "id": risk.get("id"),
                "reason": f"news risk {risk.get('tier')} ({risk.get('topic') or 'unspecified'})"}

    def red(isin):
        if not isin:
            return []
        try:
            built = build_analysis(store, f"NSE_EQ|{isin}")  # fetch=None: cache only
        except sqlite3.OperationalError:
            return []
        return (built or {}).get("analysis", {}).get("red_flags", [])

    def analysis(isin):
        if not isin:
            return None
        try:
            built = build_analysis(store, f"NSE_EQ|{isin}")  # fetch=None: cache only
        except sqlite3.OperationalError:
            return None
        if not isinstance(built, dict):
            return None
        raw = built.get("analysis") or {}
        return {"earnings_view": raw.get("earnings"), "red_flags": raw.get("red_flags", [])}

    def gate(symbol, isin):
        out = []
        try:
            with store.connect() as conn:
                for s in issuer_symbols(symbol, isin):
                    r = latest_verdict(conn, s)
                    if r is not None:
                        out.append({"id": r["id"], "symbol": r["symbol"], "verdict": r["verdict"],
                                    "data_state": r["data_state"], "expires_at": r["expires_at"]})
        except sqlite3.OperationalError:
            pass
        return out

    # ponytail: setup() stays absent by default (collect_setup needs a market client); wire it in Task 12 from cached bars.
    return EvidenceSources(financials=financials, events=events, news=news, risk_block=risk_block, red_flags=red,
                           gate=gate, analysis=analysis, stale_after_days=stale_days)


def evaluate_deterministic_gate(analysis_data, red_flags_list=None, *, stale_after_days: int = 135) -> dict:
    """Hint-only deterministic investor gate re-evaluation from cached/local analysis.
    Never writes to investor_gate_verdicts and never changes execution-time require_investor_gate()."""
    from backend.investor_gate import evaluate_gate
    if not isinstance(analysis_data, dict):
        return evaluate_gate({}, None, set(), stale_after_days=stale_after_days)
    ev = analysis_data.get("earnings_view")
    flags = analysis_data.get("red_flags")
    if flags is None:
        flags = list(red_flags_list or [])
    return evaluate_gate({"earnings_view": ev, "red_flags": flags}, None, set(), stale_after_days=stale_after_days)


def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _max_id(rows):
    ids = [r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), int)]
    return max(ids) if ids else None


def _bucket(close):
    return floor(log(close) / log(1.025)) if close and close > 0 else 0  # 2.5% bands, like the default drift limit


def build_dossier(candidate, features, *, quote, sources: EvidenceSources, settings, now: int, policy_digest: str) -> Dossier:
    sym, isin, hz = candidate.symbol, candidate.isin, candidate.horizon
    metrics = features.metrics
    blockers, checks, status = [], {}, "PASS"

    fund = sources.financials(isin)
    events, news = sources.events(sym, isin), sources.news(sym)
    hold, flags, gate = sources.risk_block(sym, isin), sources.red_flags(isin), sources.gate(sym, isin)
    analysis_wired = sources.analysis is not _ABSENT["analysis"]
    analysis_data = sources.analysis(isin) if analysis_wired else None
    if not flags and isinstance(analysis_data, dict) and isinstance(analysis_data.get("red_flags"), list):
        flags = list(analysis_data["red_flags"])
    setup = sources.setup(sym)

    pts, factors, reason = rank_score(hz, metrics, quote=quote, fundamentals=fund, settings=settings)
    factor_coverage = (
        float(factors["factor_coverage"]) if isinstance(factors, dict) and "factor_coverage" in factors
        else (0.0 if pts is None else 1.0)
    )
    ai_eligible = True
    checks.update(score_factors=factors, factor_coverage=factor_coverage, setup=setup,
                  quote="UNAVAILABLE" if quote is None else "AVAILABLE",
                  fundamentals="AVAILABLE" if fund else "UNAVAILABLE", news_items=len(news), events=len(events))
    if pts is None:
        blockers.append(reason or "Score unavailable")
        status = "INCOMPLETE" if (hz in NEEDS_FUNDAMENTALS and not fund) or (reason or "").endswith("unavailable") else "BLOCKED"
    if hz in NEEDS_FUNDAMENTALS and not fund:
        blockers, status = ["Fundamentals unavailable"], "INCOMPLETE"  # never scored as zero-risk
        ai_eligible = False
    elif hz in NEEDS_FUNDAMENTALS and pts is not None and factor_coverage < MIN_FUNDAMENTAL_COVERAGE:
        ai_eligible = False
        blockers.append(f"Fundamental factor coverage below {MIN_FUNDAMENTAL_COVERAGE:.2f}")
        status = "INCOMPLETE"
    hard = []
    if hold:
        hard.append(f"Risk block: {hold.get('reason') or hold.get('source') or 'active'}")
    for g in gate:
        if g.get("verdict") == "HOLD":  # issuer-wide: a HOLD on any venue blocks every listing
            hard.append(f"Investor gate HOLD on {g.get('symbol')}")
    has_gate_hold = any(g.get("verdict") == "HOLD" for g in gate)
    has_fresh_pass = any(
        g.get("verdict") == "PASS" and (g.get("expires_at") is None or g["expires_at"] > now)
        for g in gate
    )
    det_gate = None
    if analysis_wired and not has_gate_hold and (not gate or not has_fresh_pass):
        det_gate = evaluate_deterministic_gate(analysis_data, flags, stale_after_days=sources.stale_after_days)
        checks["deterministic_gate"] = {
            "verdict": det_gate["verdict"],
            "data_state": det_gate["data_state"],
            "reasons": det_gate["reasons"],
            "source": "DETERMINISTIC_REEVAL",
        }
        if det_gate["verdict"] == "INSUFFICIENT_DATA":
            if hz in NEEDS_FUNDAMENTALS:
                ai_eligible = False
                if "INVESTOR_GATE_INSUFFICIENT_DATA" not in blockers:
                    blockers.append("INVESTOR_GATE_INSUFFICIENT_DATA")
                if status == "PASS":
                    status = "INCOMPLETE"
        elif det_gate["verdict"] == "HOLD":
            ai_eligible = False
            for r in det_gate["reasons"] or ["deterministic gate HOLD"]:
                hard.append(f"Investor gate deterministic HOLD: {r}")
    crit = [f for f in flags if f.get("severity") == "CRITICAL"]
    hard += [f"Critical red flag: {f.get('code')}" for f in crit]
    checks["red_flags"] = {"critical": len(crit), "warning": sum(f.get("severity") == "WARNING" for f in flags)}
    checks["gate"] = [g.get("verdict") for g in gate]
    if quote:
        lo, hi, px = quote.get("lower_circuit"), quote.get("upper_circuit"), quote.get("price")
        if lo and hi and px and not lo * 1.001 < px < hi * 0.999:
            hard.append("Price near an exchange circuit limit")
        if quote.get("turnover") is not None and quote["turnover"] < 500_000:
            hard.append("Illiquid: turnover below 5 lakh")
        if quote.get("spread") is not None and quote["spread"] > 0.005:
            hard.append("Illiquid: bid-ask spread exceeds 0.5%")
    if hard:
        blockers = list(dict.fromkeys(hard + blockers))
        status = "BLOCKED"
    passes = status == "PASS" and not blockers
    if not passes:
        ai_eligible = False

    parts = EvidenceParts(
        symbol=sym, horizon=hz, ref_date=features.session_date, close_bucket=_bucket(metrics.get("close")),
        max_story_id=_max_id([{"id": n.get("story_id", n.get("id"))} for n in news if isinstance(n, dict)]),
        max_intel_id=_max_id(events), fundamentals_hash=_sha(fund) if fund else None,
        gate_verdict_id=_max_id(gate),
        risk_hash=_sha([sorted(f.get("code", "") for f in flags), hold]) if flags or hold else None, policy_digest=policy_digest,
        gate_status=_gate_status(gate))
    src = {"financials": "AVAILABLE" if fund else "UNAVAILABLE", "events": len(events), "news": len(news),
           "gate": len(gate), "risk_block": bool(hold), "setup": "AVAILABLE" if setup else "UNAVAILABLE"}
    if det_gate is not None:
        src["deterministic_gate"] = det_gate["verdict"]
    if news:  # third-party headlines: display/evidence only, rendered via textContent, never instructions
        src["headlines"] = {"untrusted": True, "items": [
            {k: n.get(k) for k in ("title", "publisher", "verified", "item_class", "story_id", "published_at")}
            for n in news[:5] if isinstance(n, dict)]}
    return Dossier(sym, hz, passes, status, pts, checks, blockers, src, parts,
                   fingerprint(parts), now, factor_coverage=factor_coverage, ai_eligible=ai_eligible)


def save_dossier(conn, d: Dossier) -> bool:
    """Upsert. True when the evidence fingerprint is new or changed."""
    prior = conn.execute("SELECT fingerprint FROM shortlist_dossiers WHERE symbol=? AND horizon=?", (d.symbol, d.horizon)).fetchone()
    blob = {"sources": d.sources, "parts": asdict(d.parts), "status": d.status,
            "factor_coverage": d.factor_coverage, "ai_eligible": d.ai_eligible}
    conn.execute("INSERT OR REPLACE INTO shortlist_dossiers VALUES(?,?,?,?,?,?,?,?,?)",
                 (d.symbol, d.horizon, d.computed_at, d.fingerprint, int(d.passes), d.score, json.dumps(d.checks, default=str),
                  json.dumps(d.blockers), json.dumps(blob, default=str)))
    conn.commit()
    return prior is None or prior[0] != d.fingerprint


def load_dossier(conn, symbol: str, horizon: str) -> Dossier | None:
    r = conn.execute("SELECT fingerprint,passes,score,checks,blockers,sources,computed_at FROM shortlist_dossiers WHERE symbol=? AND horizon=?",
                     (symbol, horizon)).fetchone()
    if r is None:
        return None
    blob = json.loads(r[5])
    return Dossier(symbol, horizon, bool(r[1]), blob["status"], r[2], json.loads(r[3]), json.loads(r[4]), blob["sources"],
                   EvidenceParts(**blob["parts"]), r[0], r[6],
                   factor_coverage=float(blob.get("factor_coverage", 1.0)),
                   ai_eligible=bool(blob.get("ai_eligible", True)))
