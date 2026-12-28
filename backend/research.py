"""Historical screening and specialist review with no order-execution path."""

import asyncio
from collections import deque
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
import logging
import re
from math import isfinite, sqrt
from statistics import fmean, median
from time import monotonic, time
from types import SimpleNamespace
from typing import Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool

from backend.activity import label, redacted
from backend.ai_router import settings_for as router_settings
from backend.engine import (EVIDENCE_LABELS, REQUIRED_EVIDENCE, ROLES, VOTES, Review, apply_news_policy, engine_config, evidence_snapshot, evidence_sources, gate_check,
                            gate_record, seal, sealed_votes)
from backend.intelligence import public_url
from backend.investment import financial_evidence
from backend.lifecycle import IST, active_session, cached
from backend.market_intelligence import collect, historical_rating, rank_history
from backend.research_pressure import ResearchPressure
from backend.research_state import (JOB_LIMIT, MAX_CONCURRENT_INDIVIDUAL, ResearchSettings, activity_key, begin, configuration, control, current_research,
                                    event, finish, promote, research_window)
from backend import candle_cache
from backend.upstox import FULL_QUOTES_PATH, QUOTE_BATCH_LIMIT, MarketError, load_settings
from backend.upstox_routes import localhost_settings

log = logging.getLogger(__name__)


SCREENING_PROFILES = {"live": (128, 8, 0.25), "balanced": (256, 24, 0.15), "deep": (384, 32, 0.10)}
FEATURE_MAX_AGE = 7 * 86400


def emergency_stopped(store) -> bool:
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()
    return bool(row) and row[0] == "true"


def review_scope(config, refs):
    if config.mode == "individual":
        return tuple(ROLES)
    if config.mode == "long_term":
        return ("Fundamental Research", "Quantitative", "Critical Review")
    selected = {"Momentum", "Quantitative"}
    for item in refs.get("public_intelligence", []):
        if item.get("category") in {"results", "distress", "institutional", "promoter", "rating"}:
            selected.add("Fundamental Research")
        if item.get("category") in {"announcement", "news", "results", "contracts", "governance", "regulatory"}:
            selected.add("News")
        if item.get("conflict") or item.get("category") in {"distress", "rating", "governance", "regulatory"}:
            selected.add("Critical Review")
    return tuple(role for role in ROLES if role in selected)


def research_fingerprint(symbol, mode, selected, policy, routes, evidence):
    identity = {"version": 1, "symbol": symbol, "mode": mode, "selected": selected,
                "policy": policy, "routes": routes, "evidence": evidence_sources(evidence)}
    return "verified-research:" + sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def epoch_day(stamp):
    return datetime.fromtimestamp(stamp, IST).date()


def market_phase(timings, venue, stamp):
    local = datetime.fromtimestamp(stamp, IST)
    periods = [(item["start_time"] / 1000, item["end_time"] / 1000) for item in timings or []
               if isinstance(item, dict) and item.get("exchange") == venue
               and isinstance(item.get("start_time"), (int, float)) and isinstance(item.get("end_time"), (int, float))
               and item["end_time"] > item["start_time"]]
    if periods:
        if any(start <= stamp < stop for start, stop in periods):
            return "LIVE", False
        if stamp >= max(stop for _, stop in periods):
            return "AFTER_MARKET", True
        if stamp < min(start for start, _ in periods):
            return "PRE_MARKET", False
        return "BETWEEN_SESSIONS", False
    if timings is not None:
        return "WEEKEND_HOLIDAY", False
    return ("WEEKEND" if local.weekday() >= 5 else "SCHEDULE_UNAVAILABLE"), False


def _bars_checksum(bars) -> str:
    return sha256(";".join(f"{b['time']},{b['open']},{b['high']},{b['low']},{b['close']},{b['volume']}" for b in bars).encode()).hexdigest()


def daily_metrics(bars, baseline):
    if not bars:
        return {}, "No historical candles returned"
    latest = bars[-1]
    result = {"close": latest["close"], "candle_time": latest["time"], "session_date": epoch_day(latest["time"]).isoformat(),
              "source": "UPSTOX_HISTORICAL_V3", "completed_bars": len(bars)}
    if result["session_date"] != baseline:
        return result, "No verified candle for the last completed exchange session"
    if len(bars) < 21:
        return result, "Fewer than 21 completed daily bars"
    last = bars[-21:]
    closes = [row["close"] for row in last]
    volumes = [row["volume"] for row in last]
    changes = [(right / left - 1) * 100 for left, right in zip(closes, closes[1:])]
    gains = sum(x for x in changes[-14:] if x > 0)
    losses = sum(-x for x in changes[-14:] if x < 0)
    liquidity = median(row["close"] * row["volume"] for row in last)
    average_volume = fmean(volumes[:-1])
    average = fmean(closes[-20:])
    mean_c = sum(changes) / len(changes)
    vol_pct = sqrt(sum((x - mean_c) ** 2 for x in changes) / len(changes))
    result.update(return_pct=round((closes[-1] / closes[0]-1) * 100, 3), daily_change_pct=round(changes[-1], 3),
                  sma_20=round(average, 3), trend_distance_pct=round((closes[-1] / average - 1) * 100, 3),
                  bar_volatility_pct=round(vol_pct, 3),
                  rsi_14=round(100 * gains / (gains + losses), 2) if gains or losses else 50,
                  relative_volume=round(volumes[-1] / average_volume, 3) if average_volume else None,
                  median_daily_turnover=round(liquidity, 2))
    if len(bars) >= 127:
        result["return_126_sessions_pct"] = round((closes[-1] / bars[-127]["close"] - 1) * 100, 3)
    return result, None if liquidity >= 500_000 else "Median 21-session turnover below ₹5 lakh"


def score(metrics, long_term):
    return rank_history(metrics, long_term)


def state(conn, row, exchange: str = "BOTH", *, include_leaders: bool = True):
    if not row:
        return {"run": None, "counts": {}, "leaders": [], "usage": []}
    identifier = row["id"]
    key_like = f"{exchange}_%" if exchange in ("NSE", "BSE") else "%"
    sym_cond = "symbol LIKE 'BSE:%'" if exchange == "BSE" else "symbol NOT LIKE 'BSE:%'" if exchange == "NSE" else "1=1"
    f_sym_cond = "f." + sym_cond if exchange in ("NSE", "BSE") else "1=1"
    counts = dict(conn.execute("SELECT state,COUNT(*) FROM historical_screen WHERE run_id=? AND instrument_key LIKE ? GROUP BY state", (identifier, key_like)))
    counts["eligible"] = sum(counts.values())
    outcomes = dict(conn.execute(f"""SELECT CASE WHEN state='INCOMPLETE' THEN CASE WHEN EXISTS (
             SELECT 1 FROM json_each(reports) WHERE value->>'state' IN ('APPROVE','HOLD','REJECT')) THEN 'PARTIAL' ELSE 'FAILED' END
             ELSE state END AS outcome,COUNT(*) FROM historical_findings WHERE run_id=? AND {sym_cond} GROUP BY outcome""", (identifier,)))
    counts["analysed"] = sum(outcomes.get(key, 0) for key in ("COMPLETE", "TARGETED", "PARTIAL", "FAILED", "HELD", "DETERMINISTIC"))
    counts["ai_complete"] = outcomes.get("COMPLETE", 0)
    counts["ai_targeted"] = outcomes.get("TARGETED", 0)
    counts["ai_partial"] = outcomes.get("PARTIAL", 0)
    counts["ai_failed"] = outcomes.get("FAILED", 0)
    counts["deterministic"] = outcomes.get("DETERMINISTIC", 0)
    counts["compliance_held"] = outcomes.get("HELD", 0)
    counts["validated_reviews"] = conn.execute(f"""SELECT COUNT(*) FROM historical_findings f, json_each(f.reports) r
        WHERE f.run_id=? AND {f_sym_cond} AND r.value->>'state' IN ('APPROVE','HOLD','REJECT')""", (identifier,)).fetchone()[0]
    counts["main_brain_conclusions"] = counts["analysed"]
    counts["risk_approved"] = 0  # Independent research grants no entry authorization.
    counts["revalidated"] = conn.execute(f"SELECT COUNT(*) FROM historical_findings WHERE run_id=? AND {sym_cond} AND reopen_state='FRESH_REVIEW_REQUIRED'",
                                        (identifier,)).fetchone()[0]
    counts["scanned"] = counts["eligible"] - counts.get("QUEUED", 0)
    counts["with_candles"] = conn.execute("SELECT COUNT(at) FROM historical_screen WHERE run_id=? AND instrument_key LIKE ?", (identifier, key_like)).fetchone()[0]
    counts["cache_hits"] = conn.execute("SELECT COUNT(*) FROM historical_screen WHERE run_id=? AND instrument_key LIKE ? AND json_extract(metrics,'$.feature_cache_hit')=1",
                                        (identifier, key_like)).fetchone()[0]
    filters = dict(conn.execute("""SELECT reason,COUNT(*) FROM historical_screen WHERE run_id=? AND instrument_key LIKE ? AND state IN ('FILTERED','UNAVAILABLE')
                                   GROUP BY reason ORDER BY COUNT(*) DESC LIMIT 15""", (identifier, key_like)))
    leaders = []
    if include_leaders:
        conn.create_function("historical_rating", 2, historical_rating, deterministic=True)
        for item in conn.execute("""SELECT s.symbol,s.name,CASE WHEN s.state='RANKED' THEN historical_rating(s.metrics,?) END AS score,
                s.metrics,s.state,s.reason,f.state AS review_state,
                f.summary,f.reopen_state,f.reopened_at,f.reopen_reason FROM historical_screen s LEFT JOIN historical_findings f USING(run_id,symbol)
                WHERE s.run_id=? AND s.instrument_key LIKE ? AND (s.score IS NOT NULL OR s.at IS NOT NULL AND s.symbol IN
                     (SELECT symbol FROM historical_findings WHERE run_id=?)) ORDER BY score DESC,
                     s.metrics->>'median_daily_turnover' DESC,s.metrics->>'relative_volume' DESC,s.at DESC,s.symbol LIMIT 50""",
                                 (configuration(row).mode == "long_term", identifier, key_like, identifier)):
            leaders.append({**dict(item), "metrics": json.loads(item["metrics"] or "{}")})
    usage = [dict(item) for item in conn.execute("""SELECT provider,COUNT(*) AS calls,COUNT(dispatched_at) AS dispatched,
        COUNT(CASE WHEN state IN ('COMPLETED','USAGE_NOT_REPORTED') THEN 1 END) AS responses,
        COUNT(CASE WHEN dispatched_at IS NULL AND state IN ('COMPLETED','USAGE_NOT_REPORTED','INVALID_RESPONSE') THEN 1 END) AS legacy_responses,
        SUM(input_tokens) AS input_tokens,
        SUM(output_tokens) AS output_tokens,SUM(COALESCE(estimated_microusd,reserved_microusd)) AS microusd
        FROM research_ai_requests WHERE session_id=? GROUP BY provider ORDER BY provider""", (identifier,))]
    counters = {"requests_dispatched": sum(provider["dispatched"] for provider in usage),
                "responses_parsed": sum(provider["responses"] for provider in usage),
                "votes_validated": counts["validated_reviews"], "analyses_complete": counts["ai_complete"],
                "analyses_partial": counts["ai_partial"], "analyses_failed": counts["ai_failed"]}
    return {"run": {**dict(row), **counters, "failure_reason": row["error"] if row["state"] == "FAILED" else None,
                    "settings": configuration(row), "calendar": json.loads(row["calendar"] or "{}")},
            "counts": counts, "leaders": leaders, "usage": usage, "filters": filters}


