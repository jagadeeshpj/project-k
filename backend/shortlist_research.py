"""Stage 4: queue shortlist candidates onto the existing focused (individual) research jobs.

Free-only settings, hard caps, dedup by evidence fingerprint. Never touches orders, positions or decisions."""
import json
import sqlite3
from datetime import datetime, timedelta

from backend import research_state
from backend.lifecycle import IST
from backend.research_state import ResearchSettings
from backend.shortlist_config import ShortlistSettings

VALID_STATES = ("QUEUED", "DISPATCHED", "DONE", "DROPPED", "FAILED", "EXPIRED_UNRUN")
DEFAULT_TTL_SECONDS = dict(ShortlistSettings().ttl_seconds)

_SHORTLIST_RESEARCH_DDL = """CREATE TABLE IF NOT EXISTS {name}(
  id INTEGER PRIMARY KEY, symbol TEXT, horizon TEXT, fingerprint TEXT, trigger_key TEXT, research_id TEXT,
  state TEXT CHECK(state IN ('QUEUED','DISPATCHED','DONE','DROPPED','FAILED','EXPIRED_UNRUN')),
  queued_at INT, dispatched_at INT, completed_at INT, outcome TEXT, expires_at INTEGER,
  UNIQUE(symbol,horizon,fingerprint))"""

