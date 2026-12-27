"""Measure proactive-shortlisting targets T2 (cold Stage 1) and T3 (rerank) on a synthetic universe.

    python -m scripts.benchmark_shortlist --symbols 5000 --sessions 260 --stage1 --rerank \
        --latency-ms 100,400,1500 --runs 5 --out docs/benchmarks

    python -m scripts.benchmark_shortlist --symbols 1000 --sessions 260 --ai --ai-latency 2,10,30 \
        --ai-mode local,cloud --api --out docs/benchmarks

--ai measures T4/T5 with a MOCK reviewer (injected latency) at the Engine.review seam, behind a real ResearchService.
--api measures T1's backend slice (GET /api/shortlist p50/p95 and a uvicorn cold start).
Always a temp DB, a fixture transport and the e2e network guard; no real data and no external call.
The .json is the measurement record, the .md table is rendered from that JSON and nothing else.
"""
import argparse
import asyncio
import ctypes
import json
import math
import os
import sqlite3
import statistics
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.e2e_server import guard_network  # noqa: E402

TARGETS = {"t2": 15, "t3": 60}
T1_UI_MS = 2000  # first shortlist row visible, p95 (the Playwright benchmark spec measures it)
AI_TARGETS = {"t4": 180, "t5": 900}  # seconds: first AI-reviewed opportunity, top-20 researched
API_TARGET_MS = 2000                 # T1 is page-visible in 2 s; this script measures only the backend GET slice
NOTE_MOCK = "mock provider latencies; real-provider results require a user-run benchmark"
RESERVED_PORTS = {8001, 8765, 8766, 8767}
# Fundamentals come from a cache in the app; the benchmark supplies one fixed synthetic record so all five horizons score.
SYNTHETIC_FUNDAMENTALS = {"roe": 15.0, "debt_equity": 0.5, "revenue_growth": 10.0, "earnings_growth": 10.0,
                          "ownership_signal": 0.0, "periods": 4}


def ram_mib():
    if os.name == "nt":
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                        ("avail", ctypes.c_ulonglong), ("ptotal", ctypes.c_ulonglong), ("pavail", ctypes.c_ulonglong),
                        ("vtotal", ctypes.c_ulonglong), ("vavail", ctypes.c_ulonglong), ("ext", ctypes.c_ulonglong)]
        status = Status(length=ctypes.sizeof(Status))
        return int(status.total // 2**20) if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20
    except (ValueError, OSError, AttributeError):
        return None


def git_sha():
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10,
                             cwd=Path(__file__).resolve().parent.parent)
        return out.stdout.strip() or "nogit"
    except (OSError, subprocess.SubprocessError):
        return "nogit"


def calibration_s():
    """Best of three fixed pure-Python loops: a rough indicator of how contended the CPU was at start."""
    best = float("inf")
    for _ in range(3):
        start = perf_counter()
        sum(i * i for i in range(2_000_000))
        best = min(best, perf_counter() - start)
    return round(best, 3)


def cpu_times():
    """(idle, busy) system CPU seconds since boot on Windows, else None."""
    if os.name != "nt":
        return None
    idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    return idle.value, kernel.value + user.value - idle.value  # kernel time includes idle


def cpu_busy_pct(window_s=0.5):
    """System-wide CPU busy percent over a short window: how loaded the shared machine was at start."""
    before = cpu_times()
    if before is None:
        return None
    sleep(window_s)
    after = cpu_times()
    idle, busy = after[0] - before[0], after[1] - before[1]
    return round(100 * busy / (idle + busy), 1) if idle + busy else None


def machine():
    return {"cpu_count": os.cpu_count(), "ram_mib": ram_mib(), "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version, "git_sha": git_sha(), "calibration_s": calibration_s(),
            "cpu_busy_pct": cpu_busy_pct()}


def stage1_once(store, keys, reference, chunk):
    from backend import shortlist_features as sf
    start = perf_counter()
    rows = sum(len(part) for part in sf.stream_features(store, keys, chunk=chunk, reference=reference))
    elapsed = perf_counter() - start
    assert rows == len(keys)
    return elapsed


def measure_stage1(store, keys, reference, runs, chunk):
    from backend import shortlist_features as sf
    cold, warm = [], []
    for _ in range(runs):
        with store.connect() as conn:
            sf.init(conn)
            conn.execute("DELETE FROM shortlist_features")
        cold.append(stage1_once(store, keys, reference, chunk))
        warm.append(stage1_once(store, keys, reference, chunk))
    return cold, warm


