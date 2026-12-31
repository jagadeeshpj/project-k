"""Read models for the existing market scanner, research findings and paper decisions."""

from datetime import datetime
from functools import lru_cache
import json
from time import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request

from backend.intelligence import public_url
from backend.lifecycle import IST, UNIVERSE_SYMBOL, active_session, day_key, entry_cutoff, settings_of
from backend.discovery_policy import coverage as discovery_coverage
from backend.market_intelligence import historical_rating, rank_quote, scan_view
from backend.upstox import INDEX_KEYS
from backend.upstox_routes import localhost_settings


BoardView = Literal["preliminary", "reviewing", "reviewed", "approved", "long_term", "rejected", "gainers", "losers", "volume",
                    "catalysts", "fundamental", "multibaggers", "all", "monitored"]
ORDER = {
    "gainers": "change DESC, turnover DESC", "losers": "change ASC, turnover DESC", "volume": "relative_volume DESC, turnover DESC",
    "catalysts": "materiality DESC, catalyst_at DESC", "fundamental": "financial_growth DESC, turnover DESC",
    "reviewed": "support DESC, evidence_count DESC, technical DESC, turnover DESC",
    "approved": "composite_score DESC, technical DESC, turnover DESC",
    "rejected": "completed DESC, evidence_count DESC", "reviewing": "started DESC, technical DESC",
}
FILTER = {
    "preliminary": "qualified AND (review_state IS NULL OR review_state IN ('DISCOVERED','DETERMINISTIC'))",
    "reviewing": "review_state IN ('RESEARCHING','ANALYSING')", "reviewed": "valid_votes=5 AND completed IS NOT NULL",
    "approved": "risk_state='PASSED' AND freshness='LIVE' AND valid_votes=5 AND support=5 AND completed IS NOT NULL",
    "rejected": "review_state IN ('REJECTED','HELD','INCOMPLETE','FAILED','PARTIAL')",
    "long_term": "qualified", "gainers": "change>0", "losers": "change<0", "volume": "relative_volume IS NOT NULL",
    "catalysts": "materiality IS NOT NULL", "fundamental": "financial_growth>0", "all": "1", "multibaggers": "0",
}


@lru_cache(maxsize=16384)
def _cached_sql_rating(body: str, regime: str | None):
    try:
        return rank_quote(json.loads(body), regime) if body else None
    except (KeyError, TypeError, ValueError):
        return None


@lru_cache(maxsize=16384)
def _cached_historical_rating(body: str, long_term: bool):
    return historical_rating(body, long_term)


def sql_rating(body, regime):
    if not body or not isinstance(body, str):
        return None
    return _cached_sql_rating(body, regime)


def memo_historical_rating(body, long_term):
    if not body or not isinstance(body, str):
        return None
    return _cached_historical_rating(body, bool(long_term))


_MISSING_KEYWORDS = ("unavailable", "missing", "stale", "no candle", "no verified", "no bar", "no quote", "fewer than")


def _row_outcome(row: dict) -> str:
    """Four explicit outcomes: APPROVED, WATCHLIST, REJECTED, INSUFFICIENT_DATA.
    Preliminary rankings NEVER return APPROVED."""
    if (row.get("risk_state") == "PASSED" and row.get("valid_votes") == 5
            and row.get("support") == 5 and row.get("freshness") == "LIVE"):
        return "APPROVED"
    freshness = row.get("freshness")
    review_state = row.get("review_state")
    reason_low = (row.get("reason") or "").lower()
    if (freshness in ("UNAVAILABLE", "STALE")
            or review_state in ("INCOMPLETE", "UNAVAILABLE")
            or (row.get("technical") is None and any(k in reason_low for k in _MISSING_KEYWORDS))):
        return "INSUFFICIENT_DATA"
    if (row.get("risk_state") == "BLOCKED"
            or review_state in ("REJECTED", "HELD", "FAILED")
            or (not row.get("qualified", True) and row.get("reason"))):
        return "REJECTED"
    if freshness == "LAST_OBSERVED":
        return "INSUFFICIENT_DATA"
    return "WATCHLIST"


