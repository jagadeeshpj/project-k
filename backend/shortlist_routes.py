"""Read routes and Mission Control telemetry for proactive shortlisting. GETs never write and never touch the network."""
import json
import sqlite3
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request

from backend import shortlist_store
from backend.shortlist_config import ShortlistSettings, load_settings, save_settings
from backend.shortlist_research import ResearchDispatcher, oldest_queued_age_s, queue_health
from backend.shortlist_triggers import freshness_label
from backend.shortlist_types import HORIZONS, Horizon
from backend.upstox import load_settings as load_market_settings
from backend.upstox_routes import localhost_settings

HEARTBEAT_FRESH_S = 90  # heartbeat is written every 30 s
ROW_KEYS = ("rank", "symbol", "score", "status", "freshness")


def _rows(conn, sql, args=()):
    """Read helper: a table that does not exist yet means no data, not an error."""
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    except sqlite3.OperationalError:
        return []


def _json(v):
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return v


def ai_current(conn, research_service):
    """The proactive research job now running, with the five specialist roles (panel contract: symbol, horizon, research_id,
    roles[{role,state}]). A role is "running" while the engine holds its activity, else "waiting"; None when nothing runs."""
    from backend.engine import ROLES
    from backend.research_state import activity_key
    rows = _rows(conn, "SELECT s.research_id,s.symbol,s.horizon FROM shortlist_research s JOIN research_runs r ON r.id=s.research_id "
                       "WHERE s.state='DISPATCHED' AND r.state='RUNNING' ORDER BY s.dispatched_at LIMIT 1")
    if not rows:
        return None
    active = getattr(getattr(research_service, "engine", None), "active", {}) or {}
    rid = rows[0]["research_id"]
    return {**rows[0], "roles": [{"role": r, "state": "running" if activity_key(rid, r) in active else "waiting"} for r in ROLES]}


def _matches_exchange(row: dict, exchange: str) -> bool:
    if exchange == "BOTH":
        return True
    key = row.get("instrument_key") or ""
    if key:
        return key.startswith(f"{exchange}_")
    sym = (row.get("symbol") or "").upper()
    return sym.startswith("BSE:") if exchange == "BSE" else not sym.startswith("BSE:")