async def rerank_once(store, universe, keys, latency_ms, settings):
    """Trigger to every horizon committed: 500-key quote batches through the real scheduler and UpstoxMarket,
    quote normalization, five-horizon scoring, pool offers and persistence."""
    from backend import shortlist_data as sd
    from backend import shortlist_features as sf
    from backend import shortlist_fixtures as fx
    from backend import shortlist_rank as rank
    from backend.market_intelligence import quote_data, regime
    from backend.shortlist_config import quotas
    from backend.shortlist_scheduler import ReadBudget, ShortlistScheduler, default_lanes
    from backend.shortlist_types import HORIZONS, Candidate, Priority
    from backend.upstox import MarketSettings, UpstoxMarket

    fetch = fx.fixture_fetch(universe, latency_ms=latency_ms)
    market = UpstoxMarket(fetch=fetch, token_store=fx.FixtureTokenStore())
    now = fx._ms(universe.sessions[-1], 15, 29) // 1000 + 10
    with store.connect() as conn:
        conn.executescript(rank.SCHEMA)
        conn.execute("DELETE FROM shortlist_pool")
    sched = ShortlistScheduler(lanes=default_lanes(), budget=ReadBudget())
    stop = asyncio.Event()
    worker = asyncio.create_task(sched.run(stop))
    try:
        started = perf_counter()
        raw = await sd.bulk_quotes(market, MarketSettings(enabled=True), sched, keys, priority=Priority.P3_PROMOTION,
                                   now=now, max_age_s=0, store=store)
        fetched = perf_counter()
        with store.connect() as conn:
            features = sf.load_features(conn, keys)
            quotes = {k: quote_data(raw.get(k), now)[0] for k in keys}
            market_regime = regime(quotes.values())
            pool = rank.Pool(quotas(settings, "market"))
            for key in keys:
                feat, ins = features.get(key), universe.instruments[key]
                for horizon in HORIZONS:
                    value, factors, reason = rank.score(horizon, feat.metrics if feat else {}, quote=quotes[key],
                                                        fundamentals=SYNTHETIC_FUNDAMENTALS, regime=market_regime, settings=settings)
                    pool.offer(Candidate(horizon, key, ins["symbol"], ins["isin"], value, factors, reason))
        conn = store.connect()
        try:  # persist_pool does not close the connection it is given
            committed = rank.persist_pool(conn, pool, now=now)
        finally:
            conn.close()
        finished = perf_counter()
    finally:
        stop.set()
        await worker
    batches = sum(1 for url, _ in fetch.calls if url.endswith("/v3/market-quote/quotes"))
    return {"total": finished - started, "fetch": fetched - started, "score_commit": finished - fetched,
            "quote_batches": batches, "quotes": len(raw), "pool_rows": committed}


def measure_rerank(store, universe, keys, latencies, runs, settings):
    out = {}
    for latency in latencies:
        out[latency] = [asyncio.run(rerank_once(store, universe, keys, latency, settings)) for _ in range(runs)]
    return out


def label(latency):
    return str(int(latency)) if float(latency).is_integer() else str(latency)


# ---------------------------------------------------------------------------------------------- resident (--resident)

RESIDENT_TARGET_S = 1.0  # candidate target (05-scanner-decision), pending a personal-laptop baseline


def current_once(store, universe, keys, reference, settings, now):
    """The current path end to end with warm features: warm Stage-1 pass (hash check + load per chunk), five-horizon
    scoring, streaming Pool offers, persist_pool. No quotes (intraday is the pre-open estimate): no network."""
    from backend import shortlist_features as sf
    from backend import shortlist_rank as rank
    from backend.shortlist_config import quotas
    from backend.shortlist_types import HORIZONS, Candidate
    started = perf_counter()
    rows = [r for part in sf.stream_features(store, keys, chunk=settings.chunk_size, reference=reference) for r in part]
    loaded = perf_counter()
    q = quotas(settings, "market")
    pool = rank.Pool(q)
    for row in rows:
        ins = universe.instruments[row.instrument_key]
        for h in HORIZONS:
            if q[h]["pool"]:
                value, factors, reason = rank.score(h, row.metrics, fundamentals=SYNTHETIC_FUNDAMENTALS, settings=settings)
                pool.offer(Candidate(h, row.instrument_key, ins["symbol"], ins["isin"], value, factors, reason))
    ranked = perf_counter()
    conn = store.connect()
    try:  # persist_pool does not close the connection it is given
        committed = rank.persist_pool(conn, pool, now=now)
    finally:
        conn.close()
    finished = perf_counter()
    return {"total": finished - started, "features": loaded - started, "rank": ranked - loaded,
            "publish": finished - ranked, "rows": committed}, pool


def resident_once(res, settings):
    """Resident path: rank every horizon from the in-memory vectors and swap the snapshot (no SQLite, no network)."""
    from backend.shortlist_config import quotas
    started = perf_counter()
    snap = res.rebuild(quotas(settings, "market"), settings=settings, now=0.0)
    finished = perf_counter()
    assert res.current() is snap
    return {"total": finished - started, "rank_publish": finished - started}, snap


def series_stats(values):
    return {"raw_s": [round(v, 4) for v in values], "p50_s": round(statistics.median(values), 4),
            "p95_s": round(percentile(values, 0.95), 4), "p99_s": round(percentile(values, 0.99), 4)}


def measure_resident(store, universe, keys, reference, runs, settings):
    from backend import shortlist_features as sf
    from backend import shortlist_rank as rank
    now = int(datetime.now().timestamp())
    with store.connect() as conn:  # warm features are a precondition, not part of the timing
        sf.init(conn)
        conn.executescript(rank.SCHEMA)
        have = conn.execute("SELECT COUNT(*) FROM shortlist_features").fetchone()[0]
    if have < len(keys):
        stage1_once(store, keys, reference, settings.chunk_size)
    from backend.shortlist_resident import ResidentShortlist
    from backend.shortlist_types import HORIZONS
    current = [current_once(store, universe, keys, reference, settings, now) for _ in range(runs)]
    res = ResidentShortlist()  # loading the resident vectors happens once at startup, then per changed chunk
    loaded = perf_counter()
    with store.connect() as conn:
        res.update(sf.load_features(conn, keys).values(), universe.instruments, dict.fromkeys(keys, SYNTHETIC_FUNDAMENTALS))
    load_s = perf_counter() - loaded
    resident = [resident_once(res, settings) for _ in range(runs)]
    pool, snap = current[-1][1], resident[-1][1]
    parity = all([(c.instrument_key, c.score) for c in pool.ranked(h)] == [(c.instrument_key, c.score) for c in snap.horizons[h]]
                 for h in HORIZONS)
    out = {"keys": len(keys), "runs": runs, "target_s": RESIDENT_TARGET_S,
           "current": {**series_stats([r["total"] for r, _ in current]),
                       "breakdown_s": {k: [round(r[k], 4) for r, _ in current] for k in ("features", "rank", "publish")},
                       "pool_rows": current[0][0]["rows"]},
           "resident": {**series_stats([r["total"] for r, _ in resident]),
                        "breakdown_s": {"rank_publish": [round(r["rank_publish"], 4) for r, _ in resident]},
                        "startup_load_s": round(load_s, 4), "generation": snap.generation,
                        "rows": sum(len(snap.horizons[h]) for h in HORIZONS)},
           "parity_top_n": parity}
    out["pass"] = out["resident"]["p95_s"] < RESIDENT_TARGET_S
    return out