def _scan_status(cov: dict, run=None, session=None) -> str:
    """Explicit scan status: QUEUED, RUNNING, COMPLETED, PARTIAL, FAILED."""
    eligible = cov.get("eligible") or 0
    attempted = cov.get("attempted") or 0
    unavailable = cov.get("unavailable") or 0
    source = cov.get("source")
    if session is not None or source == "SESSION":
        if session is not None and session["state"] == "ACTIVE":
            return "RUNNING"
        return "PARTIAL" if eligible and attempted < eligible else "COMPLETED"
    if run is not None:
        rstate = run["state"] if isinstance(run, dict) or hasattr(run, "__getitem__") else None
        if rstate in ("FAILED", "BLOCKED"):
            return "FAILED"
        if rstate == "QUEUED":
            return "QUEUED"
        if rstate in ("RUNNING", "PAUSED"):
            return "RUNNING"
        if rstate == "COMPLETED":
            return "COMPLETED" if eligible and attempted >= eligible and unavailable == 0 else "PARTIAL"
        return "PARTIAL"
    if source == "DISCOVERY":
        if attempted == 0:
            return "QUEUED"
        return "PARTIAL" if eligible and attempted < eligible else "COMPLETED"
    return "QUEUED"


HISTORICAL = """SELECT s.symbol,s.name,s.reason,s.at AS observed_at,CASE WHEN s.state='RANKED' THEN historical_rating(s.metrics,?) END AS technical,
    json_extract(s.metrics,'$.close') AS price, json_extract(s.metrics,'$.daily_change_pct') AS change,
    json_extract(s.metrics,'$.median_daily_turnover') AS turnover, json_extract(s.metrics,'$.relative_volume') AS relative_volume,
    json_extract(f.evidence,'$.fundamental.reported_financials.rows[0].revenue_yoy_pct') AS financial_growth,
    f.run_id AS research_id, NULL AS decision_id, f.state AS review_state, f.completed,f.started,f.summary AS conclusion,
    CASE WHEN f.state='HELD' OR f.reopen_state='RECHECK_BLOCKED' THEN 'BLOCKED' ELSE 'REVIEW_REQUIRED' END AS risk_state,
    (SELECT COUNT(*) FROM json_each(f.reports) WHERE value->>'state' IN ('APPROVE','HOLD','REJECT')) AS valid_votes,
    (SELECT COUNT(*) FROM json_each(f.reports) WHERE value->>'state'='APPROVE' AND COALESCE(json_array_length(value->'objections'),0)=0) AS support,
    (SELECT COUNT(*) FROM json_each(f.evidence) WHERE type NOT IN ('null') AND (type<>'array' OR json_array_length(value)>0)) AS evidence_count,
    (SELECT isec.sector FROM instrument_sectors isec WHERE isec.instrument_key=s.instrument_key) AS sector,
    s.state='RANKED' AS qualified, 'HISTORICAL' AS freshness, NULL AS composite_score
    FROM historical_screen s LEFT JOIN historical_findings f USING(run_id,symbol)
    WHERE s.run_id=? AND s.state<>'QUEUED'"""

HISTORICAL_COUNT = """SELECT s.symbol,s.name,
    json_extract(s.metrics,'$.daily_change_pct') AS change,
    json_extract(s.metrics,'$.relative_volume') AS relative_volume,
    json_extract(f.evidence,'$.fundamental.reported_financials.rows[0].revenue_yoy_pct') AS financial_growth,
    f.state AS review_state, f.completed,
    CASE WHEN f.state='HELD' OR f.reopen_state='RECHECK_BLOCKED' THEN 'BLOCKED' ELSE 'REVIEW_REQUIRED' END AS risk_state,
    (SELECT COUNT(*) FROM json_each(f.reports) WHERE value->>'state' IN ('APPROVE','HOLD','REJECT')) AS valid_votes,
    (SELECT COUNT(*) FROM json_each(f.reports) WHERE value->>'state'='APPROVE' AND COALESCE(json_array_length(value->'objections'),0)=0) AS support,
    s.state='RANKED' AS qualified, 'HISTORICAL' AS freshness
    FROM historical_screen s LEFT JOIN historical_findings f USING(run_id,symbol)
    WHERE s.run_id=? AND s.state<>'QUEUED'"""

