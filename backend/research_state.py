"""Research authorization and storage, independent of the paper ledger."""

import os
from decimal import Decimal
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.activity import publish
from backend.lifecycle import UNIVERSE_SYMBOL

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_runs (
  id TEXT PRIMARY KEY, state TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
  ended INTEGER, settings TEXT NOT NULL, calendar TEXT, error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_research_run ON research_runs((1)) WHERE state IN ('RUNNING','PAUSED');
CREATE TABLE IF NOT EXISTS historical_screen (
  run_id TEXT NOT NULL REFERENCES research_runs(id), symbol TEXT NOT NULL, instrument_key TEXT NOT NULL,
  name TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'QUEUED', at INTEGER, score REAL,
  metrics TEXT, reason TEXT, PRIMARY KEY(run_id,symbol)
);
CREATE INDEX IF NOT EXISTS historical_pending ON historical_screen(run_id,state,symbol);
CREATE INDEX IF NOT EXISTS historical_ranking ON historical_screen(run_id,score DESC);
CREATE TABLE IF NOT EXISTS historical_findings (
  run_id TEXT NOT NULL, symbol TEXT NOT NULL, started INTEGER NOT NULL, completed INTEGER,
  state TEXT NOT NULL, summary TEXT, evidence TEXT, reports TEXT, reopen_state TEXT, reopened_at INTEGER,
  reopen_reason TEXT, PRIMARY KEY(run_id,symbol), FOREIGN KEY(run_id,symbol) REFERENCES historical_screen(run_id,symbol)
);
CREATE INDEX IF NOT EXISTS historical_watchlist ON historical_findings(state,reopened_at,completed);
CREATE TABLE IF NOT EXISTS research_ai_requests (
  id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES research_runs(id), agent TEXT NOT NULL, symbol TEXT NOT NULL,
  provider TEXT NOT NULL, day TEXT NOT NULL, state TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
  cached_tokens INTEGER, reasoning_tokens INTEGER, reserved_microusd INTEGER NOT NULL, estimated_microusd INTEGER,
  latency_ms INTEGER, started INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS research_ai_budget ON research_ai_requests(day,session_id);
CREATE VIEW IF NOT EXISTS combined_ai_requests AS
  SELECT day,estimated_microusd,reserved_microusd FROM ai_requests UNION ALL
  SELECT day,estimated_microusd,reserved_microusd FROM research_ai_requests;
"""

FEATURE_SCHEMA = """
CREATE TABLE IF NOT EXISTS historical_features (
  instrument_key TEXT NOT NULL, session_date TEXT NOT NULL, calculation TEXT NOT NULL,
  input_hash TEXT NOT NULL, calculated_at INTEGER NOT NULL, metrics TEXT NOT NULL, reason TEXT,
  PRIMARY KEY(instrument_key,session_date,calculation)
);
CREATE INDEX IF NOT EXISTS historical_features_age ON historical_features(calculated_at);
"""

# Keep one screening slot and up to MAX_CONCURRENT_INDIVIDUAL focused stock slots in the same durable scheduler.
MAX_CONCURRENT_INDIVIDUAL = max(1, min(4, int(os.environ.get("NEXUS_MAX_CONCURRENT_RESEARCH", "3"))))
JOB_SCHEMA = """
DROP INDEX IF EXISTS one_research_run;
DROP INDEX IF EXISTS one_running_research_per_lane;
CREATE INDEX IF NOT EXISTS research_jobs_state ON research_runs(state,created);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_screening_research ON research_runs((1)) WHERE state='RUNNING' AND (settings->>'mode'!='individual');
"""
JOB_LIMIT = 12
OPEN_JOBS = ('QUEUED', 'RUNNING', 'PAUSED')


class ResearchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["auto", "live", "after_market", "weekend_holiday", "pre_market", "long_term", "individual", "historical_screen"] = "auto"
    minutes: int = Field(120, ge=5, le=720)
    symbols: list[str] = Field(default_factory=list, max_length=50)
    ai_calls: int = Field(30, ge=0, le=2000)
    ai_paid_usd: Decimal = Field(Decimal("0"), ge=0, le=50, decimal_places=4)
    ai_daily_usd: Decimal = Field(Decimal("0"), ge=0, le=100, decimal_places=4)
    ai_monthly_usd: Decimal = Field(Decimal("0"), ge=0, le=500, decimal_places=4)
    shortlist: int = Field(15, ge=1, le=50)
    performance_profile: Literal["live", "balanced", "deep"] = "balanced"

    @field_validator("symbols")
    @classmethod
    def normalize(cls, values):
        symbols = list(dict.fromkeys(value.strip().upper() for value in values))
        if any(not UNIVERSE_SYMBOL.fullmatch(symbol) for symbol in symbols):
            raise ValueError("Enter valid exchange symbols")
        return symbols

    @model_validator(mode="after")
    def scope(self):
        if self.mode == "individual" and len(self.symbols) != 1:
            raise ValueError("Individual research requires exactly one instrument")
        if self.mode == "historical_screen" and self.symbols:
            raise ValueError("Full-market research uses the entire eligible catalog")
        return self


def configuration(row):
    return ResearchSettings.model_validate_json(row["settings"])


def current_research(conn):
    return conn.execute("""SELECT * FROM research_runs WHERE state IN ('QUEUED','RUNNING','PAUSED') AND expires>?
        ORDER BY CASE state WHEN 'RUNNING' THEN 0 WHEN 'PAUSED' THEN 1 ELSE 2 END,
        (settings->>'mode'='individual'), created, rowid LIMIT 1""", (int(time()),)).fetchone()


def promote(conn, now):
    for row in conn.execute("SELECT id FROM research_runs WHERE state IN ('QUEUED','RUNNING','PAUSED') AND expires<=?", (now,)).fetchall():
        finish(conn, row["id"], "EXPIRED", now, "Research duration ended. Completed findings were retained.")
    for focused, limit in ((True, MAX_CONCURRENT_INDIVIDUAL), (False, 1)):
        running = conn.execute(
            "SELECT COUNT(*) FROM research_runs WHERE state='RUNNING' AND (settings->>'mode'='individual')=?",
            (focused,),
        ).fetchone()[0]
        slots = limit - running
        if slots <= 0:
            continue
        rows = conn.execute(
            """SELECT id FROM research_runs WHERE state='QUEUED' AND (settings->>'mode'='individual')=?
               ORDER BY created,rowid LIMIT ?""",
            (focused, slots),
        ).fetchall()
        for row in rows:
            conn.execute("UPDATE research_runs SET state='RUNNING' WHERE id=? AND state='QUEUED'", (row["id"],))
            event(conn, row["id"], "RESEARCH_STARTED", "Independent market research started.", 1)


def research_window(conn, identifier, now):
    row = conn.execute("SELECT * FROM research_runs WHERE id=?", (identifier,)).fetchone()
    return row if row and row["state"] == "RUNNING" and now < row["expires"] else None


def event(conn, identifier, event_type, message, severity=0, metadata=None, dedupe=None, quiet=None):
    publish(conn, event_type, "research", severity, message, {**(metadata or {}), "research_id": identifier}, dedupe=dedupe, quiet=quiet)


def activity_key(identifier, agent, *fence):
    """Run+role key (router, live activity). Add symbol, snapshot and attempt to name one fenced role attempt (MR-50)."""
    return ":".join(("research", identifier, agent, *map(str, fence))) if identifier else agent


def begin(store, settings):
    now = int(time())
    identifier = str(uuid4())
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        promote(conn, now)
        payload = settings.model_dump_json()
        open_jobs = conn.execute("SELECT id,settings FROM research_runs WHERE state IN ('QUEUED','RUNNING','PAUSED')").fetchall()
        prior = next((job for job in open_jobs if configuration(job) == settings), None)
        if prior:
            return prior["id"]
        if len(open_jobs) >= JOB_LIMIT:
            raise ValueError("Research queue is full. Wait for a job to finish or stop a queued job.")
        checkpoints = conn.execute("""SELECT id,settings FROM research_runs WHERE state='INTERRUPTED' AND expires>?
                                    ORDER BY created DESC""", (now,))
        interrupted = next((job for job in checkpoints if configuration(job) == settings), None)
        if interrupted:
            identifier = interrupted["id"]
            conn.execute("UPDATE research_runs SET state='QUEUED',ended=NULL,error=NULL WHERE id=?", (identifier,))
            event(conn, identifier, "RESEARCH_CONTROL", "Research resumed from the committed checkpoint with its original deadline.")
            promote(conn, now)
            return identifier
        conn.execute("INSERT INTO research_runs VALUES(?,'QUEUED',?,?,NULL,?,NULL,NULL)",
                     (identifier, now, now + settings.minutes * 60, payload))
        event(conn, identifier, "RESEARCH_QUEUED", "Independent market research submitted.", 1)
        promote(conn, now)
        store.audit("research_started", {"id": identifier, "mode": settings.mode}, conn)
    return identifier


def finish(conn, identifier, state, now, message, error=None):
    changed = conn.execute("UPDATE research_runs SET state=?,ended=?,error=? WHERE id=? AND state IN ('QUEUED','RUNNING','PAUSED')",
                           (state, now, error, identifier)).rowcount
    if changed:
        conn.execute("UPDATE historical_findings SET state='INTERRUPTED' WHERE run_id=? AND state='ANALYSING'", (identifier,))
        event(conn, identifier, "RESEARCH_FINISHED", message, 1 if not error else 2, dedupe=f"research-end:{identifier}:{state}",
              quiet=600 if error else None)  # identical failures (e.g. AI unavailable) show once per 10 minutes


def recover_research(store):
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute("SELECT id FROM research_runs WHERE state IN ('RUNNING','PAUSED')").fetchall():
            finish(conn, row["id"], "INTERRUPTED", int(time()), "Previous research was interrupted. Findings were preserved.")
        conn.execute("UPDATE research_ai_requests SET state='FAILED_OR_INTERRUPTED' WHERE state='RESERVED'")


def control(store, identifier, action):
    now = int(time())
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM research_runs WHERE id=?", (identifier,)).fetchone()
        if not row or now >= row["expires"] or row["state"] not in (*OPEN_JOBS, "INTERRUPTED"):
            raise ValueError("Research session has already ended")
        if action == "stop" and row["state"] in OPEN_JOBS:
            if row["state"] == "QUEUED":
                finish(conn, identifier, "CANCELLED", now, "Queued research cancelled.")
                return
            finish(conn, identifier, "STOPPED", now, "Research stopped. Completed findings were retained.")
        elif action == "pause" and row["state"] in {"RUNNING", "QUEUED"}:
            conn.execute("UPDATE research_runs SET state='PAUSED' WHERE id=?", (identifier,))
            conn.execute("UPDATE historical_findings SET state='INTERRUPTED' WHERE run_id=? AND state='ANALYSING'", (identifier,))
            event(conn, identifier, "RESEARCH_CONTROL", "Research paused.")
        elif action == "resume" and row["state"] in {"PAUSED", "INTERRUPTED"}:
            if row["state"] == "INTERRUPTED" and conn.execute("SELECT COUNT(*) FROM research_runs WHERE state IN ('QUEUED','RUNNING','PAUSED')").fetchone()[0] >= JOB_LIMIT:
                raise ValueError("Research queue is full. Wait for a job to finish or stop a queued job.")
            conn.execute("UPDATE research_runs SET state='QUEUED',ended=NULL,error=NULL WHERE id=?", (identifier,))
            promote(conn, now)
            event(conn, identifier, "RESEARCH_CONTROL", "Research authorized to resume from its checkpoint.")
        else:
            raise ValueError("That action is unavailable for the current research state")