# ---------------------------------------------------------------------------------------------- T4 / T5 (--ai)

class IndexFetch:
    """The fixture transport serves stock candles only; ResearchService also needs index candles for its calendar.
    Serve them from the universe's synthetic benchmark series and delegate everything else unchanged."""

    def __init__(self, universe, inner):
        self.universe, self.inner, self.calls = universe, inner, inner.calls

    def __call__(self, url, params=None, token=None, limit=16_000_000, **kw):
        from urllib.parse import unquote, urlsplit
        path = unquote(urlsplit(url).path)
        if path.startswith("/v3/historical-candle/") and "_INDEX|" in path:
            parts = path.split("/")  # '', v3, historical-candle, key, unit, step, to, from
            key, to, since = parts[3], parts[6], parts[7]
            series = self.universe.benchmarks["NIFTY 50" if key.startswith("NSE") else "SENSEX"]
            rows = [[f"{b['date']}T00:00:00+05:30", b["open"], b["high"], b["low"], b["close"], b["volume"]]
                    for b in series if since <= b["date"] <= to]
            return json.dumps({"status": "success", "data": {"candles": rows[::-1]}}).encode()
        return self.inner(url, params, token, limit, **kw)


class SimClock:
    """Pipeline clock pinned inside a Friday market window and advancing with real time, so the 10-per-cycle market
    AI cap and the freshness rules behave as on a trading day whatever the wall clock is."""

    def __init__(self, start):
        import time
        self.start, self._time, self.m0 = start, time, time.monotonic()

    def time(self):
        return self.start + (self._time.monotonic() - self.m0)

    def monotonic(self):
        return self._time.monotonic()


class MockEngine:
    """The Engine surface ResearchService.analyse uses. Only `review` is mocked (injected latency); evidence is a
    fixed synthetic bundle. Review decisions are not part of any timing."""

    def __init__(self, reviewer):
        from types import SimpleNamespace
        self.router = SimpleNamespace(assignments={}, inflight={})
        self.active, self.visible = {}, {}
        self.review = reviewer.review

    async def evidence(self, store, row, *, historical=None):
        return {"symbol": row["symbol"], "evidence": {"market": historical or {"source": "synthetic"},
                "news": {"articles": []}, "fundamental": {"source": "synthetic benchmark record"}}}


def research_counts(store):
    with store.connect() as conn:
        return dict(conn.execute("SELECT state,COUNT(*) FROM shortlist_research GROUP BY state").fetchall())