def active_job_counters(conn, job_id):
    requests = conn.execute("""SELECT COUNT(dispatched_at), COUNT(CASE WHEN state IN ('COMPLETED','USAGE_NOT_REPORTED') THEN 1 END)
        FROM research_ai_requests WHERE session_id=?""", (job_id,)).fetchone()
    analyses = conn.execute("""SELECT COALESCE(SUM(votes),0), COUNT(CASE WHEN state='COMPLETE' THEN 1 END),
        COUNT(CASE WHEN state='PARTIAL' OR state='INCOMPLETE' AND votes>0 THEN 1 END),
        COUNT(CASE WHEN state='FAILED' OR state='INCOMPLETE' AND votes=0 THEN 1 END) FROM
        (SELECT state,(SELECT COUNT(*) FROM json_each(reports) WHERE value->>'state' IN ('APPROVE','HOLD','REJECT')) votes
        FROM historical_findings WHERE run_id=?)""", (job_id,)).fetchone()
    return dict(zip(("requests_dispatched", "responses_parsed", "votes_validated", "analyses_complete", "analyses_partial", "analyses_failed"),
                    (*requests, *analyses)))


ROLE_QUEUE_DEPTH = 8  # per role: five broad candidates plus the focused lane, with headroom
REVIEWS_IN_FLIGHT = 5  # candidates one broad run may have under review at once (live profile / trading session: 1)
SHARED_REPORT_SECONDS = 900  # same as the longest research-cache TTL


def withdrawn(role, reason):
    return {"agent": role, "state": "INCOMPLETE", "rationale": reason, "objections": []}


class RoleBoard:
    """Performance package 6: one bounded queue and one worker per voting role, so different roles can review different
    candidates at once while router provider slots decide how many calls really overlap. Task tracking (queues, leases)
    is separate from those slots. One worker per role also keeps the router's run+role keys unambiguous.
    MR-50: every task is fenced by (owner run, symbol, evidence snapshot, role, attempt) with a lease; a result is sealed
    only while its lease holds. The same symbol+snapshot+role is reviewed once and its sealed report is shared."""

    def __init__(self, depth=ROLE_QUEUE_DEPTH):
        self.depth = depth
        self.loop = None
        self.queues, self.workers, self.shared, self.leases = {}, {}, {}, {}

    async def submit(self, owner, symbol, snapshot, role, call, lease):
        loop = asyncio.get_running_loop()
        if self.loop is not loop:  # a new event loop (restart, tests) starts with no leases and nothing shared
            self.loop, self.queues, self.workers, self.shared, self.leases = loop, {}, {}, {}, {}
        now = monotonic()
        for key, (created, future) in list(self.shared.items()):
            if future.done() and now - created > SHARED_REPORT_SECONDS:
                del self.shared[key]
        key = (symbol, snapshot, role)
        if key not in self.shared:
            future = loop.create_future()
            self.shared[key] = (now, future)
            if role not in self.workers or self.workers[role].done():
                self.queues.setdefault(role, asyncio.Queue(self.depth))
                self.workers[role] = asyncio.create_task(self.work(role))
            try:
                await self.queues[role].put((owner, symbol, snapshot, role, call, lease, future))
            except asyncio.CancelledError:
                if not future.done():
                    future.set_result(withdrawn(role, "Role task was withdrawn before it started."))
                    self.shared.pop(key, None)
                raise
        return deepcopy(await asyncio.shield(self.shared[key][1]))

    async def work(self, role):
        queue = self.queues[role]
        while True:
            owner, symbol, snapshot, _, call, lease, future = await queue.get()
            if future.done():
                continue
            attempt = uuid4().hex
            running = asyncio.create_task(call(attempt))
            self.leases[attempt] = (owner, role, symbol, monotonic() + lease, running)
            try:
                report = await running
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                report = withdrawn(role, "Role task was stopped with its research run.")
            except Exception:  # never strand the waiting candidates; the role counts as not approved
                log.exception("research role task failed for %s %s", role, symbol)
                report = withdrawn(role, "Specialist task failed.")
            held = self.leases.pop(attempt, None)
            if future.done():
                continue
            if not held:
                report = withdrawn(role, "Role lease was released before the report was submitted.")
            elif monotonic() > held[3]:
                report = withdrawn(role, "Role lease expired before the report was submitted.")
            future.set_result(seal(report, owner=owner, symbol=symbol, snapshot=snapshot, attempt=attempt))
            if report["state"] not in VOTES:  # failures are never shared; a later task may retry
                self.shared.pop((symbol, snapshot, role), None)

    def revoke(self, owner):
        """A stopped run's in-flight attempts lose their lease and are cancelled; late results never seal."""
        for attempt, lease in list(self.leases.items()):
            if lease[0] == owner:
                self.leases.pop(attempt)
                lease[4].cancel()

    def close(self):
        """Shutdown: drop every lease and resolve every waiter. Nothing carries over to the next start."""
        for (_, _, role), (_, future) in self.shared.items():
            if not future.done():
                future.set_result(withdrawn(role, "Research worker stopped."))
        workers = list(self.workers.values())
        for worker in workers:
            worker.cancel()
        self.queues, self.workers, self.shared, self.leases = {}, {}, {}, {}
        return workers

    def status(self):  # read from the API threadpool: copy before iterating, as engine.active does
        leased = {role: symbol for _, role, symbol, _, _ in self.leases.copy().values()}
        queues = self.queues.copy()
        return {role: {"queued": queues[role].qsize() if role in queues else 0, "symbol": leased.get(role)} for role in ROLES}