LIVE = """SELECT m.symbol,m.symbol AS name,m.reason, CAST(m.quote->>'trade_time' AS INTEGER) AS observed_at,
    CASE WHEN m.reason IS NULL AND m.quote->>'trade_time'>=? THEN screen_rating(m.quote,?) END AS technical,
    m.quote->>'price' AS price,m.quote->>'change_pct' AS change,m.quote->>'turnover' AS turnover,
    m.quote->>'relative_volume' AS relative_volume,NULL AS financial_growth,NULL AS research_id,d.id AS decision_id,
    p.state AS review_state,p.completed,p.started,d.action AS conclusion,
    CASE WHEN p.state='VALIDATED' AND p.expires>? AND p.execution_check_at>=? THEN 'PASSED'
         WHEN p.state='FILLED' THEN 'FILLED' WHEN p.state='REJECTED' THEN 'BLOCKED' ELSE 'REVIEW_REQUIRED' END AS risk_state,
    (SELECT COUNT(DISTINCT value->>'agent') FROM json_each(d.reports)
        WHERE value->>'source'<>'Unavailable' AND value->>'verdict' IN ('BUY','HOLD','REJECT')) AS valid_votes,
    (SELECT COUNT(DISTINCT value->>'agent') FROM json_each(d.reports)
        WHERE value->>'source'<>'Unavailable' AND value->>'verdict'='BUY' AND COALESCE(json_array_length(value->'objections'),0)=0) AS support,
    json_array_length(p.evidence_links) AS evidence_count,
    (m.reason IS NULL AND m.quote->>'trade_time'>=?) AS qualified, NULL AS sector,
    CASE WHEN m.quote->>'trade_time'>=? AND (CASE WHEN substr(m.symbol,1,4)='BSE:' THEN ? ELSE ? END) THEN 'LIVE'
         WHEN m.quote IS NOT NULL THEN 'LAST_OBSERVED' ELSE 'UNAVAILABLE' END AS freshness,d.score AS composite_score
    FROM market_observations m LEFT JOIN opportunity_records p ON p.id=(SELECT p2.id FROM opportunity_records p2
      WHERE p2.session_id=m.session_id AND p2.symbol=m.symbol ORDER BY p2.discovered DESC,p2.rowid DESC LIMIT 1)
    LEFT JOIN research_decisions link ON link.candidate=p.id LEFT JOIN decisions d ON d.id=link.decision_id
    WHERE m.session_id=?"""

LIVE_COUNT = """SELECT m.symbol,m.symbol AS name,
    m.quote->>'change_pct' AS change,
    m.quote->>'relative_volume' AS relative_volume,NULL AS financial_growth,
    p.state AS review_state,p.completed,
    CASE WHEN p.state='VALIDATED' AND p.expires>? AND p.execution_check_at>=? THEN 'PASSED'
         WHEN p.state='FILLED' THEN 'FILLED' WHEN p.state='REJECTED' THEN 'BLOCKED' ELSE 'REVIEW_REQUIRED' END AS risk_state,
    (SELECT COUNT(DISTINCT value->>'agent') FROM json_each(d.reports)
        WHERE value->>'source'<>'Unavailable' AND value->>'verdict' IN ('BUY','HOLD','REJECT')) AS valid_votes,
    (SELECT COUNT(DISTINCT value->>'agent') FROM json_each(d.reports)
        WHERE value->>'source'<>'Unavailable' AND value->>'verdict'='BUY' AND COALESCE(json_array_length(value->'objections'),0)=0) AS support,
    (m.reason IS NULL AND m.quote->>'trade_time'>=?) AS qualified,
    CASE WHEN m.quote->>'trade_time'>=? AND (CASE WHEN substr(m.symbol,1,4)='BSE:' THEN ? ELSE ? END) THEN 'LIVE'
         WHEN m.quote IS NOT NULL THEN 'LAST_OBSERVED' ELSE 'UNAVAILABLE' END AS freshness
    FROM market_observations m LEFT JOIN opportunity_records p ON p.id=(SELECT p2.id FROM opportunity_records p2
      WHERE p2.session_id=m.session_id AND p2.symbol=m.symbol ORDER BY p2.discovered DESC,p2.rowid DESC LIMIT 1)
    LEFT JOIN research_decisions link ON link.candidate=p.id LEFT JOIN decisions d ON d.id=link.decision_id
    WHERE m.session_id=?"""


def research_run(conn, long_term):
    return conn.execute("""SELECT r.id,r.state,r.calendar,r.settings FROM research_runs r WHERE r.calendar IS NOT NULL
        AND (NOT ? OR r.settings->>'mode'='long_term') ORDER BY
        CASE WHEN json_array_length(r.settings->'symbols')=0 THEN 0 ELSE 1 END,
        (SELECT MAX(value->>'reference_date') FROM json_each(r.calendar)) DESC,
        (SELECT COUNT(*) FROM historical_screen s WHERE s.run_id=r.id AND s.state<>'QUEUED') DESC,
        r.created DESC,r.rowid DESC LIMIT 1""", (long_term,)).fetchone()