def research_profile(store, reviewer):
    """Where the cycle time goes: finding states, review calls per job and dispatch-to-done spans (epoch seconds)."""
    with store.connect() as conn:
        states = dict(conn.execute("SELECT state,COUNT(*) FROM historical_findings GROUP BY state").fetchall())
        reused = conn.execute("SELECT COUNT(*) FROM historical_findings WHERE evidence LIKE '%\"reused\": true%'").fetchone()[0]
        fresh = [r[0] for r in conn.execute("""SELECT symbol FROM historical_findings WHERE evidence NOT LIKE '%\"reused\": true%'""")]
        rows = conn.execute("""SELECT symbol,horizon,research_id,dispatched_at,completed_at FROM shortlist_research
                 WHERE dispatched_at IS NOT NULL ORDER BY dispatched_at,id""").fetchall()
        t0 = rows[0]["dispatched_at"] if rows else 0
        timeline = [[r["symbol"], r["horizon"], r["dispatched_at"] - t0, None if r["completed_at"] is None else r["completed_at"] - t0]
                    for r in rows]
        spans = [r["completed_at"] - r["dispatched_at"] for r in rows if r["completed_at"]]
    return {"finding_states": states, "findings_reused": reused, "fresh_findings": len(fresh),
            "duplicate_fresh_symbols": len(fresh) - len(set(fresh)), "job_span_s": spans, "timeline_s": timeline,
            "median_job_span_s": sorted(spans)[len(spans) // 2] if spans else None, "review_calls": reviewer.calls}


async def ai_case_async(spec):
    from starlette.concurrency import run_in_threadpool
    from backend import research as research_module
    from backend import research_state
    from backend import shortlist_fixtures as fx
    from backend import shortlist_pipeline as sp
    from backend.core import Store
    from backend.lifecycle import IST
    from backend.research import ResearchService
    from backend.shortlist_config import ShortlistSettings, save_settings
    from backend.shortlist_recovery import ensure_schema
    from backend.upstox import MarketSettings, UpstoxMarket

    universe = fx.make_universe(spec["symbols"], spec["sessions"], end=date(2026, 12, 4))
    clock = SimClock(int(datetime(2026, 12, 11, 12, 0, tzinfo=IST).timestamp()))
    top_n, timeout_s = spec["top_n"], spec["timeout_s"]
    out = {"latency_s": spec["latency_s"], "mode": spec["mode"], "top_n": top_n, "timeout_s": timeout_s}
    patched = [(research_module, research_module.time), (research_state, research_state.time)]
    research_module.time = research_state.time = clock.time  # one clock for the pipeline and the research jobs
    try:
        with TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "ai.db"))
            fx.write_bars(store, universe)
            with store.connect() as conn:
                conn.executemany("INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)",
                                 [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", universe.sessions[-1])
                                  for k, i in universe.instruments.items()])
                ensure_schema(conn)
            settings = ShortlistSettings()  # production defaults: pool 200, detail 50, ai 20, 10 per cycle, 150 per day
            save_settings(store, settings)
            reviewer = fx.MockReviewer(spec["latency_s"], local=spec["mode"] == "local")
            fetch = IndexFetch(universe, fx.fixture_fetch(universe))
            market = UpstoxMarket(fetch=fetch, token_store=fx.FixtureTokenStore())
            service = ResearchService(market, MockEngine(reviewer))

            def new_pipeline():
                return sp.ShortlistPipeline(market, service, clock=clock, market_settings=lambda s: MarketSettings(enabled=True),
                                            poll_s=spec["poll_s"])

            seen, cycles = [], []
            clock0 = perf_counter()

            def instrument(pipeline, phase):
                consolidate, run_cycle = pipeline._consolidate, pipeline.run_cycle

                def hooked(store_, ctx, cand, dossier, view, price, since):
                    if view is not None:
                        seen.append((perf_counter() - clock0, phase, view.get("status")))
                    return consolidate(store_, ctx, cand, dossier, view, price, since)

                async def timed(store_, *, trigger):
                    began = perf_counter()
                    result = await run_cycle(store_, trigger=trigger)
                    cycles.append((perf_counter() - began, bool(result.get("ran")), (result.get("stats") or {}).get("dispatched")))
                    return result
                pipeline._consolidate, pipeline.run_cycle = hooked, timed

            # ---- cold: no previous snapshot; the worker loops of the app (pipeline + ResearchService) run together
            pipeline = new_pipeline()
            instrument(pipeline, "cold")
            stop = asyncio.Event()
            tasks = [asyncio.create_task(pipeline.worker(store, stop)), asyncio.create_task(service.worker(store, stop))]
            first = {"dispatch": None, "done": None, "new": None}
            top_s, stable = None, 0
            clock0 = perf_counter()
            stopped = "timeout"
            while perf_counter() - clock0 < timeout_s:
                await asyncio.sleep(0.25)
                elapsed = perf_counter() - clock0
                counts = await run_in_threadpool(research_counts, store)
                if first["dispatch"] is None and (counts.get("DISPATCHED") or counts.get("DONE")):
                    first["dispatch"] = elapsed
                if first["done"] is None and counts.get("DONE"):
                    first["done"] = elapsed
                if first["new"] is None and seen:
                    first["new"] = seen[0][0]
                if counts.get("DONE", 0) >= top_n:
                    if top_s is None:
                        top_s, stopped = elapsed, "target"
                    if first["new"] is not None or elapsed - top_s >= 10.0:
                        break
                idle = not (counts.get("QUEUED") or counts.get("DISPATCHED"))
                stable = stable + 1 if idle and any(c[1] for c in cycles) else 0
                if stable >= 4 * 40 and len([c for c in cycles if c[1]]) >= 3:  # ~40 s idle across 3+ completed cycles
                    stopped = "exhausted"
                    break
            end_s = perf_counter() - clock0
            if first["new"] is None and seen:
                first["new"] = seen[0][0]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            counts = research_counts(store)
            out["profile"] = research_profile(store, reviewer)
            ran = [c for c in cycles if c[1]]
            out.update(first_dispatch_s=_r(first["dispatch"]), first_research_done_s=_r(first["done"]),
                       first_new_s=_r(first["new"]), **{f"top{top_n}_s": _r(top_s)}, completed=counts.get("DONE", 0),
                       failed=counts.get("FAILED", 0), research_rows=sum(counts.values()), stopped=stopped,
                       run_s=_r(end_s), cycles=len(ran), first_cycle_s=_r(ran[0][0]) if ran else None,
                       mock_review_calls=reviewer.calls)
            # ---- reused: a restarted pipeline over the snapshot and completed research the cold run left behind
            out.update(first_reused_s=None, reused_cycle_s=None, reused_dispatched=None)
            if counts.get("DONE"):
                seen.clear()
                again = new_pipeline()
                instrument(again, "reused")
                clock0 = perf_counter()
                result = await again.run_cycle(store, trigger="startup")
                reused = [t for t, _, status in seen if status is not None]
                out.update(first_reused_s=_r(reused[0]) if reused else None, reused_cycle_s=_r(perf_counter() - clock0),
                           reused_dispatched=(result.get("stats") or {}).get("dispatched"))
    finally:
        for module, original in patched:
            module.time = original
    return out


def _r(value):
    return None if value is None else round(value, 3)


def ai_case(spec):
    """One (latency, mode) case. Module-level so it can run in a worker process."""
    guard_network()
    return asyncio.run(ai_case_async(spec))


def measure_ai(symbols, sessions, latencies, modes, *, top_n, poll_s, timeout_s, workers):
    specs = [{"symbols": symbols, "sessions": sessions, "latency_s": lat, "mode": mode, "top_n": top_n,
              "poll_s": poll_s, "timeout_s": timeout_s} for mode in modes for lat in latencies]
    if workers > 1 and len(specs) > 1:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(ai_case, specs))
    return [ai_case(spec) for spec in specs]


