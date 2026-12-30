"""Streaming five-stage shortlist pipeline (DS 7, 11). One scheduler for all modes (U5).

Stage 1 features stream in chunks through an asyncio.Queue(maxsize=8) into the Stage-2 pool; promotions run Stage 3
dossiers at once; passing AI-cutoff dossiers queue Stage-4 research (existing focused jobs, caps in the dispatcher);
Stage 5 consolidates and publishes progressively. Nothing here creates orders, positions or decisions, and Stage 5 is
only a hint to the engine. All SQLite work runs in the threadpool.
"""
import asyncio
import hashlib
import json
import os
import sqlite3
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

from fastapi.concurrency import run_in_threadpool

from backend import activity
from backend import pit_snapshots
from backend import shortlist_brain as brain
from backend import shortlist_data as data
from backend import shortlist_features as sf
from backend import shortlist_rank as rank
from backend import shortlist_store as sstore
from backend import shortlist_triggers as trig
from backend.lifecycle import IST
from backend.market_intelligence import quote_data
from backend.shortlist_config import current_window, load_settings, quotas, should_run
from backend import shortlist_detail as detail
from backend.shortlist_detail import build_dossier, default_sources, load_dossier, save_dossier
from backend.shortlist_recovery import RESUMABLE, call, ensure_schema, mark_recovered
from backend.shortlist_research import ResearchDispatcher
from backend.shortlist_resident import ResidentShortlist
from backend.shortlist_scheduler import AimdLane, ReadBudget, ShortlistScheduler, default_lanes
from backend.shortlist_types import HORIZONS, Candidate, Priority
from backend.upstox import INDEX_KEYS, MarketError

HEARTBEAT_S = 30
WAKE_EVERY_S = 60
QUEUE_SIZE = 8
INTRADAY_QUOTE_AGE_S = 60
NEWS_LATE_WINDOW_S = 48 * 3600  # late official items older than this are not re-scanned
NEWS_FLOOR = 65  # same floor intelligence uses: official filings (70) and risk topics (80) clear it, plain media (40) does not
STALL_AFTER_S = 900  # no stage progress for this long: the supervisor ends the cycle as INTERRUPTED
QUOTE_STAGE_TIMEOUT_S = 120.0  # bounded wall-clock timeout per quote wave so failures never block Stage 1
CANCEL_GRACE_S = 10  # a cancelled cycle gets this long to unwind; the supervisor never waits on it forever
NEWS_WAITING_FOR = ["stage3_dossier", "stage4_research", "stage5_consolidation"]


# ---------------------------------------------------------------- research boundary (T10 -> T11 contract)

def research_view(row: dict | None) -> dict | None:
    """Map a DONE shortlist_research row to the brain's research contract:
    {status, approvals, objections, finding_id, fingerprint, completed_at, ref_close}.
    Fields that collect() already provides pass through unchanged; older rows are derived with the research.py rule
    (APPROVE without objections; Critical Review does not count when the investor gate is not PASS)."""
    if not row or row.get("state") != "DONE" or not isinstance(row.get("outcome"), dict):
        return None
    o = row["outcome"]
    reports = [r for r in o.get("reports") or [] if isinstance(r, dict)]
    evidence = o.get("evidence") or {}
    gate = evidence.get("investor_gate") if isinstance(evidence, dict) else None
    gate_fails = isinstance(gate, dict) and gate.get("verdict") != "PASS"
    approvals = len({r.get("agent", i) for i, r in enumerate(reports) if r.get("state") == "APPROVE"
                     and not r.get("objections") and not (gate_fails and r.get("agent") == "Critical Review")})
    market = evidence.get("market") if isinstance(evidence, dict) else None
    derived = {"status": o.get("stage"), "approvals": approvals, "objections": sum(bool(r.get("objections")) for r in reports),
               "finding_id": f"{o.get('research_id') or row.get('research_id')}:{o.get('symbol') or row.get('symbol')}",
               "fingerprint": row.get("fingerprint"), "completed_at": o.get("completed_at") or row.get("completed_at"),
               "ref_close": market.get("quote") if isinstance(market, dict) else None}
    return {k: o.get(k, v) if k in o else v for k, v in derived.items()}


def research_freshness(view: dict | None, *, fingerprint: str, horizon: str, price: float | None, now: float,
                       triggers_since: int, settings) -> str | None:
    """None when there is no research. A different evidence fingerprint, a pending trigger, TTL expiry or a drift
    beyond the limit is STALE; a missing price or reference close is UNAVAILABLE (never assumed fresh)."""
    if view is None:
        return None
    ref, done = view.get("ref_close"), view.get("completed_at")
    drift = abs(price - ref) / ref * 100 if price and ref else None
    return trig.freshness_label(
        age_s=None if done is None else now - done, ttl_s=settings.ttl_seconds[horizon], drift_pct=drift,
        drift_limit=settings.drift_pct[horizon], trigger_pending=triggers_since > 0 or view.get("fingerprint") != fingerprint,
        blocked=False, available=bool(price and ref))


