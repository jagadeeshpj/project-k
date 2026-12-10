"""Reproduce the isolated warm-feature benchmark: python -m scripts.benchmark_research."""

import argparse
import asyncio
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, time


async def measure(path, count):
    from backend.core import Store
    from backend.lifecycle import IST
    from backend.research import ResearchService
    from backend.research_state import ResearchSettings, begin
    from backend.upstox import MarketSettings, UpstoxMarket

    store = Store(path)
    run = begin(store, ResearchSettings(mode="historical_screen", ai_calls=0))
    reference = date.today() - timedelta(days=1)
    payload = {"close": 100, "candle_time": int(datetime.fromisoformat(reference.isoformat()).replace(tzinfo=IST).timestamp()),
               "session_date": reference.isoformat(), "return_pct": 3., "trend_distance_pct": 1.,
               "median_daily_turnover": 1000000., "bar_volatility_pct": 2., "relative_volume": 1.2}
    snapshot = json.dumps(payload)
    stamp = int(time())
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET state='RUNNING',calendar=? WHERE id=?",
                     (json.dumps({"NSE": {"phase": "AFTER_MARKET", "reference_date": reference.isoformat()}}), run))
        conn.executemany("INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)",
                         [(run, f"WARM{i:05}", f"NSE_EQ|TEST{i:08}", f"Benchmark fixture {i}") for i in range(count)])
        conn.executemany("INSERT INTO historical_features VALUES(?,?,?,?,?,?,?)",
                         [(f"NSE_EQ|TEST{i:08}", reference.isoformat(), "daily-v1-standard", "fixture", stamp, snapshot, None) for i in range(count)])
    started = perf_counter()
    store = Store(path)
    warm_reopen_ms = (perf_counter() - started) * 1000
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM research_runs WHERE id=?", (run,)).fetchone()

    def refuse_network(*args, **kwargs):
        raise AssertionError("Warm-cache benchmark attempted an external request")

    service = ResearchService(UpstoxMarket(fetch=refuse_network), None)
    config = MarketSettings(enabled=True)
    started = perf_counter()
    first = await service.screen_batch(store, row, config)
    first_ms = (perf_counter() - started) * 1000
    scanned = first
    while scanned < count:
        processed = await service.screen_batch(store, row, config)
        if not processed:
            raise AssertionError("The research pipeline stopped before reaching fixture coverage")
        scanned += processed
    return {"fixture_instruments": scanned, "warm_store_reopen_ms": round(warm_reopen_ms, 2),
            "first_ranked_batch": first, "first_batch_ms": round(first_ms, 2),
            "total_seconds": round(perf_counter() - started, 3), **service.performance(row)}


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("counts", type=int, nargs="*", default=[300, 8872])
    for value in parser.parse_args().counts:
        if value < 1:
            parser.error("Counts must be positive")
        with TemporaryDirectory(prefix="nexus-screen-benchmark-") as root:
            print(json.dumps(asyncio.run(measure(Path(root) / "warm.db", value))))


if __name__ == "__main__":
    main()