def ai_report(results, top_n, symbols, poll_s, timeout_s, workers):
    cases4, cases5 = {}, {}
    top_key = f"top{top_n}_s"
    for r in results:
        name = f"{label(r['latency_s'])}s_{r['mode']}"
        cases4[name] = {k: r[k] for k in ("first_new_s", "first_reused_s", "first_dispatch_s", "first_research_done_s",
                                         "first_cycle_s", "reused_cycle_s", "reused_dispatched", "cycles")}
        cases4[name]["pass"] = r["first_new_s"] is not None and r["first_new_s"] <= AI_TARGETS["t4"]
        cases5[name] = {k: r[k] for k in (top_key, "completed", "failed", "research_rows", "stopped", "run_s", "mock_review_calls")}
        cases5[name]["profile"] = r.get("profile")
        cases5[name]["pass"] = r[top_key] is not None and r[top_key] <= AI_TARGETS["t5"]
    common = {"symbols": symbols, "cycle_poll_s": poll_s, "timeout_s": timeout_s, "workers": workers,
              "production_cycle_s": 900}
    return ({"target_s": AI_TARGETS["t4"], "cases": cases4, "pass": all(c["pass"] for c in cases4.values()), **common},
            {"target_s": AI_TARGETS["t5"], "top_n": top_n, "cases": cases5, "pass": all(c["pass"] for c in cases5.values()),
             **common})


# ---------------------------------------------------------------------------------------------- T1 backend (--api)

class StaticPipeline:
    """GET /api/shortlist never calls the pipeline; this satisfies shortlist_router's constructor only."""

    def status(self):
        return {}

    def wake(self, reason):
        return False


def api_app(store):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from backend.shortlist_routes import shortlist_router
    market = SimpleNamespace(status=lambda s: {"websocket": "CONNECTED", "rate_limit_count": 0, "retry_after_seconds": 0,
                                               "read_budget": []})
    app = FastAPI()
    app.include_router(shortlist_router(StaticPipeline(), lambda: store, market, SimpleNamespace()))
    return app


def seed_api_db(path, symbols, sessions, rows=200):
    """Temp DB with the synthetic archive and `rows` published shortlist rows spread over the five horizons."""
    from backend import shortlist_fixtures as fx
    from backend import shortlist_store as sstore
    from backend.core import Store
    from backend.shortlist_recovery import ensure_schema
    from backend.shortlist_types import HORIZONS
    universe = fx.make_universe(symbols, sessions, end=date(2026, 12, 4))
    store = Store(str(path))
    fx.write_bars(store, universe)
    keys = sorted(universe.instruments)[:rows]
    now = int(datetime.now().timestamp())
    conn = store.connect()
    try:
        ensure_schema(conn)
        sstore.publish(conn, [{"horizon": HORIZONS[i % 5], "symbol": universe.instruments[k]["symbol"], "instrument_key": k,
                               "rank": i // 5 + 1, "score": 60.0 + i % 30, "status": "MONITOR", "freshness": "FRESH",
                               "reasons": ["benchmark row"], "research": None, "cycle_id": "bench"}
                              for i, k in enumerate(keys)], now=now)
    finally:
        conn.close()
    return store, len(keys)


def free_port():
    import socket
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in RESERVED_PORTS:
            return port


def percentile(values, q):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def measure_api(symbols, sessions, runs, cold_runs=1):
    from fastapi.testclient import TestClient
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "api.db"
        store, rows = seed_api_db(path, symbols, sessions)
        client = TestClient(api_app(store), base_url="http://127.0.0.1")
        for _ in range(3):  # warm: imports, route compilation, page cache
            assert len(client.get("/api/shortlist").json()["rows"]) == rows
        times = []
        for _ in range(runs):
            start = perf_counter()
            body = client.get("/api/shortlist")
            times.append((perf_counter() - start) * 1000)
            assert body.status_code == 200 and len(body.json()["rows"]) == rows
        starts = [cold_start(path) for _ in range(cold_runs)]
    return {"p50_ms": round(statistics.median(times), 3), "p95_ms": round(percentile(times, 0.95), 3),
            "max_ms": round(max(times), 3), "requests": runs, "rows": rows, "cold_start_s": round(min(starts), 3),
            "cold_start_runs_s": [round(v, 3) for v in starts], "target_ms": API_TARGET_MS,
            "pass": percentile(times, 0.95) <= API_TARGET_MS}


def cold_start(db_path):
    """Spawn uvicorn on a free loopback port and time process start to the first 200 from GET /api/shortlist."""
    from urllib.request import urlopen
    port = free_port()
    command = [sys.executable, str(Path(__file__).resolve()), "--serve-api", str(db_path), "--port", str(port)]
    start = perf_counter()
    proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=Path(__file__).resolve().parent.parent)
    try:
        while perf_counter() - start < 120:
            if proc.poll() is not None:
                raise RuntimeError(f"api server exited with {proc.returncode}")
            try:
                with urlopen(f"http://127.0.0.1:{port}/api/shortlist", timeout=2) as response:
                    if response.status == 200:
                        return perf_counter() - start
            except OSError:
                sleep(0.02)
        raise RuntimeError("api server did not answer within 120 s")
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


def serve_api(db_path, port):
    if port in RESERVED_PORTS:
        sys.exit(f"port {port} is reserved")
    guard_network()
    import uvicorn
    from backend.core import Store
    uvicorn.run(api_app(Store(db_path)), host="127.0.0.1", port=port, log_level="warning", access_log=False)


