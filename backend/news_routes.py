"""News read routes plus source management. POST .../verify is the only path that touches the network (user-triggered)."""
import json
from time import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend import news_risk, news_sources, news_store
from backend.intelligence_sources import download
from backend.news_worker import SCHEMA as WORKER_SCHEMA, bytes_fetch
from backend.upstox_routes import localhost_settings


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

    def source_view(key):
        spec, state = news_sources.SOURCES[key], news_sources.feed_state(current_store(), key)
        report = json.loads(state["verify_report"]) if state["verify_report"] else None
        return {"key": key, "label": spec.label, "source_class": spec.source_class, "enabled": bool(state["enabled"]),
                "status": state["status"], "url": state["url"] or spec.candidate_url, "url_is_candidate": not state["url"],
                "domains": sorted(spec.domains), "last_ok_at": state["last_ok_at"], "last_error": state["last_error"],
                "backoff_until": state["backoff_until"], "newest_item_at": state["newest_item_at"],
                "verified_at": state["verified_at"], "verify_report": report}

    @router.get("/sources")
    def sources(request: Request):
        localhost_settings(request)
        return {"sources": [source_view(k) for k in news_sources.SOURCES]}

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