def sweep_triggers(conn, *, now: int, ttl_s: int = 86400) -> int:
    """Transition stale/expired NEW shortlist_triggers out of NEW into terminal SUPPRESSED state."""
    day_start = int(datetime.fromtimestamp(now, IST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    cutoff = min(now - ttl_s, day_start)
    cur = conn.execute(
        """UPDATE shortlist_triggers
           SET state='SUPPRESSED', handled_at=?, outcome=?
           WHERE state='NEW' AND detected_at < ?""",
        (now, json.dumps({"status": "EXPIRED", "reason": "ttl_or_day_boundary", "expired_at": now}), cutoff),
    )
    return cur.rowcount or 0


def handle_symbol_triggers(conn, symbol: str, *, now: int, outcome: dict | None = None) -> int:
    """Transition NEW shortlist_triggers for a processed symbol out of NEW into terminal DONE state."""
    norm = pit_snapshots.normalize_symbol(symbol)
    if not norm:
        return 0
    payload = json.dumps(outcome or {"status": "HANDLED", "symbol": norm})
    cur = conn.execute(
        """UPDATE shortlist_triggers
           SET state='DONE', handled_at=?, outcome=?
           WHERE state='NEW' AND UPPER(REPLACE(REPLACE(symbol, 'NSE:', ''), 'BSE:', '')) = ?""",
        (now, payload, norm),
    )
    return cur.rowcount or 0


# ---------------------------------------------------------------- local reads (threadpool)

def default_universe(store) -> list[dict]:
    """Eligible, active discovery catalog rows scoped to active exchange focus (always retaining held positions)."""
    from backend.discovery_policy import active_exchange
    try:
        with store.connect() as conn:
            focus = active_exchange(conn)
            if focus in ("NSE", "BSE"):
                rows = conn.execute(
                    "SELECT instrument_key,symbol FROM discovery_catalog "
                    "WHERE eligible=1 AND active=1 AND (exchange=? OR symbol IN (SELECT symbol FROM positions WHERE quantity > 0)) "
                    "ORDER BY instrument_key",
                    (focus,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT instrument_key,symbol FROM discovery_catalog WHERE eligible=1 AND active=1 "
                                    "ORDER BY instrument_key").fetchall()
    except sqlite3.OperationalError:
        return []
    return [{"instrument_key": k, "symbol": s, "isin": (k.partition("|")[2] or None)} for k, s in rows]


def _reference(store) -> dict[str, str]:
    """Newest imported exchange session per venue; the feature reference. Empty when nothing is imported."""
    try:
        with store.connect() as conn:
            return dict(conn.execute("SELECT exchange, MAX(session_date) FROM exchange_archive_files GROUP BY exchange"))
    except sqlite3.OperationalError:
        return {}


def _bars(store, key: str, before: str) -> list[dict]:
    sql = "WITH " + sf._BEST + " SELECT d,c,v FROM best WHERE k=:key AND d<:before ORDER BY d"
    try:
        with store.connect() as conn:
            rows = conn.execute(sql, {"keys": json.dumps([key]), "key": key, "before": before}).fetchall()
    except sqlite3.OperationalError:
        return []
    return [{"time": int(datetime.fromisoformat(d).replace(tzinfo=IST).timestamp()), "close": c, "volume": v}
            for d, c, v in rows]


def cached_setup(store, key: str | None, symbol: str, now: float) -> dict | None:
    """The 9-point setup score from local daily bars only (T9 left `setup` unwired because collect_setup fetches
    candles and quotes through the market client). Hourly bars and breadth are not cached, so the score stays
    INSUFFICIENT_DATA with its warnings instead of being guessed."""
    from backend.setup_score import SetupRequest, score_setup
    if not key:
        return None
    at = datetime.fromtimestamp(now, IST)
    daily = _bars(store, key, at.date().isoformat())
    if not daily:
        return None
    exchange = "NSE" if key.startswith("NSE_") else "BSE"
    request = SetupRequest(symbol=pit_snapshots.normalize_symbol(symbol), exchange=exchange,
                           entry_price=min(100_000_000, max(1, round(daily[-1]["close"] * 100))))
    nifty = _bars(store, INDEX_KEYS["NIFTY 50"], at.date().isoformat())
    out = score_setup(request, at, daily[-180:], nifty[-100:], [], None, None, None)
    return {"score": out["score"], "verdict": out["verdict"], "warnings": out["data_warnings"][:5], "source": "LOCAL_BARS"}


def _positions(store) -> list[dict]:
    try:
        with store.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT p.symbol, p.quantity, p.average_price, m.stop FROM positions p "
                                                  "LEFT JOIN managed_positions m USING(symbol) ORDER BY p.symbol")]
    except sqlite3.OperationalError:
        return []


def _latest_done(conn, symbol, horizon):
    r = conn.execute("SELECT * FROM shortlist_research WHERE symbol=? AND horizon=? AND state='DONE' "
                     "ORDER BY completed_at DESC, id DESC LIMIT 1", (symbol, horizon)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["outcome"] = json.loads(d["outcome"]) if d["outcome"] else None
    return d


def _normalize(record, now):
    if not isinstance(record, dict):
        return None
    if "last_price" in record:
        return quote_data(record, now)[0]
    return record if record.get("price") else None


def _db_code(error) -> str:
    """Bounded reason code for a SQLite failure (never the raw message)."""
    text = str(error).lower()
    return ("db_locked" if "locked" in text or "busy" in text else "db_missing_table" if "no such table" in text
            else "db_corrupt" if "malformed" in text or "not a database" in text or "corrupt" in text else "db_error")


def _weekday_sessions(after: str | None, today: date, limit: int = 10) -> list[str]:
    """Weekday dates after `after` and before today (weekday fallback; holidays simply stay missing)."""
    if not after:
        return []
    out, d = [], date.fromisoformat(after) + timedelta(days=1)
    while d < today and len(out) < limit:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


# ---------------------------------------------------------------- the pipeline

class _Progress:
    """Market seen by gap recovery: each finished candle range counts as stage progress, so a long recovery that keeps
    moving is not cancelled as stalled (I3), while one that hangs on a single call still is."""

    def __init__(self, market, touch):
        self._market, self._touch = market, touch

    def candles(self, *args, **kwargs):
        try:
            return self._market.candles(*args, **kwargs)
        finally:
            self._touch()

    def __getattr__(self, name):
        return getattr(self._market, name)


def default_scheduler() -> ShortlistScheduler:
    """The shared scheduler (U5). Stage-3 dossiers get their own lane: they are local reads plus a few short commits,
    and the cpu_db lane's 250 ms latency target (meant for feature chunks) would otherwise back them off for minutes."""
    lanes = default_lanes()
    lanes["stage3"] = AimdLane("stage3", maximum=2, target_ms=None)
    return ShortlistScheduler(lanes=lanes, budget=ReadBudget(share=0.5))


def _empty_horizon_coverage() -> dict:
    return {
        h: {
            "evaluated": 0,
            "admitted": 0,
            "rejected": 0,
            "rejection_reasons": {},
            "_completeness_sum": 0.0,
            "history_buckets": {b: 0 for b in rank.HISTORY_BUCKETS},
            "fundamentals": {"fresh": 0, "stale": 0, "missing": 0},
        }
        for h in HORIZONS
    }


def _finalize_horizon_coverage(raw: dict) -> dict:
    out = {}
    for h in HORIZONS:
        entry = raw.get(h) or {}
        evaluated = int(entry.get("evaluated", 0))
        csum = float(entry.get("_completeness_sum", 0.0))
        out[h] = {
            "evaluated": evaluated,
            "admitted": int(entry.get("admitted", 0)),
            "rejected": int(entry.get("rejected", 0)),
            "rejection_reasons": dict(entry.get("rejection_reasons") or {}),
            "avg_data_completeness": round(csum / evaluated, 4) if evaluated else 0.0,
            "history_buckets": {b: int((entry.get("history_buckets") or {}).get(b, 0)) for b in rank.HISTORY_BUCKETS},
            "fundamentals": {k: int((entry.get("fundamentals") or {}).get(k, 0)) for k in ("fresh", "stale", "missing")},
        }
    return out


@dataclass
class _Cycle:
    id: str
    window: str
    work: frozenset
    estop: bool
    settings: object
    now: int
    reference: dict
    pool: object = None
    quotes: dict = field(default_factory=dict)
    features: dict = field(default_factory=dict)
    fundamentals: dict = field(default_factory=dict)
    futures: dict = field(default_factory=dict)
    dispatched: int = 0
    cursor: dict = field(default_factory=dict)
    dossiers: int = 0
    session_share: bool = False
    failed_quotes: dict = field(default_factory=dict)
    auth_failed: str | None = None
    catalog_stats: dict = field(default_factory=dict)
    effective_reference: dict = field(default_factory=dict)
    submitted_stage3: set = field(default_factory=set)
    horizon_coverage: dict = field(default_factory=_empty_horizon_coverage)


class ShortlistPipeline:
    def __init__(self, market, research_service, *, clock=time, sources_factory=default_sources,
                 dispatcher_factory=ResearchDispatcher, scheduler_factory=None, universe=default_universe,
                 market_settings=None, bhavcopy_fetch=None, news_block=None, poll_s: float | None = None,
                 stall_after_s: float = STALL_AFTER_S, quote_timeout_s: float = QUOTE_STAGE_TIMEOUT_S):
        from backend.upstox import load_settings as upstox_settings
        self.market, self.research, self.clock = market, research_service, clock
        self.sources_factory, self.dispatcher_factory, self.universe = sources_factory, dispatcher_factory, universe
        self.market_settings = market_settings or upstox_settings
        self.bhavcopy_fetch = bhavcopy_fetch or (lambda url: None)  # no source is verified by default (U3)
        self.news_block, self.poll_s, self.stall_after_s = news_block, poll_s, stall_after_s
        self.quote_timeout_s = quote_timeout_s
        self._progress_m = self._progress_at = None  # monotonic / wall time of the last stage progress
        self.scheduler = (scheduler_factory or default_scheduler)()
        self.events: deque = deque(maxlen=2000)
        self.resident = ResidentShortlist()  # readers: self.resident.current(), the last complete generation
        self._wake = asyncio.Event()
        self._last_wake = None
        self._sched_task = None
        self._dispatch_lock = asyncio.Lock()
        self._cycle_lock = asyncio.Lock()
        self._active_ctx = None
        self._pressure = None
        self._dispatcher = None
        self._news_seen = None
        self._beat_started = None
        self._status = {"stage": "IDLE", "window": None, "scanned": 0, "remaining": 0, "universe": 0, "speed": None,
                        "eta_s": None, "samples": 0, "current": None, "delays": [], "cycle_id": None, "trigger": None,
                        "modes": [], "emergency_stop": False, "pool": {}, "next": {}, "last_ok": {}, "data": {},
                        "resources": {}, "resident": {}}

    # ------------------------------------------------------------ control and telemetry
    def wake(self, reason: str, *, force: bool = False) -> bool:
        now = self.clock.monotonic()
        if not force and self._last_wake is not None and now - self._last_wake < WAKE_EVERY_S:
            return False
        self._last_wake = now
        self.events.append(("wake", reason))
        self._wake.set()
        return True

    def status(self) -> dict:
        """In-memory telemetry in the shape shortlist_routes (T13) reads. Speed is measured (None until sampled);
        `blocked` lists per-symbol blocks only, Emergency Stop is pipeline.emergency_stop."""
        st = self._status
        stage = st["stage"]
        if stage in ("FAILED", "ERROR", "INTERRUPTED"):
            scan_status = "FAILED"
        elif stage in ("RUNNING", "STAGE1"):
            scan_status = "RUNNING"
        elif st["universe"] and st["scanned"] >= st["universe"] and st["remaining"] == 0:
            scan_status = "PARTIAL" if (st["delays"] or st["data"].get("quotes_failed")) else "COMPLETED"
        elif st["scanned"] > 0:
            scan_status = "PARTIAL"
        else:
            scan_status = "QUEUED"
        pipe = {k: st[k] for k in ("stage", "window", "modes", "cycle_id", "trigger", "emergency_stop")}
        pipe["scan_status"] = scan_status
        return {"pipeline": pipe,
                "stage1": {"universe": st["universe"], "scanned": st["scanned"], "remaining": st["remaining"]},
                "speed": {"instruments_per_s": st["speed"], "reviews_per_h": None, "eta_s": st["eta_s"],
                          "samples": st["samples"]},
                "pool": dict(st["pool"]), "delays": list(st["delays"])[-10:], "blocked": [], "current": st["current"],
                "next": dict(st["next"]), "last_ok": dict(st["last_ok"]), "data": dict(st["data"]),
                "progress": {"last_chunk_at": self._progress_at, "age_s": None if self._progress_m is None else
                             round(self.clock.monotonic() - self._progress_m, 1)},
                "resources": dict(st["resources"]), "resident": dict(st["resident"]), "scheduler": self.scheduler.snapshot(),
                "lanes": [lane.snapshot() for lane in self.scheduler.lanes.values()]}

    def _event(self, kind, **detail):
        self.events.append((kind, detail))

    def _touch(self):
        self._progress_m, self._progress_at = self.clock.monotonic(), int(self.clock.time())

    def _now(self) -> int:
        """Wall time at the moment of use; the cycle's `now` is frozen at its start (MR-08)."""
        return int(self.clock.time())

    def _delay(self, what, error):
        self._status["delays"].append({"code": what, "message": str(error)[:200], "since": int(self.clock.time())})
        self._status["delays"] = self._status["delays"][-20:]

    # ------------------------------------------------------------ worker
    async def worker(self, store, shutdown: asyncio.Event) -> None:
        beat = asyncio.create_task(self._heartbeat(store, shutdown))
        stop = asyncio.Event()
        self._sched_task = asyncio.create_task(self.scheduler.run(stop))
        trigger = "startup"
        try:
            while not shutdown.is_set():
                woken = self._wake.is_set()
                self._wake.clear()
                try:
                    result = await self.run_cycle(store, trigger="wake" if woken and trigger != "startup" else trigger)
                except Exception as e:  # noqa: BLE001 - one failed cycle must not stop monitoring
                    self._delay("cycle", e)
                    result = {"next_in_s": 60}
                trigger = "schedule"
                wait = self.poll_s if self.poll_s is not None else result.get("next_in_s", 900)
                waiters = [asyncio.create_task(shutdown.wait()), asyncio.create_task(self._wake.wait())]
                await asyncio.wait(waiters, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                for w in waiters:
                    w.cancel()
        finally:
            stop.set()
            await asyncio.gather(self._sched_task, return_exceptions=True)
            self._sched_task = None
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
            if self._beat_started:
                await run_in_threadpool(sstore.write_heartbeat, sstore.heartbeat_path(store), pid=os.getpid(),
                                        started_at=self._beat_started, now=self.clock.time(),
                                        stopped_at=self.clock.time(), reason="app_closed")

    async def _heartbeat(self, store, shutdown):
        """A file, not SQLite (idle rule). Written every 30 s while enabled; stopped_at is set by worker()."""
        while not shutdown.is_set():
            settings = await run_in_threadpool(load_settings, store)
            if settings.enabled:
                self._beat_started = self._beat_started or self.clock.time()
                await run_in_threadpool(sstore.write_heartbeat, sstore.heartbeat_path(store), pid=os.getpid(),
                                        started_at=self._beat_started, now=self.clock.time())
            try:
                await asyncio.wait_for(shutdown.wait(), HEARTBEAT_S)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------ one cycle (R2-R7)
    def _read_state(self, store):
        settings = load_settings(store)
        try:
            estop = store.setting("emergency_stop") == "true"
        except TypeError:  # setting row absent
            estop = False
        return settings, estop

    def _force_close_interrupted(self, store, ctx) -> None:
        with store.connect() as conn:
            conn.execute("UPDATE shortlist_cycles SET ended=?, state='INTERRUPTED' WHERE id=? AND state='RUNNING'",
                         (int(self.clock.time()), ctx.id))
            conn.commit()

    def _build_data_summary(self, store, ctx) -> dict:
        """Honest full-universe freshness breakdown distinguishing historical cached bars from live quotes."""
        keys = list(self._by_key)
        feats = dict(ctx.features)
        missing_keys = [k for k in keys if k not in feats]
        if missing_keys:
            with store.connect() as conn:
                feats = {**sf.load_features(conn, missing_keys), **feats}
        ref_imported = bool(ctx.reference)
        ref_by_venue = dict(ctx.effective_reference or ctx.reference)
        if not ref_by_venue:
            latest_all = max((getattr(row, "session_date", None) or "" for row in feats.values()), default="")
            if latest_all:
                ref_by_venue = {"NSE": latest_all, "BSE": latest_all}
        fallback_ref = max(ref_by_venue.values(), default="")
        bars_fresh = bars_stale = bars_missing = 0
        latest_session = None
        for k in keys:
            row = feats.get(k)
            d = getattr(row, "session_date", None) if row is not None else None
            if not d or not (getattr(row, "bars", 0) or 0):
                bars_missing += 1
                continue
            if latest_session is None or d > latest_session:
                latest_session = d
            vref = ref_by_venue.get(k.partition("_")[0]) or fallback_ref
            if vref and d >= vref:
                bars_fresh += 1
            else:
                bars_stale += 1
        now = self._now()
        live_fresh = 0
        for q in ctx.quotes.values():
            tt = q.get("trade_time") if isinstance(q, dict) else None
            if tt and now - tt <= INTRADAY_QUOTE_AGE_S:
                live_fresh += 1
        live_stale = len(ctx.quotes) - live_fresh
        q_source = "LIVE_QUOTES" if live_fresh > 0 else ("AUTH_FAILED" if ctx.auth_failed else "UNAVAILABLE")
        out = {
            "reference": dict(ctx.reference),
            "universe": dict(ctx.catalog_stats),
            "bars": {
                "source": "HISTORICAL_CACHE",
                "reference_imported": ref_imported,
                "latest_session": latest_session,
                "total": len(keys),
                "processed": len(feats),
                "fresh": bars_fresh,
                "stale": bars_stale,
                "missing": bars_missing,
                "unavailable": bars_missing,
            },
            "quotes": {
                "source": q_source,
                "fresh": live_fresh,
                "stale": live_stale,
                "failed": len(ctx.failed_quotes),
                "unavailable": max(0, len(keys) - live_fresh - live_stale),
            },
        }
        if ctx.failed_quotes:
            out["quotes_failed"] = dict(ctx.failed_quotes)
        return out

    async def run_cycle(self, store, *, trigger: Literal["startup", "schedule", "wake", "event"]) -> dict:
        """Supervisor: the cycle runs as a task; no stage progress for `stall_after_s` cancels it (INTERRUPTED), so a
        hung stage can never block the next cycle. A heartbeat is not progress."""
        if self._cycle_lock.locked():
            return {"ran": False, "reason": "already_running", "next_in_s": 5}
        async with self._cycle_lock:
            task = asyncio.ensure_future(self._run_cycle(store, trigger=trigger))
            self._touch()
            try:
                while True:
                    await asyncio.wait({task}, timeout=min(5.0, self.stall_after_s / 4))
                    if task.done():
                        return task.result()
                    if self.clock.monotonic() - self._progress_m > self.stall_after_s:
                        task.cancel()
                        await asyncio.wait({task}, timeout=CANCEL_GRACE_S)
                        if self._active_ctx is not None:
                            await run_in_threadpool(self._force_close_interrupted, store, self._active_ctx)
                        self._status.update(stage="INTERRUPTED", current=None)
                        self._delay("stalled", f"no stage progress for {self.stall_after_s:g}s")
                        return {"ran": False, "reason": "stalled", "next_in_s": 60}
            except asyncio.CancelledError:
                task.cancel()
                await asyncio.wait({task}, timeout=CANCEL_GRACE_S)
                if self._active_ctx is not None:
                    try:
                        self._force_close_interrupted(store, self._active_ctx)
                    except Exception:  # noqa: BLE001 - best-effort cleanup on cancellation
                        pass
                raise

    async def _run_cycle(self, store, *, trigger) -> dict:
        settings, estop = await run_in_threadpool(self._read_state, store)
        now = int(self.clock.time())
        window = current_window(now, settings, trading_day=None)  # ponytail: weekday fallback until a calendar is wired
        decision = should_run(settings, window, emergency_stop=estop, woken=trigger in ("startup", "wake"))
        self._status.update(window=window.name, trigger=trigger, emergency_stop=estop,
                            modes=[m for m in ("continuous", "on_demand", "scheduled") if getattr(settings, m)],
                            next={"window_at": window.next_change_at})
        if not decision.run:  # disabled or outside the scheduled windows: write nothing
            self._status["stage"] = "IDLE" if decision.reason != "disabled" else "DISABLED"
            return {"ran": False, "reason": decision.reason, "next_in_s": 60}
        started_here = False
        if self._sched_task is None or self._sched_task.done():
            stop = asyncio.Event()
            self._sched_task, self._sched_stop, started_here = asyncio.create_task(self.scheduler.run(stop)), stop, True
        ctx = None
        try:
            ctx = await run_in_threadpool(self._open, store, settings, window.name, decision.workload, estop, trigger, now)
            self._active_ctx = ctx
            self._status["delays"] = []
            self._status.update(stage="RUNNING", cycle_id=ctx.id,
                                data={"reference": ctx.reference, "universe": dict(ctx.catalog_stats)})
            self._touch()
            await run_in_threadpool(self._warmup_resident, store, ctx)
            await self._positions(store, ctx)                                   # R2 (P0)
            self._touch()
            await run_in_threadpool(self._news_triggers, store, ctx)            # news stories -> triggers
            if trigger in ("startup", "wake") or "backfill" in ctx.work:
                await self._gap_recovery(store, ctx, trigger)                   # R3
            await self._previous_shortlist(store, ctx)                          # R4 (P2)
            await self._stage1(store, ctx)                                      # R5 -> stages 2, 3, 4, 5 streaming
            if "stage3" in ctx.work and ctx.pool is not None:
                for h in HORIZONS:
                    ctx.pool.fill_open_stages(h)
                    for ident in list(ctx.pool.members[h]["detail"]):
                        cand = ctx.pool.items[h].get(ident)
                        if cand is not None and (h, cand.instrument_key) not in ctx.submitted_stage3:
                            self._submit_stage3(store, ctx, cand, Priority.P3_PROMOTION)
            self._status["data"] = await run_in_threadpool(self._build_data_summary, store, ctx)
            await self._finish_stage3(ctx)
            self._touch()
            await self._research_round(store, ctx)                              # R6 + Stage 4 completion -> Stage 5
            self._status["data"] = await run_in_threadpool(self._build_data_summary, store, ctx)
            stats = await run_in_threadpool(self._close, store, ctx, "COMPLETE")
            nxt = settings.rescore_minutes * 60 if window.name == "market" else 900
            self._status.update(stage="IDLE", current=None, last_ok={**self._status["last_ok"], "cycle_at": now},
                                next={"window_at": window.next_change_at, "reassessment_at": now + nxt})
            return {"ran": True, "cycle_id": ctx.id, "window": window.name, "stats": stats, "next_in_s": nxt}
        except BaseException:
            if ctx is not None:
                for fut in ctx.futures.values():
                    fut.cancel()
                try:  # synchronous on purpose: this may run while the task is being cancelled
                    self._close(store, ctx, "INTERRUPTED")
                except Exception:  # noqa: BLE001 - recovery requeues RUNNING cycles anyway
                    pass
            self._status.update(stage="INTERRUPTED", current=None)
            raise
        finally:
            self._active_ctx = None
            if started_here:
                self._sched_stop.set()
                await asyncio.gather(self._sched_task, return_exceptions=True)
                self._sched_task = None

    def _open(self, store, settings, window, work, estop, trigger, now) -> _Cycle:
        with store.connect() as conn:
            ensure_schema(conn)
            session = conn.execute("SELECT 1 FROM trading_sessions WHERE state='ACTIVE'").fetchone()
            resumable = conn.execute(
                f"SELECT id,cursor FROM shortlist_cycles WHERE state IN ({','.join('?' * len(RESUMABLE))}) AND started>=? "
                "ORDER BY started DESC LIMIT 1", (*RESUMABLE, now - 86400)).fetchone()
            prior = conn.execute("SELECT stats FROM shortlist_cycles WHERE state='COMPLETE' AND window=? "
                                 "ORDER BY started DESC, rowid DESC LIMIT 1", (window,)).fetchone()
            conn.execute(f"UPDATE shortlist_cycles SET state='ABANDONED' WHERE state IN ({','.join('?' * len(RESUMABLE))})"
                         " AND started<?", (*RESUMABLE, now - 86400))
            try:
                cat_rows = conn.execute(
                    "SELECT exchange, eligible, COUNT(*) FROM discovery_catalog WHERE active=1 GROUP BY exchange, eligible"
                ).fetchall()
            except sqlite3.OperationalError:
                cat_rows = []
        if resumable:
            cid, cursor = resumable[0], json.loads(resumable[1] or "{}")
            with store.connect() as conn:
                conn.execute("UPDATE shortlist_cycles SET state='RUNNING', trigger=? WHERE id=?", (trigger, cid))
        else:
            cid, cursor = call(store, sstore.open_cycle, window=window, trigger=trigger, now=now), {}
        cutoffs = (json.loads(prior[0] or "{}").get("cutoffs") if prior else None) or {}
        q = quotas(settings, window)
        with store.connect() as conn:
            pool = rank.load_pool(conn, q, prior_cutoffs=cutoffs)
        universe = self.universe(store)
        if cat_rows:
            cstats = {"total": 0, "eligible": 0, "restricted": 0, "nse_total": 0, "bse_total": 0,
                      "nse_eligible": 0, "bse_eligible": 0}
            for ex, elig, cnt in cat_rows:
                cstats["total"] += cnt
                if elig:
                    cstats["eligible"] += cnt
                else:
                    cstats["restricted"] += cnt
                if ex == "NSE":
                    cstats["nse_total"] += cnt
                    if elig:
                        cstats["nse_eligible"] += cnt
                elif ex == "BSE":
                    cstats["bse_total"] += cnt
                    if elig:
                        cstats["bse_eligible"] += cnt
        else:
            cstats = {"total": len(universe), "eligible": len(universe), "restricted": 0,
                      "nse_total": sum(1 for u in universe if u["instrument_key"].startswith("NSE_")),
                      "bse_total": sum(1 for u in universe if u["instrument_key"].startswith("BSE_")),
                      "nse_eligible": sum(1 for u in universe if u["instrument_key"].startswith("NSE_")),
                      "bse_eligible": sum(1 for u in universe if u["instrument_key"].startswith("BSE_"))}
        if not any(pool.items[h] for h in HORIZONS):  # a cold pool waits for max(2 chunks, 10%) before promoting
            pool = rank.Pool(q, prior_cutoffs=cutoffs, warmup=max(2 * settings.chunk_size, -(-len(universe) // 10)))
        self.scheduler.budget.set_share(settings.read_share_session if session else settings.read_share_idle)
        try:
            from backend.research_pressure import ResearchPressure
            self._pressure = self._pressure or ResearchPressure()
            sample = self._pressure.sample(self.market)
            self._status["resources"] = sample
            self.scheduler.apply_pressure(sample["background_reduction"])
        except Exception as e:  # noqa: BLE001 - pressure sampling is advisory
            self._delay("pressure", e)
        if self._dispatcher is None:
            self._dispatcher = self.dispatcher_factory(store)
        self._sources = self.sources_factory(store)
        self._keys = {pit_snapshots.normalize_symbol(u["symbol"]): u for u in universe}
        self._by_key = {u["instrument_key"]: u for u in universe}
        if self._by_key:
            for h in HORIZONS:
                zero_q = q.get(h, {}).get("pool", 0) <= 0
                for ident, c in list(pool.items[h].items()):
                    if zero_q or c.instrument_key not in self._by_key:
                        pool._drop(h, ident)
        if self._sources.setup in (None, detail._ABSENT["setup"]):  # T9 left setup unwired; local bars only
            self._sources.setup = lambda symbol: cached_setup(
                store, (self._keys.get(pit_snapshots.normalize_symbol(symbol)) or {}).get("instrument_key"), symbol, now)
        ref = _reference(store)
        eff_ref = dict(ref)
        if not eff_ref:
            latest_all = ""
            with store.connect() as conn:
                for sql in (
                    "SELECT MAX(trade_date) FROM candle_cache_bars WHERE interval='1d'",
                    "SELECT MAX(session_date) FROM shortlist_eod_bars",
                    "SELECT MAX(session_date) FROM shortlist_features",
                ):
                    try:
                        val = conn.execute(sql).fetchone()[0]
                        if val and val > latest_all:
                            latest_all = val
                    except sqlite3.OperationalError:
                        continue
            if latest_all:
                eff_ref = {"NSE": latest_all, "BSE": latest_all}
        ctx = _Cycle(cid, window, work, estop, settings, now, ref, pool, session_share=bool(session),
                     catalog_stats=cstats, effective_reference=eff_ref)
        ctx.cursor = cursor
        self._event("cycle", id=cid, resumed=bool(resumable), window=window, trigger=trigger)
        return ctx

    def _close(self, store, ctx, state) -> dict:
        stats = {"cutoffs": ctx.pool.cutoffs() if ctx.pool else {}, "dossiers": ctx.dossiers, "dispatched": ctx.dispatched,
                 "scanned": self._status["scanned"], "estop": ctx.estop,
                 "horizon_coverage": _finalize_horizon_coverage(ctx.horizon_coverage)}
        if state == "COMPLETE":
            if ctx.pool is not None and "stage3" in ctx.work:
                call(store, rank.persist_pool, ctx.pool, now=ctx.now)
                self._prune_published(store, ctx)
                call(store, sstore.snapshot, label="cycle", now=ctx.now)
            elif ctx.pool is not None:
                call(store, rank.persist_pool, ctx.pool, now=ctx.now)
        with store.connect() as conn:  # close_cycle stamps wall time itself; set our clock's time explicitly
            conn.execute("UPDATE shortlist_cycles SET ended=?, state=?, stats=? WHERE id=?",
                         (int(self.clock.time()), state, json.dumps(stats, default=str), ctx.id))
        self._event("cycle_end", id=ctx.id, state=state)
        return stats

    def _prune_published(self, store, ctx):
        """After a full scan, a published row whose listing left its horizon's detail set (and is not held) goes."""
        held = {self._keys.get(pit_snapshots.normalize_symbol(p["symbol"]), {}).get("instrument_key")
                for p in _positions(store)}
        with store.connect() as conn:
            rows = conn.execute("SELECT horizon,symbol,instrument_key FROM shortlist_published").fetchall()
        for h in HORIZONS:
            keep = {ctx.pool.items[h][i].instrument_key for i in ctx.pool.members[h]["detail"] if i in ctx.pool.items[h]}
            gone = [s for hz, s, k in rows if hz == h and k not in keep and k not in held]
            if gone:
                call(store, sstore.unpublish, h, gone)

    # ------------------------------------------------------------ R2: positions first (P0)
    async def _quotes(self, store, ctx, keys, priority, max_age_s):
        if not keys:
            return {}
        if ctx.auth_failed:
            raw = await run_in_threadpool(data._reuse, store, keys, ctx.now, max_age_s)
            missing = {k: ctx.auth_failed for k in keys if k not in raw}
            if missing:
                ctx.failed_quotes.update(missing)
                self._status["data"] = {**self._status["data"], "quotes_failed": dict(ctx.failed_quotes)}
            out = {k: q for k, r in raw.items() if (q := _normalize(r, self._now()))}
            ctx.quotes.update(out)
            return out
        failed = {}
        try:
            settings = await run_in_threadpool(self.market_settings, store)
            raw = await asyncio.wait_for(
                data.bulk_quotes(self.market, settings, self.scheduler, keys, priority=priority, now=ctx.now,
                                 max_age_s=max_age_s, store=store, on_progress=self._touch),
                timeout=self.quote_timeout_s,
            )
        except asyncio.TimeoutError:
            msg = f"quote fetch timed out after {self.quote_timeout_s:g}s"
            timed_out = {k: msg for k in keys if k not in ctx.quotes}
            if timed_out:
                ctx.failed_quotes.update(timed_out)
                self._status["data"] = {**self._status["data"], "quotes_failed": dict(ctx.failed_quotes)}
            self._delay(f"quotes:{priority.name}", msg)
            return {}
        except getattr(data, "PartialQuoteError", ()) as e:  # keep every quote that did arrive; failures stay explicit
            raw, failed = e.records, e.failed
            if getattr(e, "auth_failed", False):
                ctx.auth_failed = next(iter(failed.values()), "Upstox auth failed")
            ctx.failed_quotes.update(failed)
            self._status["data"] = {**self._status["data"], "quotes_failed": dict(ctx.failed_quotes)}
            self._delay(f"quotes:{priority.name}", f"{len(failed)} quotes failed: {next(iter(failed.values()), '')}")
        except (MarketError, OSError, ValueError) as e:  # missing keys stay UNAVAILABLE
            if isinstance(e, MarketError) and e.status in (401, 403):
                ctx.auth_failed = str(e)
                ctx.failed_quotes.update({k: str(e) for k in keys if k not in ctx.quotes})
                self._status["data"] = {**self._status["data"], "quotes_failed": dict(ctx.failed_quotes)}
            self._delay(f"quotes:{priority.name}", e)
            return {}
        out = {k: q for k, r in raw.items() if (q := _normalize(r, self._now()))}
        ctx.quotes.update(out)
        return out

    async def _positions(self, store, ctx):
        self._status["current"] = "positions"
        held = await run_in_threadpool(_positions, store)
        keys = [self._keys[pit_snapshots.normalize_symbol(p["symbol"])]["instrument_key"]
                for p in held if pit_snapshots.normalize_symbol(p["symbol"]) in self._keys]
        quotes = await self._quotes(store, ctx, keys, Priority.P0_POSITIONS, ctx.settings.position_quote_seconds)
        by_symbol = {pit_snapshots.normalize_symbol(self._by_key[k]["symbol"]): {"ltp": q.get("price")}
                     for k, q in quotes.items()}
        rows = [{"id": p["symbol"], "symbol": p["symbol"],
                 "isin": (self._keys.get(pit_snapshots.normalize_symbol(p["symbol"])) or {}).get("isin"),
                 "entry_price": p["average_price"], "stop_price": p["stop"]} for p in held]
        found = trig.deterioration_triggers(positions=rows, quotes=by_symbol, gate_rows={}, research_labels={},
                                            settings=ctx.settings)
        if found:
            await run_in_threadpool(call, store, trig.record, found, now=ctx.now)
        if quotes:
            self._status["last_ok"] = {**self._status["last_ok"], "positions_at": ctx.now}
        self._event("positions", keys=keys, quotes=len(quotes))

    def _news_triggers(self, store, ctx) -> list[str]:
        """New news stories (id > last seen) with a matched issuer become idempotent triggers. Headlines are never
        copied into triggers or activity text (untrusted). Writes only when a new trigger is recorded."""
        try:
            with store.connect() as conn:
                sweep_triggers(conn, now=ctx.now)
                if self._news_seen is None:  # resume from the newest story already turned into a trigger
                    self._news_seen = conn.execute(
                        "SELECT COALESCE(MAX(CAST(substr(source_ref, 6) AS INTEGER)), 0) FROM shortlist_triggers "
                        "WHERE source_ref LIKE 'news:%'").fetchone()[0]
                # window end is taken without the JOIN, so a window of issuer-less stories still advances the cursor
                window_end = conn.execute("SELECT MAX(id) FROM (SELECT id FROM news_stories WHERE id>? ORDER BY id LIMIT 200)",
                                          (self._news_seen,)).fetchone()[0]
                rows = conn.execute(
                    """SELECT s.id, s.category, s.best_class, s.risk_topic, i.symbol, i.isin FROM news_stories s
                       JOIN news_story_issuers i ON i.story_id=s.id
                       WHERE s.id>? AND s.id<=? ORDER BY s.id""",
                    (self._news_seen, window_end or self._news_seen)).fetchall()
                # a later official item on a story already past the cursor: stateless and idempotent. It is covered
                # when a trigger for that story/issuer was detected at or after the item arrived; otherwise it gets its own key
                late = conn.execute(
                    """SELECT n.story_id||':'||i.isin||':'||n.id, s.category, n.item_class, s.risk_topic, i.symbol, i.isin
                       FROM news_items n JOIN news_item_issuers i ON i.item_id=n.id JOIN news_stories s ON s.id=n.story_id
                       WHERE n.item_class IN ('exchange_filing','regulatory','company_disclosure') AND n.story_id<=?
                         AND n.retrieved_at>? AND NOT EXISTS (SELECT 1 FROM shortlist_triggers t
                           WHERE (t.source_ref='news:'||n.story_id||':'||i.isin AND t.detected_at>=n.retrieved_at)
                              OR t.source_ref='news:'||n.story_id||':'||i.isin||':'||n.id)
                       ORDER BY n.id LIMIT 200""", (self._news_seen, ctx.now - NEWS_LATE_WINDOW_S)).fetchall()
        except sqlite3.OperationalError:  # news tables absent: news phase not installed yet
            return []
        if window_end is None and not late:
            return []
        by_isin = {u["isin"]: u["symbol"] for u in reversed(list(self._keys.values())) if u.get("isin")}
        official = ("exchange_filing", "regulatory", "company_disclosure")
        events = [{"id": eid or f"{sid}:{isin}", "symbol": by_isin.get(isin) or sym.rpartition(":")[2], "isin": isin,
                   "category": cat, "item_class": klass, "score": 80 if topic else 70 if klass in official else 40}
                  for sid, eid, cat, klass, topic, sym, isin in
                  [(r[0], None, *r[1:]) for r in rows] + [(None, r[0], *r[1:]) for r in late]]
        found = trig.event_triggers(events, source="news", floor=lambda _cat: NEWS_FLOOR)
        if not found:
            self._news_seen = window_end or self._news_seen
            return []
        with store.connect() as conn:
            new = trig.record(conn, found, now=ctx.now)
            for t in found:
                if t.key in new:
                    sid = t.source_ref.split(":")[1]
                    activity.publish(conn, "SHORTLIST_NEWS_TRIGGER", "research", 1 if t.materiality >= 80 else 0,
                                     f"News story {sid} for {t.symbol} queued for shortlist reassessment.",
                                     {"story_id": int(sid), "symbol": t.symbol, "step": "trigger", "kind": t.kind,
                                      "waiting_for": NEWS_WAITING_FOR}, dedupe=f"shortlist-news:{t.key}")
            conn.commit()
        self._news_seen = window_end or self._news_seen  # advance only after the triggers are durably recorded
        self._event("news_triggers", keys=new)
        return new

    # ------------------------------------------------------------ R3: gaps (U3 hybrid; network only if allowed)
    async def _gap_recovery(self, store, ctx, trigger):
        if ctx.estop:
            return
        if "broad_fetch" not in ctx.work:
            plan = {"sessions": [], "examined": 0, "deferred_network": True, "reason": "no_broad_fetch_in_window"}
            await run_in_threadpool(mark_recovered, store, plan, now=ctx.now)
            self._event("gap", **plan)
            return
        self._status["current"] = "gap analysis"
        today = datetime.fromtimestamp(ctx.now, IST).date()
        sessions = _weekday_sessions(max(ctx.reference.values(), default=None), today)
        held = await run_in_threadpool(_positions, store)
        published = await run_in_threadpool(call, store, sstore.published)
        first = list(dict.fromkeys([self._keys[pit_snapshots.normalize_symbol(p["symbol"])]["instrument_key"]
                                    for p in held if pit_snapshots.normalize_symbol(p["symbol"]) in self._keys]
                                   + [r["instrument_key"] for r in published["rows"] if r.get("instrument_key")]))
        keys = list(self._by_key) if "backfill" in ctx.work else first
        plan = {"sessions": sessions, "examined": len(keys)}
        if sessions and keys:
            try:
                settings = await run_in_threadpool(self.market_settings, store)
                out = await data.recover_missing(store, _Progress(self.market, self._touch), settings, self.scheduler,
                                                 keys=keys, symbols={k: self._by_key[k]["symbol"] for k in keys},
                                                 sessions=sessions, priority_keys=first, fetch=self._fetch_bhavcopy,
                                                 now=ctx.now)
                plan.update(bhavcopy=out["bhavcopy"], candle_ranges=out["candles"]["ranges"],
                            manual_import=out["manual_import"], still_missing=len(out["still_missing"]))
            except (MarketError, OSError, ValueError) as e:
                self._delay("gap recovery", e)
        await run_in_threadpool(mark_recovered, store, plan, now=ctx.now)
        self._event("gap", **plan)

    def _fetch_bhavcopy(self, url):
        try:
            return self.bhavcopy_fetch(url)
        finally:
            self._touch()  # each finished download is recovery progress (I3)

    # ------------------------------------------------------------ R4: previous shortlist re-evaluated first (P2)
    async def _previous_shortlist(self, store, ctx):
        published = await run_in_threadpool(call, store, sstore.published)
        rows = [r for r in published["rows"] if r.get("instrument_key") in self._by_key]
        keys = list(dict.fromkeys(r["instrument_key"] for r in rows))
        if not ctx.estop and ({"pool_quotes", "broad_fetch"} & ctx.work):
            pool_keys = [c.instrument_key for h in HORIZONS for c in ctx.pool.items[h].values()]
            await self._quotes(store, ctx, list(dict.fromkeys(keys + pool_keys)), Priority.P2_REEVAL, 60)
            if ctx.window in ("market", "pre_market") and "broad_fetch" in ctx.work:  # emergents need fresh bulk quotes
                await self._quotes(store, ctx, list(self._by_key), Priority.P2_REEVAL, 60)
        if "stage3" not in ctx.work or not rows:
            return
        self._status["current"] = "previous shortlist"
        ctx.features.update(await run_in_threadpool(self._features, store, keys, ctx.reference))
        for r in rows:
            u = self._by_key[r["instrument_key"]]
            cand = Candidate(r["horizon"], u["instrument_key"], u["symbol"], u["isin"], r.get("score"), {}, None)
            self._submit_stage3(store, ctx, cand, Priority.P2_REEVAL)
        await self._finish_stage3(ctx)

    @staticmethod
    def _features(store, keys, reference):
        with store.connect() as conn:
            have = sf.load_features(conn, keys)
        missing = [k for k in keys if k not in have]
        if missing:
            for part in sf.stream_features(store, missing, chunk=250, reference=reference):
                have.update({r.instrument_key: r for r in part})
        return have

    # ------------------------------------------------------------ R5: Stage 1 -> Stage 2 streaming
    async def _stage1(self, store, ctx):
        if "stage1" not in ctx.work:
            return
        keys = sorted(self._by_key)
        chunk = ctx.settings.chunk_size
        last = ctx.cursor.get("last_key")
        digest = hashlib.sha256("\n".join(keys).encode()).hexdigest()
        cur = ctx.cursor
        # a cursor from another universe or reference session is not trusted: scan from the start (MR-11)
        valid = bool(last) and (cur.get("count"), cur.get("hash"), cur.get("reference")) == (len(keys), digest, ctx.reference)
        start = next((i + 1 for i, k in enumerate(keys) if k == last), 0) if valid else 0
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._status.update(stage="STAGE1", scanned=0, remaining=len(keys), universe=len(keys), samples=0,
                            current="universe screen")
        began = time.monotonic()

        async def produce():
            try:
                for i in range(0, len(keys), chunk):
                    part = keys[i:i + chunk]
                    if i + len(part) <= start:  # committed before the interruption: cached features, no recompute
                        rows = await run_in_threadpool(self._load_chunk, store, part, ctx.reference)
                    else:
                        rows = await run_in_threadpool(self._compute_chunk, store, part, ctx.reference)
                    await queue.put((i, part, rows))
            except asyncio.CancelledError:  # the consumer is gone or cancelling: never block on a full queue (C1)
                with suppress(asyncio.QueueFull):
                    queue.put_nowait(None)
                raise
            except BaseException:  # always end the stream, so the consumer never waits forever (MR-06)
                await queue.put(None)
                raise
            await queue.put(None)

        producer = asyncio.create_task(produce())
        try:
            while (item := await queue.get()) is not None:
                i, part, rows = item
                await self._stage2(store, ctx, rows)
                done = i + len(part)
                if done > start:
                    ctx.cursor = {"last_key": part[-1], "index": done, "reference": ctx.reference, "count": len(keys),
                                  "hash": digest}
                    await run_in_threadpool(call, store, sstore.checkpoint_cycle, ctx.id, ctx.cursor,
                                            {"scanned": done, "total": len(keys)})
                elapsed = max(1e-6, time.monotonic() - began)
                speed = done / elapsed
                self._status.update(scanned=done, remaining=len(keys) - done, speed=round(speed, 1),
                                    eta_s=round((len(keys) - done) / speed, 1) if speed else None,
                                    samples=self._status["samples"] + 1, pool=self._pool_view(ctx))
                self._touch()
                self._event("chunk", index=i // chunk, done=done, remaining=len(keys) - done)
                await self._after_chunk(ctx, i // chunk)
            await producer  # re-raises the producer's error
            await run_in_threadpool(self._publish_resident, ctx)
        except Exception as e:
            self._delay("stage1", e)
            raise
        finally:
            if not producer.done():
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)

    def _warmup_resident(self, store, ctx):
        """Publish an initial ResidentShortlist snapshot from cached features before network gap recovery."""
        if self.resident.current() is not None or not self._by_key:
            return
        keys = list(self._by_key)
        with store.connect() as conn:
            have = sf.load_features(conn, keys)
        if not have:
            return
        need_fund = any(ctx.pool.quotas[h]["pool"] for h in ("long_term", "multibagger"))
        rows = list(have.values())
        fund = self._fundamentals_for(store, ctx, rows) if need_fund else {}
        self.resident.retain(self._by_key)
        self.resident.update(rows, self._by_key, fund)
        self._publish_resident(ctx)

    def _publish_resident(self, ctx):
        """One consistent generation after a full pass, ranked from memory; readers keep the previous one until the swap."""
        self.resident.retain(self._by_key)
        now = self._now()
        live = {k: q for k, q in ctx.quotes.items() if now - (q.get("trade_time") or 0) <= INTRADAY_QUOTE_AGE_S}
        snap = self.resident.rebuild(ctx.pool.quotas, settings=ctx.settings, now=now, quotes=live,
                                     reference=ctx.effective_reference)
        self._status["resident"] = {"generation": snap.generation, "built_at": snap.built_at, "listings": snap.listings}

    @staticmethod
    def _pool_view(ctx) -> dict:
        out = {}
        for h in HORIZONS:
            for ident, c in ctx.pool.items[h].items():
                stage = "ai" if ident in ctx.pool.members[h]["ai"] else "detail" if ident in ctx.pool.members[h]["detail"] else "pool"
                out.setdefault(c.symbol, []).append(f"{h}_{stage}")
        return out

    async def _after_chunk(self, ctx, index):
        """Test seam; yields so Stage-3 jobs interleave with Stage 1."""
        await asyncio.sleep(0)

    @staticmethod
    def _compute_chunk(store, part, reference):
        rows = next(sf.stream_features(store, part, chunk=len(part), reference=reference))
        if rows:
            now = int(time.time())
            with store.connect() as conn:
                pit_snapshots.ensure_schema(conn)
                for r in rows:
                    norm_sym = pit_snapshots.normalize_symbol(r.symbol)
                    pit_snapshots.record_snapshot(
                        conn,
                        "shortlist_features",
                        norm_sym,
                        {
                            "instrument_key": r.instrument_key,
                            "symbol": norm_sym,
                            "session_date": r.session_date,
                            "calc_version": sf.CALC_VERSION,
                            "inputs_hash": r.inputs_hash,
                            "bars": r.bars,
                            "source": r.source,
                            "metrics": r.metrics,
                            "reason": r.reason,
                        },
                        observed_at=now,
                        session_date=r.session_date,
                        dedupe_key=f"features:{r.instrument_key}:{r.inputs_hash}",
                    )
                conn.commit()
        return rows

    @staticmethod
    def _load_chunk(store, part, reference):
        with store.connect() as conn:
            have = sf.load_features(conn, part)
        if len(have) < len(part):
            return next(sf.stream_features(store, part, chunk=len(part), reference=reference))
        return [have[k] for k in part]

    def _fundamentals_for(self, store, ctx, rows):
        isins = {i for r in rows if (i := (self._by_key.get(r.instrument_key) or {}).get("isin")) and i not in ctx.fundamentals}
        if isins and self.sources_factory is default_sources:  # one query instead of a connection per ISIN
            have = detail.cached_financial_isins(store, isins)
            ctx.fundamentals.update(dict.fromkeys(isins - have))
        out = {}
        for r in rows:
            isin = (self._by_key.get(r.instrument_key) or {}).get("isin")
            if isin and isin not in ctx.fundamentals:
                try:
                    ctx.fundamentals[isin] = self._sources.financials(isin)
                except Exception as e:  # noqa: BLE001 - a bad cache row is just unavailable
                    if isinstance(e, sqlite3.Error):
                        self._delay(_db_code(e), e)
                    ctx.fundamentals[isin] = None
            out[r.instrument_key] = ctx.fundamentals.get(isin)
        return out

    async def _stage2(self, store, ctx, rows):
        need_fund = any(ctx.pool.quotas[h]["pool"] for h in ("long_term", "multibagger"))
        fund = await run_in_threadpool(self._fundamentals_for, store, ctx, rows) if need_fund else {}
        self.resident.update(rows, self._by_key, fund)
        promotions = []
        now = self._now()
        ref_map = ctx.effective_reference
        fallback_ref = max(ref_map.values(), default="")
        for row in rows:
            ctx.features[row.instrument_key] = row
            u = self._by_key.get(row.instrument_key) or {"symbol": row.symbol, "isin": None}
            q = ctx.quotes.get(row.instrument_key)
            live = q if q and now - (q.get("trade_time") or 0) <= INTRADAY_QUOTE_AGE_S else None
            venue = "NSE" if row.instrument_key.startswith("NSE_") else "BSE"
            vref = ref_map.get(venue) or fallback_ref
            is_stale = bool(vref and row.session_date and row.session_date < vref)
            for h in HORIZONS:
                if not ctx.pool.quotas[h]["pool"]:
                    continue
                diag = rank.evaluate_horizon_diagnostics(
                    h, row.metrics, quote=live if h == "intraday" else None,
                    fundamentals=fund.get(row.instrument_key), settings=ctx.settings,
                    stale=is_stale, session_date=row.session_date, reference_date=vref,
                    bars=getattr(row, "bars", None),
                )
                hc = ctx.horizon_coverage[h]
                hc["evaluated"] += 1
                hc["history_buckets"][diag["history_bucket"]] += 1
                hc["fundamentals"][diag["fundamentals_status"]] += 1
                hc["_completeness_sum"] += diag["data_completeness"]
                if diag["score"] is None:
                    hc["rejected"] += 1
                    code = diag["rejection_code"] or "UNKNOWN_REJECTION"
                    hc["rejection_reasons"][code] = hc["rejection_reasons"].get(code, 0) + 1
                else:
                    hc["admitted"] += 1
                promotions += ctx.pool.offer(Candidate(
                    h, row.instrument_key, u["symbol"], u["isin"],
                    diag["score"], diag["factors"], diag["reason"],
                ))
        await self._preempt(store, ctx, ctx.pool.demotions())
        if "stage3" in ctx.work:
            for p in promotions:
                c = ctx.pool.items[p.horizon].get(self._ident(p.horizon, p.instrument_key, ctx))
                if c is not None:
                    self._submit_stage3(store, ctx, c, Priority.P3_PROMOTION)

    @staticmethod
    def _ident(h, key, ctx):
        u = next((c for c in ctx.pool.items[h].values() if c.instrument_key == key), None)
        return (u.isin or u.instrument_key) if u else None

    async def _preempt(self, store, ctx, demotions):
        """Queued (not started) Stage-3 work and queued Stage-4 rows for demoted listings are dropped: RANK_DROPPED."""
        for h, key in demotions:
            ident = self._ident(h, key, ctx) or (self._by_key.get(key) or {}).get("isin") or key
            if ident not in ctx.pool.members[h]["detail"]:
                if self.scheduler.cancel(f"stage3:{h}:{key}", "RANK_DROPPED"):
                    ctx.futures.pop((h, key), None)
                    self._event("preempted", horizon=h, key=key)
            if ident not in ctx.pool.members[h]["ai"]:
                symbol = (self._by_key.get(key) or {}).get("symbol")
                if symbol:
                    await run_in_threadpool(self._drop_queued, store, symbol, h)

    def _drop_queued(self, store, symbol, horizon):
        with store.connect() as conn:
            self._dispatcher.drop(conn, symbol, horizon, "RANK_DROPPED")  # queued rows only; started jobs finish

    # ------------------------------------------------------------ Stage 3 -> 4 -> 5
    def _fresh_quote(self, ctx, key):
        q = ctx.quotes.get(key)
        if q and self._now() - (q.get("trade_time") or 0) <= INTRADAY_QUOTE_AGE_S:
            return q
        return None

    def _submit_stage3(self, store, ctx, cand, priority):
        key = (cand.horizon, cand.instrument_key)
        ctx.submitted_stage3.add(key)
        lane = "stage3" if "stage3" in self.scheduler.lanes else "cpu_db"
        fut = self.scheduler.submit(f"stage3:{cand.horizon}:{cand.instrument_key}", priority, lane,
                                    lambda: self._stage3(store, ctx, cand, priority))
        ctx.futures[key] = fut

    async def _finish_stage3(self, ctx):
        while ctx.futures:
            futs = list(ctx.futures.values())
            ctx.futures.clear()
            for r in await asyncio.gather(*futs, return_exceptions=True):
                if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
                    self._delay("stage3", r)

    def _policy(self, settings) -> str:
        body = json.dumps({"calc": sf.CALC_VERSION, "ttl": settings.ttl_seconds, "drift": settings.drift_pct}, sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()[:16]

    async def _stage3(self, store, ctx, cand, priority):
        feats = ctx.features.get(cand.instrument_key)
        if feats is None:
            feats = (await run_in_threadpool(self._features, store, [cand.instrument_key], ctx.reference)).get(cand.instrument_key)
        if feats is None:
            return None
        self._status["current"] = f"dossier {cand.symbol} ({cand.horizon})"
        self._touch()
        quote = self._fresh_quote(ctx, cand.instrument_key)
        dossier = await run_in_threadpool(build_dossier, cand, feats, quote=quote, sources=self._sources,
                                          settings=ctx.settings, now=ctx.now, policy_digest=self._policy(ctx.settings))
        ctx.dossiers += 1
        self._event("dossier", symbol=cand.symbol, horizon=cand.horizon, priority=int(priority),
                    remaining=self._status["remaining"], stage=self._status["stage"])
        queued = await run_in_threadpool(self._decide, store, ctx, cand, dossier, feats)
        if queued:
            await self._dispatch(ctx)
        return dossier.fingerprint

    def _in_ai(self, ctx, cand):
        return (cand.isin or cand.instrument_key) in ctx.pool.members[cand.horizon]["ai"]

    def _decide(self, store, ctx, cand, dossier, feats) -> bool:
        """Save the dossier, queue research when needed (Stage 4), consolidate (Stage 5) and publish. Returns
        True when a research row was queued."""
        s, h = ctx.settings, cand.horizon
        quote = ctx.quotes.get(cand.instrument_key)
        price = (quote or {}).get("price") or feats.metrics.get("close")
        queued = False
        with store.connect() as conn:
            save_dossier(conn, dossier)
            norm_sym = pit_snapshots.normalize_symbol(dossier.symbol)
            pit_snapshots.record_snapshot(
                conn,
                "shortlist_dossier",
                norm_sym,
                {
                    "symbol": norm_sym,
                    "horizon": h,
                    "fingerprint": dossier.fingerprint,
                    "passes": dossier.passes,
                    "status": dossier.status,
                    "score": dossier.score,
                    "blockers": dossier.blockers,
                    "checks": dossier.checks,
                    "sources": dossier.sources,
                    "factor_coverage": dossier.factor_coverage,
                    "ai_eligible": dossier.ai_eligible,
                },
                horizon=h,
                observed_at=dossier.computed_at or ctx.now,
                session_date=feats.session_date,
                dedupe_key=f"dossier:{h}:{dossier.fingerprint}",
            )
            handle_symbol_triggers(conn, dossier.symbol, now=ctx.now,
                                   outcome={"status": "HANDLED", "horizon": h, "fingerprint": dossier.fingerprint})
            prior = research_view(_latest_done(conn, dossier.symbol, h))
            since = trig.since(conn, dossier.symbol, int(prior["completed_at"] or 0)) if prior else 0
            if (dossier.passes and getattr(dossier, "ai_eligible", True) and "stage4" in ctx.work and not ctx.estop
                    and (not self._by_key or cand.instrument_key in self._by_key) and self._in_ai(ctx, cand)):
                ok, _why = trig.reusable(
                    prior if prior and prior.get("status") == "COMPLETE" and prior.get("completed_at") else None,
                    fingerprint=dossier.fingerprint, now=self._now(), price=price, triggers_since=since, horizon=h,
                    settings=s)
                if not ok:
                    queued = self._dispatcher.enqueue(conn, dossier, trigger_key=None, now=ctx.now,
                                                      ttl_s=s.ttl_seconds[h]) is not None
            conn.commit()
        self._consolidate(store, ctx, cand, dossier, prior, price, since)
        return queued

    def _maybe_reeval_gate_hint(self, gates, isin: str | None, symbol: str, now: int):
        """Hint-only Stage-5 deterministic gate re-evaluation when a stored PASS is missing or expired.
        Never writes to investor_gate_verdicts, never overrides a HOLD, and never weakens require_investor_gate()."""
        if any(v.get("verdict") == "HOLD" for v in gates.verdicts):
            return gates
        all_fresh_pass = bool(gates.verdicts) and all(
            v.get("verdict") == "PASS" and (v.get("expires_at") or 0) > now
            for v in gates.verdicts
        )
        if all_fresh_pass:
            return gates
        sources = getattr(self, "_sources", None)
        if sources is None or sources.analysis is detail._ABSENT["analysis"]:
            return gates
        try:
            analysis_data = sources.analysis(isin)
        except Exception:  # noqa: BLE001 - cache read failure stays fail-closed
            return gates
        if not isinstance(analysis_data, dict):
            return gates
        det = detail.evaluate_deterministic_gate(analysis_data, None, stale_after_days=sources.stale_after_days)
        if det["verdict"] == "PASS":
            if gates.verdicts:
                updated = [
                    {**v, "expires_at": now + 1, "source": "DETERMINISTIC_REEVAL"}
                    if v.get("verdict") == "PASS" and (v.get("expires_at") or 0) <= now
                    else v
                    for v in gates.verdicts
                ]
            else:
                updated = [{
                    "id": None, "symbol": symbol, "verdict": "PASS",
                    "data_state": det["data_state"], "expires_at": now + 1,
                    "source": "DETERMINISTIC_REEVAL",
                }]
            return brain.GateReads(
                verdicts=updated, news_block=gates.news_block, news_checked=gates.news_checked,
                intel_hold=gates.intel_hold, session=gates.session, entry_cutoff=gates.entry_cutoff,
                emergency_stop=gates.emergency_stop, paper_mode=gates.paper_mode, authorized=gates.authorized,
            )
        if det["verdict"] == "HOLD":
            hold_entry = {
                "id": None, "symbol": symbol, "verdict": "HOLD",
                "data_state": det["data_state"], "expires_at": now,
                "source": "DETERMINISTIC_REEVAL", "reasons": det["reasons"],
            }
            return brain.GateReads(
                verdicts=list(gates.verdicts) + [hold_entry], news_block=gates.news_block,
                news_checked=gates.news_checked, intel_hold=gates.intel_hold, session=gates.session,
                entry_cutoff=gates.entry_cutoff, emergency_stop=gates.emergency_stop,
                paper_mode=gates.paper_mode, authorized=gates.authorized,
            )
        return gates

    def _consolidate(self, store, ctx, cand, dossier, view, price, since):
        h, now = cand.horizon, self._now()
        fresh = research_freshness(view, fingerprint=dossier.fingerprint, horizon=h, price=price, now=now,
                                   triggers_since=since, settings=ctx.settings)
        with store.connect() as conn:
            if fresh is None:
                # each venue is judged against its own newest session, never the newest venue's
                venue = cand.instrument_key.partition("_")[0]
                if ctx.reference and venue not in ctx.reference:
                    fresh = "UNAVAILABLE"
                else:
                    fresh = data.data_freshness(conn, [cand.instrument_key], session=ctx.reference.get(venue, ""))[cand.instrument_key]
            gate_read_failed = False
            try:  # news risk is wired by default (news_risk.blocking, issuer-wide); a test may inject its own
                gates = brain.read_gates(conn, store, dossier.symbol, cand.isin, now=now,
                                         news_block=self.news_block or brain.news_block(conn))
            except sqlite3.OperationalError as e:  # gate tables absent: no verdict, so never ALERT or ENGINE_ELIGIBLE
                self._delay(_db_code(e), e)
                gates = brain.GateReads()
                gate_read_failed = True
            if ctx.estop:
                gates.emergency_stop = True
            if not gate_read_failed and not gates.emergency_stop and not gates.intel_hold and not gates.news_block:
                gates = self._maybe_reeval_gate_hint(gates, cand.isin, dossier.symbol, now)
            outcome = brain.consolidate(dossier, view, gates, freshness=fresh, now=now)
            if isinstance(outcome.evidence, dict) and "gate_verdict_ids" in outcome.evidence:
                outcome.evidence["gate_verdict_ids"] = [
                    vid for vid in (outcome.evidence.get("gate_verdict_ids") or []) if vid is not None
                ]
            brain.record_outcome(conn, outcome, dossier.fingerprint, now=now)  # upsert: latest verdict wins
            conn.commit()
        rnk = None
        if ctx.pool:
            pool_items = ctx.pool.items[h]
            pool_cand = next((c for c in pool_items.values() if c.instrument_key == cand.instrument_key), None)
            if pool_cand is not None and pool_cand.score is not None:
                target_ord = (-pool_cand.score, pool_cand.instrument_key)
                rnk = 1 + sum((-c.score, c.instrument_key) < target_ord for c in pool_items.values() if c.score is not None)
        pub_reasons = list(outcome.reasons)
        if outcome.status == "INCOMPLETE" and view is None and "no investor gate verdict on record" in pub_reasons:
            if ctx.pool is not None:
                pub_reasons.append(
                    "awaiting AI research dispatch" if self._in_ai(ctx, cand)
                    else "stage 3 detail only: not selected for AI research yet"
                )
        call(store, sstore.publish, [{"horizon": h, "symbol": dossier.symbol, "instrument_key": cand.instrument_key,
                                      "rank": rnk, "score": dossier.score, "status": outcome.status, "freshness": fresh,
                                      "reasons": pub_reasons, "research": view, "cycle_id": ctx.id}], now=ctx.now)
        self._event("outcome", symbol=dossier.symbol, horizon=h, status=outcome.status, freshness=fresh)
        return outcome

    async def _dispatch(self, ctx):
        if ctx.estop or "stage4" not in ctx.work:
            return
        async with self._dispatch_lock:
            started = await run_in_threadpool(self._dispatcher.dispatch_ready, window=ctx.window,
                                              cycle_dispatched=ctx.dispatched, emergency_stop=ctx.estop,
                                              settings=ctx.settings, now=ctx.now)
            ctx.dispatched += len(started)
            if started:
                self._event("dispatched", ids=started)

    # ------------------------------------------------------------ R6: resume, collect, consolidate
    async def _research_round(self, store, ctx):
        if ctx.estop:
            return
        done = await run_in_threadpool(self._dispatcher.collect, now=ctx.now)
        if "stage4" in ctx.work:
            async with self._dispatch_lock:  # C3: resume is capped and refuses under Emergency Stop
                resumed = await run_in_threadpool(self._dispatcher.resume_interrupted, emergency_stop=ctx.estop,
                                                  window=ctx.window, cycle_dispatched=ctx.dispatched,
                                                  settings=ctx.settings, now=ctx.now)
                ctx.dispatched += len(resumed)
            if resumed:
                self._event("resumed", ids=resumed)
        for out in done:
            await run_in_threadpool(self._reconsolidate, store, ctx, out["symbol"], out["horizon"])
        if done and "stage4" in ctx.work:
            await self._dispatch(ctx)

    def _reconsolidate(self, store, ctx, symbol, horizon):
        with store.connect() as conn:
            dossier = load_dossier(conn, symbol, horizon)
            view = research_view(_latest_done(conn, symbol, horizon))
            since = trig.since(conn, symbol, int(view["completed_at"] or 0)) if view else 0
        u = self._keys.get(pit_snapshots.normalize_symbol(symbol))
        if dossier is None or u is None:
            return None
        quote = ctx.quotes.get(u["instrument_key"])
        feats = ctx.features.get(u["instrument_key"])
        price = (quote or {}).get("price") or (feats.metrics.get("close") if feats else None)
        cand = Candidate(horizon, u["instrument_key"], u["symbol"], u["isin"], dossier.score, {}, None)
        return self._consolidate(store, ctx, cand, dossier, view, price, since)
