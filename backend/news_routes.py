"""News read routes plus source management. POST .../verify is the only path that touches the network (user-triggered)."""
import json
import logging
import sqlite3
from time import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend import news_risk, news_sources, news_store
from backend.intelligence_sources import download
from backend.news_worker import SCHEMA as WORKER_SCHEMA, bytes_fetch
from backend.upstox_routes import localhost_settings

logger = logging.getLogger("nexus.news")


class SourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    url: str | None = Field(None, max_length=300)


def _rows(cursor):
    return [dict(r) for r in cursor]


def news_router(current_store, fetch=None):
    router = APIRouter(prefix="/api/news")

    def conn_for(request):
        localhost_settings(request)
        conn = news_store._conn(current_store())
        for ensure in (news_risk.SCHEMA, WORKER_SCHEMA):
            conn.executescript(ensure)
        return conn

    @router.get("")
    def stories(request: Request, symbol: str | None = Query(None, max_length=60), hours: int = Query(72, ge=1, le=720),
                klass: str | None = Query(None, alias="class", max_length=40)):
        conn = conn_for(request)
        where, args = ["s.last_seen>=?"], [int(time()) - hours * 3600]
        if symbol:
            bare = symbol.strip().upper().rpartition(":")[2]
            where.append("EXISTS (SELECT 1 FROM news_story_issuers i WHERE i.story_id=s.id AND (i.symbol=? OR i.symbol LIKE '%:'||?))")
            args += [bare, bare]
        if klass:
            where.append("s.best_class=?")
            args.append(klass)
        out = []
        for s in _rows(conn.execute(f"SELECT s.* FROM news_stories s WHERE {' AND '.join(where)} ORDER BY s.last_seen DESC, s.id DESC LIMIT 100", args)):
            s["issuers"] = _rows(conn.execute("SELECT symbol,isin FROM news_story_issuers WHERE story_id=?", (s["id"],)))
            s["item_count"] = conn.execute("SELECT COUNT(*) FROM news_items WHERE story_id=?", (s["id"],)).fetchone()[0]
            s["official_origins"] = news_store.story_origins(conn, s["id"])
            out.append(s)
        return {"stories": out}

    @router.get("/stories/{story_id}")
    def story(story_id: int, request: Request):
        conn = conn_for(request)
        row = conn.execute("SELECT * FROM news_stories WHERE id=?", (story_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Unknown story")
        return {**dict(row), "official_origins": news_store.story_origins(conn, story_id),
                "items": _rows(conn.execute("SELECT id,source,title,summary,link,published_at,item_class,retrieved_at FROM news_items "
                                            "WHERE story_id=? ORDER BY id", (story_id,))),
                "issuers": _rows(conn.execute("SELECT symbol,isin FROM news_story_issuers WHERE story_id=?", (story_id,))),
                "risk": _rows(conn.execute("SELECT * FROM news_risks WHERE story_id=? ORDER BY id", (story_id,))),
                "influence": _rows(conn.execute("SELECT symbol,isin,material,tracked,research_id,reeval,risk_id FROM news_story_chain "
                                                "WHERE story_id=?", (story_id,)))}

    @router.get("/risks")
    def risks(request: Request, state: str = Query("open", pattern="^(open|cleared|all)$")):
        conn = conn_for(request)
        cond = {"open": "tier!='CLEARED'", "cleared": "tier='CLEARED'", "all": "1"}[state]
        out = _rows(conn.execute(f"SELECT * FROM news_risks WHERE {cond} ORDER BY id DESC LIMIT 200"))
        for r in out:
            r["reviews"] = _rows(conn.execute("SELECT * FROM news_risk_reviews WHERE risk_id=? ORDER BY id", (r["id"],)))
        return {"risks": out}

    @router.get("/activity")
    def activity(request: Request, symbol: str | None = Query(None, max_length=60)):
        conn = conn_for(request)
        args = [symbol.strip().upper().rpartition(":")[2]] if symbol else []
        rows = conn.execute("SELECT id,created,severity,message,metadata FROM workstation_events WHERE type='news'"
                            + (" AND json_extract(metadata,'$.symbol')=?" if symbol else "") + " ORDER BY id DESC LIMIT 200", args)
        events = []
        for r in rows:
            meta = json.loads(r["metadata"])
            events.append({"id": r["id"], "created": r["created"], "severity": r["severity"], "message": r["message"],
                           "symbol": meta.get("symbol"), "story_id": meta.get("story_id"), "step": meta.get("step"),
                           "waiting_for": meta.get("waiting_for")})
        cost = conn.execute("""SELECT COUNT(DISTINCT c.research_id) AS runs, COALESCE(SUM(q.input_tokens),0) AS input_tokens,
                               COALESCE(SUM(q.output_tokens),0) AS output_tokens, COALESCE(SUM(q.latency_ms),0) AS latency_ms
                               FROM news_story_chain c LEFT JOIN research_ai_requests q ON q.session_id=c.research_id
                               WHERE c.research_id IS NOT NULL""" if conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_ai_requests'").fetchone()
                               else "SELECT COUNT(DISTINCT research_id) AS runs, 0 AS input_tokens, 0 AS output_tokens, 0 AS latency_ms "
                                    "FROM news_story_chain WHERE research_id IS NOT NULL").fetchone()
        return {"events": events, "ai_cost": dict(cost)}

    def _degraded_source(key, spec, error):
        return {
            "key": key,
            "label": spec.label,
            "source_class": spec.source_class,
            "enabled": False,
            "status": "DEGRADED",
            "url": spec.candidate_url,
            "url_is_candidate": True,
            "domains": sorted(spec.domains),
            "last_ok_at": None,
            "last_error": f"{type(error).__name__}: {str(error)[:200]}",
            "backoff_until": None,
            "newest_item_at": None,
            "verified_at": None,
            "verify_report": None,
        }

    def source_view(key):
        spec = news_sources.SOURCES[key]
        try:
            state = news_sources.feed_state(current_store(), key)
        except (sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError, OSError) as error:
            logger.warning("News source %s state unavailable: %s: %s", key, type(error).__name__, error)
            return _degraded_source(key, spec, error)
        if not isinstance(state, dict):
            return _degraded_source(key, spec, TypeError("feed_state returned non-dict"))
        status = state.get("status") or "UNVERIFIED"
        last_error = state.get("last_error")
        raw_report = state.get("verify_report")
        report = None
        if raw_report:
            try:
                report = json.loads(raw_report)
            except (TypeError, ValueError) as error:
                logger.warning("News source %s has corrupt verify_report JSON: %s", key, error)
                status = "DEGRADED"
                detail = f"Corrupt verify_report JSON: {error}"
                last_error = f"{last_error}; {detail}" if last_error else detail
        url = state.get("url")
        return {
            "key": key,
            "label": spec.label,
            "source_class": spec.source_class,
            "enabled": bool(state.get("enabled")),
            "status": status,
            "url": url or spec.candidate_url,
            "url_is_candidate": not url,
            "domains": sorted(spec.domains),
            "last_ok_at": state.get("last_ok_at"),
            "last_error": last_error,
            "backoff_until": state.get("backoff_until"),
            "newest_item_at": state.get("newest_item_at"),
            "verified_at": state.get("verified_at"),
            "verify_report": report,
        }

    @router.get("/sources")
    def sources(request: Request):
        localhost_settings(request)
        items = []
        for k, spec in news_sources.SOURCES.items():
            try:
                items.append(source_view(k))
            except Exception as error:
                logger.warning("News source %s view failed: %s: %s", k, type(error).__name__, error)
                items.append(_degraded_source(k, spec, error))
        return {"sources": items}

    @router.put("/sources/{key}")
    def update(key: str, body: SourceBody, request: Request):
        localhost_settings(request)
        try:
            news_sources.set_feed(current_store(), key, enabled=body.enabled, url=body.url)
        except KeyError:
            raise HTTPException(404, "Unknown news source")
        except ValueError as error:
            raise HTTPException(422, str(error))
        return source_view(key)

    @router.post("/sources/{key}/verify")
    def verify(key: str, request: Request):
        localhost_settings(request)
        if key not in news_sources.SOURCES:
            raise HTTPException(404, "Unknown news source")
        net = fetch or bytes_fetch(download)  # the only network path, and only on this user action
        return news_sources.verify_source(current_store(), key, net, net)

    return router
