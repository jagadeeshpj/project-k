"""Persisted workstation events with safe user-facing messages and native alerts."""

import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
from time import time

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

SCHEMA = """
CREATE TABLE IF NOT EXISTS workstation_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT REFERENCES trading_sessions(id),
    created INTEGER NOT NULL, severity INTEGER NOT NULL, type TEXT NOT NULL, category TEXT NOT NULL,
    message TEXT NOT NULL, metadata TEXT NOT NULL, dedupe TEXT UNIQUE, read_at INTEGER
);
CREATE INDEX IF NOT EXISTS workstation_events_session ON workstation_events(session_id,id);
CREATE INDEX IF NOT EXISTS workstation_events_unread ON workstation_events(read_at,severity,id);
CREATE TABLE IF NOT EXISTS desktop_deliveries (
    event_id INTEGER PRIMARY KEY REFERENCES workstation_events(id) ON DELETE CASCADE,
    category TEXT NOT NULL, attempted INTEGER NOT NULL, status TEXT NOT NULL
);
"""

CATEGORIES = {"market", "filters", "agents", "opportunities", "rejections", "providers", "trades", "positions", "pnl", "risk", "system", "sessions", "research"}
DESKTOP = {"OPPORTUNITY_DISCOVERED", "PAPER_ORDER_FILLED", "STOP_LOSS_TRIGGERED", "TARGET_TRIGGERED", "CONNECTION_LOST",
           "AI_UNAVAILABLE", "RISK_WARNING", "SESSION_ENDING", "SESSION_COMPLETED", "PNL_ALERT", "IPO_DISCOVERED"}
SECRET = re.compile(r"(?:AIza[a-zA-Z0-9_-]{20,}|sk-[a-zA-Z0-9_-]{12,}|gsk_[a-zA-Z0-9_-]{12,}|\bBearer\s+[\w.\-]{8,}|\b[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,})", re.I)
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &.:_/@-]{0,159}\Z")


class NotificationSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    muted: set[str] = Field(default_factory=set, max_length=13)
    minimum_severity: int = Field(0, ge=0, le=3)
    desktop: bool = False
    sound: bool = False
    do_not_disturb: bool = False
    frequency_seconds: int = Field(60, ge=10, le=900)
    pnl_alert_rupees: int = Field(250, ge=1, le=10000)


def notification_settings(conn):
    row = conn.execute("SELECT value FROM settings WHERE key='notification_settings'").fetchone()
    return NotificationSettings.model_validate_json(row[0]) if row else NotificationSettings()


def redacted(value):
    return SECRET.sub("[redacted]", str(value or ""))


def label(value, default="—"):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value) or SECRET.search(value):
        return default
    return value


def publish(conn, kind, category, severity, message, metadata=None, *, session=None, dedupe=None, quiet=None):
    # quiet: seconds during which an identical (type, message) event is not repeated, so a failing loop cannot flood the feed
    if quiet and conn.execute("SELECT 1 FROM workstation_events WHERE type=? AND message=? AND created>? LIMIT 1",
                              (kind, redacted(message)[:500], int((time() - quiet) * 1000))).fetchone():
        return
    conn.execute("""INSERT OR IGNORE INTO workstation_events(session_id,created,severity,type,category,message,metadata,dedupe)
                    VALUES(?,?,?,?,?,?,?,?)""", (session, int(time() * 1000), severity, kind, category, redacted(message)[:500],
                                                 json.dumps(metadata or {}, ensure_ascii=False), dedupe))