def run(symbols, sessions, *, stage1=True, rerank=True, latencies=(100, 400, 1500), runs=5, ai=None, api=None, ai_symbols=None,
        resident=False):
    """ai: {"latencies": [s], "modes": [...], "top_n", "poll_s", "timeout_s", "workers"} or None.
    api: {"runs": n} or None."""
    guard_network()
    from backend import shortlist_features as sf
    from backend import shortlist_fixtures as fx
    from backend.core import Store
    from backend.shortlist_config import ShortlistSettings

    report = {"machine": machine(), "dataset": {"symbols": symbols, "sessions": sessions}, "targets": {}}
    if stage1:
        report["targets"]["t2"] = TARGETS["t2"]
    if rerank:
        report["targets"]["t3"] = TARGETS["t3"]
    settings = ShortlistSettings()
    if resident:
        report["targets"]["resident_p95_s"] = RESIDENT_TARGET_S
    if stage1 or rerank or resident:
        universe = fx.make_universe(symbols, sessions, end=date(2026, 12, 4))
        keys = sorted(universe.instruments)
        reference = {"NSE": universe.sessions[-1], "BSE": universe.sessions[-1]}
        with TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "benchmark.db"))
            report["dataset"].update(fx.write_bars(store, universe))
            if stage1:
                cold, warm = measure_stage1(store, keys, reference, runs, settings.chunk_size)
                report["t2"] = {"cold_s": [round(v, 3) for v in cold], "warm_s": [round(v, 3) for v in warm],
                                "instruments_per_s": round(len(keys) / statistics.median(cold), 3),
                                "pass": max(round(v, 3) for v in cold) <= TARGETS["t2"]}
            if rerank:
                with store.connect() as conn:  # features must exist; building them here is not part of T3
                    sf.init(conn)
                    have = conn.execute("SELECT COUNT(*) FROM shortlist_features").fetchone()[0]
                if have < len(keys):
                    stage1_once(store, keys, reference, settings.chunk_size)
                results = measure_rerank(store, universe, keys, latencies, runs, settings)
                totals = {label(lat): [round(r["total"], 3) for r in rs] for lat, rs in results.items()}
                report["t3"] = {"latency_ms": totals,
                                "breakdown_s": {label(lat): {"fetch": [round(r["fetch"], 3) for r in rs],
                                                             "score_commit": [round(r["score_commit"], 3) for r in rs]}
                                                for lat, rs in results.items()},
                                "quote_batches": results[latencies[0]][0]["quote_batches"],
                                "pool_rows": results[latencies[0]][0]["pool_rows"],
                                "pass": all(v <= TARGETS["t3"] for series in totals.values() for v in series)}
            if resident:
                report["resident"] = measure_resident(store, universe, keys, reference, runs, settings)
    notes =["Synthetic universe only; fixture transport; temp DB; no network.",
             "machine.calibration_s is a fixed pure-Python loop timed at start; compare it across runs to judge CPU contention. "
             "machine.cpu_busy_pct is the system-wide CPU use over 0.5 s at start (the machine is shared with other agents)."]
    if stage1 or rerank:
        notes += ["Long-term and multibagger use one fixed synthetic fundamentals record.",
                  "instruments_per_s = symbols / median(cold_s).",
                  "t3 is trigger to pool committed: quote fetch through the scheduler and UpstoxMarket, then scoring and persist."]
    if resident:
        notes += ["resident: warm features already computed; no quotes (intraday is the pre-open estimate); one fixed synthetic "
                  "fundamentals record. current = warm Stage-1 pass (hash check + load), score, streaming Pool, persist_pool. "
                  "p95/p99 are nearest-rank over the raw runs (with few runs they equal the max).",
                  "Label: synthetic fixture, office laptop; not the personal Windows baseline."]
    if ai:
        started = perf_counter()
        ai_n = ai_symbols or symbols
        results = measure_ai(ai_n, sessions, ai["latencies"], ai["modes"], top_n=ai["top_n"], poll_s=ai["poll_s"],
                             timeout_s=ai["timeout_s"], workers=ai["workers"])
        report["t4"], report["t5"] = ai_report(results, ai["top_n"], ai_n, ai["poll_s"], ai["timeout_s"], ai["workers"])
        report["targets"].update(AI_TARGETS)
        report["machine"]["calibration_after_ai_s"] = calibration_s()
        notes += [NOTE_MOCK.capitalize() + ".",
                  "t4/t5: full ShortlistPipeline worker loop with production default sizes (pool 200, detail 50, ai 20, 10 research jobs per "
                  "market cycle, 2 outstanding jobs) and a real ResearchService lane; only Engine.review is mocked (MockReviewer, injected latency), "
                  "evidence is a fixed synthetic bundle, and the clock is pinned to a Friday 12:00 IST market window.",
                  "mode local = one review at a time (Free Only local gate); cloud = reviews in parallel. Mock reviews bypass the AI router, "
                  "so ai_daily_calls is never consumed and its cap is not exercised.",
                  "first_new_s = start to the first Stage-5 outcome built on a review made in this run (no previous snapshot). first_reused_s = a "
                  "restarted pipeline over the left-over snapshot: start to the first outcome that carries completed research, with no new review.",
                  f"t5 counts DONE Stage-4 rows; the run stops at {ai['top_n']} completions, when no research remains, or at timeout_s "
                  f"({ai['timeout_s']} s). The pipeline re-runs a cycle every cycle_poll_s ({ai['poll_s']} s) here; the app's cadence is "
                  "rescore_minutes (900 s), and the 10-per-cycle cap means 20 completions need at least two cycles, so production T5 adds cadence waits.",
                  f"ai cases ran with {ai['workers']} worker process(es); parallel cases share the CPU.",
                  f"ai wall time {round(perf_counter() - started, 1)} s."]
    if api:
        report["t1_backend"] = measure_api(symbols, sessions, api["runs"])
        report["targets"]["t1_backend_ms"] = API_TARGET_MS
        notes += ["t1_backend: GET /api/shortlist (200 published rows, all horizons) through the FastAPI TestClient; the target is the "
                  "page-visible time, so this is only its backend slice. cold_start_s = uvicorn process start to first 200 on a minimal app "
                  "hosting shortlist_router (backend.app wiring is T15), reported separately and not counted against T1."]
    report["notes"] = notes
    return report


