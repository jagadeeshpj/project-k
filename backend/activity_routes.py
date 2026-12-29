"""Local activity stream, reporting and workstation notification controls."""

import asyncio
import csv
from datetime import date
import io
from backend.execution_trace import timeline
import json
from statistics import fmean
from time import time

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field

from backend.activity import CATEGORIES, NotificationSettings, label, messages, native_alert, notification_settings, publish, redacted
from backend.core import snapshot
from backend.lifecycle import active_session, entry_cutoff, paise
from backend.market_intelligence import scan_view
from backend.portfolio_tools import journal, performance
from backend.upstox_routes import localhost_settings


AGENTS = ("Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review", "Main Brain", "Risk Guardian")


def drawdown(samples):
    if len(samples) < 2:
        return None
    peak = samples[0]
    worst = 0
    for value in samples:
        peak = max(peak, value)
        worst = max(worst, peak - value)
    return worst


def latency_summary(values):
    samples = sorted(value for value in values if value is not None and value >= 0)
    if not samples:
        return {"count": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
    return {"count": len(samples), "p50_ms": round(samples[(len(samples) * 50 - 1) // 100]),
            "p95_ms": round(samples[(len(samples) * 95 - 1) // 100]), "max_ms": round(samples[-1])}


def session_analytics(conn, session):
    day = date.fromisoformat(session["trading_day"])
    identifier = session["id"]
    entries = [row for row in journal(conn, day, day) if row["session_id"] == identifier]
    outcomes = performance(entries)
    durations = [float(row["holding_duration_minutes"]) for row in entries if row["holding_duration_minutes"] is not None]
    outcomes["average_holding_minutes"] = round(fmean(durations), 2) if durations else None
    specialists = [row[0] for row in conn.execute("""SELECT a.latency_ms FROM ai_router_attempts a JOIN research_tasks r ON a.work=r.id
                                                WHERE r.session_id=? AND a.status='VALID' AND a.latency_ms IS NOT NULL""", (identifier,))]
    reviews = [dict(row) for row in conn.execute("""SELECT o.discovered,o.started,o.completed,d.reports
                FROM opportunity_records o LEFT JOIN research_decisions r ON r.candidate=o.id
                LEFT JOIN decisions d ON r.decision_id=d.id WHERE o.session_id=?""", (identifier,))]
    complete = sum(sum(report.get("verdict") != "INCOMPLETE" for report in json.loads(row["reports"])) == 5
                   for row in reviews if row["reports"])
    failed = sum(bool(row["completed"] and not row["reports"]) for row in reviews)
    recorded = sum(bool(row["reports"]) for row in reviews)
    return {"paper_fill_analytics": outcomes, "complete_reviews": complete, "incomplete_reviews": recorded - complete,
            "terminal_without_review": failed, "specialist_latency": latency_summary(specialists),
            "candidate_latency": latency_summary((row["completed"] - row["discovered"]) * 1000 for row in reviews
                                                 if row["started"] is not None and row["completed"] is not None),
            "average_specialist_ms": round(fmean(specialists), 1) if specialists else None}


def session_report(conn, identifier, *, detailed=True, scan=None):
    session = conn.execute("SELECT * FROM trading_sessions WHERE id=?", (identifier,)).fetchone()
    if not session:
        return None
    scan = scan if scan is not None else scan_view(conn, identifier)
    discovered = conn.execute("SELECT COUNT(*) FROM opportunity_records WHERE session_id=?", (identifier,)).fetchone()[0]
    states = dict(conn.execute("SELECT state,COUNT(*) FROM opportunity_records WHERE session_id=? GROUP BY state", (identifier,)))
    reasons = dict(conn.execute("SELECT reason,COUNT(*) FROM opportunity_records WHERE session_id=? AND state IN ('EXPIRED','REJECTED') AND reason IS NOT NULL GROUP BY reason", (identifier,)))
    paper = conn.execute("""SELECT COUNT(*),COALESCE(SUM(CASE WHEN side='BUY' THEN 1 END),0),
        COALESCE(SUM(CASE WHEN side='SELL' THEN 1 END),0),COALESCE(SUM(realized_paise),0),COALESCE(SUM(fee_paise),0)
        FROM orders WHERE session_id=? AND status='FILLED'""", (identifier,)).fetchone()
    usage = conn.execute("""SELECT COUNT(*),SUM(input_tokens),SUM(output_tokens),
                     COALESCE(SUM(COALESCE(estimated_microusd,reserved_microusd)),0),
                     COUNT(CASE WHEN dispatched_at IS NOT NULL OR state IN ('COMPLETED','USAGE_NOT_REPORTED','INVALID_RESPONSE') THEN 1 END),
                     COUNT(CASE WHEN state IN ('COMPLETED','USAGE_NOT_REPORTED') THEN 1 END) FROM ai_requests WHERE session_id=?""",
                         (identifier,)).fetchone()
    samples = [row[0] for row in conn.execute("SELECT equity_paise FROM session_equity_samples WHERE session_id=? ORDER BY stamp", (identifier,))]
    routes = [dict(row) for row in conn.execute("""SELECT a.agent,a.provider,a.model,a.status,COUNT(*) AS requests FROM ai_router_attempts a
        JOIN research_tasks r ON a.work=r.id OR a.work=r.id||':clarification' WHERE r.session_id=?
        GROUP BY a.agent,a.provider,a.model,a.status ORDER BY a.agent,a.provider,a.model""", (identifier,))]
    for attempt in routes:
        attempt["model"] = label(attempt["model"])
    switches = [row[0] for row in conn.execute("SELECT message FROM workstation_events WHERE session_id=? AND type='PROVIDER_SWITCHED' ORDER BY id", (identifier,))]
    closed = conn.execute("""SELECT COUNT(*) FROM workstation_events WHERE session_id=? AND type='POSITION_UPDATED'
                             AND json_extract(metadata,'$.side')='sell' AND json_extract(metadata,'$.remaining')=0""", (identifier,)).fetchone()[0]
    failures = dict(conn.execute("""SELECT type,COUNT(*) FROM workstation_events WHERE session_id=? AND
                                 type IN ('AI_UNAVAILABLE','CONNECTION_LOST','QUOTA_EXHAUSTED','RISK_WARNING') GROUP BY type""", (identifier,)))
    # A later rise is descriptive. Only a candidate recorded as eligible before that observation can be flagged for research.
    observations = [dict(row) for row in conn.execute("""SELECT o.symbol,o.state,o.reason,o.reference_paise,m.quote FROM opportunity_records o
        JOIN market_observations m ON m.session_id=o.session_id AND m.symbol=o.symbol
        WHERE o.session_id=? AND o.state IN ('REJECTED','EXPIRED','APPROVED','VALIDATED') AND o.reference_paise>0
        AND o.completed+900<=m.retrieved AND m.quote IS NOT NULL ORDER BY o.completed DESC LIMIT 30""", (identifier,))]
    followup = []
    for row in observations:
        observed = json.loads(row.pop("quote"))
        row["later_move_pct"] = round((paise(observed["price"]) / row["reference_paise"] - 1) * 100, 2)
        row["qualified_before_expiry"] = row["state"] == "VALIDATED"
        followup.append(row)
    opening = json.loads(session["opening"])
    closing = json.loads(session["summary"] or "{}")
    return {"id": identifier, "trading_day": session["trading_day"], "state": session["state"], "started": session["started"],
            "ended": session["ended"], "scan": scan, "discovered": discovered, "states": states, "rejection_reasons": reasons,
            "ai_reviewed": conn.execute("""SELECT COUNT(DISTINCT r.id) FROM research_tasks r JOIN ai_router_attempts a ON a.work=r.id
                                           WHERE r.session_id=? AND a.status='VALID'""", (identifier,)).fetchone()[0],
            "fills": paper[0], "buys": paper[1], "sells": paper[2], "closed_positions": closed,
            "starting_equity_paise": opening.get("equity_paise"), "last_sampled_equity_paise": samples[-1] if samples else None,
            "ending_cash_paise": closing.get("cash_paise"), "analytics": session_analytics(conn, session) if detailed else None,
            "realized_paise": paper[3], "fees_paise": paper[4],
            "drawdown_paise": drawdown(samples), "drawdown_samples": len(samples), "strategy": json.loads(session["settings"])["strategy"],
            "best_validated_strategy": None, "ai_calls": usage[0], "input_tokens": usage[1], "output_tokens": usage[2],
            "ai_dispatched": usage[4], "ai_responses": usage[5],
            "ai_validated": sum(item["requests"] for item in routes if item["status"] == "VALID"),
            "estimated_microusd": usage[3], "models": routes, "switches": switches, "failures": failures,
            "observed_after_review": followup, "suggestions": ["Review recorded quote failures and spreads before testing filter changes."]
            if failures or reasons else []}


def activity_state(store, engine, market):
    session = active_session(store)
    with store.connect() as conn:
        latest = conn.execute("SELECT id FROM trading_sessions ORDER BY started DESC,rowid DESC LIMIT 1").fetchone()
        identifier = session["id"] if session else latest[0] if latest else None
        scan = scan_view(conn, identifier)
        report = session_report(conn, identifier, detailed=False, scan=scan) if identifier else None
        tasks = [dict(row) for row in conn.execute("""SELECT o.id,o.symbol,o.state,o.rating,o.discovered,o.started,o.completed,
             o.expires,o.strategy,o.reason,o.market_at,o.evidence_at,d.decision_id FROM opportunity_records o
             LEFT JOIN research_decisions d ON d.candidate=o.id WHERE o.session_id=? ORDER BY o.discovered DESC LIMIT 25""", (identifier,))]
        endings = [dict(row) for row in conn.execute("SELECT id,trading_day,state FROM trading_sessions WHERE ended IS NOT NULL ORDER BY started DESC LIMIT 20")]
        prior = {row["agent"]: dict(row) for row in conn.execute("""SELECT a.agent,a.symbol,a.summary,a.disposition,a.stored_at
            FROM agent_memory a JOIN (SELECT agent,MAX(id) AS id FROM agent_memory WHERE session_id=? GROUP BY agent) latest ON latest.id=a.id""", (identifier,))}
        last_routes = {row["agent"]: {"provider": row["provider"], "model": label(row["model"])} for row in conn.execute("""
            SELECT a.agent,a.provider,a.model FROM ai_router_attempts a JOIN (
                SELECT b.agent,MAX(b.id) AS id FROM ai_router_attempts b JOIN research_tasks t ON t.id=b.work
                WHERE t.session_id=? AND b.status='VALID' GROUP BY b.agent
            ) latest ON latest.id=a.id""", (identifier,))}
        settings = notification_settings(conn)
        delivery = conn.execute("SELECT status FROM desktop_deliveries ORDER BY attempted DESC LIMIT 1").fetchone()
        managed = [row[0] for row in conn.execute("SELECT symbol FROM managed_positions")]
        eligible = scan["eligible"]
        with market.lock:
            subscribed = sorted(market.subscribed - {"NIFTY 50", "SENSEX", "BANK NIFTY", "INDIA VIX"})
            connection = market.connection
        if not eligible and market.catalog:
            scan["catalog_loaded"] = len(market.catalog)
    quotes, quote_status = market.quote_snapshot()
    portfolio = snapshot(store, quotes)
    invested = sum(item["cost_paise"] for item in portfolio["positions"])
    now = time()
    active = dict(engine.active)
    working = {agent: {"symbol": active.get(agent), "started": engine.active_since.get(agent),
                       "elapsed": int(now - engine.active_since[agent]) if agent in engine.active_since else None,
                       "route": engine.router.inflight.get(agent) if engine.router else None,
                       "last_route": last_routes.get(agent),
                       "last": {**prior[agent], "summary": redacted(prior[agent]["summary"])} if agent in prior else None}
               for agent in AGENTS}
    authorized = json.loads(session["settings"]) if session else {}
    return {"session": {"id": identifier, "state": "WIND_DOWN" if session["state"] == "ACTIVE" and now >= entry_cutoff(session)
                         else session["state"], "ends": session["ends"], "strategy": authorized["strategy"], "mode": authorized["mode"],
                         "entry_cutoff": entry_cutoff(session)}
            if session else {"id": identifier, "state": "IDLE", "ends": None},
            "now": now, "scan": scan, "report": report, "sessions": endings, "opportunities": tasks,
            "scan_count": scan["scanned"], "agents": working, "monitored": subscribed, "connection": connection,
            "market_data": quote_status, "cash_paise": paise(portfolio["cash"]), "open_positions": len(portfolio["positions"]),
            "invested_paise": invested, "unrealized_paise": paise(portfolio["market_value"]) - invested if portfolio["market_value"] is not None else None,
            "emergency_stop": portfolio["emergency_stop"], "providers": engine.providers.health,
            "protection": {"managed": len(managed), "waiting": sum(quotes.get(symbol, {}).get("source") != "LIVE" or
                           symbol in getattr(engine, "protection_waiting", ()) for symbol in managed), "heartbeat": engine.last_tick},
            "notifications": settings, "desktop_status": delivery[0] if delivery else None, "engine_error": engine.error,
            "admission": engine.admission}


async def activity_worker(store, market, shutdown):
    last_connection = None
    last_sample = 0
    while not shutdown.is_set():
        now = int(time())
        present = market.connection
        session = active_session(store)
        identifier = session["id"] if session else None
        with store.connect() as conn:
            if present != last_connection:
                if present == "CONNECTED" or last_connection == "CONNECTED" and present in {"RECONNECTING", "AUTH_FAILED"}:
                    restored = present == "CONNECTED"
                    publish(conn, "CONNECTION_RESTORED" if restored else "CONNECTION_LOST", "system", 1 if restored else 3,
                            "Upstox streaming connection established." if restored else "Upstox streaming connection lost. Fresh prices are required for execution.",
                            session=identifier)
            last_connection = present
            if session and now >= entry_cutoff(session) and now <= session["ends"]:
                publish(conn, "SESSION_ENDING", "sessions", 2, "Session wind-down began. New entries are closed.",
                        session=identifier, dedupe=f"winddown:{identifier}")
        if session and now - last_sample >= 15:
            last_sample = now
            portfolio = snapshot(store, market.quote_snapshot()[0])
            if portfolio["equity"] is not None:
                equity = paise(portfolio["equity"])
                with store.connect() as conn:
                    conn.execute("INSERT OR IGNORE INTO session_equity_samples VALUES(?,?,?)", (identifier, now, equity))
                    config = notification_settings(conn)
                    initial = json.loads(session["opening"]).get("equity_paise")
                    if initial is not None and abs(equity - initial) >= config.pnl_alert_rupees * 100:
                        up = equity > initial
                        publish(conn, "PNL_ALERT", "pnl", 1 if up else 2, f"Paper session equity is {'up' if up else 'down'} ₹{abs(equity-initial)/100:,.2f}.",
                                session=identifier, dedupe=f"pnl:{identifier}:{up}:{now//config.frequency_seconds}")
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=2)
        except TimeoutError:
            pass


class MarkRead(BaseModel):
    through: int = Field(ge=0)
    ids: list[int] = Field(default_factory=list, max_length=250)


def activity_router(current_store, engine, market, research=None):
    routes = APIRouter(prefix="/api/workstation")

    @routes.get("/state")
    def state(request: Request):
        localhost_settings(request)
        store = current_store()
        view = activity_state(store, engine, market)
        if research:
            research_state = research.status(store, include_leaders=False)
            view["research"] = {key: research_state.get(key) for key in
                                ("run", "counts", "current_task", "agents", "usage", "review_status", "active_jobs", "jobs")}
        return view

    @routes.get("/events")
    def events(request: Request, after: int | None = Query(None, ge=0), before: int | None = Query(None, ge=1),
               severity: int = Query(0, ge=0, le=3), category: str | None = None):
        localhost_settings(request)
        return messages(current_store(), after=after, before=before, severity=severity, category=category)

    @routes.websocket("/stream")
    async def stream(socket: WebSocket, after: int = 0):
        host = socket.headers.get("host")
        origin = socket.headers.get("origin")
        if socket.url.hostname not in {"localhost", "127.0.0.1", "::1"} or origin and origin not in {f"http://{host}", f"https://{host}"}:
            await socket.close(code=1008)
            return
        await socket.accept()
        try:
            while True:
                update = await run_in_threadpool(messages, current_store(), after=max(0, after))
                if update["events"]:
                    after = update["events"][-1]["id"]
                await socket.send_json(update)
                try:
                    await asyncio.wait_for(socket.receive_text(), timeout=2)
                except TimeoutError:
                    pass
        except WebSocketDisconnect:
            pass

    @routes.post("/read")
    def read(body: MarkRead, request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            if body.ids:
                conn.executemany("UPDATE workstation_events SET read_at=unixepoch() WHERE read_at IS NULL AND id=?", [(id,) for id in body.ids])
            else:
                conn.execute("UPDATE workstation_events SET read_at=unixepoch() WHERE read_at IS NULL AND id<=?", (body.through,))
        return {"saved": True}

    @routes.put("/notifications")
    def save(config: NotificationSettings, request: Request):
        localhost_settings(request)
        if not config.muted <= CATEGORIES:
            raise HTTPException(422, "Unknown notification category")
        store = current_store()
        with store.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
                         ("notification_settings", config.model_dump_json()))
            store.audit("notification_settings_updated", {
                "desktop": config.desktop,
                "sound": config.sound,
                "do_not_disturb": config.do_not_disturb,
                "muted": sorted(config.muted),
            }, conn, actor="user")
        return config

    @routes.post("/notifications/test")
    async def test(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            config = notification_settings(conn)
        if not config.desktop or config.do_not_disturb:
            raise HTTPException(409, "Enable desktop alerts and turn off Do not disturb first")
        if not await run_in_threadpool(native_alert, "This is a NEXUS PRO desktop alert test.", config.sound):
            raise HTTPException(503, "Windows could not display the test notification")
        return {"submitted": True}

    @routes.get("/report/{identifier}")
    def report(identifier: str, request: Request, format: str = "json"):
        localhost_settings(request)
        with current_store().connect() as conn:
            result = session_report(conn, identifier)
        if not result:
            raise HTTPException(404, "Unknown session")
        if format not in {"json", "csv"}:
            raise HTTPException(422, "Choose JSON or CSV")
        headers = {"Content-Disposition": f'attachment; filename="nexus-{identifier}.{format}"'}
        if format == "json":
            return Response(json.dumps(result, indent=2), media_type="application/json", headers=headers)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Metric", "Value"])
        for key, value in result.items():
            writer.writerow([key, json.dumps(value) if isinstance(value, (dict, list)) else value])
        return Response(output.getvalue(), media_type="text/csv", headers=headers)

    @routes.get("/decision/{identifier}")
    def decision(identifier: int, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            row = conn.execute("SELECT * FROM decisions WHERE id=?", (identifier,)).fetchone()
            if not row:
                raise HTTPException(404, "Decision unavailable")
            opportunity = conn.execute("""SELECT o.* FROM opportunity_records o JOIN research_decisions d ON d.candidate=o.id
                                          WHERE d.decision_id=?""", (identifier,)).fetchone()
            order = conn.execute("""SELECT o.*,p.stop_paise/100.0 AS stop,p.target_paise/100.0 AS target
                FROM orders o JOIN execution_intents i ON i.order_id=o.id JOIN research_decisions r ON r.candidate=i.id
                LEFT JOIN paper_entry_policies p ON p.order_id=o.id WHERE r.decision_id=?""", (identifier,)).fetchone()
            model_choices = [dict(item) for item in conn.execute("SELECT agent,provider,model FROM ai_router_attempts WHERE work=? AND status='VALID'",
                                                                (opportunity["id"] if opportunity else None,))]
            price_trace = timeline(conn, opportunity["id"]) if opportunity else []
            task = conn.execute("SELECT payload FROM research_tasks WHERE id=?", (opportunity["id"],)).fetchone() if opportunity else None
        data = dict(row)
        data["reports"] = [{"agent": label(item.get("agent")), "verdict": label(item.get("verdict")),
                            "rationale": redacted(item.get("rationale")), "source": redacted(item.get("source")),
                            "duration_ms": item.get("duration_ms"), "timing": item.get("timing", {}),
                            "objections": [redacted(value) for value in (item.get("objections") or [])]}
                           for item in json.loads(row["reports"])]
        data["opportunity"] = {**dict(opportunity), "evidence_links": json.loads(opportunity["evidence_links"])} if opportunity else None
        data["order"] = dict(order) if order else None
        data["price_trace"] = price_trace
        details = json.loads(task[0]) if task else {}
        fields = ("reason_code", "evidence_available", "evidence_missing", "queue_wait_ms", "evidence_fetch_ms", "evidence_validate_ms",
                  "specialist_wall_ms", "main_brain_ms", "risk_check_ms", "score_factors", "news_influence")
        data["candidate_details"] = {name: details[name] for name in fields if name in details}
        data["models"] = [{**model, "model": label(model["model"])} for model in model_choices]
        with market.lock:
            data["name"] = market.catalog.get(data["symbol"], {}).get("name")
        return data

    @routes.get("/fill/{order_id}")
    def fill(order_id: int, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            related = conn.execute("""SELECT d.decision_id FROM execution_intents i JOIN research_decisions d ON d.candidate=i.id
                                      WHERE i.order_id=?""", (order_id,)).fetchone()
            if not related:
                row = conn.execute("SELECT * FROM orders WHERE id=? AND status='FILLED'", (order_id,)).fetchone()
        if related:
            return decision(related["decision_id"], request)
        if not row:
            raise HTTPException(404, "Paper fill unavailable")
        with market.lock:
            name = market.catalog.get(row["symbol"], {}).get("name")
        return {"symbol": row["symbol"], "name": name, "created_at": row["created_at"], "order": dict(row),
                "reports": [], "models": [], "action": row["side"], "opportunity": None}

    return routes