def coverage(conn, run, session):
    if session:
        data = scan_view(conn, session["id"])
        ranked, unavailable = conn.execute("""SELECT COUNT(CASE WHEN reason IS NULL AND quote IS NOT NULL THEN 1 END),
            COUNT(CASE WHEN quote IS NULL THEN 1 END) FROM market_observations WHERE session_id=?""", (session["id"],)).fetchone()
        reviewed, ai_complete, pending = conn.execute("""SELECT COUNT(DISTINCT CASE WHEN p.completed IS NOT NULL THEN p.symbol END),
            COUNT(DISTINCT CASE WHEN (SELECT COUNT(DISTINCT value->>'agent') FROM json_each(d.reports)
                WHERE value->>'source'<>'Unavailable')=5 THEN p.symbol END),
            COUNT(DISTINCT CASE WHEN p.state IN ('DISCOVERED','RESEARCHING') THEN p.symbol END)
            FROM opportunity_records p LEFT JOIN research_decisions r ON r.candidate=p.id LEFT JOIN decisions d ON d.id=r.decision_id
            WHERE p.session_id=?""", (session["id"],)).fetchone()
        return {**data, "filtered": sum(data["filters"].values()) - unavailable, "unavailable": unavailable,
                "ranked": ranked, "reviewed": reviewed, "ai_complete": ai_complete, "ai_pending": pending,
                "reference": session["trading_day"], "source": "SESSION"}
    if not run:
        return {"eligible": None, "attempted": 0, "scanned": 0, "filtered": 0, "unavailable": 0, "ranked": 0,
                "reviewed": 0, "ai_complete": 0, "ai_pending": 0, "reference": None, "source": "NONE"}
    counts = dict(conn.execute("SELECT state,COUNT(*) FROM historical_screen WHERE run_id=? GROUP BY state", (run["id"],)))
    completed, ai_complete, pending = conn.execute("""SELECT COUNT(completed),COUNT(CASE WHEN state='COMPLETE' THEN 1 END),
        COUNT(CASE WHEN state='ANALYSING' THEN 1 END) FROM historical_findings WHERE run_id=?""", (run["id"],)).fetchone()
    references = sorted({item["reference_date"] for item in json.loads(run["calendar"]).values() if item.get("reference_date")})
    successful = counts.get("RANKED", 0) + counts.get("FILTERED", 0)
    return {"eligible": sum(counts.values()), "attempted": sum(counts.values()) - counts.get("QUEUED", 0), "scanned": successful,
            "filtered": counts.get("FILTERED", 0), "unavailable": counts.get("UNAVAILABLE", 0), "ranked": counts.get("RANKED", 0),
            "reviewed": completed, "ai_complete": ai_complete, "ai_pending": pending,
            "reference": ", ".join(references), "source": "HISTORICAL", "run_state": run["state"]}