def project_audit(conn, name, detail, audit_id):
    mapped = {"session_started", "session_end", "session_reconciled", "market_batch_scanned", "market_scan_error",
              "candidate_discovered", "candidate_evidence", "agent_review_requested", "agent_review_completed", "agent_review_failed",
              "consensus_completed", "opportunity_expired", "risk_rejected", "pre_ai_cost_wait", "paper_order_filled", "emergency_stop",
              "engine_error", "protection_worker_error"}
    if name not in mapped:
        return
    session = detail.get("session_id") or (detail.get("id") if name.startswith("session_") else None)
    if not session:
        active = conn.execute("SELECT id FROM trading_sessions WHERE state IN ('ACTIVE','PAUSED','ENDING')").fetchone()
        session = active[0] if active else None
    symbol = label(detail.get("symbol"))
    role = label(detail.get("agent"), "Analyst")
    suffix = str(audit_id)
    meta = {"symbol": symbol} if symbol != "—" else {}
    order_id = detail.get("id")
    if name == "paper_order_filled" and isinstance(order_id, int):
        qty, price = detail["quantity"], detail["price"]
        side = "buy" if detail["side"] == "BUY" else "sell"
        meta.update(order_id=order_id, quantity=qty, amount_paise=round(price * qty * 100), side=side, remaining=detail["remaining"])
        publish(conn, "PAPER_ORDER_CREATED", "trades", 0, f"Paper {side} intent recorded for {symbol}.", meta,
                session=session, dedupe="intent:" + str(order_id))
        publish(conn, "PAPER_ORDER_FILLED", "trades", 1, f"Paper {side} filled for {qty} × {symbol} at ₹{price:,.2f}.", meta,
                session=session, dedupe="fill:" + str(order_id))
        publish(conn, "POSITION_UPDATED", "positions", 0, f"Paper position updated for {symbol}.", meta,
                session=session, dedupe="position:" + str(order_id))
        if detail.get("trigger") in {"stop", "target"}:
            stop = detail["trigger"] == "stop"
            publish(conn, "STOP_LOSS_TRIGGERED" if stop else "TARGET_TRIGGERED", "risk" if stop else "positions",
                    2 if stop else 1, f"{'Stop loss' if stop else 'Target'} triggered for {symbol}; paper exit filled.", meta,
                    session=session, dedupe="trigger:" + str(order_id))
        return
    if name == "market_batch_scanned":
        scanned, eligible = detail["scanned"], detail["eligible"]
        publish(conn, "MARKET_SCAN", "market", 0, f"Scanned {scanned:,} of {eligible:,} eligible instruments.",
                {key: detail[key] for key in ("scanned", "eligible", "coverage", "attempted", "cycle")}, session=session, dedupe="scan:" + suffix)
        if detail["filters"]:
            common = next(iter(detail["filters"]))
            publish(conn, "FILTER_APPLIED", "filters", 0, f"{sum(detail['filters'].values()):,} instruments filtered. Most frequent reason: {common}.",
                    detail["filters"], session=session, dedupe="filters:" + suffix)
        return
    if name == "consensus_completed":
        approved = detail.get("decision") == "BUY"
        meta.update(decision_id=detail.get("decision_id"), approved=approved, valid_responses=detail.get("valid_responses"))
        kind = "AGENT_COMPLETED" if approved else "OPPORTUNITY_REJECTED"
        summary = redacted(detail.get("reason"))[:240]
        msg = (f"Five analysts approved {symbol}. Independent risk checks still apply." if approved else
               f"{symbol} · {summary}" if summary else f"{symbol} did not receive all mandatory approvals.")
        publish(conn, kind, "opportunities" if approved else "rejections", 1 if approved else 0, msg, meta, session=session, dedupe="audit:" + suffix)
        return
    if name in {"agent_review_requested", "agent_review_completed", "agent_review_failed"}:
        started, failed = name == "agent_review_requested", name == "agent_review_failed"
        kind = "AGENT_STARTED" if started else "AGENT_FAILED" if failed else "AGENT_COMPLETED"
        outcome = label(detail.get("vote"), "Incomplete")
        meta.update(agent=role, outcome=outcome)
        if isinstance(detail.get("latency_ms"), int):
            meta["latency_ms"] = detail["latency_ms"]
        if detail.get("provider") and detail.get("model"):
            meta.update(provider=label(detail["provider"]), model=label(detail["model"]))
        msg = (f"{role} started reviewing {symbol}." if started else f"{role} could not complete the review of {symbol}."
               if failed else f"{role} reviewed {symbol} and returned {outcome}.")
        if failed and detail.get("reason"):
            msg += " " + redacted(detail["reason"])[:240]
        publish(conn, kind, "agents", 1 if failed else 0, msg, meta, session=session, dedupe="audit:" + suffix)
        return
    templates = {
        "session_started": ("SESSION_STARTED", "sessions", 1, "Trading session started."),
        "session_end": ("SESSION_ENDING", "sessions", 2, "Session ending. New research and entries are closed."),
        "session_reconciled": ("SESSION_COMPLETED", "sessions", 1, "Trading session completed and the paper ledger was reconciled."),
        "market_scan_started": ("MARKET_SCAN", "market", 0, "Market scanning started."),
        "market_scan_error": ("QUOTA_EXHAUSTED" if detail.get("rate_limited") else "RISK_WARNING", "system", 2,
                              "Upstox rate limit reached. Scanning will resume after the cooldown." if detail.get("rate_limited")
                              else "A market quote batch could not be checked."),
        "candidate_discovered": ("OPPORTUNITY_DISCOVERED", "opportunities", 1, f"{symbol} entered the research shortlist."),
        "candidate_evidence": ("EVIDENCE_UPDATED", "agents", 0, f"Main Brain checked available evidence for {symbol}."),
        "opportunity_expired": ("OPPORTUNITY_REJECTED", "rejections", 1, f"The research window expired for {symbol}."),
        "pre_ai_cost_wait": ("OPPORTUNITY_REJECTED", "rejections", 0, f"{symbol} kept in cash before AI review. " + redacted(detail.get("reason"))[:220]),
        "risk_rejected": ("RISK_WARNING", "risk", 2, f"Risk Guardian blocked an entry for {symbol}. " + redacted(detail.get("reason"))[:220]),
        "emergency_stop": ("RISK_WARNING", "risk", 3 if detail.get("active") else 1,
                           "Emergency stop is active. New entries are disabled." if detail.get("active") else "Emergency stop was cleared."),
        "engine_error": ("RISK_WARNING", "system", 2, "Research paused after a backend error."),
        "protection_worker_error": ("RISK_WARNING", "risk", 3, "The position protection worker could not complete a check."),
    }
    if name in templates:
        kind, category, severity, msg = templates[name]
        publish(conn, kind, category, severity, msg, meta, session=session, dedupe="audit:" + suffix)