class ResearchService:
    def __init__(self, market, engine):
        self.market = market
        self.engine = engine
        self.tasks = {}
        self.activities = {}
        self.wake = asyncio.Event()
        self.requests = deque()
        self.review_tasks = {}  # run id -> {symbol: analyse task}
        self.awaiting_review = set()
        self.board = RoleBoard()
        self.screen_timings = {}
        self.pressure = ResearchPressure()
        self.last_progress = {}
        self.next_recheck = 0

    def status(self, store, identifier=None, exchange: str = "BOTH", *, include_leaders: bool = True):
        with store.connect() as conn:
            row = (conn.execute("SELECT * FROM research_runs WHERE id=?", (identifier,)).fetchone() if identifier else
                   current_research(conn) or conn.execute("SELECT * FROM research_runs ORDER BY created DESC,rowid DESC LIMIT 1").fetchone())
            view = state(conn, row, exchange=exchange, include_leaders=include_leaders)
            view["history"] = [dict(item) for item in conn.execute("""SELECT id,state,created,ended,
                settings->>'mode' AS mode,settings->>'$.symbols[0]' AS symbol FROM research_runs
                ORDER BY state NOT IN ('RUNNING','QUEUED','PAUSED'), created DESC,rowid DESC LIMIT 32""")]
            view["jobs"] = dict(conn.execute("SELECT state,COUNT(*) FROM research_runs GROUP BY state"))
            view["active_jobs"] = [{**job, "task": self.activities.get(job["id"]),
                                    **active_job_counters(conn, job["id"])} for job in view["history"]
                                   if job["state"] in {"QUEUED", "RUNNING", "PAUSED"}]
        view["job_limit"] = JOB_LIMIT
        selected = row["id"] if row and row["state"] == "RUNNING" else None
        view["now"] = time()
        view["current_task"] = self.activities.get(selected)
        view["screen_performance"] = self.performance(row)
        view["resource_pressure"] = self.pressure.sample(self.market)
        prefix = f"research:{selected}:"
        view["agents"] = [{"role": key.removeprefix(prefix), "symbol": symbol,
                           "provider": self.engine.router.inflight.get(key) if self.engine.router else None}
                          for key, symbol in self.engine.active.copy().items() if key.startswith(prefix)] if selected else []
        view["role_tasks"] = self.board.status()
        counts = view["counts"]
        if row and row["state"] in {"RUNNING", "PAUSED", "QUEUED"}:
            used = sum(provider["calls"] for provider in view["usage"])
            call_limit = view["run"]["settings"].ai_calls
            if row["state"] == "QUEUED":
                view["review_status"] = "Waiting for a slot in the selected research lane. The authorization clock is running."
            elif row["state"] == "PAUSED":
                view["review_status"] = "Research paused"
            elif row["error"]:
                view["review_status"] = "Waiting for the market-data provider"
            elif not call_limit:
                view["review_status"] = "Skipped by session settings. Deterministic research continues."
            elif used >= call_limit:
                view["review_status"] = "AI request limit reached. Deterministic research continues."
            elif view["agents"]:
                view["review_status"] = "Specialists are analysing evidence"
            elif counts.get("RANKED"):
                view["review_status"] = "Waiting for shortlisted evidence review"
            else:
                view["review_status"] = "Waiting for eligible candidates with sufficient candle history"
        return view

    def performance(self, row):
        stream = self.screen_timings.get(row["id"]) if row else None
        if not stream:
            return None
        samples = stream.copy()
        timings = sorted(item["seconds"] * 1000 for item in samples)
        seconds = sum(item["seconds"] for item in samples)
        return {"batches": len(samples), "instruments_per_second": round(sum(item["count"] for item in samples) / max(seconds, .001), 2),
                "warm_instruments": sum(item["warm"] for item in samples), "archive_instruments": sum(item["archive"] for item in samples),
                "historical_fetches": sum(item["fetches"] for item in samples),
                **{f"p{n}_batch_ms": round(timings[max(0, (len(samples) * n + 99) // 100 - 1)], 2) for n in (50, 95, 99)}}

    async def pace(self, movement, *, burst_per_sec: int | None = None):
        # Leave capacity for the trading feed and position guardian. Sliding-window limiter covers research candles only.
        # Allows bounded concurrent bursts up to burst_per_sec while enforcing 250/60s and 1100/1800s ceilings.
        if burst_per_sec is None:
            burst_per_sec = max(1, min(12, int(round(1.0 / max(movement, 0.05)))))
        while True:
            now = monotonic()
            while self.requests and self.requests[0] <= now - 1800:
                self.requests.popleft()
            wait = 0.0
            if len(self.requests) >= 1100:
                wait = max(wait, self.requests[0] + 1800 - now)
            if len(self.requests) >= 250 and self.requests[-250] > now - 60:
                wait = max(wait, self.requests[-250] + 60 - now)
            if len(self.requests) >= burst_per_sec and self.requests[-burst_per_sec] > now - 1.0:
                wait = max(wait, self.requests[-burst_per_sec] + 1.0 - now)
            if wait <= 0:
                self.requests.append(now)
                return
            await asyncio.sleep(min(wait, 15))

    def initialize(self, store, row, config):
        settings = configuration(row)
        timestamp = int(time())
        today = epoch_day(timestamp)
        try:
            self.market.token(config)
        except MarketError as error:
            raise ValueError(str(error)) from None
        if settings.symbols:
            catalog = {}
            for symbol in settings.symbols:
                key = self.market.symbol_key(config, symbol)
                catalog[symbol] = {"instrument_key": key, "name": self.market.catalog.get(symbol, {}).get("name", symbol)}
        else:
            catalog = cached(store, "research-instrument-master-v1", lambda: self.market.instrument_catalog(config, all_exchanges=True), 21600)
        if not catalog:
            raise ValueError("No eligible research instruments in the official catalog")
        try:
            timings = self.market.get(config, "/v2/market/timings/" + today.isoformat())
            if not isinstance(timings, list):
                timings = None
        except MarketError as error:
            if error.status in (401, 403, 429):
                raise
            timings = None
        modes = {}
        for venue in sorted({item["instrument_key"].split("_")[0] for item in catalog.values()}):
            phase, completed = market_phase(timings, venue, timestamp)
            cutoff = today if completed else today - timedelta(days=1)
            benchmark = "NIFTY 50" if venue == "NSE" else "SENSEX"
            try:
                bars = self.market.candles(config, benchmark, "1d", cutoff - timedelta(days=24), cutoff, store=store)
            except MarketError as error:
                if error.status in (401, 403, 429):
                    raise
                bars = []
            modes[venue] = {"phase": phase, "reference_date": epoch_day(bars[-1]["time"]).isoformat() if bars else None}
        if not any(item["reference_date"] for item in modes.values()):
            raise ValueError("Verified completed exchange candles are unavailable")
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not research_window(conn, row["id"], int(time())):
                return
            conn.execute("DELETE FROM historical_features WHERE calculated_at<unixepoch()-604800")
            conn.executemany("INSERT OR IGNORE INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)",
                             [(row["id"], symbol, item["instrument_key"], str(item.get("name") or symbol)[:180]) for symbol, item in catalog.items()])
            conn.execute("UPDATE research_runs SET calendar=?,error=NULL WHERE id=?", (json.dumps(modes), row["id"]))
            event(conn, row["id"], "RESEARCH_UNIVERSE", f"Loaded {len(catalog):,} eligible instruments for historical research.", 1,
                  {"eligible": len(catalog), "exchange_calendar": modes})

    @staticmethod
    def queued_batch(store, row, limit):
        calculation = "daily-v1-long" if configuration(row).mode == "long_term" else "daily-v1-standard"
        dates = json.loads(row["calendar"])
        with store.connect() as conn:
            focus_row = conn.execute("SELECT value FROM settings WHERE key='exchange_focus'").fetchone()
            focus = focus_row["value"] if focus_row else "BOTH"
            key_like = f"{focus}_%" if focus in ("NSE", "BSE") else "%"
            return conn.execute("""WITH watched AS (SELECT DISTINCT instrument_key FROM watchlist_members)
                SELECT s.symbol,s.instrument_key,f.metrics AS saved_metrics,f.reason AS saved_reason
                FROM historical_screen s LEFT JOIN historical_features f
                  ON f.instrument_key=s.instrument_key AND f.calculation=?
                  AND f.session_date=CASE WHEN substr(s.instrument_key,1,3)='BSE' THEN ? ELSE ? END
                  AND f.calculated_at>=unixepoch()-?
                LEFT JOIN watched w ON w.instrument_key=s.instrument_key
                WHERE s.run_id=? AND s.state='QUEUED'
                ORDER BY CASE WHEN s.instrument_key LIKE ? THEN 0 ELSE 1 END,f.metrics IS NULL,w.instrument_key IS NULL,s.symbol LIMIT ?""",
                (calculation, dates.get("BSE", {}).get("reference_date"), dates.get("NSE", {}).get("reference_date"),
                 FEATURE_MAX_AGE, row["id"], key_like, limit)).fetchall()

    def commit_screen(self, store, row, settings, dates, results):
        live = self.market.quote_snapshot()[0] if settings.mode in {"auto", "live", "individual"} else {}
        inputs, updates = [], []
        calculation = "daily-v1-long" if settings.mode == "long_term" else "daily-v1-standard"
        for item, metrics, reason, checksum, reused in results:
            symbol = item["symbol"]
            venue = item["instrument_key"].split("_", 1)[0]
            if checksum:
                inputs.append((item["instrument_key"], metrics["session_date"], calculation, checksum, json.dumps(metrics), reason))
            tick = live.get(symbol)
            if metrics and dates.get(venue, {}).get("phase") == "LIVE" and tick and tick.get("source") == "LIVE":
                metrics["live_observation"] = {"price": tick["price"], "trade_time": tick["trade_time"], "source": "UPSTOX_V3_STREAM"}
            if reused:
                metrics["feature_cache_hit"] = True
            result = "RANKED" if not reason else "FILTERED" if metrics else "UNAVAILABLE"
            updates.append((result, metrics.get("candle_time"), score(metrics, settings.mode == "long_term") if not reason else None,
                            json.dumps(metrics), reason, row["id"], symbol))
        if not updates:
            return 0
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not research_window(conn, row["id"], int(time())):
                return 0
            conn.executemany("""INSERT OR REPLACE INTO historical_features VALUES(?,?,?,?,unixepoch(),?,?)""", inputs)
            conn.executemany("""UPDATE historical_screen SET state=?,at=?,score=?,metrics=?,reason=? WHERE run_id=? AND symbol=?
                             AND state='QUEUED'""", updates)
            if row["error"]:
                conn.execute("UPDATE research_runs SET error=NULL WHERE id=?", (row["id"],))
                event(conn, row["id"], "RESEARCH_RESUMED", "The market-data provider responded. Historical screening resumed.")
            if time() - self.last_progress.get(row["id"], 0) >= 60:
                done = conn.execute("SELECT COUNT(*) FROM historical_screen WHERE run_id=? AND state<>'QUEUED'", (row["id"],)).fetchone()[0]
                event(conn, row["id"], "RESEARCH_SCAN", f"Screened {done:,} instruments against the completed-session reference.", metadata={"scanned": done})
                self.last_progress[row["id"]] = time()
        return len(updates)

    @staticmethod
    def _cached_candle_screen(store, items, dates, long_term):
        results = []
        days = 365 if long_term else 100
        by_ref = {}
        for item in items:
            venue = item["instrument_key"].split("_", 1)[0]
            reference = dates.get(venue, {}).get("reference_date")
            if reference:
                by_ref.setdefault(reference, []).append(item)
        for reference, group in by_ref.items():
            end = datetime.fromisoformat(reference).date()
            start = end - timedelta(days=days)
            found = candle_cache.lookup_many(store, [it["instrument_key"] for it in group], "1d", start, end)
            for item in group:
                bars, gaps = found.get(item["instrument_key"], ([], True))
                if gaps or not bars:
                    continue
                metrics, reason = daily_metrics(bars, reference)
                checksum = _bars_checksum(bars) if metrics.get("session_date") == reference else None
                results.append((item, metrics, reason, checksum, True))
        return results

    async def _bulk_quote_screen(self, store, config, items, dates, long_term):
        if long_term or not getattr(config, "enabled", False) or not callable(getattr(self.market, "get", None)):
            return []
        from backend.shortlist_data import active_route, eod_bars_from_quotes, reusable_quotes

        by_ref = {}
        for item in items:
            venue = item["instrument_key"].split("_", 1)[0]
            reference = dates.get(venue, {}).get("reference_date")
            if reference:
                by_ref.setdefault(reference, []).append(item)
        if not by_ref:
            return []

        def load_prior_and_reused():
            prior = {}
            with store.connect() as conn:
                cur = conn.cursor()
                cur.row_factory = None
                for reference, group in by_ref.items():
                    end = datetime.fromisoformat(reference).date()
                    start = (end - timedelta(days=100)).isoformat()
                    keys = json.dumps([it["instrument_key"] for it in group])
                    grouped = {}
                    for k, ts, o, h, l, c, v in cur.execute(
                        """SELECT instrument_key, time, open, high, low, close, volume
                           FROM candle_cache_bars
                           WHERE interval='1d' AND trade_date>=? AND trade_date<?
                             AND instrument_key IN (SELECT value FROM json_each(?))
                           ORDER BY instrument_key, time""",
                        (start, reference, keys),
                    ):
                        grouped.setdefault(k, []).append(
                            {"time": ts, "open": o, "high": h, "low": l, "close": c, "volume": v}
                        )
                    for it in group:
                        bars = grouped.get(it["instrument_key"], ())
                        if len(bars) >= 20:
                            prior[it["instrument_key"]] = (it, reference, bars)
                raw_reused = {
                    k: v for k, v in (reusable_quotes(conn, list(prior), now=int(time()), max_age_s=60) if prior else {}).items()
                    if isinstance(v, dict) and isinstance(v.get("ohlc"), dict) and "last_price" in v
                }
            return prior, raw_reused

        prior, raw_by_key = await run_in_threadpool(load_prior_and_reused)
        if not prior:
            return []
        todo = [k for k in prior if k not in raw_by_key]
        if todo:
            algo = await run_in_threadpool(active_route, self.market, store)
            routes = [lambda p: self.market.get(config, FULL_QUOTES_PATH, p)]
            if algo:
                routes.append(lambda p: algo.get(FULL_QUOTES_PATH, p))
            chunks = [todo[i:i + QUOTE_BATCH_LIMIT] for i in range(0, len(todo), QUOTE_BATCH_LIMIT)]
            sem = asyncio.Semaphore(2)

            async def fetch_chunk(idx, chunk):
                async with sem:
                    start = idx % len(routes)
                    for route in routes[start:] + routes[:start]:
                        try:
                            data = await run_in_threadpool(route, {"instrument_key": ",".join(chunk)})
                            if isinstance(data, dict):
                                return data
                        except MarketError as err:
                            if err.status == 429:
                                continue
                            break
                    return None

            responses = await asyncio.gather(*(fetch_chunk(idx, chunk) for idx, chunk in enumerate(chunks)))
            for data in responses:
                if isinstance(data, dict):
                    for rec in data.values():
                        if isinstance(rec, dict) and rec.get("instrument_token"):
                            raw_by_key[rec["instrument_token"]] = rec

        if not raw_by_key:
            return []
        results = []
        for reference in by_ref:
            ref_raw = {k: v for k, v in raw_by_key.items() if prior.get(k, (None, None, None))[1] == reference}
            if not ref_raw:
                continue
            stamp = int(datetime.fromisoformat(reference).replace(tzinfo=IST, hour=15, minute=30).timestamp())
            for k, _d, o, h, l, c, v in eod_bars_from_quotes(ref_raw, session_date=reference):
                item, _ref, bars = prior[k]
                full = list(bars) + [{"time": stamp, "open": o, "high": h, "low": l, "close": c, "volume": v}]
                metrics, reason = daily_metrics(full, reference)
                metrics["price_basis"] = "Provisional quote EOD combined with cached daily bars"
                checksum = _bars_checksum(full) if metrics.get("session_date") == reference else None
                results.append((item, metrics, reason, checksum, False))
        return results

    @staticmethod
    def _hybrid_local_screen(store, items, dates, long_term):
        """Combine exchange_archive_bars (precedence 1) and candle_cache_bars (precedence 2) locally with strict
        continuity, reference-date, and corporate-action break checks. Never fabricates missing bars."""
        from datetime import date as _date

        required = 127 if long_term else 21
        days = 365 if long_term else 100
        by_ref = {}
        for item in items:
            venue = item["instrument_key"].split("_", 1)[0]
            reference = dates.get(venue, {}).get("reference_date")
            if reference:
                by_ref.setdefault(reference, []).append(item)
        if not by_ref:
            return []
        results = []
        with store.connect() as conn:
            cur = conn.cursor()
            cur.row_factory = None
            has_arch = cur.execute("SELECT 1 FROM exchange_archive_bars LIMIT 1").fetchone() is not None
            has_cc = cur.execute("SELECT 1 FROM candle_cache_bars WHERE interval='1d' LIMIT 1").fetchone() is not None
            if not (has_arch and has_cc):
                return []
            for reference, group in by_ref.items():
                end_d = _date.fromisoformat(reference)
                start_s = (end_d - timedelta(days=days)).isoformat()
                keys_arg = json.dumps([it["instrument_key"] for it in group])
                arch_by_key = {}
                for k, sd_str, o, h, l, c, prior, v in cur.execute(
                    """SELECT instrument_key,session_date,open,high,low,close,prior,volume
                       FROM exchange_archive_bars
                       WHERE session_date BETWEEN ? AND ?
                         AND instrument_key IN (SELECT value FROM json_each(?))
                       ORDER BY instrument_key,session_date""",
                    (start_s, reference, keys_arg),
                ):
                    arch_by_key.setdefault(k, []).append((sd_str, o, h, l, c, v, prior))
                cc_by_key = {}
                for k, sd_str, o, h, l, c, v in cur.execute(
                    """SELECT instrument_key,trade_date,open,high,low,close,volume
                       FROM candle_cache_bars
                       WHERE interval='1d' AND trade_date BETWEEN ? AND ?
                         AND instrument_key IN (SELECT value FROM json_each(?))
                       ORDER BY instrument_key,trade_date""",
                    (start_s, reference, keys_arg),
                ):
                    cc_by_key.setdefault(k, []).append((sd_str, o, h, l, c, v, None))
                stamp_cache = {}
                for item in group:
                    k = item["instrument_key"]
                    a_list = arch_by_key.get(k)
                    c_list = cc_by_key.get(k)
                    if not (a_list and c_list):
                        continue
                    # Sorted merge: archive wins on identical session_date
                    if a_list[0][0] > c_list[-1][0]:
                        merged = c_list + a_list
                    elif c_list[0][0] > a_list[-1][0]:
                        merged = a_list + c_list
                    else:
                        merged = []
                        i = j = 0
                        na, nc = len(a_list), len(c_list)
                        while i < na and j < nc:
                            ad, cd = a_list[i][0], c_list[j][0]
                            if ad < cd:
                                merged.append(a_list[i]); i += 1
                            elif cd < ad:
                                merged.append(c_list[j]); j += 1
                            else:
                                merged.append(a_list[i]); i += 1; j += 1
                        if i < na:
                            merged.extend(a_list[i:])
                        elif j < nc:
                            merged.extend(c_list[j:])
                    # Truncate at corporate-action price break if any archive row carries prior
                    brk_idx = 0
                    last_close = None
                    for idx, row in enumerate(merged):
                        prior = row[6]
                        if prior is not None and last_close is not None and abs(prior - last_close) > 0.011:
                            brk_idx = idx
                        last_close = row[4]
                    if brk_idx:
                        merged = merged[brk_idx:]
                    if not merged or merged[-1][0] != reference or len(merged) < required:
                        continue
                    tail = merged[-required:]
                    # Reject series with an interior gap > 5 calendar days (missing trading sessions)
                    if any((_date.fromisoformat(tail[idx][0]) - _date.fromisoformat(tail[idx - 1][0])).days > 5
                           for idx in range(1, len(tail))):
                        continue
                    series = []
                    for sd_str, o, h, l, c, v, _p in merged:
                        ts = stamp_cache.get(sd_str)
                        if ts is None:
                            ts = int(datetime.fromisoformat(sd_str).replace(tzinfo=IST).timestamp())
                            stamp_cache[sd_str] = ts
                        series.append({"time": ts, "open": o, "high": h, "low": l, "close": c, "volume": v})
                    metrics, reason = daily_metrics(series, reference)
                    metrics["source"] = "LOCAL_ARCHIVE_AND_CACHE"
                    metrics["price_basis"] = "Archive + cached daily bars (continuity verified)"
                    checksum = _bars_checksum(series) if metrics.get("session_date") == reference else None
                    results.append((item, metrics, reason, checksum, True))
        return results

    async def screen_batch(self, store, row, config):
        from backend.exchange_archive import archived_screen
        from backend.shortlist_data import active_route

        started = monotonic()
        settings = configuration(row)
        dates = json.loads(row["calendar"])
        batch, cold_limit, interval = SCREENING_PROFILES[settings.performance_profile]
        live_or_pressure = bool(await run_in_threadpool(active_session, store) or self.pressure.sample(self.market)["background_reduction"])
        if live_or_pressure:
            batch, cold_limit, interval = min(batch, 128), min(cold_limit, 4), max(0.5, interval)
        items = await run_in_threadpool(self.queued_batch, store, row, batch)
        if not items:
            return 0
        # Combined local waterfall: warm features -> exchange archive -> batched candle_cache -> single commit
        local_results = []
        warm_count = 0
        archive_count = 0
        remaining = []
        for item in items:
            if item["saved_metrics"] is not None:
                local_results.append((item, json.loads(item["saved_metrics"]), item["saved_reason"], None, True))
                warm_count += 1
            else:
                remaining.append(item)
        if remaining:
            archive = await run_in_threadpool(archived_screen, store, remaining, dates, settings.mode == "long_term", daily_metrics)
            if archive:
                local_results.extend(archive)
                archive_count = len(archive)
                done_keys = {entry[0]["instrument_key"] for entry in archive}
                remaining = [it for it in remaining if it["instrument_key"] not in done_keys]
        if remaining:
            cached_results = await run_in_threadpool(self._cached_candle_screen, store, remaining, dates, settings.mode == "long_term")
            if cached_results:
                local_results.extend(cached_results)
                warm_count += len(cached_results)
                done_keys = {entry[0]["instrument_key"] for entry in cached_results}
                remaining = [it for it in remaining if it["instrument_key"] not in done_keys]
        if remaining:
            hybrid_results = await run_in_threadpool(self._hybrid_local_screen, store, remaining, dates, settings.mode == "long_term")
            if hybrid_results:
                local_results.extend(hybrid_results)
                archive_count += len(hybrid_results)
        if local_results:
            if archive_count and warm_count == 0:
                label_text = f"Screening {archive_count:,} exchange archive instruments"
            elif warm_count and archive_count == 0:
                label_text = f"Screening {warm_count:,} cached instruments"
            else:
                label_text = f"Screening {len(local_results):,} local/cached instruments"
            self.activities[row["id"]] = {"kind": label_text}
            return await self.record_batch(store, row, settings, dates, local_results, started, warm_count, archive_count, 0)
        bulk_results = await self._bulk_quote_screen(store, config, items, dates, settings.mode == "long_term")
        if bulk_results:
            fetches = (len(bulk_results) + QUOTE_BATCH_LIMIT - 1) // QUOTE_BATCH_LIMIT
            self.activities[row["id"]] = {"kind": f"Screening {len(bulk_results):,} bulk-quote instruments"}
            return await self.record_batch(store, row, settings, dates, bulk_results, started, 0, 0, fetches)
        selected = items[:cold_limit]
        self.activities[row["id"]] = {"kind": f"Loading up to {len(selected)} missing historical series", "symbol": selected[0]["symbol"]}
        algo = await run_in_threadpool(active_route, self.market, store)
        clients = [(self.market, config)] + ([(algo.market, algo.settings_for(config))] if algo else [])
        concurrency = max(1, min(len(selected), 4 if live_or_pressure else 8 * len(clients)))
        sem = asyncio.Semaphore(concurrency)
        burst = max(2, min(12, concurrency)) if not live_or_pressure else 2

        async def fetch(idx, item):
            venue = item["instrument_key"].split("_", 1)[0]
            reference = dates.get(venue, {}).get("reference_date")
            if not reference:
                return item, {}, "Exchange reference candle unavailable", None, False
            end = datetime.fromisoformat(reference).date()
            start = end - timedelta(days=365 if settings.mode == "long_term" else 100)
            async with sem:
                await self.pace(interval, burst_per_sec=burst)
                route_start = idx % len(clients)
                last_err = None
                for client, client_cfg in clients[route_start:] + clients[:route_start]:
                    try:
                        bars = await run_in_threadpool(client.candles, client_cfg, item["symbol"], "1d", start, end, store=store)
                        metrics, reason = daily_metrics(bars, reference)
                        checksum = _bars_checksum(bars) if metrics.get("session_date") == reference else None
                        return item, metrics, reason, checksum, False
                    except MarketError as error:
                        last_err = error
                        if error.status == 429:
                            continue
                        if error.status in (401, 403) or str(error) == "Could not reach Upstox":
                            return error
                        return item, {}, "Historical data request did not return a usable candle series", None, False
                return last_err if isinstance(last_err, MarketError) else (
                    item, {}, "Historical data request did not return a usable candle series", None, False
                )

        outcomes = await asyncio.gather(*(fetch(idx, item) for idx, item in enumerate(selected)))
        results = [value for value in outcomes if not isinstance(value, MarketError)]
        failure = next((value for value in outcomes if isinstance(value, MarketError)), None)
        count = await self.record_batch(store, row, settings, dates, results, started, 0, 0, len(outcomes))
        if failure:
            raise failure
        return count

    async def record_batch(self, store, row, settings, dates, results, started, warm, archive, fetches):
        count = await run_in_threadpool(self.commit_screen, store, row, settings, dates, results)
        if count:
            self.screen_timings.setdefault(row["id"], deque(maxlen=128)).append(
                {"seconds": monotonic() - started, "count": count, "warm": warm, "archive": archive, "fetches": fetches})
        return count

    @staticmethod
    def record_deterministic(store, row, item):
        now = int(time())
        metrics = json.loads(item["metrics"])
        evidence = {"market": {"source": metrics.get("source"), "reference_date": metrics.get("session_date"),
                               "quote": metrics.get("close"), "indicators": metrics}}
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not research_window(conn, row["id"], now):
                return
            conn.execute("""INSERT INTO historical_findings(run_id,symbol,started,completed,state,summary,evidence,reports)
                VALUES(?,?,?,?,'DETERMINISTIC',?,?,'[]')
                ON CONFLICT(run_id,symbol) DO UPDATE SET completed=excluded.completed,state=excluded.state,
                summary=excluded.summary,evidence=excluded.evidence,reports=excluded.reports
                WHERE historical_findings.state='INTERRUPTED'""",
                (row["id"], item["symbol"], now, now, "Recorded the completed-session technical screening. AI calls are disabled for this job.", json.dumps(evidence)))

    async def analyse(self, store, row, item):
        identifier, symbol = row["id"], item["symbol"]
        started = int(time())
        self.activities[identifier] = {"kind": "Evidence and specialist research", "symbol": symbol}
        config = configuration(row)
        policy = engine_config(store)
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not research_window(conn, identifier, started):
                return
            conn.execute("""INSERT INTO historical_findings(run_id,symbol,started,state) VALUES(?,?,?,'ANALYSING')
                            ON CONFLICT(run_id,symbol) DO UPDATE SET started=excluded.started,state='ANALYSING'""", (identifier, symbol, started))
            event(conn, identifier, "RESEARCH_ANALYSIS", f"Main Brain started reviewing {symbol}.", metadata={"symbol": symbol})
        metrics = json.loads(item["metrics"] or "{}")
        market_evidence = {"source": metrics.get("source") or "Upstox completed daily candles", "reference_date": metrics.get("session_date"),
                           "quote": metrics.get("close"), "indicators": metrics} if metrics else {}
        evidence = await self.engine.evidence(store, {"symbol": symbol}, historical=market_evidence)
        refs = evidence["evidence"]
        if config.mode == "long_term" and not evidence.get("blocked") and evidence.get("issuer"):
            market_config = load_settings(store).model_copy(update={"enabled": True})
            isin = evidence["issuer"]
            financials = await run_in_threadpool(financial_evidence, store, self.market, market_config, isin)
            if financials["rows"]:
                financial = refs.setdefault("fundamental", {"source": "Upstox consolidated statements"})
                financial["reported_financials"] = financials
        reports = []
        selected = review_scope(config, refs)
        review_cache_key = snapshot = None
        reused = False
        if not evidence.get("blocked") and self.engine.router and config.ai_calls:
            context = (policy.model_dump(mode="json"), router_settings(store).model_dump(mode="json"))
            snapshot = evidence_snapshot(symbol, refs, *context)

            async def call(role, attempt):
                if emergency_stopped(store):  # no new role task starts under Emergency Stop
                    return {"agent": role, "state": "INCOMPLETE", "objections": [],
                            "rationale": "Emergency Stop is active. No new specialist task was started."}
                provider = policy.agent_providers.get(role, policy.provider)
                result, latency, problem = await self.engine.review(store, role, provider, evidence, policy.timeout,
                    policy.agent_models.get(role), research_id=identifier, work=activity_key(identifier, role, symbol, snapshot[:16], attempt))
                # RoleBoard runs one task per role at a time, so these run+role keys belong to this attempt.
                route = self.engine.router.assignments.get(activity_key(identifier, role), {}) if result else {}
                report = {"agent": role, "state": result.decision if result else "INCOMPLETE", "latency_ms": latency,
                          "model": label(route.get("model")), "provider": route.get("provider"),
                          "rationale": redacted(result.rationale if result else problem),
                          "limitations": redacted(result.limitations) if result else None,
                          "evidence": result.evidence if result else [],
                          "objections": [redacted(item) for item in result.objections] if result else []}
                if role == "Critical Review":
                    visible = getattr(self.engine, "visible", {}).pop(activity_key(identifier, role), None)
                    if result:  # what the investor gate needs travels inside the sealed report
                        report.update(
                            flag_reviews=result.model_dump().get("flag_reviews", []),
                            visible=sorted(visible or ()),
                            objections_checked=list(getattr(result, "objections_checked", ()) or ()),
                            unresolved_risks=list(getattr(result, "unresolved_risks", ()) or ()),
                        )
                return report

            async def review(role):
                required = REQUIRED_EVIDENCE[role]
                if required not in refs:
                    return {"agent": role, "state": "INCOMPLETE", "rationale":
                            evidence.get("issues", {}).get(required, f"Missing {EVIDENCE_LABELS[required]}")}
                return await self.board.submit(identifier, symbol, snapshot, role, lambda attempt: call(role, attempt), policy.timeout + 10)

            review_cache_key = research_fingerprint(symbol, config.mode, selected, *context, refs)
            with store.connect() as conn:
                saved = conn.execute("SELECT body FROM research_cache WHERE key=? AND expires>?",
                                     (review_cache_key, started)).fetchone()
                conn.execute("""INSERT INTO research_cache_usage VALUES(?,1)
                              ON CONFLICT(result) DO UPDATE SET total=total+1""", ("review_hit" if saved else "review_miss",))
            if saved:
                reports = [{**report, "cached": True} for report in json.loads(saved["body"])]
                reused = True
            elif active_session(store) or config.performance_profile == "live":
                reports = [await review(role) for role in selected]
            else:
                reports = await asyncio.gather(*(review(role) for role in selected))
            # Apply news policy consistently with Engine.evaluate_candidate before verifying sealed votes.
            news_idx = next((idx for idx, r in enumerate(reports) if r.get("agent") == "News" and r.get("state") == "APPROVE" and not r.get("cached")), None)
            if news_idx is not None:
                nr = reports[news_idx]
                news_review = Review(
                    decision="APPROVE",
                    evidence=nr.get("evidence") or ["news"],
                    rationale=nr.get("rationale") or "ok",
                    limitations=nr.get("limitations") or "none",
                    objections=nr.get("objections") or [],
                )
                adjusted, downgraded = apply_news_policy({"News": news_review}, refs)
                if downgraded:
                    adj = adjusted["News"]
                    updated_news = {**nr, "state": adj.decision, "rationale": adj.rationale, "objections": list(adj.objections)}
                    reports[news_idx] = seal(updated_news, owner=identifier, symbol=symbol, snapshot=snapshot, attempt=f"{identifier}:news-policy")
            # MR-50: only intact sealed reports on this candidate's current evidence count; anything else is not a vote.
            valid = sealed_votes(reports, symbol, evidence_snapshot(symbol, refs, *context))
            reports = [report if report["state"] not in VOTES or valid.get(report["agent"]) is report else
                       withdrawn(report["agent"], "Report was not sealed on this candidate's current evidence snapshot.")
                       for report in reports]
        critical_report = next((item for item in reports if item["agent"] == "Critical Review" and item["state"] in VOTES
                                and not item.get("cached")), None)  # cached reuse keeps failing the gate closed, as before
        critical = {"result": SimpleNamespace(decision=critical_report["state"], flag_reviews=critical_report.get("flag_reviews", [])),
                    "visible": set(critical_report.get("visible", ()))} if critical_report else {}
        completed = sum(item["state"] != "INCOMPLETE" for item in reports)
        stage = ("HELD" if evidence.get("blocked") else "COMPLETE" if completed == len(ROLES)
                 else "TARGETED" if reports and completed == len(selected)
                 else "PARTIAL" if completed else "FAILED" if reports else "DETERMINISTIC")
        gate = forced = None
        if not evidence.get("blocked"):
            gate, forced = gate_check(store, evidence, critical.get("result"), critical.get("visible"))
        # A failed investor gate removes the Critical Review's support; it never grants approval either way.
        supported = sum(item["state"] == "APPROVE" and not item.get("objections")
                        and not (gate and gate["verdict"] != "PASS" and item["agent"] == "Critical Review") for item in reports)
        sources = {"market": market_evidence, "fundamental": refs.get("fundamental"),
                   "news": [{"ref": public_url(article.get("ref")), "title": redacted(article.get("title")),
                             "published_at": article.get("published_at")} for article in refs.get("news", {}).get("articles", [])],
                   "public_intelligence": refs.get("public_intelligence", []),
                   "review": {"planned_roles": selected if reports else [], "reused": reused}}
        if gate:
            sources["investor_gate"] = gate
        summary = (f"Information compliance hold for {symbol}." if stage == "HELD" else
                   f"{symbol} research used a {metrics.get('session_date', 'unavailable')} historical reference and {completed} of {len(selected)} scheduled reviews.")
        if reused:
            summary += " Reused previously validated reviews for this evidence."
        if reports:
            summary += (" All specialists supported provisional monitoring." if supported == len(ROLES) else
                        f" {supported} of five specialists supported provisional monitoring without objections.")
        if gate and gate["verdict"] != "PASS":
            summary += " Investor gate " + gate["verdict"] + ": " + "; ".join(gate["reasons"]) + "."
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not research_window(conn, identifier, int(time())):
                return
            if gate:
                original_reviews = {item["agent"]: {"decision": item["state"], "rationale": item.get("rationale"),
                                                    "objections": item.get("objections", [])} for item in reports}
                if critical.get("result"):  # keep flag_reviews for the audit record
                    original_reviews["Critical Review"] = {
                        **original_reviews.get("Critical Review", {}),
                        "flag_reviews": critical["result"].flag_reviews}
                gate_record(store, conn, symbol.upper(), evidence, gate, forced,
                            original_reviews,
                            research_id=identifier)
            if review_cache_key and not reused and stage in {"COMPLETE", "TARGETED"}:
                ttl = 300 if config.mode == "live" else 900
                conn.execute("INSERT OR REPLACE INTO research_cache(key,expires,body) VALUES(?,?,?)",
                             (review_cache_key, int(time()) + ttl, json.dumps(reports)))
            conn.execute("""UPDATE historical_findings SET completed=?,state=?,summary=?,evidence=?,reports=?,reopen_state=?
                            WHERE run_id=? AND symbol=? AND state='ANALYSING'""",
                         (int(time()), stage, summary, json.dumps(sources if stage != "HELD" else {}), json.dumps(reports),
                          "PENDING" if stage != "HELD" and item["score"] is not None else None, identifier, symbol))
            event(conn, identifier, "RESEARCH_ANALYSIS_DONE", summary, 1,
                  {"symbol": symbol, "status": stage, "completed": completed, "supported": supported, "planned": len(selected)})

    async def step(self, store, row):
        if emergency_stopped(store):  # Emergency Stop halts all AI research dispatch; the run resumes when it is released
            self.activities[row["id"]] = {"kind": "Held: Emergency Stop is active"}
            return
        config = load_settings(store).model_copy(update={"enabled": True})
        if not row["calendar"]:
            self.activities[row["id"]] = {"kind": "Preparing official exchange calendar and catalog"}
            await run_in_threadpool(self.initialize, store, row, config)
            return
        identifier = row["id"]
        settings = configuration(row)
        inflight = self.review_tasks.get(identifier, {})
        # Several candidates of one broad run may be under review at once; the RoleBoard bounds the role work.
        limit = 1 if settings.performance_profile == "live" or active_session(store) else REVIEWS_IN_FLIGHT
        with store.connect() as conn:
            queued = conn.execute("SELECT 1 FROM historical_screen WHERE run_id=? AND state='QUEUED' LIMIT 1", (identifier,)).fetchone()
            analysed = conn.execute("SELECT COUNT(*) FROM historical_findings WHERE run_id=? AND completed IS NOT NULL", (identifier,)).fetchone()[0]
            eligible, reviewed_candles = conn.execute("SELECT COUNT(*),COUNT(at) FROM historical_screen WHERE run_id=?", (identifier,)).fetchone()
            reserve_for_end = min(120, settings.shortlist * 12)
            if queued and row["expires"] - time() > reserve_for_end:
                warmup_review = int(reviewed_candles >= 10)
                eligible_reviews = min(max(1, settings.shortlist // 2), max(warmup_review, int(settings.shortlist * reviewed_candles / max(1, eligible))))
            else:
                eligible_reviews = settings.shortlist
            if analysed + len(inflight) < eligible_reviews and len(inflight) < limit:
                conn.create_function("historical_rating", 2, historical_rating, deterministic=True)
                item = conn.execute("""SELECT s.* FROM historical_screen s LEFT JOIN historical_findings f USING(run_id,symbol)
                    WHERE s.run_id=? AND (s.state='RANKED' OR (s.state IN ('FILTERED','UNAVAILABLE') AND ?))
                    AND (f.state IS NULL OR f.state='INTERRUPTED') AND s.symbol NOT IN (SELECT value FROM json_each(?)) ORDER BY CASE WHEN s.state='RANKED' THEN historical_rating(s.metrics,?) END DESC,
                    s.metrics->>'median_daily_turnover' DESC,s.metrics->>'relative_volume' DESC,s.at DESC,s.symbol LIMIT 1""",
                                    (identifier, bool(settings.symbols), json.dumps(list(inflight)), settings.mode == "long_term")).fetchone()
            else:
                item = None
        if item:
            if settings.mode == "individual":
                await self.analyse(store, row, item)
                return
            if settings.ai_calls == 0 and not settings.symbols and settings.mode != "long_term":
                await run_in_threadpool(self.record_deterministic, store, row, item)
            else:
                task = asyncio.create_task(self.analyse(store, row, item))
                self.review_tasks.setdefault(identifier, {})[item["symbol"]] = task
                task.add_done_callback(lambda _: self.wake.set())
        inflight = self.review_tasks.get(identifier, {})
        if queued:
            await self.screen_batch(store, row, config)
        elif inflight:
            if not item or len(inflight) >= limit:  # nothing more to admit until a review finishes
                self.awaiting_review.add(identifier)
        elif item:
            return
        else:
            with store.connect() as conn:
                outcome = conn.execute("SELECT state FROM historical_findings WHERE run_id=?", (identifier,)).fetchone() if settings.mode == "individual" else None
                final = outcome["state"] if outcome and outcome["state"] in {"FAILED", "PARTIAL"} else "COMPLETED"
                if outcome and outcome["state"] == "HELD":
                    final = "BLOCKED"
                result = state(conn, row)["run"]
                no_route = result["analyses_failed"] and not result["requests_dispatched"] and not result["votes_validated"]
                if no_route:
                    final = "FAILED"
                message = {"FAILED": "Research produced no validated specialist reviews.",
                           "PARTIAL": "Focused research produced only part of the required specialist reviews.",
                           "BLOCKED": "Focused research was held by information compliance."}.get(final, "Historical screening and scheduled reviews completed.")
                finish(conn, identifier, final, int(time()), message, "no_eligible_model" if no_route else None)

    async def recheck(self, store):
        if self.market.connection != "CONNECTED" or monotonic() < self.next_recheck:
            return
        self.next_recheck = monotonic() + 15
        with self.market.lock:
            normal = dict(self.market.segments)
        opened = tuple(venue for venue in ("NSE_EQ", "BSE_EQ") if normal.get(venue) == "NORMAL_OPEN")
        if not opened:
            return
        with store.connect() as conn:
            conn.execute("""UPDATE historical_findings SET reopen_state='EXPIRED',reopened_at=unixepoch(),
                            reopen_reason='The provisional observation is older than seven days' WHERE reopen_state='PENDING'
                            AND completed<unixepoch()-604800""")
            placeholders = ",".join("?" for venue in opened)
            item = conn.execute(f"""SELECT f.run_id,f.symbol,r.instrument_key,r.metrics FROM historical_findings f
                JOIN historical_screen r USING(run_id,symbol) WHERE f.reopen_state='PENDING'
                AND substr(r.instrument_key,1,instr(r.instrument_key,'|')-1) IN ({placeholders})
                AND f.completed>=unixepoch()-604800 ORDER BY COALESCE(f.reopened_at,0),f.completed DESC LIMIT 1""", opened).fetchone()
        if not item:
            return
        config = load_settings(store)
        _, results = await run_in_threadpool(collect, self.market, config,
                                               {item["symbol"]: {"instrument_key": item["instrument_key"]}})
        fresh, reason = results[item["symbol"]]
        reference = json.loads(item["metrics"] or "{}").get("close")
        if fresh and reference and abs(fresh["price"] / reference - 1) > .025:
            reason = "Price changed more than 2.5% from the research reference"
        if not reason:
            updated = await self.engine.evidence(store, {"symbol": item["symbol"], "price": fresh["price"]})
            if updated.get("blocked"):
                reason = "Information compliance hold"
            elif not {"market", "news", "fundamental"} <= set(updated["evidence"]):
                reason = "Fresh price or verified public evidence unavailable"
            elif any(data.get("conflict") for data in updated["evidence"].get("public_intelligence", [])):
                reason = "Conflicting verified public evidence"
        with store.connect() as conn:
            conn.execute("""UPDATE historical_findings SET reopen_state=?,reopened_at=unixepoch(),reopen_reason=?
                            WHERE run_id=? AND symbol=? AND reopen_state='PENDING'""",
                         ("RECHECK_BLOCKED" if reason else "FRESH_REVIEW_REQUIRED", reason or "Fresh market and evidence checks passed. Independent trading approval is still required.",
                          item["run_id"], item["symbol"]))
            event(conn, item["run_id"], "RESEARCH_RECHECK", f"Reopening checks completed for {item['symbol']}.", 1)

    async def worker(self, store, shutdown):
        retry = {}
        try:
            while not shutdown.is_set():
                self.wake.clear()  # clear before scanning so a wake set during the scan is not lost
                for identifier, task in list(self.tasks.items()):
                    if not task.done():
                        continue
                    self.tasks.pop(identifier)
                    self.activities.pop(identifier, None)
                    retry_at = self.finish_step(store, identifier, task)
                    if retry_at:
                        retry[identifier] = retry_at
                    else:
                        retry.pop(identifier, None)
                for identifier, reviews in list(self.review_tasks.items()):
                    for symbol, task in list(reviews.items()):
                        if task.done():
                            reviews.pop(symbol)
                            self.awaiting_review.discard(identifier)
                            retry_at = self.finish_step(store, identifier, task)
                            if retry_at:
                                retry[identifier] = retry_at
                    if not reviews:
                        self.review_tasks.pop(identifier)
                with store.connect() as conn:
                    now = int(time())
                    idle = not self.tasks and not self.review_tasks and not conn.execute(
                        "SELECT 1 FROM research_runs WHERE state IN ('RUNNING','PAUSED','QUEUED') LIMIT 1").fetchone()
                    transition_due = conn.execute("""SELECT 1 FROM research_runs AS candidate
                        WHERE (candidate.state IN ('RUNNING','PAUSED','QUEUED') AND candidate.expires<=?)
                        OR (candidate.state='QUEUED' AND (
                            SELECT COUNT(*) FROM research_runs AS active
                            WHERE active.state='RUNNING' AND (active.settings->>'mode'='individual')
                            =(candidate.settings->>'mode'='individual'))
                            < CASE WHEN candidate.settings->>'mode'='individual' THEN ? ELSE 1 END) LIMIT 1""",
                        (now, MAX_CONCURRENT_INDIVIDUAL)).fetchone()
                    if transition_due:
                        conn.execute("BEGIN IMMEDIATE")
                        promote(conn, now)
                    running = {row["id"]: row for row in conn.execute("""SELECT * FROM research_runs WHERE state='RUNNING'
                               ORDER BY (settings->>'mode'='individual') DESC,created,rowid""")}
                for identifier in self.tasks.keys() - running.keys():
                    self.tasks[identifier].cancel()
                for identifier in self.review_tasks.keys() - running.keys():
                    for task in self.review_tasks[identifier].values():
                        task.cancel()
                    self.board.revoke(identifier)
                for identifier in retry.keys() - running.keys():
                    retry.pop(identifier)
                for identifier in set(self.last_progress) - running.keys():
                    self.last_progress.pop(identifier)
                for identifier in list(self.screen_timings)[:-32]:
                    if identifier not in running:
                        self.screen_timings.pop(identifier, None)
                # Cancellation may take one loop iteration. Keep the task count bounded during handover.
                for identifier, row in running.items():
                    if (len(self.tasks) < MAX_CONCURRENT_INDIVIDUAL + 1 and identifier not in self.tasks and identifier not in self.awaiting_review
                            and monotonic() >= retry.get(identifier, 0)):
                        self.tasks[identifier] = asyncio.create_task(self.step(store, row))
                        self.tasks[identifier].add_done_callback(lambda _: self.wake.set())
                try:
                    # Idle: nothing queued or running; start/resume/stop routes set self.wake.
                    await asyncio.wait_for(self.wake.wait(), timeout=5 if idle else .5)
                except TimeoutError:
                    pass
        finally:
            pending = [*self.tasks.values(), *(task for reviews in self.review_tasks.values() for task in reviews.values())]
            for task in pending:
                task.cancel()
            pending += self.board.close()
            await asyncio.gather(*pending, return_exceptions=True)
            self.tasks.clear()
            self.review_tasks.clear()
            self.awaiting_review.clear()
            self.activities.clear()

    def finish_step(self, store, identifier, task):
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except (MarketError, ValueError) as error:
            with store.connect() as conn:
                if isinstance(error, MarketError) and error.status not in (401, 403):
                    changed = conn.execute("UPDATE research_runs SET error=? WHERE id=? AND state='RUNNING'",
                                           (str(error), identifier)).rowcount
                    if changed:
                        event(conn, identifier, "RESEARCH_DELAY", "Research is waiting for the market-data provider.", 2)
                        return monotonic() + max(15, min(600, error.retry_after or 30))
                else:
                    finish(conn, identifier, "BLOCKED", int(time()), "Research preflight or data access did not pass.", str(error))
        except Exception:
            log.exception("research worker failed for %s", identifier)
            reason = ("AI unavailable: no AI provider is enabled, so research could not run. Enable one in Settings."
                      if not self.engine.router else "Research worker encountered an error.")
            with store.connect() as conn:
                finish(conn, identifier, "BLOCKED", int(time()), reason, "Research worker could not complete the task")
        return None

    async def reopen_worker(self, store, shutdown):
        while not shutdown.is_set():
            try:
                await self.recheck(store)
            except (MarketError, ValueError):
                pass
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=5)
            except TimeoutError:
                pass


def instrument_search(universe, query, offset=0):
    def normalize(value):
        return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()

    term = normalize(query)
    if len(term) < 2:
        raise HTTPException(422, "Enter at least two search characters")
    tokens = term.split()
    suffixes = {"limited", "ltd", "private", "pvt"}
    while len(tokens) > 1 and tokens[-1] in suffixes:
        tokens.pop()
    rows = []
    for symbol, item in universe.items():
        exchange = item["instrument_key"].partition("_")[0]
        trading_symbol = item.get("trading_symbol") or symbol.partition(":")[2] or symbol
        isin = item.get("isin") or item["instrument_key"].partition("|")[2]
        name = item.get("name") or trading_symbol
        identity = [normalize(value) for value in (trading_symbol, name, item.get("short_name"), isin)]
        haystack = " ".join([normalize(symbol), normalize(exchange), *identity])
        official_name = identity[1].split()
        last_word = official_name[-1] if official_name else ""
        matched = all(token in haystack for token in tokens)
        truncated = (len(tokens) >= 2 and len(last_word) >= 5 and tokens[-1].startswith(last_word)
                     and all(token in haystack for token in tokens[:-1]))
        if not (matched or truncated):
            continue
        priority = (term not in {normalize(symbol), identity[0], identity[-1]}, not identity[0].startswith(term),
                    not identity[1].startswith(term), exchange != "NSE", symbol)
        rows.append((priority, {"symbol": symbol, "trading_symbol": trading_symbol, "name": name, "isin": isin,
                                "exchange": exchange, "instrument_type": item.get("instrument_type") or "Equity"}))
    rows.sort(key=lambda row: row[0])
    return {"total": len(rows), "eligible": len(universe), "rows": [row[1] for row in rows[offset:offset+30]]}


def research_router(service, current_store, *, on_exchange_change=None):
    router = APIRouter(prefix="/api/research")

    @router.get("/exchange")
    def get_exchange(request: Request):
        from backend.discovery_policy import active_exchange
        localhost_settings(request)
        with current_store().connect() as conn:
            return {"exchange": active_exchange(conn)}

    @router.put("/exchange")
    def set_exchange(request: Request, exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH"):
        from backend.discovery_policy import set_active_exchange
        localhost_settings(request)
        store = current_store()
        normalized = set_active_exchange(store, exchange, actor="user", source="research_exchange")
        if on_exchange_change is not None:
            try:
                on_exchange_change(normalized)
            except Exception as exc:  # noqa: BLE001 - exchange-change notification is advisory
                log.warning("on_exchange_change callback failed for %s: %s", normalized, exc)
        return {"exchange": normalized}

    @router.get("/sessions")
    def status(request: Request, id: str | None = Query(None, max_length=36), exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH"):
        localhost_settings(request)
        return service.status(current_store(), id, exchange=exchange)

    @router.post("/sessions", status_code=202)
    async def start(settings: ResearchSettings, request: Request):
        localhost_settings(request)
        store = current_store()
        if emergency_stopped(store):
            raise HTTPException(409, "Emergency stop is active: research cannot start until it is released")
        try:
            identifier = await run_in_threadpool(begin, store, settings)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        service.wake.set()
        return {"research_id": identifier}

    @router.post("/sessions/{identifier}/{action}")
    async def manage(identifier: str, action: Literal["pause", "resume", "stop"], request: Request):
        localhost_settings(request)
        try:
            await run_in_threadpool(control, current_store(), identifier, action)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        if action in {"pause", "stop"} and (task := service.tasks.get(identifier)):
            task.cancel()
        service.wake.set()
        return {"applied": True}

    @router.get("/sessions/{identifier}/findings/{symbol}")
    def findings(identifier: str, symbol: str, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            result = conn.execute("SELECT * FROM historical_findings WHERE run_id=? AND symbol=?", (identifier, symbol)).fetchone()
        if not result:
            raise HTTPException(404, "No findings saved for this instrument")
        return {**dict(result), "reports": json.loads(result["reports"] or "[]"), "evidence": json.loads(result["evidence"] or "{}")}

    @router.get("/instruments")
    def instruments(request: Request, q: str = Query("", min_length=2, max_length=80),
                    exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH", offset: int = Query(0, ge=0, le=10000)):
        localhost_settings(request)
        config = load_settings(current_store()).model_copy(update={"exchange": exchange})
        universe = service.market.instrument_catalog(config, all_exchanges=exchange == "BOTH")
        return instrument_search(universe, q, offset)

    @router.get("/instruments/{symbol}/quote")
    def quote_preview(symbol: str, request: Request):
        localhost_settings(request)
        config = load_settings(current_store()).model_copy(update={"enabled": True})
        key = service.market.symbol_key(config, symbol)
        response = service.market.get(config, "/v3/market-quote/quotes", {"instrument_key": key})
        matched = next((item for item in response.values() if isinstance(item, dict) and item.get("instrument_token") == key), None) if isinstance(response, dict) else None
        if not matched:
            raise HTTPException(404, "No recorded quote for this instrument")
        try:
            price = float(matched["last_price"])
            observed = int(matched["last_trade_time"]) // 1000
            if price <= 0 or not isfinite(price) or not 0 < observed <= time() + 5:
                raise ValueError
        except (ValueError, TypeError, KeyError, OverflowError):
            raise HTTPException(502, "Upstox did not supply a valid price and timestamp") from None
        with service.market.lock:
            name = service.market.catalog.get(symbol, {}).get("name", symbol)
        return {"symbol": symbol, "name": name, "price": price, "observed_at": observed, "source": "UPSTOX_REST_LAST_RECORDED"}

    return router