def independent_rankings(conn, market, catalog, view, query, exchange, offset, limit, sector, now):
    day = day_key(now)
    checkpoint = conn.execute("SELECT 1 FROM discovery_checkpoints WHERE day=?", (day,)).fetchone()
    if not checkpoint or view not in {"preliminary", "all", "gainers", "losers", "volume"}:
        return None
    details = discovery_coverage(conn, market, now)
    sectors = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
    result = []
    for saved in conn.execute("""SELECT v.* FROM discovery_visits v JOIN discovery_catalog c USING(instrument_key)
                                 WHERE v.day=? AND v.quote IS NOT NULL AND c.active=1""", (day,)):
        quote = json.loads(saved["quote"])
        venue = saved["instrument_key"].split("_", 1)[0]
        item = catalog.get(saved["symbol"], {})
        name = item.get("name") or saved["symbol"]
        if exchange not in {"BOTH", venue} or query.casefold() not in (saved["symbol"] + " " + name).casefold():
            continue
        if sector and (item.get("sector") or sectors.get(saved["instrument_key"])) != sector:
            continue
        fresh = -5 <= now - quote["trade_time"] <= 60
        if view == "preliminary" and (not fresh or saved["reason"]):
            continue
        change = quote.get("change_pct")
        if view in {"gainers", "losers"} and (change is None or (change > 0 if view == "losers" else change < 0) or change == 0):
            continue
        if view == "volume" and not quote.get("volume"):
            continue
        row = {"symbol": saved["symbol"], "name": name, "exchange": venue, "observed_at": quote["trade_time"],
               "price": quote["price"], "change": change, "volume": quote.get("volume"), "turnover": quote.get("turnover"),
               "technical": rank_quote(quote, None) if not saved["reason"] else None, "reason": saved["reason"],
               "freshness": "REST_OBSERVED" if fresh else "LAST_OBSERVED", "risk_state": "REVIEW_REQUIRED",
               "stage": "Deterministic market screening", "qualified": fresh and not saved["reason"]}
        row["outcome"] = _row_outcome(row)
        result.append(row)
    def ordering(item):
        if view in {"gainers", "losers"}:
            return (-item["change"] if view == "gainers" else item["change"], item["symbol"])
        if view == "volume":
            return (-item["volume"], item["symbol"])
        return (item["technical"] is None, -(item["technical"] or 0), item["symbol"])
    result.sort(key=ordering)
    stats = {"eligible": details["eligible"], "attempted": details["scanned"], "scanned": details["scanned"]-details["unavailable"],
             "unavailable": details["unavailable"], "ranked": details["candidates"], "filtered": 0, "reviewed": 0,
             "ai_complete": 0, "ai_pending": 0, "reference": day, "source": "DISCOVERY",
             "subscriptions": details["subscribed"], "catalog": details["universe"], "positions": details["positions"]}
    stats["scan_status"] = _scan_status(stats)
    return {"rows": result[offset:offset+limit], "total": len(result), "coverage": stats} if result else None


