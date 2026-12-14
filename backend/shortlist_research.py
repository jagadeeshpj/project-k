"""Stage 4: queue shortlist candidates onto the existing focused (individual) research jobs.

Free-only settings, hard caps, dedup by evidence fingerprint. Never touches orders, positions or decisions."""
import json
from datetime import datetime

from backend import research_state
from backend.lifecycle import IST
from backend.research_state import ResearchSettings

SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_research(
  id INTEGER PRIMARY KEY, symbol TEXT, horizon TEXT, fingerprint TEXT, trigger_key TEXT, research_id TEXT,
  state TEXT CHECK(state IN ('QUEUED','DISPATCHED','DONE','DROPPED','FAILED')),
  queued_at INT, dispatched_at INT, completed_at INT, outcome TEXT, UNIQUE(symbol,horizon,fingerprint));
-- append-only: every run this dispatcher started, so requeues (research_id=NULL) never hide spent calls from the daily cap (C23)
CREATE TABLE IF NOT EXISTS shortlist_research_runs(research_id TEXT PRIMARY KEY, day TEXT NOT NULL, created_at INT);
"""
_FINAL = ("COMPLETE", "TARGETED", "PARTIAL", "FAILED", "HELD", "DETERMINISTIC")
_OPEN = research_state.OPEN_JOBS
CALLS_PER_JOB = 10
# U4 reserves held back from proactive research (calls/day). Read from settings when shortlist_config exposes them.
# ponytail: getattr defaults until ShortlistSettings grows ai_reserve_* fields (owned by the config fix).
RESERVE_DEFAULTS = {"ai_reserve_buddy": 15, "ai_reserve_positions": 15, "ai_reserve_risk": 15}
_PRIORITY_KEYS = ("risk:", "level:", "deteriorate:")  # position monitoring + material risk may use their reserves

# Research-result contract (collect() -> shortlist_brain.consolidate / shortlist_triggers.reusable):
#   symbol: str, horizon: str, research_id: str, finding_id: str | None ("{run_id}:{symbol}"),
#   status: str (finding stage: COMPLETE|TARGETED|PARTIAL|FAILED|HELD|DETERMINISTIC),
#   approvals: int (APPROVE verdicts without objections; Critical Review excluded when the gate is not PASS),
#   objections: int (reports carrying objections), fingerprint: str (evidence the research ran on),
#   completed_at: int | None (finding completion epoch s), ref_close: float | None (close the research used),
#   summary: str | None


def research_settings(symbol: str) -> ResearchSettings:
    return ResearchSettings(mode="individual", symbols=[symbol], minutes=10, ai_calls=CALLS_PER_JOB, ai_paid_usd=0,
                            ai_daily_usd=0, ai_monthly_usd=0, performance_profile="balanced")


def _row(r) -> dict:
    d = dict(r)
    d["outcome"] = json.loads(d["outcome"]) if d["outcome"] else None
    return d


def result_contract(s, f) -> tuple[str, dict]:
    """(row state, contract dict) for one shortlist_research row and its finding (or None when the run ended empty)."""
    reports = json.loads(f["reports"] or "[]") if f else []
    ev = json.loads(f["evidence"] or "{}") if f else {}
    gate = ev.get("investor_gate")
    gate_failed = bool(gate) and gate.get("verdict") != "PASS"
    status = f["state"] if f else "FAILED"
    return ("FAILED" if status == "FAILED" else "DONE"), {
        "symbol": s["symbol"], "horizon": s["horizon"], "research_id": s["research_id"],
        "finding_id": f"{s['research_id']}:{s['symbol']}" if f else None, "status": status,
        "approvals": sum(r.get("state") == "APPROVE" and not r.get("objections")
                         and not (gate_failed and r.get("agent") == "Critical Review") for r in reports),
        "objections": sum(bool(r.get("objections")) for r in reports), "fingerprint": s["fingerprint"],
        "completed_at": f["completed"] if f else None, "ref_close": (ev.get("market") or {}).get("quote"),
        "summary": f["summary"] if f else None}


class ResearchDispatcher:
    def __init__(self, store, *, begin=research_state.begin):
        self.store, self.begin = store, begin
        with store.connect() as conn:
            conn.executescript(SCHEMA)

    def enqueue(self, conn, dossier, *, trigger_key: str | None, now: int, ttl_s: int | None = None) -> int | None:
        """Dedup by evidence; a DROPPED/FAILED row, or a DONE row older than ttl_s, is re-queued (I6)."""
        cur = conn.execute("""INSERT INTO shortlist_research(symbol,horizon,fingerprint,trigger_key,state,queued_at)
            VALUES(?,?,?,?,'QUEUED',?) ON CONFLICT(symbol,horizon,fingerprint) DO UPDATE SET state='QUEUED',
            trigger_key=excluded.trigger_key,queued_at=excluded.queued_at,research_id=NULL,dispatched_at=NULL,
            completed_at=NULL,outcome=NULL
            WHERE state IN ('DROPPED','FAILED') OR (state='DONE' AND ? IS NOT NULL AND completed_at<=?)""",
                           (dossier.symbol, dossier.horizon, dossier.fingerprint, trigger_key, now, ttl_s,
                            now - (ttl_s or 0)))
        if not cur.rowcount:
            return None
        return conn.execute("SELECT id FROM shortlist_research WHERE symbol=? AND horizon=? AND fingerprint=?",
                            (dossier.symbol, dossier.horizon, dossier.fingerprint)).fetchone()[0]

    def _outstanding(self, conn) -> int:
        """Running jobs plus rows claimed but not yet begun (research_id NULL)."""
        return conn.execute(f"""SELECT COUNT(DISTINCT COALESCE(s.research_id,'claim:'||s.id)) FROM shortlist_research s
            LEFT JOIN research_runs r ON r.id=s.research_id WHERE s.state='DISPATCHED'
            AND (s.research_id IS NULL OR r.state IN ({",".join("?" * len(_OPEN))}))""", _OPEN).fetchone()[0]

    def _claim(self, *, window, cycle_dispatched, settings, now) -> list:
        """Atomically pick rows within every cap and mark them DISPATCHED (research_id NULL) (I3, I4, I5)."""
        res = {k: getattr(settings, k, v) for k, v in RESERVE_DEFAULTS.items()}
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            jobs = self._outstanding(conn)
            slots = settings.outstanding_ai_jobs - jobs
            if window == "market":
                slots = min(slots, settings.market_ai_per_cycle - cycle_dispatched)
            # hard daily cap: assume every in-flight job spends its full allowance
            free = settings.ai_daily_calls - self.usage_today(conn, now=now)["calls"] - jobs * CALLS_PER_JOB
            queued = conn.execute("SELECT id,symbol,trigger_key,queued_at FROM shortlist_research WHERE state='QUEUED'").fetchall()
            # One review set serves every horizon of a symbol (same focused job, research cache): rows of a symbol that
            # already has an open job join it for free, siblings queued together share one slot, and never-researched symbols go before refreshes, and groups with more
            # horizons go first (more finished rows per model-second). Position/risk triggers still come first.
            inflight = {r[0]: r[1] for r in conn.execute(f"""SELECT s.symbol,s.research_id FROM shortlist_research s
                JOIN research_runs r ON r.id=s.research_id WHERE s.state='DISPATCHED'
                AND r.state IN ({",".join("?" * len(_OPEN))})""", _OPEN)}
            seen = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM shortlist_research WHERE state='DONE'")}
            size, first = {}, {}
            for r in queued:
                size[r["symbol"]] = size.get(r["symbol"], 0) + 1
                first[r["symbol"]] = min(first.get(r["symbol"], r["queued_at"]), r["queued_at"])
            queued.sort(key=lambda r: (not (r["trigger_key"] or "").startswith(_PRIORITY_KEYS), r["symbol"] not in inflight,
                                       r["symbol"] in seen,  # first-time research before refreshes of finished symbols
                                       -size[r["symbol"]], first[r["symbol"]], r["queued_at"], r["id"]))
            claimed, taken = [], set()
            for row in queued:
                if row["symbol"] in inflight:  # join the running job: no new slot, no new calls
                    conn.execute("UPDATE shortlist_research SET state='DISPATCHED',research_id=?,dispatched_at=? WHERE id=?",
                                 (inflight[row["symbol"]], now, row["id"]))
                    continue
                if row["symbol"] in taken:  # same-round sibling: begin() returns the identical open job
                    conn.execute("UPDATE shortlist_research SET state='DISPATCHED',research_id=NULL,dispatched_at=? WHERE id=?",
                                 (now, row["id"]))
                    claimed.append(row)
                    continue
                if slots <= 0:
                    continue
                priority = (row["trigger_key"] or "").startswith(_PRIORITY_KEYS)
                held = res["ai_reserve_buddy"] + (0 if priority else res["ai_reserve_positions"] + res["ai_reserve_risk"])
                if free - held < CALLS_PER_JOB:
                    continue
                try:
                    research_settings(row["symbol"])
                except ValueError as e:  # pydantic ValidationError: bad row fails alone, the queue keeps moving
                    conn.execute("UPDATE shortlist_research SET state='FAILED',outcome=? WHERE id=?",
                                 (json.dumps({"reason": "invalid symbol", "error": str(e)[:200]}), row["id"]))
                    continue
                conn.execute("UPDATE shortlist_research SET state='DISPATCHED',research_id=NULL,dispatched_at=? WHERE id=?",
                             (now, row["id"]))
                claimed.append(row)
                taken.add(row["symbol"])
                slots -= 1
                free -= CALLS_PER_JOB
            conn.commit()
        return claimed

    def dispatch_ready(self, *, window: str, cycle_dispatched: int, emergency_stop: bool, settings, now: int) -> list[str]:
        if emergency_stop:
            return []
        claimed = self._claim(window=window, cycle_dispatched=cycle_dispatched, settings=settings, now=now)
        started = []
        for i, row in enumerate(claimed):
            try:
                rid = self.begin(self.store, research_settings(row["symbol"]))  # returns an existing identical job, never a duplicate
            except ValueError:  # research queue full: release this and the remaining claims
                with self.store.connect() as conn:
                    conn.executemany("UPDATE shortlist_research SET state='QUEUED',dispatched_at=NULL WHERE id=? AND research_id IS NULL",
                                     [(r["id"],) for r in claimed[i:]])
                break
            with self.store.connect() as conn:
                conn.execute("UPDATE shortlist_research SET research_id=? WHERE id=?", (rid, row["id"]))
                conn.execute("INSERT OR IGNORE INTO shortlist_research_runs(research_id,day,created_at) VALUES(?,?,?)",
                             (rid, datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d"), now))
            if rid not in started:  # siblings of one symbol share one job
                started.append(rid)
        return started

    def collect(self, *, now: int) -> list[dict]:
        done = []
        with self.store.connect() as conn:
            for s in conn.execute("SELECT * FROM shortlist_research WHERE state='DISPATCHED' AND research_id IS NOT NULL").fetchall():
                f = conn.execute("SELECT * FROM historical_findings WHERE run_id=? AND symbol=?", (s["research_id"], s["symbol"])).fetchone()
                run = conn.execute("SELECT state FROM research_runs WHERE id=?", (s["research_id"],)).fetchone()
                if f and f["state"] in _FINAL:
                    state, out = result_contract(s, f)
                elif run and run["state"] not in (*_OPEN, "INTERRUPTED"):  # ended with no usable finding
                    state, out = result_contract(s, None)
                else:
                    continue
                # completed_at = finding time (freshness/expiry), collect time only when there is no finding
                conn.execute("UPDATE shortlist_research SET state=?,completed_at=?,outcome=? WHERE id=?",
                             (state, out["completed_at"] or now, json.dumps(out), s["id"]))
                done.append(out)
        return done

    def drop(self, conn, symbol: str, horizon: str, reason: str) -> int:
        """Drops queued work only; started jobs finish (DS 7.2) and keep counting against the caps."""
        return conn.execute("""UPDATE shortlist_research SET state='DROPPED',outcome=? WHERE symbol=? AND horizon=?
                               AND state='QUEUED'""", (json.dumps({"reason": reason}), symbol, horizon)).rowcount

    def usage_today(self, conn, *, now: int | None = None) -> dict:
        day = (datetime.fromtimestamp(now, IST) if now else datetime.now(IST)).strftime("%Y-%m-%d")
        n, i, o, u = conn.execute("""SELECT COUNT(*),COALESCE(SUM(input_tokens),0),COALESCE(SUM(output_tokens),0),
            COALESCE(SUM(estimated_microusd),0) FROM research_ai_requests WHERE day=?
            AND (session_id IN (SELECT research_id FROM shortlist_research_runs)
                 OR session_id IN (SELECT research_id FROM shortlist_research WHERE research_id IS NOT NULL))""", (day,)).fetchone()
        return {"calls": n, "input_tokens": i, "output_tokens": o, "usd": u / 1e6}

    def latest(self, conn, symbol: str, horizon: str) -> dict | None:
        r = conn.execute("SELECT * FROM shortlist_research WHERE symbol=? AND horizon=? ORDER BY id DESC LIMIT 1",
                         (symbol, horizon)).fetchone()
        return _row(r) if r else None

    def resume_interrupted(self, *, emergency_stop: bool, window: str, cycle_dispatched: int, settings, now: int) -> list[str]:
        """Re-queue interrupted (and claimed-but-never-begun) rows, then dispatch under Emergency Stop and every cap (C3).
        begin() resumes the matching INTERRUPTED checkpoint, so the research id is kept."""
        with self.store.connect() as conn:
            conn.execute("""UPDATE shortlist_research SET state='QUEUED' WHERE state='DISPATCHED' AND (research_id IS NULL
                            OR research_id IN (SELECT id FROM research_runs WHERE state='INTERRUPTED'))""")
        return self.dispatch_ready(window=window, cycle_dispatched=cycle_dispatched, emergency_stop=emergency_stop,
                                   settings=settings, now=now)