def fmt(value):
    return "n/a" if value is None else f"{value:.3f}"


def render_md(data):
    m, d, t = data["machine"], data["dataset"], data["targets"]
    lines = [f"# Proactive shortlisting benchmark ({m['git_sha']})", "",
             f"- Machine: {m['cpu_count']} CPUs, {m['ram_mib']} MiB RAM, Python {m['python']}, SQLite {m['sqlite']}, "
             f"calibration loop {m.get('calibration_s')} s, CPU busy at start {m.get('cpu_busy_pct')}%",
             f"- Dataset: {d['symbols']} symbols x {d['sessions']} sessions (synthetic)", ""]
    if "t2" in data:
        t2 = data["t2"]
        lines += [f"## T2 Stage 1 ({'PASS' if t2['pass'] else 'FAIL'}, target {t['t2']} s cold)", "",
                  "| run | cold_s | warm_s |", "|---|---|---|"]
        lines += [f"| {i + 1} | {c:.3f} | {w:.3f} |" for i, (c, w) in enumerate(zip(t2["cold_s"], t2["warm_s"]))]
        lines += ["", f"Instruments per second (cold, median): {t2['instruments_per_s']:.3f}", ""]
    if "t3" in data:
        t3 = data["t3"]
        lines += [f"## T3 Rerank ({'PASS' if t3['pass'] else 'FAIL'}, target {t['t3']} s)", "",
                  "| injected latency ms | runs (s) |", "|---|---|"]
        lines += [f"| {lat} | {', '.join(f'{v:.3f}' for v in series)} |" for lat, series in t3["latency_ms"].items()]
        lines += ["", f"Quote batches: {t3['quote_batches']}, pool rows committed: {t3['pool_rows']}", ""]
    if "t4" in data:
        t4, t5 = data["t4"], data["t5"]
        lines += [f"## T4 First AI-reviewed opportunity ({'PASS' if t4['pass'] else 'FAIL'}, target {t['t4']} s)", "",
                  f"Mock provider latencies; {t4['symbols']} symbols; cycle poll {t4['cycle_poll_s']} s.", "",
                  "| case | first new review s | first reused s | first dispatch s | first research done s | first cycle s | result |",
                  "|---|---|---|---|---|---|---|"]
        lines += [f"| {n} | {fmt(c['first_new_s'])} | {fmt(c['first_reused_s'])} | {fmt(c['first_dispatch_s'])} | "
                  f"{fmt(c['first_research_done_s'])} | {fmt(c['first_cycle_s'])} | {'PASS' if c['pass'] else 'FAIL'} |"
                  for n, c in t4["cases"].items()]
        top = f"top{t5['top_n']}_s"
        lines += ["", f"## T5 Top {t5['top_n']} researched ({'PASS' if t5['pass'] else 'FAIL'}, target {t['t5']} s)", "",
                  f"| case | time to {t5['top_n']} s | completed | failed | research rows | stopped | run s | result |",
                  "|---|---|---|---|---|---|---|---|"]
        lines += [f"| {n} | {fmt(c[top])} | {c['completed']} | {c['failed']} | {c['research_rows']} | {c['stopped']} | "
                  f"{fmt(c['run_s'])} | {'PASS' if c['pass'] else 'FAIL'} |" for n, c in t5["cases"].items()]
        lines.append("")
    if "t1_backend" in data:
        a = data["t1_backend"]
        lines += [f"## T1 backend GET /api/shortlist ({'PASS' if a['pass'] else 'FAIL'}, p95 target {a['target_ms']} ms)", "",
                  "| p50 ms | p95 ms | max ms | requests | rows | cold start s (separate) |", "|---|---|---|---|---|---|",
                  f"| {a['p50_ms']:.3f} | {a['p95_ms']:.3f} | {a['max_ms']:.3f} | {a['requests']} | {a['rows']} | "
                  f"{a['cold_start_s']:.3f} |", ""]
    if "resident" in data:
        r = data["resident"]
        lines += [f"## Resident rank all horizons + publish ({'PASS' if r['pass'] else 'FAIL'}, candidate target p95 < "
                  f"{r['target_s']} s)", "", f"{r['keys']} keys, warm features, {r['runs']} runs.", "",
                  "| path | p50 s | p95 s | p99 s | raw s |", "|---|---|---|---|---|"]
        lines += [f"| {name} | {r[name]['p50_s']:.4f} | {r[name]['p95_s']:.4f} | {r[name]['p99_s']:.4f} | "
                  f"{', '.join(f'{v:.4f}' for v in r[name]['raw_s'])} |" for name in ("current", "resident") if name in r]
        for name in ("current", "resident"):
            if name in r:
                lines += ["", f"{name} breakdown (s): " + "; ".join(f"{k} {', '.join(f'{v:.4f}' for v in vs)}"
                                                                    for k, vs in r[name]["breakdown_s"].items())]
        if "resident" in r:
            lines += ["", f"Resident vectors loaded once at startup in {r['resident']['startup_load_s']:.4f} s (not timed per run). "
                      f"Top-N parity with the current path (same keys, scores and order per horizon): "
                      f"{'yes' if r['parity_top_n'] else 'NO'}."]
        lines.append("")
    if "t1_ui" in data:
        ui = data["t1_ui"]
        lines += [f"## T1 first shortlist row ({'PASS' if ui['pass'] else 'FAIL'}, target p95 <= {ui['target_ms']} ms)", "",
                  f"p50 {ui['p50_ms']} ms, p95 {ui['p95_ms']} ms over {len(ui['samples_ms'])} navigations: "
                  + ", ".join(str(v) for v in ui["samples_ms"]), ""]
    lines += [f"- {n}" for n in data.get("notes", [])]
    return "\n".join(lines) + "\n"


