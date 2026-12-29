"""Repeatable market scanner benchmark (synthetic temp DB + optional read-only real DB copy).

    python -m scripts.benchmark_scanner --symbols 1000 --real-db data/nexus.db
    python -m scripts.benchmark_scanner --symbols 5000 --sessions 260 --out docs/benchmarks/scanner-before.json

Network-guarded via scripts.e2e_server.guard_network(). Never writes to the real database.
"""
import argparse
import asyncio
import json
import sqlite3
import sys
import threading
import time
import tracemalloc
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.e2e_server import guard_network  # noqa: E402


SYNTH_FUND = {
    "roe": 15.0,
    "debt_equity": 0.5,
    "revenue_growth": 10.0,
    "earnings_growth": 10.0,
    "ownership_signal": 0.0,
    "periods": 4,
}


class _NoopMarket:
    def __init__(self):
        self.lock = threading.RLock()
        self.catalog = {}
        self.instruments = {}
        self.subscribed = set()
        self.segments = {}
        self.connection = "DISCONNECTED"
        self.quotes = {}

    def quote_snapshot(self, symbols=None):
        return {}, "DISCONNECTED"

    def scanner(self):
        return []


def _bench_real_db(db_path: Path) -> dict:
    from backend import candle_cache, shortlist_data as sd, shortlist_features as sf
    from backend.discovery_policy import coverage as disc_coverage
    from backend.research import state as research_state_fn

    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        fm = _NoopMarket()
        out = {}

        t0 = time.perf_counter()
        cov = disc_coverage(conn, fm)
        out["discovery_coverage_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        out["discovery_universe"] = cov.get("universe")
        out["discovery_scanned"] = cov.get("scanned")

        broad = conn.execute(
            "SELECT * FROM research_runs WHERE settings->>'mode'!='individual' ORDER BY created DESC LIMIT 1"
        ).fetchone()
        if broad:
            t0 = time.perf_counter()
            st_full = research_state_fn(conn, broad, "BOTH")
            out["research_state_with_leaders_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            out["research_state_leaders_count"] = len(st_full.get("leaders") or [])
            try:
                t0 = time.perf_counter()
                research_state_fn(conn, broad, "BOTH", include_leaders=False)
                out["research_state_no_leaders_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            except TypeError:
                out["research_state_no_leaders_ms"] = None

        keys = [
            r[0]
            for r in conn.execute(
                "SELECT instrument_key FROM discovery_catalog WHERE eligible=1 AND active=1 ORDER BY instrument_key LIMIT 2000"
            )
        ]
        if keys:
            t0 = time.perf_counter()
            latest = sf._latest(conn, keys)
            out["sf_latest_2000_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            out["sf_latest_2000_count"] = len(latest)

            t0 = time.perf_counter()
            rq = sd.reusable_quotes(conn, keys[:250], now=int(time.time()), max_age_s=60)
            out["reusable_quotes_250_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            out["reusable_quotes_250_count"] = len(rq)

            end = date(2026, 12, 11)
            start = (end - timedelta(days=100)).isoformat()
            end_s = end.isoformat()
            t0 = time.perf_counter()
            hits = 0
            for k in keys[:250]:
                conn.execute(
                    "SELECT start,end FROM candle_cache_ranges WHERE instrument_key=? AND interval='1d' AND end>=? AND start<=? ORDER BY start,end",
                    (k, start, end_s),
                ).fetchall()
                bars = conn.execute(
                    "SELECT time,open,high,low,close,volume FROM candle_cache_bars WHERE instrument_key=? AND interval='1d' AND trade_date BETWEEN ? AND ? ORDER BY time",
                    (k, start, end_s),
                ).fetchall()
                if bars:
                    hits += 1
            out["candle_cache_lookup_250_seq_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            out["candle_cache_lookup_250_hits"] = hits

            if hasattr(candle_cache, "lookup_many"):
                class _ROStore:
                    def connect(self_inner):
                        c = sqlite3.connect(uri, uri=True)
                        c.row_factory = sqlite3.Row
                        return c
                t0 = time.perf_counter()
                many = candle_cache.lookup_many(_ROStore(), keys[:250], "1d", date(2026, 12, 11) - timedelta(days=100), date(2026, 12, 11))
                out["candle_cache_lookup_250_many_ms"] = round((time.perf_counter() - t0) * 1000, 2)
                out["candle_cache_lookup_250_many_hits"] = sum(1 for b, g in many.values() if b and not g)
            else:
                out["candle_cache_lookup_250_many_ms"] = None

        return out
    finally:
        conn.close()


def _bench_synthetic(n_symbols: int, sessions: int) -> dict:
    from backend import shortlist_data as sd
    from backend import shortlist_features as sf
    from backend import shortlist_fixtures as fx
    from backend import shortlist_rank as rank
    from backend.core import Store
    from backend.market_board import board
    from backend.research import ResearchService
    from backend.research_state import ResearchSettings, begin
    from backend.shortlist_config import ShortlistSettings, quotas
    from backend.shortlist_resident import ResidentShortlist
    from backend.shortlist_scheduler import ReadBudget, ShortlistScheduler, default_lanes
    from backend.shortlist_types import HORIZONS, Candidate, Priority
    from backend.upstox import MarketSettings, UpstoxMarket

    universe = fx.make_universe(n_symbols, sessions, end=date(2026, 12, 4))
    keys = sorted(universe.instruments)
    reference = {"NSE": universe.sessions[-1], "BSE": universe.sessions[-1]}
    ref_date = universe.sessions[-1]
    settings = ShortlistSettings()
    res_out = {"symbols": n_symbols, "sessions": sessions}

    with TemporaryDirectory(prefix="nexus-scanner-bench-") as tmp:
        db = Path(tmp) / "bench.db"
        store = Store(str(db))
        fx.write_bars(store, universe)

        # 1. Stage 1 Cold
        tracemalloc.start()
        c0 = time.process_time()
        t0 = time.perf_counter()
        s1_cold_rows = sum(len(part) for part in sf.stream_features(store, keys, chunk=250, reference=reference))
        t_s1_cold = time.perf_counter() - t0
        cpu_s1_cold = time.process_time() - c0
        _, peak_s1 = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        # 2. Stage 1 Warm
        t0 = time.perf_counter()
        s1_warm_rows = sum(len(part) for part in sf.stream_features(store, keys, chunk=250, reference=reference))
        t_s1_warm = time.perf_counter() - t0
        with store.connect() as conn:
            t0 = time.perf_counter()
            changed_warm = sf.changed_instruments(conn, keys, reference=reference)
            t_changed = time.perf_counter() - t0
            t0 = time.perf_counter()
            feats = sf.load_features(conn, keys)
            t_load_feat = time.perf_counter() - t0

        # 3. 5-Horizon Scoring & Pool
        q = quotas(settings, "market")
        pool = rank.Pool(q)
        t0 = time.perf_counter()
        for k in keys:
            f = feats[k]
            ins = universe.instruments[k]
            for h in HORIZONS:
                v, fac, rsn = rank.score(h, f.metrics, fundamentals=SYNTH_FUND, settings=settings)
                pool.offer(Candidate(h, k, ins["symbol"], ins["isin"], v, fac, rsn))
        t_score_pool = time.perf_counter() - t0

        # 4. ResidentShortlist Rebuild
        res = ResidentShortlist()
        res.update(feats.values(), universe.instruments, dict.fromkeys(keys, SYNTH_FUND))
        t0 = time.perf_counter()
        res.rebuild(q, settings=settings, now=0.0)
        t_resident = time.perf_counter() - t0

        # 5. Bulk quotes (100 ms simulated latency)
        async def bench_bulk_quotes():
            fetch = fx.fixture_fetch(universe, latency_ms=100)
            mkt = UpstoxMarket(fetch=fetch, token_store=fx.FixtureTokenStore())
            now = fx._ms(ref_date, 15, 29) // 1000 + 10
            sched = ShortlistScheduler(lanes=default_lanes(), budget=ReadBudget())
            stop = asyncio.Event()
            w = asyncio.create_task(sched.run(stop))
            t0_q = time.perf_counter()
            raw = await sd.bulk_quotes(
                mkt, MarketSettings(enabled=True), sched, keys, priority=Priority.P3_PROMOTION, now=now, max_age_s=0, store=store
            )
            dt = time.perf_counter() - t0_q
            stop.set()
            await w
            return dt, len(fetch.calls), len(raw), max(0, len(keys) - len(raw))

        t_bulk_q, n_bulk_calls, n_bulk_got, n_bulk_miss = asyncio.run(bench_bulk_quotes())

        # 6. ResearchService screen_batch — candle_cache_bars path (0 API calls expected)
        with store.connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO candle_cache_bars
                   SELECT instrument_key, '1d', CAST(strftime('%s', session_date || 'T00:00:00') AS INTEGER),
                          session_date, open, high, low, close, volume
                   FROM exchange_archive_bars"""
            )
            conn.execute(
                """INSERT OR IGNORE INTO candle_cache_ranges
                   SELECT instrument_key, '1d', MIN(session_date), MAX(session_date)
                   FROM exchange_archive_bars GROUP BY instrument_key"""
            )
            conn.execute("DELETE FROM exchange_archive_bars")
            conn.execute("DELETE FROM exchange_archive_files")

        run_id = begin(store, ResearchSettings(mode="historical_screen", ai_calls=0))
        with store.connect() as conn:
            conn.execute(
                "UPDATE research_runs SET state='RUNNING', calendar=? WHERE id=?",
                (
                    json.dumps(
                        {
                            "NSE": {"phase": "AFTER_MARKET", "reference_date": ref_date},
                            "BSE": {"phase": "AFTER_MARKET", "reference_date": ref_date},
                        }
                    ),
                    run_id,
                ),
            )
            conn.executemany(
                "INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)",
                [(run_id, universe.instruments[k]["symbol"], k, universe.instruments[k]["symbol"]) for k in keys],
            )
            row = conn.execute("SELECT * FROM research_runs WHERE id=?", (run_id,)).fetchone()

        fetch_cc = fx.fixture_fetch(universe, latency_ms=20)
        mkt_cc = UpstoxMarket(fetch=fetch_cc, token_store=fx.FixtureTokenStore())
        svc_cc = ResearchService(mkt_cc, None)
        cfg = MarketSettings(enabled=True)

        async def run_screen(service):
            t0_s = time.perf_counter()
            c0_s = time.process_time()
            scanned = 0
            batches = 0
            while scanned < n_symbols:
                got = await service.screen_batch(store, row, cfg)
                if not got:
                    break
                scanned += got
                batches += 1
            return time.perf_counter() - t0_s, time.process_time() - c0_s, scanned, batches

        t_res_cc, cpu_res_cc, res_cc_n, res_cc_b = asyncio.run(run_screen(svc_cc))
        with store.connect() as conn:
            fresh_count = conn.execute(
                "SELECT COUNT(*) FROM historical_screen WHERE run_id=? AND state='RANKED'", (run_id,)
            ).fetchone()[0]
            filtered_count = conn.execute(
                "SELECT COUNT(*) FROM historical_screen WHERE run_id=? AND state='FILTERED'", (run_id,)
            ).fetchone()[0]
            unavail_count = conn.execute(
                "SELECT COUNT(*) FROM historical_screen WHERE run_id=? AND state='UNAVAILABLE'", (run_id,)
            ).fetchone()[0]

        # 7. Market board query latency over N screened rows
        board_mkt = _NoopMarket()
        t0 = time.perf_counter()
        b_prelim = board(store, board_mkt, "preliminary", "", "BOTH", 0, 50)
        t_board_prelim = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        board(store, board_mkt, "all", "", "BOTH", 0, 50)
        t_board_all = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        board(store, board_mkt, "reviewed", "", "BOTH", 0, 50)
        t_board_reviewed = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        board(store, board_mkt, "approved", "", "BOTH", 0, 50)
        t_board_approved = (time.perf_counter() - t0) * 1000

        # 8. ResearchService bulk-quote EOD (1-day stale candle_cache)
        with store.connect() as conn:
            conn.execute("DELETE FROM candle_cache_bars WHERE trade_date=?", (ref_date,))
            conn.execute("UPDATE candle_cache_ranges SET end=?", (universe.sessions[-2],))
            conn.execute("DELETE FROM historical_features")
            conn.execute(
                "UPDATE historical_screen SET state='QUEUED', at=NULL, score=NULL, metrics=NULL, reason=NULL WHERE run_id=?",
                (run_id,),
            )
            row = conn.execute("SELECT * FROM research_runs WHERE id=?", (run_id,)).fetchone()

        fetch_bq = fx.fixture_fetch(universe, latency_ms=50)
        mkt_bq = UpstoxMarket(fetch=fetch_bq, token_store=fx.FixtureTokenStore())
        svc_bq = ResearchService(mkt_bq, None)
        t_res_bq, _, res_bq_n, res_bq_b = asyncio.run(run_screen(svc_bq))

        # 9. ResearchService cold historical fallback (48 symbols, 50 ms latency)
        run_cold = begin(store, ResearchSettings(mode="after_market", ai_calls=0, symbols=[]))
        cold_n = min(48, n_symbols)
        with store.connect() as conn:
            conn.execute("UPDATE research_runs SET state='STOPPED' WHERE id=?", (run_id,))
            conn.execute(
                "UPDATE research_runs SET state='RUNNING', calendar=? WHERE id=?",
                (
                    json.dumps(
                        {
                            "NSE": {"phase": "AFTER_MARKET", "reference_date": ref_date},
                            "BSE": {"phase": "AFTER_MARKET", "reference_date": ref_date},
                        }
                    ),
                    run_cold,
                ),
            )
            conn.execute("DELETE FROM candle_cache_bars")
            conn.execute("DELETE FROM candle_cache_ranges")
            conn.execute("DELETE FROM historical_features")
            conn.executemany(
                "INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)",
                [(run_cold, universe.instruments[k]["symbol"], k, universe.instruments[k]["symbol"]) for k in keys[:cold_n]],
            )
            row_cold = conn.execute("SELECT * FROM research_runs WHERE id=?", (run_cold,)).fetchone()

        fetch_cold = fx.fixture_fetch(universe, latency_ms=50)
        mkt_cold = UpstoxMarket(fetch=fetch_cold, token_store=fx.FixtureTokenStore())
        mkt_cold.catalog = {
            v["symbol"]: {**v, "instrument_key": k, "segment": k.split("|")[0]}
            for k, v in universe.instruments.items()
        }
        mkt_cold.catalog_days = {"NSE": date.today(), "BSE": date.today()}
        svc_cold = ResearchService(mkt_cold, None)

        async def run_cold_screen():
            t0_c = time.perf_counter()
            scanned = 0
            batches = 0
            while scanned < cold_n:
                got = await svc_cold.screen_batch(store, row_cold, cfg)
                if not got:
                    break
                scanned += got
                batches += 1
            return time.perf_counter() - t0_c, scanned, batches

        t_res_cold, res_cold_n, res_cold_b = asyncio.run(run_cold_screen())

        res_out.update(
            {
                "stage1_cold_s": round(t_s1_cold, 3),
                "stage1_cold_cpu_s": round(cpu_s1_cold, 3),
                "stage1_cold_sym_per_min": round(s1_cold_rows / max(t_s1_cold, 1e-6) * 60, 1),
                "stage1_peak_mem_mb": round(peak_s1 / 1e6, 2),
                "stage1_warm_s": round(t_s1_warm, 3),
                "stage1_changed_check_s": round(t_changed, 3),
                "stage1_load_features_s": round(t_load_feat, 3),
                "stage1_warm_cache_hit_pct": round(100 * (s1_warm_rows - len(changed_warm)) / max(1, s1_warm_rows), 2),
                "score_and_pool_5h_s": round(t_score_pool, 3),
                "resident_rebuild_5h_s": round(t_resident, 3),
                "bulk_quotes_100ms_s": round(t_bulk_q, 3),
                "bulk_quotes_api_calls": n_bulk_calls,
                "bulk_quotes_received": n_bulk_got,
                "bulk_quotes_failed": n_bulk_miss,
                "research_candle_cache_s": round(t_res_cc, 3),
                "research_candle_cache_cpu_s": round(cpu_res_cc, 3),
                "research_candle_cache_sym_per_min": round(res_cc_n / max(t_res_cc, 1e-6) * 60, 1),
                "research_candle_cache_batches": res_cc_b,
                "research_candle_cache_api_calls": len(fetch_cc.calls),
                "research_candle_cache_hit_pct": round(100 * (res_cc_n - unavail_count) / max(1, n_symbols), 2),
                "research_ranked": fresh_count,
                "research_filtered": filtered_count,
                "research_unavailable": unavail_count,
                "research_bulk_eod_s": round(t_res_bq, 3),
                "research_bulk_eod_sym_per_min": round(res_bq_n / max(t_res_bq, 1e-6) * 60, 1),
                "research_bulk_eod_batches": res_bq_b,
                "research_bulk_eod_api_calls": len(fetch_bq.calls),
                "research_cold_n": res_cold_n,
                "research_cold_s": round(t_res_cold, 3),
                "research_cold_sym_per_min": round(res_cold_n / max(t_res_cold, 1e-6) * 60, 1),
                "research_cold_batches": res_cold_b,
                "research_cold_api_calls": len(fetch_cold.calls),
                "board_preliminary_ms": round(t_board_prelim, 2),
                "board_all_ms": round(t_board_all, 2),
                "board_reviewed_ms": round(t_board_reviewed, 2),
                "board_approved_ms": round(t_board_approved, 2),
                "board_preliminary_total": b_prelim.get("total", 0),
                "ai_calls_during_discovery": 0,
            }
        )
    return res_out


def main():
    guard_network()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", type=int, default=1000)
    parser.add_argument("--sessions", type=int, default=260)
    parser.add_argument("--real-db", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    report = {
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "synthetic": _bench_synthetic(args.symbols, args.sessions),
    }
    if args.real_db and args.real_db.is_file():
        report["real_db_ro"] = _bench_real_db(args.real_db)

    payload = json.dumps(report, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    print(payload)


if __name__ == "__main__":
    main()