SCHEMA = f"""{_SHORTLIST_RESEARCH_DDL.format(name="shortlist_research")};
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


def next_ist_trading_day_boundary(ts: int) -> int:
    """Return Unix epoch of the next IST 09:15:00 trading-day boundary (skipping Sat/Sun)."""
    dt = datetime.fromtimestamp(ts, IST)
    today_open = dt.replace(hour=9, minute=15, second=0, microsecond=0)
    if dt.weekday() < 5 and dt < today_open:
        return int(today_open.timestamp())
    d = dt.date() + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return int(datetime(d.year, d.month, d.day, 9, 15, 0, tzinfo=IST).timestamp())


def _row_ttl_s(horizon: str | None, ttl_s: int | None = None) -> int:
    if ttl_s is not None:
        return int(ttl_s)
    return int(DEFAULT_TTL_SECONDS.get(horizon or "", DEFAULT_TTL_SECONDS["swing"]))


def _ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(shortlist_research)")}
    if "expires_at" not in cols:
        conn.execute("ALTER TABLE shortlist_research ADD COLUMN expires_at INTEGER")
    ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='shortlist_research'"
    ).fetchone()
    if ddl_row and "EXPIRED_UNRUN" not in (ddl_row[0] or ""):
        conn.execute("DROP TABLE IF EXISTS shortlist_research_new")
        conn.execute(_SHORTLIST_RESEARCH_DDL.format(name="shortlist_research_new"))
        conn.execute(
            """INSERT INTO shortlist_research_new(
                id, symbol, horizon, fingerprint, trigger_key, research_id,
                state, queued_at, dispatched_at, completed_at, outcome, expires_at
            ) SELECT
                id, symbol, horizon, fingerprint, trigger_key, research_id,
                state, queued_at, dispatched_at, completed_at, outcome, expires_at
            FROM shortlist_research"""
        )
        conn.execute("DROP TABLE shortlist_research")
        conn.execute("ALTER TABLE shortlist_research_new RENAME TO shortlist_research")


def expire_stale(conn, now: int) -> int:
    """Transition expired QUEUED rows to EXPIRED_UNRUN without deleting history."""
    now = int(now)
    outcome = json.dumps({"reason": "expired_unrun", "expired_at": now})
    cur = conn.execute(
        "UPDATE shortlist_research SET state='EXPIRED_UNRUN', outcome=? "
        "WHERE state='QUEUED' AND expires_at IS NOT NULL AND expires_at<=?",
        (outcome, now),
    )
    expired = cur.rowcount
    legacy = conn.execute(
        "SELECT id, horizon, queued_at FROM shortlist_research "
        "WHERE state='QUEUED' AND expires_at IS NULL AND queued_at IS NOT NULL"
    ).fetchall()
    legacy_ids = [
        (outcome, row[0])
        for row in legacy
        if int(row[2]) + _row_ttl_s(row[1]) <= now
    ]
    if legacy_ids:
        conn.executemany(
            "UPDATE shortlist_research SET state='EXPIRED_UNRUN', outcome=? WHERE id=? AND state='QUEUED'",
            legacy_ids,
        )
        expired += len(legacy_ids)
    return expired


def oldest_queued_age_s(conn, now: int) -> int | None:
    """Age in seconds of the oldest QUEUED row, or None when the queue is empty."""
    row = conn.execute(
        "SELECT MIN(queued_at) FROM shortlist_research WHERE state='QUEUED' AND queued_at IS NOT NULL"
    ).fetchone()
    if not row or row[0] is None:
        return None
    return max(0, int(now) - int(row[0]))


def _day_start_epoch(now: int) -> int:
    dt = datetime.fromtimestamp(int(now), IST)
    return int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def effective_daily_cap(conn, settings, *, now: int, used_today: int) -> tuple[int, str]:
    """Resolve effective daily shortlist AI cap without ever exceeding real verified free quotas."""
    configured = int(getattr(settings, "ai_daily_calls", 0))
    if configured <= 0:
        return (0, "configured")
    if not bool(getattr(settings, "use_verified_free_capacity", False)):
        return (configured, "configured")
    try:
        from backend.learning.provider_discovery import discover_free_learning_providers

        disc = discover_free_learning_providers(conn, now=now)
        summary = disc.get("summary") or {}
        eligible = int(summary.get("eligible") or 0)
        total_cap = int(summary.get("total_daily_cap") or 0)
        remaining = int(summary.get("total_remaining_quota") or 0)
        deferral_reason = summary.get("deferral_reason")
        if total_cap <= 0 or (eligible <= 0 and deferral_reason != "ALL_FREE_PROVIDERS_EXHAUSTED"):
            return (configured, "configured")
        dynamic_cap = min(total_cap, used_today + max(0, remaining))
        return (dynamic_cap, "verified_free_capacity")
    except Exception:
        return (configured, "configured")


def budget_block_reason(
    *,
    daily_cap: int,
    used_today: int,
    outstanding_jobs: int,
    reserves_total: int,
    calls_per_job: int = CALLS_PER_JOB,
) -> str | None:
    """Classify daily budget block explicitly without ever consuming protected reserves."""
    if used_today >= daily_cap:
        return "CAP_REACHED"
    free_raw = daily_cap - used_today - outstanding_jobs * calls_per_job
    if free_raw < calls_per_job:
        return "BUDGET_INSUFFICIENT"
    if free_raw - reserves_total < calls_per_job:
        return "BUDGET_RESERVED"
    return None


def queue_health(conn, *, settings, now: int, active_workers: int = 0) -> dict:
    """Return queue age, throughput, completion/failure rates, active workers, and any dispatch block reason."""
    now = int(now)
    day_start = _day_start_epoch(now)
    counts = {r[0]: int(r[1]) for r in conn.execute("SELECT state, COUNT(*) FROM shortlist_research GROUP BY state")}
    done_today = int(conn.execute(
        "SELECT COUNT(*) FROM shortlist_research WHERE state='DONE' AND completed_at IS NOT NULL AND completed_at>=?",
        (day_start,),
    ).fetchone()[0])
    failed_today = int(conn.execute(
        "SELECT COUNT(*) FROM shortlist_research WHERE state='FAILED' AND COALESCE(completed_at, queued_at)>=?",
        (day_start,),
    ).fetchone()[0])
    dropped_today = int(conn.execute(
        "SELECT COUNT(*) FROM shortlist_research WHERE state='DROPPED' AND COALESCE(completed_at, queued_at)>=?",
        (day_start,),
    ).fetchone()[0])
    terminal_today = done_today + failed_today
    completion_rate = round(done_today / terminal_today, 4) if terminal_today > 0 else None
    failure_rate = round(failed_today / terminal_today, 4) if terminal_today > 0 else None
    oldest_age = oldest_queued_age_s(conn, now)

    has_req = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_ai_requests'").fetchone())
    used_today = 0
    if has_req:
        day_str = datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d")
        used_today = int(conn.execute(
            """SELECT COUNT(*) FROM research_ai_requests WHERE day=?
               AND (session_id IN (SELECT research_id FROM shortlist_research_runs)
                    OR session_id IN (SELECT research_id FROM shortlist_research WHERE research_id IS NOT NULL))""",
            (day_str,),
        ).fetchone()[0])
    res = {k: int(getattr(settings, k, v)) for k, v in RESERVE_DEFAULTS.items()}
    reserves_total = sum(res.values())
    daily_cap, cap_source = effective_daily_cap(conn, settings, now=now, used_today=used_today)
    outstanding = int(counts.get("DISPATCHED", 0))
    free_raw = daily_cap - used_today - outstanding * CALLS_PER_JOB
    free_ordinary = free_raw - reserves_total
    blocked_reason = None
    if counts.get("QUEUED", 0) > 0:
        blocked_reason = budget_block_reason(
            daily_cap=daily_cap,
            used_today=used_today,
            outstanding_jobs=outstanding,
            reserves_total=reserves_total,
            calls_per_job=CALLS_PER_JOB,
        )
        if blocked_reason is None and outstanding >= int(getattr(settings, "outstanding_ai_jobs", 1)):
            blocked_reason = "OUTSTANDING_JOB_CAP"
    return {
        "queued": int(counts.get("QUEUED", 0)),
        "dispatched": outstanding,
        "done_today": done_today,
        "failed_today": failed_today,
        "expired_unrun": int(counts.get("EXPIRED_UNRUN", 0)),
        "dropped_today": dropped_today,
        "oldest_queued_age_s": oldest_age,
        "completion_rate": completion_rate,
        "failure_rate": failure_rate,
        "active_workers": int(active_workers),
        "ai_daily_cap": daily_cap,
        "ai_daily_cap_source": cap_source,
        "ai_used_today": used_today,
        "ai_reserves": reserves_total,
        "budget_free_raw": free_raw,
        "budget_free_for_ordinary": free_ordinary,
        "dispatch_blocked_reason": blocked_reason,
    }


def classify_queue_backlog(
    conn,
    *,
    now: int,
    active_exchange: str = "NSE",
    quotes: dict | None = None,
    gate_verdicts: dict | None = None,
    authorized_horizons: set[str] | None = None,
) -> list[dict]:
    """Read-only classifier labelling every EXPIRED_UNRUN and QUEUED row as recoverable, expired, duplicate, blocked, or invalid."""
    now = int(now)
    rows = [
        dict(r) for r in conn.execute(
            "SELECT * FROM shortlist_research WHERE state IN ('EXPIRED_UNRUN', 'QUEUED') ORDER BY id"
        ).fetchall()
    ]
    latest_by_key: dict[tuple[str, str], int] = {}
    for r in rows:
        key = (str(r.get("symbol") or "").upper(), str(r.get("horizon") or ""))
        if r.get("state") == "QUEUED":
            latest_by_key[key] = max(latest_by_key.get(key, -1), int(r["id"]))
    out = []
    for r in rows:
        sym = str(r.get("symbol") or "")
        sym_u = sym.upper()
        horizon = str(r.get("horizon") or "")
        key = (sym_u, horizon)
        reasons = []
        classification = "recoverable"
        # Validate symbol format
        try:
            research_settings(sym)
        except Exception:
            classification = "invalid"
            reasons.append("invalid_symbol")
        if classification == "recoverable":
            row_ex = "BSE" if sym_u.startswith("BSE:") else "NSE"
            if active_exchange != "BOTH" and row_ex != active_exchange.upper():
                classification = "blocked"
                reasons.append(f"exchange_mismatch:{row_ex}!={active_exchange}")
            elif r["state"] == "QUEUED" and latest_by_key.get(key, -1) > int(r["id"]):
                classification = "duplicate"
                reasons.append("superseded_by_newer_queued_row")
            elif r["state"] == "EXPIRED_UNRUN":
                classification = "expired"
                reasons.append("expired_unrun")
            elif r.get("expires_at") is not None and int(r["expires_at"]) <= now:
                classification = "expired"
                reasons.append("past_expires_at")
        if classification == "recoverable":
            if authorized_horizons is not None and horizon not in authorized_horizons:
                classification = "blocked"
                reasons.append(f"horizon_unauthorized:{horizon}")
            elif gate_verdicts is not None:
                gv = gate_verdicts.get(sym_u)
                if gv is None:
                    classification = "blocked"
                    reasons.append("investor_gate_missing")
                elif gv.get("verdict") != "PASS":
                    classification = "blocked"
                    reasons.append(f"investor_gate:{gv.get('verdict')}")
                elif gv.get("expires_at") is not None and float(gv["expires_at"]) <= now:
                    classification = "blocked"
                    reasons.append("investor_gate_expired")
            if classification == "recoverable" and quotes is not None:
                q = quotes.get(sym) or quotes.get(sym_u)
                if not q or q.get("source") != "LIVE":
                    classification = "blocked"
                    reasons.append("quote_unavailable_or_stale")
        if not reasons:
            reasons.append("eligible_for_revalidation")
        out.append({
            "id": int(r["id"]),
            "symbol": sym,
            "horizon": horizon,
            "state": r["state"],
            "queued_at": r.get("queued_at"),
            "expires_at": r.get("expires_at"),
            "age_s": max(0, now - int(r["queued_at"])) if r.get("queued_at") else None,
            "classification": classification,
            "reasons": reasons,
        })
    return out


def revalidate_for_requeue(
    conn,
    row: dict,
    *,
    now: int,
    quote: dict | None,
    gate_verdict: dict | None,
    authorized_horizons: set[str] | None,
) -> tuple[bool, str]:
    """Revalidate a historical/expired row before requeueing. Explicitly refuses stale BUY replays."""
    now = int(now)
    if str(row.get("decision_action") or row.get("action") or "").upper() == "BUY" or row.get("is_stale_buy_replay"):
        return False, "stale_buy_replay_prohibited"
    sym = str(row.get("symbol") or "")
    horizon = str(row.get("horizon") or "")
    try:
        research_settings(sym)
    except Exception:
        return False, "invalid_symbol"
    if authorized_horizons is not None and horizon not in authorized_horizons:
        return False, f"horizon_unauthorized:{horizon}"
    if not isinstance(quote, dict) or quote.get("source") != "LIVE":
        return False, "stale_or_missing_quote"
    trade_time = quote.get("trade_time")
    if not isinstance(trade_time, (int, float)) or not (-5 <= now - trade_time <= 60):
        return False, "quote_expired"
    ttl = _row_ttl_s(horizon)
    queued_at = row.get("queued_at")
    if isinstance(queued_at, (int, float)) and now - queued_at > ttl:
        return False, "evidence_stale_for_horizon"
    if not isinstance(gate_verdict, dict) or gate_verdict.get("verdict") != "PASS":
        return False, "investor_gate_not_pass"
    exp = gate_verdict.get("expires_at")
    if isinstance(exp, (int, float)) and exp <= now:
        return False, "investor_gate_expired"
    existing = conn.execute(
        "SELECT id FROM shortlist_research WHERE symbol=? AND horizon=? AND state IN ('QUEUED','DISPATCHED') AND id<>? LIMIT 1",
        (sym, horizon, int(row.get("id") or -1)),
    ).fetchone()
    if existing:
        return False, "duplicate_open_job"
    return True, "ok"


class ResearchDispatcher:
    def __init__(self, store, *, begin=research_state.begin):
        self.store, self.begin = store, begin
        with store.connect() as conn:
            _ensure_schema(conn)

    def enqueue(self, conn, dossier, *, trigger_key: str | None, now: int, ttl_s: int | None = None) -> int | None:
        """Dedup by evidence; supersede older QUEUED rows for the same (symbol, horizon) (I6)."""
        expires_at = min(next_ist_trading_day_boundary(now), int(now) + _row_ttl_s(dossier.horizon, ttl_s))
        cur = conn.execute("""INSERT INTO shortlist_research(symbol,horizon,fingerprint,trigger_key,state,queued_at,expires_at)
            VALUES(?,?,?,?,'QUEUED',?,?) ON CONFLICT(symbol,horizon,fingerprint) DO UPDATE SET state='QUEUED',
            trigger_key=excluded.trigger_key,queued_at=excluded.queued_at,expires_at=excluded.expires_at,
            research_id=NULL,dispatched_at=NULL,completed_at=NULL,outcome=NULL
            WHERE state IN ('DROPPED','FAILED','EXPIRED_UNRUN') OR (state='DONE' AND ? IS NOT NULL AND completed_at<=?)""",
                           (dossier.symbol, dossier.horizon, dossier.fingerprint, trigger_key, now, expires_at, ttl_s,
                            now - (ttl_s or 0)))
        if not cur.rowcount:
            return None
        superseded_outcome = json.dumps({"reason": "superseded_by_newer_evidence", "superseded_at": int(now)})
        conn.execute(
            "UPDATE shortlist_research SET state='DROPPED', outcome=? "
            "WHERE symbol=? AND horizon=? AND state='QUEUED' AND fingerprint<>?",
            (superseded_outcome, dossier.symbol, dossier.horizon, dossier.fingerprint),
        )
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
            expire_stale(conn, now)
            # research_state allows up to MAX_CONCURRENT_INDIVIDUAL running individual jobs in parallel.
            jobs = self._outstanding(conn)
            slots = settings.outstanding_ai_jobs - jobs
            if window == "market":
                slots = min(slots, settings.market_ai_per_cycle - cycle_dispatched)
            # hard daily cap: assume every in-flight job spends its full allowance
            used_today = self.usage_today(conn, now=now)["calls"]
            daily_cap, _ = effective_daily_cap(conn, settings, now=now, used_today=used_today)
            free = daily_cap - used_today - jobs * CALLS_PER_JOB
            queued = conn.execute(
                "SELECT id,symbol,trigger_key,queued_at FROM shortlist_research "
                "WHERE state='QUEUED' AND (expires_at IS NULL OR expires_at>?)",
                (int(now),),
            ).fetchall()
            try:
                held_syms = {r[0].upper() for r in conn.execute("SELECT symbol FROM positions WHERE quantity > 0")}
            except sqlite3.OperationalError:
                held_syms = set()
            try:
                cat_elig: dict[str, int] = {}
                for sym, elig in conn.execute("SELECT UPPER(symbol), MAX(eligible) FROM discovery_catalog WHERE active=1 GROUP BY UPPER(symbol)"):
                    cat_elig[sym] = int(elig or 0)
            except sqlite3.OperationalError:
                cat_elig = {}
            if cat_elig:
                keep_queued = []
                for r in queued:
                    sym_u = (r["symbol"] or "").upper()
                    is_prio = (r["trigger_key"] or "").startswith(_PRIORITY_KEYS)
                    if not is_prio and sym_u not in held_syms and cat_elig.get(sym_u) == 0:
                        conn.execute("UPDATE shortlist_research SET state='DROPPED',outcome=? WHERE id=?",
                                     (json.dumps({"reason": "ineligible_in_catalog"}), r["id"]))
                        continue
                    keep_queued.append(r)
                queued = keep_queued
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