def shortlist_router(pipeline, current_store, market, research_service) -> APIRouter:
    router = APIRouter(prefix="/api/shortlist")

    def pending_symbols(conn) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for t in _rows(conn, "SELECT symbol,kind FROM shortlist_triggers WHERE state='NEW'"):
            out.setdefault(t["symbol"], []).append(t["kind"])
        return out

    def monitoring(store, conn, settings, now) -> dict:
        hb = shortlist_store.read_heartbeat(shortlist_store.heartbeat_path(store))
        stop = _rows(conn, "SELECT value FROM settings WHERE key='emergency_stop'")
        if not settings.enabled:
            state = "DISABLED"
        elif stop and stop[0]["value"] == "true":
            state = "EMERGENCY_STOP"
        elif hb and hb.get("stopped_at") is None and now - float(hb.get("now") or 0) <= HEARTBEAT_FRESH_S:
            state = "ACTIVE"
        else:
            state = "INACTIVE"
        gaps = _rows(conn, "SELECT from_at,to_at,kind,recovered_at,recovery FROM shortlist_gaps ORDER BY from_at DESC LIMIT 20")
        return {"state": state, "gaps": [g for g in gaps if g["recovered_at"] is None]}

    def read_rows(conn, settings, horizon, since, now) -> dict:
        pub = shortlist_store.published(conn, horizon, since_revision=since)
        trig = pending_symbols(conn)
        rows = []
        for r in pub["rows"]:
            res = r.get("research") if isinstance(r.get("research"), dict) else {}
            if r["freshness"] not in ("STALE", "BLOCKED"):  # the pipeline knows about price drift; keep its verdict
                r["freshness"] = freshness_label(
                    age_s=max(0, now - (res.get("completed_at") or r["published_at"])),
                    ttl_s=settings.ttl_seconds[r["horizon"]], drift_pct=None, drift_limit=settings.drift_pct[r["horizon"]],
                    trigger_pending=r["symbol"] in trig, blocked=r["status"] == "BLOCKED",
                    available=r["score"] is not None)
            rows.append(r)
        # Reassign contiguous 1..N ranks per horizon after deduplicating by symbol to avoid duplicate ranks (#4, #6, #8, #12).
        by_hz_seen: dict[str, set[str]] = {}
        by_hz_rank: dict[str, int] = {}
        deduped: list[dict] = []
        for r in rows:
            hz = r.get("horizon") or ""
            sym = r.get("symbol") or ""
            seen = by_hz_seen.setdefault(hz, set())
            if sym and sym in seen:
                continue
            if sym:
                seen.add(sym)
            by_hz_rank[hz] = by_hz_rank.get(hz, 0) + 1
            r["rank"] = by_hz_rank[hz]
            deduped.append(r)
        rows = deduped
        at = _rows(conn, "SELECT MAX(published_at) AS m FROM shortlist_published" + (" WHERE horizon=?" if horizon else ""),
                   (horizon,) if horizon else ())
        return {"revision": pub["revision"], "rows": rows, "snapshot_at": at[0]["m"] if at else None}

    @router.get("")
    def shortlist(horizon: Horizon | None = None, since: int = 0, exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH"):
        store, now = current_store(), time.time()
        with store.connect() as conn:
            settings = load_settings(store)
            out = read_rows(conn, settings, horizon, since, now)
            rows = [r for r in out["rows"] if _matches_exchange(r, exchange)]
            return {"revision": out["revision"], "monitoring": monitoring(store, conn, settings, now),
                    "rows": rows, "snapshot_at": out["snapshot_at"]}

    @router.get("/resident")
    def resident(horizon: Horizon | None = None, limit: int = 50, exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH"):
        """In-memory ranking of every listing (no DB, no network): the last complete resident generation."""
        snap = pipeline.resident.current() if getattr(pipeline, "resident", None) else None
        if snap is None:
            return {"available": False, "reason": "No resident generation yet: the first scan has not completed",
                    "horizons": {}}
        limit = max(1, min(limit, 500))
        pick = [horizon] if horizon else list(snap.horizons)
        sdates = getattr(snap, "session_dates", None) or {}
        exc_map = getattr(snap, "excluded", None) or {}
        stale_map = getattr(snap, "stale_examples", None) or {}
        ref_map = getattr(snap, "reference", None) or {}
        return {"available": True, "generation": snap.generation, "built_at": snap.built_at, "listings": snap.listings,
                "reference": dict(ref_map),
                "horizons": {h: {"scored": snap.scored.get(h, 0),
                                 "excluded": dict(exc_map.get(h) or {}),
                                 "stale_examples": [dict(x) for x in stale_map.get(h) or ()],
                                 "rows": [
                    {"symbol": c.symbol, "instrument_key": c.instrument_key,
                     "exchange": "NSE" if c.instrument_key.startswith("NSE_") else "BSE",
                     "isin": c.isin, "score": c.score,
                     "session_date": sdates.get(c.instrument_key),
                     "freshness": ("LIVE" if (h == "intraday" and c.reason != "PRE-OPEN ESTIMATE"
                                              and "estimate" not in (c.factors or {})) else "HISTORICAL"),
                     "factors": {k: round(v, 2) for k, v in (c.factors or {}).items() if isinstance(v, (int, float))},
                     "reason": c.reason} for c in snap.horizons.get(h, ())
                    if exchange == "BOTH" or c.instrument_key.startswith(f"{exchange}_")][:limit]} for h in pick}}

    @router.get("/telemetry")
    def telemetry(exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH"):
        store, now = current_store(), time.time()
        st = pipeline.status() or {}
        with store.connect() as conn:
            settings = load_settings(store)
            by_h = {h: [] for h in HORIZONS}
            for r in read_rows(conn, settings, None, 0, now)["rows"]:
                if _matches_exchange(r, exchange):
                    by_h[r["horizon"]].append({k: r[k] for k in ROW_KEYS})
            reasons: dict[str, list[str]] = {}
            for t in _rows(conn, "SELECT symbol,reason,source FROM tracked_instruments WHERE status='TRACKING'"):
                reasons.setdefault(t["symbol"], []).append(f"user: {t['reason']}")
            for p in _rows(conn, "SELECT symbol FROM positions WHERE quantity<>0"):
                reasons.setdefault(p["symbol"], []).append("open_position")
            for sym, rs in (st.get("pool") or {}).items():
                reasons.setdefault(sym, []).extend(rs)
            for sym, kinds in pending_symbols(conn).items():
                reasons.setdefault(sym, []).extend(f"trigger_{k.lower()}" for k in kinds)
            # Deduplicate repeated reason/trigger tokens while preserving order.
            reasons = {sym: list(dict.fromkeys(rs)) for sym, rs in reasons.items()}
            decisions = [{"symbol": d["symbol"], "horizon": d["horizon"], "outcome": d["status"], "decided_at": d["decided_at"],
                          "reasons": _json(d["reasons"]) or [], "evidence": _json(d["evidence"])}
                         for d in _rows(conn, "SELECT * FROM shortlist_outcomes ORDER BY decided_at DESC, rowid DESC LIMIT 30")]
            blocked = list(st.get("blocked") or [])
            seen = {(b["symbol"], b["horizon"]) for b in blocked}
            blocked += [{"symbol": d["symbol"], "horizon": d["horizon"], "reasons": d["reasons"]}
                        for d in decisions if d["outcome"] == "BLOCKED" and (d["symbol"], d["horizon"]) not in seen]
            due = [{"symbol": t["symbol"], "kind": t["kind"]} for t in _rows(
                conn, "SELECT symbol,kind FROM shortlist_triggers WHERE state='NEW' ORDER BY materiality DESC, detected_at LIMIT 20")]
            ai = ResearchDispatcher.usage_today(None, conn, now=int(now)) if _rows(conn, "SELECT 1 FROM sqlite_master WHERE name='research_ai_requests'") else {}
            has_sr = bool(_rows(conn, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shortlist_research'"))
            oldest_age = oldest_queued_age_s(conn, int(now)) if has_sr else None
            expired_row = _rows(conn, "SELECT COUNT(*) AS n FROM shortlist_research WHERE state='EXPIRED_UNRUN'") if has_sr else []
            expired_unrun = int(expired_row[0]["n"]) if expired_row else 0
            mon = monitoring(store, conn, settings, now)
            current_ai = None if mon["state"] == "EMERGENCY_STOP" else ai_current(conn, research_service)
            q_health = (
                queue_health(conn, settings=settings, now=int(now), active_workers=1 if current_ai else 0)
                if has_sr else {}
            )
        sp = st.get("speed") or {}
        enough = (sp.get("samples") or 0) >= 3  # measured speed only once there are 3 samples
        speed = {k: sp.get(k) if enough else None for k in ("instruments_per_s", "reviews_per_h", "eta_s")}
        pipe = dict(st.get("pipeline") or {})
        if "scan_status" not in pipe:
            stage = pipe.get("stage") or ""
            s1 = st.get("stage1") or {}
            if stage in ("FAILED", "ERROR", "INTERRUPTED"):
                pipe["scan_status"] = "FAILED"
            elif stage in ("RUNNING", "STAGE1"):
                pipe["scan_status"] = "RUNNING"
            elif s1.get("universe") and (s1.get("scanned") or 0) >= s1["universe"] and not (s1.get("remaining") or 0):
                pipe["scan_status"] = "PARTIAL" if st.get("delays") else "COMPLETED"
            elif (s1.get("scanned") or 0) > 0:
                pipe["scan_status"] = "PARTIAL"
            else:
                pipe["scan_status"] = "QUEUED"
        ms = market.status(load_market_settings(store))
        upstox = {"websocket": ms.get("websocket"), "rate_limit_count": ms.get("rate_limit_count"),
                  "retry_after_seconds": ms.get("retry_after_seconds"),
                  **{k: ms.get(k) for k in ("token_status", "auth_type", "market_data", "last_rest_quote_at",
                                            "last_tick", "api_latency_ms", "segments") if k in ms},
                  **{f"reads_{b['window_seconds']}s": f"{b['used']}/{b['limit']}" for b in ms.get("read_budget") or []}}
        nxt = st.get("next") or {}
        return {
            "pipeline": pipe, "stage1": st.get("stage1") or {}, "data": st.get("data") or {},
            "shortlist": by_h,
            "tracked": {"count": len(reasons), "items": [{"symbol": s, "reasons": r} for s, r in sorted(reasons.items())]},
            "ai": {
                "current": current_ai,
                "oldest_queued_age_s": oldest_age,
                "expired_unrun": expired_unrun,
                **{k: q_health[k] for k in (
                    "queued", "dispatched", "done_today", "failed_today", "dropped_today",
                    "completion_rate", "failure_rate", "active_workers", "ai_daily_cap",
                    "ai_daily_cap_source", "ai_used_today", "ai_reserves", "budget_free_for_ordinary",
                    "dispatch_blocked_reason",
                ) if k in q_health},
            },
            "decisions": decisions,
            "next": {"reassessment_at": nxt.get("reassessment_at"), "window_at": nxt.get("window_at"), "due": due},
            "last_ok": st.get("last_ok") or {}, "speed": speed,
            "usage": {"upstox": upstox, "ai": ai, "resources": st.get("resources") or {}},
            "delays": st.get("delays") or [], "blocked": blocked, "monitoring": mon}

    @router.get("/coverage")
    def coverage(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return {"horizon_coverage": shortlist_store.latest_horizon_coverage(conn)}

    @router.get("/settings")
    def get_settings(request: Request):
        localhost_settings(request)
        return load_settings(current_store()).model_dump()

    @router.put("/settings")
    def put_settings(body: ShortlistSettings, request: Request):  # pydantic rejects bad sizes with 422
        localhost_settings(request)
        store = current_store()
        save_settings(store, body)
        store.audit("shortlist_settings_updated", body.model_dump())
        return body.model_dump()

    @router.post("/wake")
    def wake(request: Request):
        localhost_settings(request)
        s = load_settings(current_store())
        if not (s.enabled and s.on_demand):
            return {"accepted": False, "reason": "disabled"}
        ok = bool(pipeline.wake("on_demand"))
        return {"accepted": ok, "reason": "woken" if ok else "rate_limited"}

    @router.get("/gaps")
    def gaps():
        with current_store().connect() as conn:
            return {"gaps": _rows(conn, "SELECT * FROM shortlist_gaps ORDER BY from_at DESC LIMIT 100")}

    @router.get("/candidates/{symbol}")
    def candidate(symbol: str):
        sym = symbol.strip().upper()
        if not sym or len(sym) > 50:
            raise HTTPException(422, "Invalid symbol")
        with current_store().connect() as conn:
            dossiers = {r["horizon"]: r for r in shortlist_store.published(conn)["rows"] if r["symbol"] == sym}
            research = _rows(conn, "SELECT * FROM shortlist_research WHERE symbol=? ORDER BY id DESC LIMIT 20", (sym,))
            for r in research:
                r["outcome"] = _json(r["outcome"])
            outcomes = [{**o, "reasons": _json(o["reasons"]), "evidence": _json(o["evidence"])} for o in _rows(
                conn, "SELECT * FROM shortlist_outcomes WHERE symbol=? ORDER BY decided_at DESC LIMIT 20", (sym,))]
            triggers = _rows(conn, "SELECT * FROM shortlist_triggers WHERE symbol=? ORDER BY detected_at DESC LIMIT 20", (sym,))
        return {"symbol": sym, "dossiers": dossiers, "research": research, "outcomes": outcomes, "triggers": triggers}

    return router
