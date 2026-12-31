"""Durable trading sessions, research leases and bounded agent memory."""

from datetime import date, datetime, time as clock_time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
import logging
import re
from time import monotonic, time
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal

log = logging.getLogger("nexus.lifecycle")
INTEGRITY_CHECK_KEY = "last_integrity_check_at"
INTEGRITY_CHECK_MAX_AGE_S = 86400

IST = timezone(timedelta(hours=5, minutes=30))
LIVE_STATES = ("ACTIVE", "PAUSED", "ENDING")
UNIVERSE_SYMBOL = re.compile(r"(?:BSE:)?[A-Z0-9][A-Z0-9.&_-]{0,48}\Z")
PAPER_STRATEGY_VERSION = "verified-momentum@2.1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS trading_sessions (
  id TEXT PRIMARY KEY, trading_day TEXT NOT NULL, state TEXT NOT NULL,
  started INTEGER NOT NULL, ends INTEGER NOT NULL, market_close INTEGER NOT NULL,
  settings TEXT NOT NULL, opening TEXT NOT NULL, summary TEXT, ended INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_session ON trading_sessions((1))
  WHERE state IN ('ACTIVE','PAUSED','ENDING');
CREATE INDEX IF NOT EXISTS sessions_day ON trading_sessions(trading_day,started);
CREATE TABLE IF NOT EXISTS research_tasks (
  id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES trading_sessions(id), agent TEXT NOT NULL,
  symbol TEXT NOT NULL, type TEXT NOT NULL, priority INTEGER NOT NULL, created INTEGER NOT NULL,
  expires INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL,
  lease_until INTEGER, lease_owner TEXT, evidence_version TEXT NOT NULL, payload TEXT NOT NULL,
  output_id INTEGER, idempotency_key TEXT UNIQUE NOT NULL, available_at INTEGER NOT NULL, error TEXT
);
CREATE INDEX IF NOT EXISTS tasks_claim ON research_tasks(session_id,state,priority,available_at);
CREATE TABLE IF NOT EXISTS worker_checkpoints (
  worker TEXT PRIMARY KEY, checked_at INTEGER NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_memory (
  id INTEGER PRIMARY KEY, session_id TEXT REFERENCES trading_sessions(id), decision_id INTEGER,
  agent TEXT NOT NULL, symbol TEXT NOT NULL, stored_at INTEGER NOT NULL, summary TEXT NOT NULL,
  evidence_version TEXT, disposition TEXT NOT NULL, UNIQUE(decision_id,agent)
);
CREATE INDEX IF NOT EXISTS memory_symbol ON agent_memory(symbol,agent,stored_at);
CREATE VIRTUAL TABLE IF NOT EXISTS agent_memory_fts USING fts5(symbol,agent,summary);
CREATE TABLE IF NOT EXISTS research_cache (
  key TEXT PRIMARY KEY, expires INTEGER NOT NULL, body TEXT NOT NULL, hits INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS research_cache_usage (
  result TEXT PRIMARY KEY, total INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS historical_candle_cache (
  key TEXT PRIMARY KEY, retrieved INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_requests (
  id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES trading_sessions(id), agent TEXT NOT NULL,
  symbol TEXT NOT NULL, provider TEXT NOT NULL, day TEXT NOT NULL, state TEXT NOT NULL,
  input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, reasoning_tokens INTEGER,
  reserved_microusd INTEGER NOT NULL, estimated_microusd INTEGER, latency_ms INTEGER,
  started INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ai_requests_budget ON ai_requests(day,session_id);
CREATE TABLE IF NOT EXISTS ai_router_circuits (
  provider TEXT NOT NULL, model TEXT NOT NULL, failures INTEGER NOT NULL,
  blocked_until INTEGER NOT NULL, message TEXT NOT NULL, PRIMARY KEY(provider,model)
);
CREATE TABLE IF NOT EXISTS ai_router_attempts (
  id INTEGER PRIMARY KEY, created INTEGER NOT NULL, day TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
  agent TEXT NOT NULL, work TEXT, status TEXT NOT NULL, reason TEXT, latency_ms INTEGER
);
CREATE INDEX IF NOT EXISTS router_attempt_provider ON ai_router_attempts(provider,model,day);
CREATE INDEX IF NOT EXISTS router_attempt_created ON ai_router_attempts(created);
CREATE TABLE IF NOT EXISTS research_decisions (
  candidate TEXT PRIMARY KEY, decision_id INTEGER NOT NULL REFERENCES decisions(id)
);
CREATE TABLE IF NOT EXISTS execution_intents (
  id TEXT PRIMARY KEY, session_id TEXT REFERENCES trading_sessions(id), symbol TEXT NOT NULL,
  side TEXT NOT NULL, quantity INTEGER NOT NULL, price_paise INTEGER NOT NULL, created INTEGER NOT NULL,
  state TEXT NOT NULL, order_id INTEGER REFERENCES orders(id)
);
CREATE TABLE IF NOT EXISTS trading_days (
  trading_day TEXT PRIMARY KEY, opened_at INTEGER NOT NULL, opening_cash_paise INTEGER NOT NULL,
  last_reconciled_at INTEGER, realized_paise INTEGER NOT NULL DEFAULT 0
);
"""


MAX_RESEARCH_QUEUE = 500


class SessionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duration: Literal["15", "30", "60", "120", "180", "custom", "manual", "market_close"] = "120"
    custom_minutes: int = Field(120, ge=15, le=720)
    winddown_minutes: int = Field(10, ge=0, le=30)
    mode: Literal["monitor", "paper"] = "monitor"
    strategy: Literal["verified-momentum"] = "verified-momentum"
    symbols: list[str] = Field(default_factory=list, max_length=100)
    capital_rupees: int | None = Field(5000, ge=100)
    max_daily_loss_rupees: int = Field(300, ge=1, le=2500)
    max_position_risk_rupees: int = Field(250, ge=1, le=250)
    ai_calls: int = Field(30, ge=0, le=5000)
    ai_paid_usd: Decimal = Field(Decimal("0"), ge=0, le=50, decimal_places=4)
    ai_daily_usd: Decimal = Field(Decimal("0"), ge=0, le=100, decimal_places=4)
    ai_monthly_usd: Decimal = Field(Decimal("0"), ge=0, le=500, decimal_places=4)
    end_policy: Literal["close_intraday", "retain_delivery", "manual_review", "monitor"] = "manual_review"
    manual_buy: bool = False
    manual_sell: bool = False
    strict_cash_hours: bool = False
    intraday_open: str | None = Field(None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")  # Legacy draft input.
    intraday_entry_end: str | None = Field(None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    intraday_square_off: str | None = Field(None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")

    @model_validator(mode="after")
    def validate_intraday_times(self):
        if self.intraday_entry_end and self.intraday_square_off and self.intraday_entry_end > self.intraday_square_off:
            raise ValueError("Intraday entry cutoff must be at or before square-off")
        return self


def paise(amount):
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def round_div(numerator, denominator):
    return (2 * numerator + denominator) // (2 * denominator)


def day_key(now=None):
    return datetime.fromtimestamp(time() if now is None else now, IST).date().isoformat()


def migration(conn):
    def add(table, name, datatype):
        if name not in {column["name"] for column in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {datatype}")
    add("positions", "cost_paise", "INTEGER")
    add("orders", "price_paise", "INTEGER")
    add("orders", "fee_paise", "INTEGER")
    add("orders", "realized_paise", "INTEGER")
    add("orders", "session_id", "TEXT REFERENCES trading_sessions(id)")
    add("orders", "trading_day", "TEXT")
    conn.execute("UPDATE positions SET cost_paise=ROUND(quantity*average_price*100) WHERE cost_paise IS NULL")
    conn.execute("""UPDATE orders SET price_paise=ROUND(price*100), fee_paise=ROUND(fee*100)
                    WHERE price_paise IS NULL""")
    if conn.execute("SELECT 1 FROM orders WHERE trading_day IS NULL AND status='FILLED' LIMIT 1").fetchone():
        lots = {}
        for order in conn.execute("""SELECT id,symbol,side,quantity,price_paise,fee_paise,created_at,trading_day
                                    FROM orders WHERE status='FILLED' ORDER BY id"""):
            units, basis = lots.get(order["symbol"], (0, 0))
            gross = order["quantity"] * order["price_paise"]
            realized = -order["fee_paise"]
            if order["side"] == "BUY":
                lots[order["symbol"]] = units + order["quantity"], basis + gross
            elif units >= order["quantity"] and units:
                leaving = round_div(basis * order["quantity"], units)
                realized += gross - leaving
                lots[order["symbol"]] = units - order["quantity"], basis - leaving
            else:
                realized = None
            if order["trading_day"] is None:
                try:
                    day = day_key(datetime.fromisoformat(order["created_at"]).timestamp())
                except (TypeError, ValueError):
                    continue
                conn.execute("UPDATE orders SET trading_day=?,realized_paise=? WHERE id=?", (day, realized, order["id"]))
    if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
        conn.execute("PRAGMA user_version=1")


def active(conn):
    return conn.execute("SELECT * FROM trading_sessions WHERE state IN ('ACTIVE','PAUSED','ENDING')").fetchone()


def active_session(store):
    with store.connect() as conn:
        row = active(conn)
    return dict(row) if row else None


def settings_of(row):
    return SessionSettings.model_validate_json(row["settings"])


def entry_cutoff(row):
    config = settings_of(row)
    cutoff = row["ends"] - config.winddown_minutes * 60
    if not guarded_intraday(config):
        return cutoff
    for deadline in (config.intraday_entry_end, config.intraday_square_off):
        if deadline:
            cutoff = min(cutoff, cash_clock(row, deadline))
    return cutoff


def liquidation_cutoff(row):
    config = settings_of(row)
    cutoff = row["ends"] - config.winddown_minutes * 60
    return min(cutoff, cash_clock(row, config.intraday_square_off)) if guarded_intraday(config) and config.intraday_square_off else cutoff


def guarded_intraday(config):
    return config.strict_cash_hours and config.mode == "paper" and config.end_policy == "close_intraday"


def cash_clock(row, hhmm):
    return int(datetime.combine(date.fromisoformat(row["trading_day"]), clock_time.fromisoformat(hhmm), IST).timestamp())


def minutes_for(config):
    return config.custom_minutes if config.duration == "custom" else (
        None if config.duration in {"manual", "market_close"} else int(config.duration))


def checkpoint(store, name, state, details=None):
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO worker_checkpoints VALUES(?,?,?,?)",
                     (name, int(time()), state, json.dumps(details or {})))


def reconcile(conn):
    from backend.paper_execution import pending_reserved_paise
    from backend.rotation import cash_reserved, ledger_issues

    cash = Decimal(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
    data = [dict(row) for row in conn.execute("SELECT symbol,quantity,cost_paise FROM positions ORDER BY symbol")]
    unresolved = conn.execute("SELECT COUNT(*) FROM orders WHERE status NOT IN ('FILLED','REJECTED','CANCELLED')").fetchone()[0]
    unresolved += conn.execute("SELECT COUNT(*) FROM execution_intents WHERE state NOT IN ('FILLED','REJECTED','CANCELLED')").fetchone()[0]
    inconsistent = conn.execute("""SELECT COUNT(*) FROM execution_intents i LEFT JOIN orders o ON o.id=i.order_id
        WHERE i.state='FILLED' AND (o.id IS NULL OR o.status<>'FILLED' OR i.symbol<>o.symbol OR i.side<>o.side
        OR i.quantity<>o.quantity OR i.price_paise<>o.price_paise)""").fetchone()[0]
    if inconsistent or cash < 0 or any(item["quantity"] <= 0 or item["cost_paise"] is None or item["cost_paise"] < 0 for item in data):
        unresolved += 1
    reserved = cash_reserved(conn) + pending_reserved_paise(conn)
    return {"cash_paise": paise(cash), "reserved_cash_paise": reserved, "positions": data,
            "unresolved": unresolved + ledger_issues(conn, paise(cash), reserved)}


def authorize(store, config, close_at, *, now=None, quotes=None):
    now = int(time()) if now is None else now
    minutes = minutes_for(config)
    ends = min(close_at, now + minutes * 60) if minutes is not None else close_at
    if ends <= now or (config.mode == "paper" and ends - config.winddown_minutes * 60 <= now):
        raise ValueError("The remaining market window is too short for this wind-down")
    if any(not UNIVERSE_SYMBOL.fullmatch(symbol) for symbol in config.symbols):
        raise ValueError("Instrument list contains an invalid symbol")
    identifier = str(uuid4())
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if active(conn):
            raise ValueError("End the active session before starting a new one")
        opening = reconcile(conn)
        if opening["unresolved"]:
            raise ValueError("Paper ledger reconciliation is blocked")
        if config.mode == "paper" and opening["cash_paise"] <= 0:
            raise ValueError("No paper cash is available")
        marks = []
        for position in opening["positions"]:
            tick = (quotes or {}).get(position["symbol"], {})
            if tick.get("source") == "LIVE":
                marks.append(paise(tick["price"]) * position["quantity"])
        if len(marks) == len(opening["positions"]):
            opening["equity_paise"] = opening["cash_paise"] + sum(marks)
        from backend.funnel_optimization import build_session_config_snapshot, reconcile_new_session_config

        config, reconciled_notes = reconcile_new_session_config(conn, config)
        snap = build_session_config_snapshot(conn, config)
        opening["config_snapshot"] = snap
        conn.execute("INSERT OR IGNORE INTO trading_days VALUES (?,?,?,?,0)",
                     (day_key(now), now, opening["cash_paise"], now))
        conn.execute("UPDATE trading_days SET last_reconciled_at=? WHERE trading_day=?", (now, day_key(now)))
        conn.execute("""INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening)
                         VALUES(?,?,'ACTIVE',?,?,?,?,?)""",
                     (identifier, day_key(now), now, ends, close_at, config.model_dump_json(), json.dumps(opening)))
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('shutdown_prepared','false')")
        conn.execute("DELETE FROM worker_checkpoints WHERE worker='shutdown'")
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('session_defaults',?)", (config.model_dump_json(),))
        store.audit("session_started", {"id": identifier, "mode": config.mode}, conn)
        store.audit("session_config_snapshot_recorded", {
            "session_id": identifier,
            "snapshot_hash": snap["snapshot_hash"],
            "authorized_horizons": snap["authorized_horizons"],
            "book_max_risk_rupees": snap["book_max_risk_rupees"],
            "reconciled_notes": reconciled_notes,
        }, conn)
    return identifier


def update_session_ai_calls(store, identifier: str, ai_calls: int, *, min_calls: int = 7, update_default: bool = True) -> dict:
    """Update ONLY ai_calls on an active/paused session (and optionally session_defaults) with audit."""
    calls = int(ai_calls)
    if calls < min_calls or calls > 5000:
        raise ValueError(f"ai_calls must be between {min_calls} and 5000")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = active(conn)
        if not row or row["id"] != identifier or row["state"] not in ("ACTIVE", "PAUSED"):
            raise ValueError("Session is not active or paused")
        current_cfg = settings_of(row)
        updated = current_cfg.model_copy(update={"ai_calls": calls})
        conn.execute("UPDATE trading_sessions SET settings=? WHERE id=?", (updated.model_dump_json(), identifier))
        if update_default:
            drow = conn.execute("SELECT value FROM settings WHERE key='session_defaults'").fetchone()
            if drow and drow[0]:
                try:
                    d_obj = json.loads(drow[0])
                    d_obj["ai_calls"] = calls
                    conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('session_defaults',?)", (json.dumps(d_obj),))
                except (ValueError, TypeError):
                    pass
        store.audit("session_budget_updated", {
            "session_id": identifier,
            "previous_ai_calls": current_cfg.ai_calls,
            "ai_calls": calls,
        }, conn)
    return {"id": identifier, "previous_ai_calls": current_cfg.ai_calls, "ai_calls": calls}


def transition(store, identifier, operation, extension=0, *, now=None):
    from backend.rotation import cancel_pending

    now = int(time()) if now is None else now
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = active(conn)
        if not row or row["id"] != identifier:
            raise ValueError("Session is no longer active")
        state, ends = row["state"], row["ends"]
        if operation == "pause" and state == "ACTIVE":
            state = "PAUSED"
        elif operation == "resume" and state == "PAUSED" and now < entry_cutoff(row):
            state = "ACTIVE"
        elif operation == "extend" and state in ("ACTIVE", "PAUSED") and now < entry_cutoff(row):
            ends = min(ends + extension * 60, row["market_close"])
            if ends <= row["ends"]:
                raise ValueError("Session already ends at the authorized market close")
        elif operation == "end":
            state, ends = "ENDING", min(ends, now)
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('shutdown_prepared','true')")
            conn.execute("DELETE FROM worker_checkpoints WHERE worker='shutdown'")
        else:
            raise ValueError("Action is unavailable for this session state")
        conn.execute("UPDATE trading_sessions SET state=?, ends=? WHERE id=?", (state, ends, identifier))
        if state in ("PAUSED", "ENDING"):
            cancel_pending(store, conn, now, "Trading authorization paused or ended", session_id=identifier)
        store.audit("session_" + operation, {"id": identifier, "state": state}, conn)


def prepare_idle_shutdown(store):
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT value FROM settings WHERE key='shutdown_prepared'").fetchone()
        if not current or current[0] != "true":
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('shutdown_prepared','true')")
            conn.execute("DELETE FROM worker_checkpoints WHERE worker='shutdown'")
            store.audit("shutdown_requested", {}, conn)


def guard_order_window(row, session_id, symbol, now):
    if not row or not session_id or row["id"] != session_id or row["state"] != "ACTIVE":
        raise ValueError("No active authorization for this paper order")
    config = settings_of(row)
    if now >= entry_cutoff(row) or now >= row["market_close"] or day_key(now) != row["trading_day"]:
        raise ValueError("The paper entry window has expired")
    if config.mode != "paper" or symbol is not None and config.symbols and symbol not in config.symbols:
        raise ValueError("The session does not authorize this instrument or mode")
    return config


def guard_manual_order(conn, row, symbol, side, now):
    config = guard_order_window(row, row["id"] if row else None, symbol, now)
    allowed = {"BUY": config.manual_buy, "SELL": config.manual_sell}
    if not allowed.get(side, False):
        raise ValueError("This side is disabled in the paper session authorization")
    paused = conn.execute("SELECT value FROM settings WHERE key='shutdown_prepared'").fetchone()
    if paused and paused[0] == "true":
        raise ValueError("Discretionary orders are locked for shutdown")


def guard_entry(conn, session_id, symbol, total, *, now=None, rotation_id=None):
    from backend.rotation import cash_reserved

    now = int(time()) if now is None else now
    row = active(conn)
    config = guard_order_window(row, session_id, symbol, now)
    costs = conn.execute("SELECT COALESCE(SUM(cost_paise),0) FROM positions").fetchone()[0]
    if config.capital_rupees is not None and costs + total + cash_reserved(conn, rotation_id) > config.capital_rupees * 100:
        raise ValueError("Session capital allocation reached")
    # the daily loss limit for every BUY is enforced by backend.daily_loss inside the paper fill


def intraday_positions_to_close(conn, session):
    if not session or settings_of(session).end_policy != "close_intraday":
        return set()
    return {row[0] for row in conn.execute("""SELECT m.symbol FROM managed_positions m
         JOIN paper_position_terms p ON p.symbol=m.symbol
         WHERE p.terms->>'product'='intraday'""")}


def expire_tasks(conn, now, session_id=None):
    conn.execute("""UPDATE research_tasks SET state='expired', lease_until=NULL,lease_owner=NULL
                    WHERE state IN ('queued','running') AND expires<=?""", (now,))
    if session_id:
        conn.execute("""UPDATE research_tasks SET state='cancelled',lease_until=NULL,lease_owner=NULL
                        WHERE session_id=? AND state IN ('queued','running')""", (session_id,))
    expired = conn.execute("""UPDATE opportunity_records SET state='EXPIRED',completed=?,reason='Research window closed'
                    WHERE state IN ('DISCOVERED','RESEARCHING','APPROVED','VALIDATED') AND id IN
                    (SELECT id FROM research_tasks WHERE state IN ('expired','cancelled')) RETURNING id,session_id,symbol""", (now,)).fetchall()
    if expired:
        from backend.activity import label, publish
        for item in expired:
            symbol = label(item["symbol"])
            publish(conn, "OPPORTUNITY_REJECTED", "rejections", 1, f"The research window expired for {symbol}.",
                    {"symbol": symbol}, session=item["session_id"], dedupe=f"expired:{item['id']}")


def finish_session(store, *, now=None):
    from backend.rotation import cancel_pending

    now = int(time()) if now is None else now
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cancel_pending(store, conn, now, "Authorization expired", expired=True)
        row = active(conn)
        if not row or now < row["ends"] and row["state"] != "ENDING":
            return None
        expire_tasks(conn, now, row["id"])
        cancel_pending(store, conn, now, "Trading authorization ended", session_id=row["id"])
        account = reconcile(conn)
        if account["unresolved"] or intraday_positions_to_close(conn, row):
            conn.execute("UPDATE trading_sessions SET state='ENDING' WHERE id=?", (row["id"],))
            return None
        settled = conn.execute("SELECT COUNT(*), COALESCE(SUM(realized_paise),0) FROM orders WHERE session_id=?",
                               (row["id"],)).fetchone()
        usage = conn.execute("SELECT COUNT(*),COALESCE(SUM(COALESCE(estimated_microusd,reserved_microusd)),0) FROM ai_requests WHERE session_id=?",
                             (row["id"],)).fetchone()
        outcomes = dict(conn.execute("SELECT disposition,COUNT(*) FROM agent_memory WHERE session_id=? AND agent='Main Brain' GROUP BY disposition", (row["id"],)))
        summary = {"fills": settled[0], "realized_paise": settled[1], "ai_calls": usage[0],
                   "ai_estimated_microusd": usage[1], "decisions": outcomes, **account}
        conn.execute("UPDATE trading_sessions SET state='ENDED', ended=?, summary=? WHERE id=?",
                     (now, json.dumps(summary), row["id"]))
        conn.execute("UPDATE trading_days SET last_reconciled_at=? WHERE trading_day=?", (now, row["trading_day"]))
        store.audit("session_reconciled", {"id": row["id"], "open_positions": len(account["positions"])}, conn)
        return row["id"]


def downtime_gap(conn, now):
    """Unmonitored window from the newest heartbeat/shutdown/audit marker to this start. The path inside it is unknown."""
    marks = [row[0] for row in conn.execute("SELECT checked_at FROM worker_checkpoints")]
    last = conn.execute("SELECT created_at FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        marks.append(int(datetime.fromisoformat(last[0]).timestamp()))
    if not marks or now <= max(marks):
        return None
    start = max(marks)
    return {"start": datetime.fromtimestamp(start, timezone.utc).isoformat(), "end": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "seconds": now - start, "intragap": "intragap path unknown"}


def recover(store, *, now=None, graceful_marker: dict | None = None):
    from backend.rotation import cancel_pending

    now = int(time()) if now is None else now
    with store.connect() as conn:
        last_check_row = conn.execute(
            "SELECT value FROM settings WHERE key=?",
            (INTEGRITY_CHECK_KEY,),
        ).fetchone()
        last_check_at: int | None = None
        if last_check_row and last_check_row[0]:
            try:
                last_check_at = int(last_check_row[0])
            except (TypeError, ValueError):
                last_check_at = None

        has_graceful = isinstance(graceful_marker, dict) and graceful_marker.get("graceful") is True
        wal_clean = has_graceful and graceful_marker.get("wal_checkpoint_clean") is True
        check_age_s = (now - last_check_at) if last_check_at is not None else None
        recent_check = check_age_s is not None and 0 <= check_age_s <= INTEGRITY_CHECK_MAX_AGE_S
        skip_quick_check = has_graceful and wal_clean and recent_check

        ran_quick_check = False
        if skip_quick_check:
            log.info(
                "PRAGMA quick_check SKIPPED (graceful=True, wal_checkpoint_clean=True, last_integrity_check_age_s=%d)",
                check_age_s,
            )
        else:
            reasons = []
            if not has_graceful:
                reasons.append("missing_or_invalid_graceful_marker")
            elif not wal_clean:
                reasons.append("wal_checkpoint_not_clean")
            if last_check_at is None:
                reasons.append("no_last_integrity_check")
            elif not recent_check:
                reasons.append(f"integrity_check_stale_or_future(age_s={check_age_s})")
            reason_str = ",".join(reasons) or "unknown"
            t0 = monotonic()
            verdict = conn.execute("PRAGMA quick_check").fetchall()
            elapsed_ms = (monotonic() - t0) * 1000.0
            if any(row[0] != "ok" for row in verdict) or conn.execute("PRAGMA foreign_key_check").fetchone():
                log.error("PRAGMA quick_check FAILED (elapsed_ms=%.1f, reason=%s)", elapsed_ms, reason_str)
                raise RuntimeError("SQLite integrity validation failed")
            log.info("PRAGMA quick_check RUN ok (elapsed_ms=%.1f, reason=%s)", elapsed_ms, reason_str)
            ran_quick_check = True
        conn.execute("BEGIN IMMEDIATE")
        if ran_quick_check:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                (INTEGRITY_CHECK_KEY, str(int(now))),
            )
        gap = downtime_gap(conn, now)
        old = active(conn)
        state = reconcile(conn)
        if not state["unresolved"]:
            cancel_pending(store, conn, now, "Interrupted by restart. Confirmed paper proceeds are retained as cash.")
            state = reconcile(conn)
        if old:
            if old["state"] == "PAUSED":
                # Preserve PAUSED session resumed by a valid graceful restart marker.
                resumed = conn.execute(
                    "SELECT 1 FROM audit_log WHERE event='session_resumed_paused' AND json_extract(detail, '$.session_id')=? LIMIT 1",
                    (old["id"],),
                ).fetchone()
                if resumed:
                    old = None
        if old:
            conn.execute("UPDATE trading_sessions SET state='INTERRUPTED',ended=?,summary=? WHERE id=?",
                         (now, json.dumps(state), old["id"]))
            conn.execute("""UPDATE opportunity_records SET state='INTERRUPTED',completed=?,reason='New market evidence is required after restart'
                            WHERE session_id=? AND state IN ('DISCOVERED','RESEARCHING','APPROVED','VALIDATED')""", (now, old["id"]))
        expire_tasks(conn, now)
        count = conn.execute("""UPDATE research_tasks SET state='recovery_required',lease_owner=NULL,lease_until=NULL
                                WHERE state IN ('running','queued')""").rowcount
        conn.execute("UPDATE ai_router_attempts SET status='INTERRUPTED' WHERE status='STARTED'")
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('shutdown_prepared','false')")
        conn.execute("DELETE FROM worker_checkpoints WHERE worker='shutdown'")
        if gap:  # journal only: no fills are ever inferred for the gap
            store.audit("downtime_gap", gap, conn)
    checkpoint(store, "recovery", "BLOCKED" if state["unresolved"] else "IDLE",
               {"interrupted": old["id"] if old else None, "recovery_required": count, "downtime_gap": gap, **state})


def enqueue(
    store,
    session,
    row,
    priority=10,
    *,
    now=None,
    reserved_risk_paise=0,
    reserved_cash_paise=0,
    max_remaining_risk_paise=None,
    max_available_cash_paise=None,
):
    from backend.execution_trace import record_stage

    now = int(time()) if now is None else now
    market_version = str(row.get("trade_time") or now // 60)
    key = f"{session['id']}:{row['symbol']}:{market_version}"
    if row.get("rotation_id"):
        key += ":" + row["rotation_id"]
    req_risk = max(0, int(reserved_risk_paise or 0))
    req_cash = max(0, int(reserved_cash_paise or 0))
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = active(conn)
        if not current or current["id"] != session["id"] or current["state"] != "ACTIVE" or now >= entry_cutoff(current):
            return
        expire_tasks(conn, now)
        # Prevent duplicate active research tasks for the same symbol in the same session.
        if conn.execute(
            "SELECT 1 FROM research_tasks WHERE session_id=? AND symbol=? AND state IN ('queued','running') LIMIT 1",
            (session["id"], row["symbol"]),
        ).fetchone():
            return
        # Prevent duplicate admissions when symbol is already held, managed, or has an open/partial paper order.
        if not row.get("rotation_id"):
            sym_u = str(row["symbol"]).upper()
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "positions" in tables and conn.execute(
                "SELECT 1 FROM positions WHERE UPPER(symbol)=? AND quantity > 0 LIMIT 1", (sym_u,)
            ).fetchone():
                return
            if "managed_positions" in tables and conn.execute(
                "SELECT 1 FROM managed_positions WHERE UPPER(symbol)=? LIMIT 1", (sym_u,)
            ).fetchone():
                return
            if "paper_pending_orders" in tables and conn.execute(
                "SELECT 1 FROM paper_pending_orders WHERE UPPER(symbol)=? AND state IN ('PENDING','PARTIALLY_FILLED') LIMIT 1",
                (sym_u,),
            ).fetchone():
                return
        # Atomic shared risk-budget & available-cash reservation check across concurrent admissions.
        if req_risk > 0 or req_cash > 0:
            queued_risk = 0
            queued_cash = 0
            for (p_raw,) in conn.execute(
                "SELECT payload FROM research_tasks WHERE session_id=? AND state IN ('queued','running')",
                (session["id"],),
            ).fetchall():
                if not p_raw:
                    continue
                try:
                    p_obj = json.loads(p_raw)
                    queued_risk += max(0, int(p_obj.get("reserved_risk_paise") or 0))
                    queued_cash += max(0, int(p_obj.get("reserved_cash_paise") or 0))
                except (TypeError, ValueError):
                    pass
            if max_remaining_risk_paise is not None and (queued_risk + req_risk > int(max_remaining_risk_paise)):
                return
            if max_available_cash_paise is not None and (queued_cash + req_cash > int(max_available_cash_paise)):
                return
        count = conn.execute("SELECT COUNT(*) FROM research_tasks WHERE session_id=? AND state IN ('queued','running')",
                             (session["id"],)).fetchone()[0]
        if count < MAX_RESEARCH_QUEUE:
            identifier = str(uuid4())
            expires = min(entry_cutoff(current), now + 120)
            payload_obj = {**row}
            if req_risk > 0:
                payload_obj["reserved_risk_paise"] = req_risk
            if req_cash > 0:
                payload_obj["reserved_cash_paise"] = req_cash
            inserted = conn.execute("""INSERT OR IGNORE INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,state,
                         evidence_version,payload,idempotency_key,available_at) VALUES(?,?,'Main Brain',?,'review',?,?,?,'queued',?,?,?,?)""",
                         (identifier, session["id"], row["symbol"], priority, now, expires,
                          market_version, json.dumps(payload_obj), key, now))
            if inserted.rowcount:
                price = paise(row["price"]) if row.get("price") else None
                opp_strategy = str(row.get("strategy") or PAPER_STRATEGY_VERSION)
                conn.execute("""INSERT INTO opportunity_records(id,session_id,symbol,discovered,market_at,expires,reference_paise,strategy,state,rating)
                                VALUES(?,?,?,?,?,?,?,?,'DISCOVERED',?)""",
                             (identifier, session["id"], row["symbol"], now, row.get("trade_time"), expires, price,
                              opp_strategy, row.get("momentum_score")))
                for stage, stamp in (("DISCOVERY", row.get("retrieved_at")), ("RANKING", row.get("ranked_at")),
                                     ("SCREENING", None)):
                    record_stage(conn, identifier, stage, row, recorded_at=stamp)
                store.audit("candidate_discovered", {"session_id": session["id"], "symbol": row["symbol"]}, conn)
                return identifier


def held_ai_calls(conn, session_id, now, except_task=None):
    return conn.execute("""SELECT COALESCE(SUM(payload->>'reserved_ai_calls'),0) FROM research_tasks
                           WHERE session_id=? AND state='running' AND expires>? AND lease_until>?
                           AND (? IS NULL OR id<>?)""", (session_id, now, now, except_task, except_task)).fetchone()[0]


def claim(store, session_id, *, now=None, ai_slots=0, required_agents=()):
    now = int(time()) if now is None else now
    owner = str(uuid4())
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        expire_tasks(conn, now)
        conn.execute("""UPDATE research_tasks SET state=CASE WHEN attempts<2 THEN 'queued' ELSE 'failed' END,
                      available_at=?, lease_until=NULL,lease_owner=NULL
                      WHERE session_id=? AND state='running' AND lease_until<=?""", (now + 5, session_id, now))
        current = active(conn)
        if not current or current["id"] != session_id or current["state"] != "ACTIVE" or now >= entry_cutoff(current):
            return None
        task = conn.execute("""SELECT * FROM research_tasks WHERE session_id=? AND state='queued' AND available_at<=?
                             ORDER BY priority DESC,created,id LIMIT 1""", (session_id, now)).fetchone()
        if not task:
            return None
        if ai_slots:
            used = conn.execute("SELECT COUNT(*) FROM ai_requests WHERE session_id=?", (session_id,)).fetchone()[0]
            if used + held_ai_calls(conn, session_id, now) + ai_slots > settings_of(current).ai_calls:
                conn.execute("UPDATE research_tasks SET state='failed',error='BUDGET_EXHAUSTED' WHERE id=?", (task["id"],))
                conn.execute("UPDATE opportunity_records SET completed=?,state='REJECTED',reason='BUDGET_EXHAUSTED' WHERE id=?",
                             (now, task["id"]))
                return None
        payload = json.loads(task["payload"])
        if ai_slots:
            payload["reserved_ai_calls"] = ai_slots
            payload["required_ai_roles"] = list(required_agents)
            payload["started_ai_roles"] = []
        encoded = json.dumps(payload)
        conn.execute("UPDATE research_tasks SET state='running',attempts=attempts+1,lease_until=?,lease_owner=?,payload=? WHERE id=?",
                     (min(task["expires"], now + 95), owner, encoded, task["id"]))
        conn.execute("UPDATE opportunity_records SET state='RESEARCHING',started=? WHERE id=?", (now, task["id"]))
        return {**dict(task), "payload": encoded, "lease_owner": owner, "attempts": task["attempts"] + 1}


def task_result(store, task, output=None, error=None):
    now = int(time())
    retry = error and task["attempts"] < 2 and now + 5 < task["expires"]
    state = "queued" if retry else "failed" if error else "completed"
    with store.connect() as conn:
        expire_tasks(conn, now)
        conn.execute("""UPDATE research_tasks SET state=?,output_id=?,error=?,available_at=?,lease_owner=NULL,lease_until=NULL
                        WHERE id=? AND lease_owner=? AND state='running'""",
                     (state, output, error, now + 5 if retry else now, task["id"], task["lease_owner"]))
        if state == "failed":
            conn.execute("UPDATE opportunity_records SET state='REJECTED',completed=?,reason=? WHERE id=? AND state='RESEARCHING'",
                         (now, "Analysis timed out" if error == "TimeoutError" else "Analysis could not complete", task["id"]))


def expire_claim(store, task, reason):
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("""UPDATE research_tasks SET state='expired',error=?,lease_until=NULL,lease_owner=NULL
                           WHERE id=? AND lease_owner=? AND state='running'""",
                        (reason, task["id"], task["lease_owner"])).rowcount:
            conn.execute("""UPDATE opportunity_records SET state='EXPIRED',completed=unixepoch(),reason=?
                           WHERE id=? AND state IN ('DISCOVERED','RESEARCHING','APPROVED','VALIDATED')""", (reason, task["id"]))
            store.audit("candidate_expired", {"candidate": task["id"], "reason": reason}, conn)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def remember(conn, session_id, decision_id, symbol, agent, summary, disposition, version):
    text = " ".join(summary.split())[:600]
    row = conn.execute("""INSERT OR IGNORE INTO agent_memory(session_id,decision_id,agent,symbol,stored_at,summary,
                          evidence_version,disposition) VALUES(?,?,?,?,?,?,?,?)""",
                       (session_id, decision_id, agent, symbol, int(time()), text, version, disposition))
    if row.rowcount:
        conn.execute("INSERT INTO agent_memory_fts(rowid,symbol,agent,summary) VALUES(?,?,?,?)", (row.lastrowid, symbol, agent, text))


def memories(store, symbol=None, agent=None, query=None, since=None):
    params, conditions = [], []
    join = " JOIN agent_memory_fts f ON f.rowid=m.id" if query else ""
    if query:
        tokens = re.findall(r"\w+", query)[:10]
        if not tokens:
            return []
        conditions.append("agent_memory_fts MATCH ?")
        params.append(" AND ".join('"' + token + '"' for token in tokens))
    for column, value in (("symbol", symbol), ("agent", agent)):
        if value:
            conditions.append(f"m.{column}=?")
            params.append(value)
    if since is not None:
        conditions.append("m.stored_at>=?")
        params.append(since)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with store.connect() as conn:
        return [dict(row) for row in conn.execute("SELECT m.* FROM agent_memory m" + join + where +
                                                " ORDER BY m.id DESC LIMIT 30", params)]


def cached(store, key, loader, ttl):
    now = int(time())
    with store.connect() as conn:
        prior = conn.execute("SELECT body FROM research_cache WHERE key=? AND expires>?", (key, now)).fetchone()
        conn.execute("""INSERT INTO research_cache_usage VALUES(?,1)
                        ON CONFLICT(result) DO UPDATE SET total=total+1""", ("hit" if prior else "miss",))
        if prior:
            conn.execute("UPDATE research_cache SET hits=hits+1 WHERE key=?", (key,))
            return json.loads(prior["body"])
    value = loader()
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO research_cache(key,expires,body) VALUES(?,?,?)",
                     (key, now + ttl, json.dumps(value)))
    return value