def board(store, market, view, query, exchange, offset, limit, sector=None):
    active = active_session(store)
    with market.lock:
        stages = dict(market.segments)
        catalog = dict(market.catalog)
        subscriptions = len(market.subscribed.difference(INDEX_KEYS))
    now = int(time())
    with store.connect() as conn:
        run = research_run(conn, view == "long_term")
        last_session = conn.execute("SELECT t.* FROM trading_sessions t JOIN session_scan_state s ON s.session_id=t.id ORDER BY t.started DESC LIMIT 1").fetchone()
        live_session = active if active and active["state"] == "ACTIVE" and last_session and active["id"] == last_session["id"] else None
        session = live_session if view != "long_term" else None
        if not session and not run and view not in {"long_term", "approved"}:
            session = last_session
        if view == "approved":
            session = live_session if live_session and now < entry_cutoff(live_session) and settings_of(live_session).mode == "paper" else None
            run = None
        if not live_session:
            actual = independent_rankings(conn, market, catalog, view, query, exchange, offset, limit, sector, now)
            if actual:
                return actual
        data = coverage(conn, run, session)
        data["scan_status"] = _scan_status(data, run=None if session is not None else run, session=session)
        companies = len({item.get("isin") or item["instrument_key"].partition("|")[2] for item in catalog.values()})
        data.update({"subscriptions": subscriptions, "catalog": len(catalog), "companies": companies,
                     "positions": conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]})
        if sector:
            sector_by_key = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))

            def classify(symbol):
                row = catalog.get(symbol, {})
                return row.get("sector") or sector_by_key.get(row.get("instrument_key"))

            conn.create_function("classify_sector", 1, classify, deterministic=True)
        if view == "monitored":
            monitored = [row for row in market.scanner() if (exchange == "BOTH" or row["exchange"] == exchange)
                         and (not sector or classify(row["symbol"]) == sector)
                         and query.casefold() in (row["symbol"] + " " + row["name"]).casefold()]
            out_rows = []
            for row in monitored[offset:offset+limit]:
                item = {**row, "freshness": row["source"], "observed_at": row["trade_time"], "change": row["change_pct"]}
                item["outcome"] = _row_outcome(item)
                out_rows.append(item)
            return {"rows": out_rows, "total": len(monitored), "coverage": data}
        review_session = session or (last_session if view in {"reviewed", "reviewing", "rejected"} else None)
        if not review_session and not run:
            return {"rows": [], "total": 0, "coverage": data}

        parameters = []
        count_parameters = []
        populations = []
        count_populations = []
        if review_session:
            conn.create_function("screen_rating", 2, sql_rating, deterministic=True)
            bse_open = bool(live_session and stages.get("BSE_EQ") == "NORMAL_OPEN")
            nse_open = bool(live_session and stages.get("NSE_EQ") == "NORMAL_OPEN")
            populations.append(LIVE)
            parameters.extend((now-60, scan_view(conn, review_session["id"]).get("market_regime"), now, now-5, now-60, now-60,
                               bse_open, nse_open, review_session["id"]))
            count_populations.append(LIVE_COUNT)
            count_parameters.extend((now, now-5, now-60, now-60, bse_open, nse_open, review_session["id"]))
        if run and (not session or view in {"reviewed", "reviewing", "rejected", "fundamental"}):
            conn.create_function("historical_rating", 2, memo_historical_rating, deterministic=True)
            is_long = json.loads(run["settings"])["mode"] == "long_term"
            populations.append(HISTORICAL)
            parameters.extend((is_long, run["id"]))
            count_populations.append(HISTORICAL_COUNT)
            count_parameters.append(run["id"])
        condition = FILTER[view]
        if view == "preliminary" and session:
            condition += " AND freshness='LIVE'"
        if sector:
            condition += " AND classify_sector(c.symbol)=?"
        tail = """), filtered AS (
            SELECT c.*, CASE WHEN substr(c.symbol,1,4)='BSE:' THEN 'BSE' ELSE 'NSE' END AS exchange,
              i.title AS catalyst, i.materiality, i.published_at AS catalyst_at
            FROM candidates c LEFT JOIN intel_events i ON i.id=(SELECT e.id FROM intel_events e
              WHERE ?='catalysts' AND e.symbol=CASE WHEN substr(c.symbol,1,4)='BSE:' THEN substr(c.symbol,5) ELSE c.symbol END
                AND e.category IN ('announcement','contracts','results','expansion','rating','patent')
                AND e.published_at BETWEEN ? AND ? AND e.materiality>=50
                AND EXISTS(SELECT 1 FROM intel_evidence proof WHERE proof.event_id=e.id AND proof.verified=1)
                AND NOT EXISTS(SELECT 1 FROM intel_holds h WHERE h.issuer=e.symbol AND h.cleared_at IS NULL)
              ORDER BY e.materiality DESC,e.published_at DESC LIMIT 1)
            WHERE (?='BOTH' OR exchange=?) AND instr(lower(c.symbol||' '||c.name),lower(?))>0
            AND (""" + condition + "))"
        filter_params = [view, now-7*86400, now, exchange, exchange, query]
        if sector:
            filter_params.append(sector)
        count_stmt = "WITH candidates AS (" + " UNION ALL ".join(count_populations) + tail
        total = conn.execute(count_stmt + " SELECT COUNT(*) FROM filtered", (*count_parameters, *filter_params)).fetchone()[0]
        if total == 0:
            rows = []
        else:
            statement = "WITH candidates AS (" + " UNION ALL ".join(populations) + tail
            sort = ORDER.get(view, "technical DESC, turnover DESC, relative_volume DESC, change DESC, observed_at DESC")
            rows = [dict(row) for row in conn.execute(statement + " SELECT * FROM filtered ORDER BY " + sort + ", symbol LIMIT ? OFFSET ?",
                                                      (*parameters, *filter_params, limit, offset))]
    for row in rows:
        row["name"] = catalog.get(row["symbol"], {}).get("name", row["name"])
        if row["risk_state"] == "PASSED" and row["valid_votes"] == 5 and row["support"] == 5 and row["freshness"] == "LIVE":
            row["stage"] = "Paper eligible" if live_session and now < entry_cutoff(live_session) and settings_of(live_session).mode == "paper" else "Risk approved"
        elif row["valid_votes"] == 5:
            row["stage"] = "AI reviewed"
        elif row["review_state"] in {"RESEARCHING", "ANALYSING"}:
            row["stage"] = "Research in progress"
        else:
            row["stage"] = "Technical only"
        row["outcome"] = _row_outcome(row)
        if row["freshness"] == "HISTORICAL" and row["observed_at"]:
            row["session_date"] = datetime.fromtimestamp(row["observed_at"], IST).date().isoformat()
    return {"rows": rows, "total": total, "coverage": data}