def merge_ui(ui_file, out):
    """Add the browser-measured t1_ui section to the newest report in `out` and regenerate its md. pass is recomputed here."""
    ui = json.loads(Path(ui_file).read_text())
    target = max(Path(out).glob("proactive-shortlisting-*.json"), key=lambda p: p.stat().st_mtime)
    data = json.loads(target.read_text())
    samples = [float(v) if not float(v).is_integer() else int(v) for v in ui["samples_ms"]]
    data["t1_ui"] = {"samples_ms": samples, "p50_ms": ui["p50_ms"], "p95_ms": ui["p95_ms"],
                     "pass": ui["p95_ms"] <= T1_UI_MS, "target_ms": T1_UI_MS}
    target.write_text(json.dumps(data, indent=2) + "\n")
    md = target.with_suffix(".md")
    md.write_text(render_md(json.loads(target.read_text())))
    return [target, md]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbols", type=int, default=5000)
    parser.add_argument("--sessions", type=int, default=260)
    parser.add_argument("--stage1", action="store_true")
    parser.add_argument("--rerank", action="store_true")
    parser.add_argument("--latency-ms", default="100,400,1500")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--ai", action="store_true", help="T4/T5: full pipeline with a mock reviewer (injected latency)")
    parser.add_argument("--ai-latency", default="2,10,30", help="seconds per mock review call, comma separated")
    parser.add_argument("--ai-mode", default="local,cloud", help="local = one review at a time, cloud = parallel")
    parser.add_argument("--ai-symbols", type=int, help="universe size for --ai (default: --symbols)")
    parser.add_argument("--ai-top", type=int, default=20, help="Stage-4 completions to wait for (T5)")
    parser.add_argument("--ai-poll-s", type=float, default=5.0, help="pause between pipeline cycles in the benchmark")
    parser.add_argument("--ai-timeout-s", type=float, default=1200.0, help="give up on a case after this long")
    parser.add_argument("--ai-workers", type=int, default=1, help="cases to run in parallel processes")
    parser.add_argument("--api", action="store_true", help="T1 backend: GET /api/shortlist p50/p95 and uvicorn cold start")
    parser.add_argument("--api-runs", type=int, default=100)
    parser.add_argument("--resident", action="store_true", help="rank all horizons + publish, warm features (p50/p95/p99)")
    parser.add_argument("--provider", choices=("mock", "real"), default="mock")
    parser.add_argument("--i-have-user-approval", action="store_true", help="required for --provider real")
    parser.add_argument("--serve-api", metavar="DB", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--out", default="docs/benchmarks")
    parser.add_argument("--merge-ui", metavar="FILE", help="merge a browser T1 measurement into the newest report in --out")
    args = parser.parse_args(argv)
    if args.merge_ui:
        return merge_ui(args.merge_ui, args.out)
    if args.serve_api:
        return serve_api(args.serve_api, args.port)
    if args.provider == "real":
        if not args.i_have_user_approval:
            parser.error("--provider real needs --i-have-user-approval (loopback local models only, never in CI)")
        if os.environ.get("CI"):
            parser.error("--provider real never runs in CI")
        parser.error("--provider real is not wired in this script: real-provider T4/T5 is a user-run benchmark")
    both = not (args.stage1 or args.rerank or args.ai or args.api or args.resident)
    latencies = [float(v) for v in args.latency_ms.split(",") if v]
    ai = None
    if args.ai:
        ai = {"latencies": [float(v) for v in args.ai_latency.split(",") if v],
              "modes": [m for m in args.ai_mode.split(",") if m], "top_n": args.ai_top, "poll_s": args.ai_poll_s,
              "timeout_s": args.ai_timeout_s, "workers": args.ai_workers}
        if not set(ai["modes"]) <= {"local", "cloud"}:
            parser.error("--ai-mode takes local and/or cloud")
    report = run(args.symbols, args.sessions, stage1=args.stage1 or both, rerank=args.rerank or both,
                 latencies=latencies, runs=args.runs, ai=ai, api={"runs": args.api_runs} if args.api else None,
                 ai_symbols=args.ai_symbols, resident=args.resident)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    only_resident = args.resident and not (args.stage1 or args.rerank or args.ai or args.api)
    prefix = "resident-shortlist" if only_resident else "proactive-shortlisting"
    stem = f"{prefix}-{datetime.now().date().isoformat()}-{report['machine']['git_sha']}"
    js, md = out / f"{stem}.json", out / f"{stem}.md"
    js.write_text(json.dumps(report, indent=2) + "\n")
    md.write_text(render_md(json.loads(js.read_text())))
    print(json.dumps({k: report.get(k) for k in ("t1_backend", "t2", "t3", "t4", "t5", "resident") if k in report}))
    return [js, md]


if __name__ == "__main__":
    main()