def messages(store, *, after=None, before=None, severity=0, category=None, limit=80):
    where = ["severity>=?"]
    values = [severity]
    if after is not None:
        where.append("id>?")
        values.append(after)
    if before is not None:
        where.append("id<?")
        values.append(before)
    if category:
        where.append("category=?")
        values.append(category)
    with store.connect() as conn:
        rows = conn.execute(f"SELECT * FROM workstation_events WHERE {' AND '.join(where)} ORDER BY id {'ASC' if after is not None else 'DESC'} LIMIT ?",
                            (*values, limit))
        events = [{**dict(row), "metadata": json.loads(row["metadata"])} for row in rows]
        unread = conn.execute("SELECT COUNT(*) FROM workstation_events WHERE read_at IS NULL").fetchone()[0]
        attention = conn.execute("""SELECT COUNT(*) FROM workstation_events
            WHERE read_at IS NULL AND severity>=1 AND
            (session_id=(SELECT id FROM trading_sessions WHERE state IN ('ACTIVE','PAUSED','ENDING'))
             OR (session_id IS NULL AND created>=(unixepoch()-86400)*1000))""").fetchone()[0]
    return {"events": events, "unread": unread, "attention_unread": attention}


def native_alert(message, sound):
    if os.name != "nt":
        return False
    script = Path(__file__).resolve().parent.parent / "scripts" / "show-nexus-alert.ps1"
    try:
        payload = json.dumps({"message": message, "sound": sound}, ensure_ascii=True)
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                                input=payload, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def deliver_one(store, deliver=native_alert):
    now = int(time())
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        config = notification_settings(conn)
        if not config.desktop or config.do_not_disturb:
            return
        rows = conn.execute("""SELECT e.* FROM workstation_events e LEFT JOIN desktop_deliveries d ON d.event_id=e.id
            WHERE d.event_id IS NULL AND e.created>=? AND e.severity>=? ORDER BY e.severity DESC,e.id DESC LIMIT 80""",
                            ((now - 90) * 1000, config.minimum_severity)).fetchall()
        for row in rows:
            if row["category"] in config.muted or row["type"] not in DESKTOP:
                continue
            last = conn.execute("SELECT MAX(attempted) FROM desktop_deliveries WHERE category=?", (row["category"],)).fetchone()[0]
            if last and now - last < (10 if row["severity"] == 3 else config.frequency_seconds):
                conn.execute("INSERT INTO desktop_deliveries VALUES(?,?,?,'GROUPED')", (row["id"], row["category"], now))
                continue
            conn.execute("INSERT INTO desktop_deliveries VALUES(?,?,?,'CLAIMED')", (row["id"], row["category"], now))
            chosen = row
            break
        else:
            return
    result = deliver(chosen["message"], config.sound)
    with store.connect() as conn:
        conn.execute("UPDATE desktop_deliveries SET status=? WHERE event_id=?", ("SUBMITTED" if result else "FAILED", chosen["id"]))


async def desktop_worker(store, shutdown):
    while not shutdown.is_set():
        await run_in_threadpool(deliver_one, store)
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=3)
        except TimeoutError:
            pass