def company_findings(store, symbol):
    with store.connect() as conn:
        historical = [dict(row) for row in conn.execute("""SELECT f.*,s.score,s.at FROM historical_findings f JOIN historical_screen s USING(run_id,symbol)
                          WHERE f.symbol=? AND f.completed IS NOT NULL ORDER BY f.completed DESC LIMIT 3""", (symbol,))]
        decision = conn.execute("""SELECT d.id,d.action,d.reports,d.created_at,p.id AS work,p.state,p.reason,p.evidence_links,p.completed
             FROM opportunity_records p JOIN research_decisions r ON r.candidate=p.id JOIN decisions d ON d.id=r.decision_id
             WHERE p.symbol=? ORDER BY p.completed DESC,p.rowid DESC LIMIT 1""", (symbol,)).fetchone()
        active = [dict(row) for row in conn.execute("""SELECT f.run_id,f.started FROM historical_findings f JOIN research_runs r ON r.id=f.run_id
             WHERE f.symbol=? AND f.state='ANALYSING' AND r.state='RUNNING' AND r.expires>unixepoch()""", (symbol,))]
        model = {} if not decision else {row["agent"]: (row["provider"], row["model"]) for row in conn.execute(
            "SELECT agent,provider,model FROM ai_router_attempts WHERE work=? AND status='VALID' ORDER BY id", (decision["work"],))}
    for row in historical:
        details = json.loads(row.pop("evidence") or "{}")
        row["reports"] = json.loads(row["reports"] or "[]")
        row["links"] = [link for item in details.get("news", []) + details.get("public_intelligence", [])
                        if (link := public_url(item.get("ref") or item.get("url")))]
        row["ratios"] = (details.get("fundamental") or {}).get("ratios", [])
    trade = dict(decision) if decision else None
    if trade:
        trade["reports"] = [dict(report, provider=model.get(report["agent"], (None, None))[0],
                                 model=model.get(report["agent"], (None, None))[1]) for report in json.loads(trade["reports"])]
        trade["links"] = [link for item in json.loads(trade.pop("evidence_links")) if (link := public_url(item.get("ref")))]
    return {"historical": historical, "session_review": trade, "active": active}


SWR_MAX_ENTRIES = 256


def board_router(market, current_store):
    from threading import Lock, Thread
    from time import monotonic

    router = APIRouter(prefix="/api/opportunities")
    swr_lock = Lock()
    swr_cache: dict[tuple, tuple[float, float, dict]] = {}  # key -> (soft_exp, hard_exp, value)
    in_flight: set[tuple] = set()
    soft_ttl = 2.0
    hard_ttl = 60.0

    def _store_swr(key: tuple, value: dict, now: float) -> None:
        expired = [k for k, (_soft_exp, hard_exp, _val) in swr_cache.items() if now >= hard_exp]
        for k in expired:
            swr_cache.pop(k, None)
        swr_cache.pop(key, None)
        swr_cache[key] = (now + soft_ttl, now + hard_ttl, value)
        while len(swr_cache) > SWR_MAX_ENTRIES:
            swr_cache.pop(next(iter(swr_cache)), None)

    def _refresh(key, store, view, q_s, exchange, offset, limit, sector):
        try:
            fresh = board(store, market, view, q_s, exchange, offset, limit, sector)
            now = monotonic()
            with swr_lock:
                _store_swr(key, fresh, now)
        except Exception:
            pass
        finally:
            with swr_lock:
                in_flight.discard(key)

    @router.get("")
    def results(request: Request, view: BoardView = "preliminary", q: str = Query("", max_length=80),
                exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH", offset: int = Query(0, ge=0, le=100_000),
                limit: int = Query(30, ge=1, le=50), sector: str | None = Query(None, max_length=100)):
        localhost_settings(request)
        store = current_store()
        q_s = q.strip()
        key = (str(store.path), view, q_s.upper(), exchange, offset, limit, sector or "")
        now = monotonic()
        spawn = False
        with swr_lock:
            entry = swr_cache.get(key)
            if entry is not None and now < entry[1]:
                soft_exp, _hard_exp, val = entry
                if now >= soft_exp and key not in in_flight:
                    in_flight.add(key)
                    spawn = True
                if spawn:
                    Thread(target=_refresh, args=(key, store, view, q_s, exchange, offset, limit, sector),
                           daemon=True).start()
                return val
        data = board(store, market, view, q_s, exchange, offset, limit, sector)
        now = monotonic()
        with swr_lock:
            _store_swr(key, data, now)
        return data

    @router.get("/company/{symbol}")
    def findings(symbol: str, request: Request):
        localhost_settings(request)
        if not UNIVERSE_SYMBOL.fullmatch(symbol):
            raise HTTPException(422, "Enter a valid exchange symbol")
        return company_findings(current_store(), symbol)

    return router
