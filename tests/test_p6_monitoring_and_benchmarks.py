"""Phase 6 tests: latency percentiles, /api/monitoring/overview, and synthetic benchmarks."""

from __future__ import annotations

import json
import math
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import perf_log
from backend.continuous_scheduler import PriorityReviewQueue, SchedulerSettings
from backend.core import Store
from backend.fast_path import FastPathEngine, ProtectedPosition
from backend.learning.schema import ensure_learning_schema
from backend.monitoring_routes import monitoring_router
from backend.shortlist_rank import SCHEMA as SHORTLIST_POOL_SCHEMA
from backend.shortlist_store import init as init_shortlist_store
from backend.upstox_routes import localhost_settings


def _percentiles(samples_ms: list[float]) -> tuple[float, float, float]:
    ordered = sorted(samples_ms)
    n = len(ordered)
    p50 = ordered[max(0, math.ceil(0.50 * n) - 1)]
    p95 = ordered[max(0, math.ceil(0.95 * n) - 1)]
    return p50, p95, ordered[-1]


def _make_app(store: Store, *, app_state=None, perf_dir=None) -> FastAPI:
    app = FastAPI()
    app.include_router(
        monitoring_router(lambda: store, localhost_settings, app_state=app_state, perf_dir=perf_dir)
    )
    return app


def test_latency_percentiles_missing_dir_and_file(tmp_path):
    assert perf_log.latency_percentiles(log_dir=tmp_path / "does-not-exist", day="20261229") == {}
    empty_dir = tmp_path / "logs"
    empty_dir.mkdir()
    assert perf_log.latency_percentiles(log_dir=empty_dir, day="20261229") == {}
    assert perf_log.latency_percentiles(log_dir=empty_dir, day="../bad") == {}
    # Read-only guarantee: missing dir must never be created
    assert not (tmp_path / "does-not-exist").exists()


def test_latency_percentiles_synthetic_with_malformed_lines(tmp_path):
    log_dir = tmp_path / "perf-logs"
    log_dir.mkdir()
    log_file = log_dir / "perf-20261229.jsonl"
    rows = [
        "",
        "   ",
        "{not valid json",
        "[]",
        json.dumps({"kind": "http", "name": "/api/a", "ms": -5}),
        json.dumps({"kind": "http", "name": "/api/a", "ms": True}),
        json.dumps({"kind": "http", "name": "/api/a", "ms": "12"}),
        json.dumps({"kind": "stage", "name": "missing_ms"}),
        json.dumps({"kind": "http", "ms": 42}),
    ]
    for ms in range(1, 101):
        rows.append(json.dumps({"kind": "http", "name": "/api/a", "ms": float(ms)}))
    rows.extend(
        [
            json.dumps({"kind": "stage", "name": "rank", "ms": 250.0}),
            json.dumps({"kind": "stage", "name": "rank", "ms": 500.0}),
            json.dumps({"route": "/api/legacy", "ms": 7.5}),
        ]
    )
    log_file.write_text("\n".join(rows) + "\n", encoding="utf-8")

    result = perf_log.latency_percentiles(log_dir=log_dir, day="2026-12-29")
    assert list(result.keys())[0] == "stage:rank"  # sorted by p95 desc
    assert result["http:/api/a"] == {
        "n": 100,
        "p50_ms": 50.0,
        "p95_ms": 95.0,
        "p99_ms": 99.0,
        "max_ms": 100.0,
    }
    assert result["stage:rank"] == {
        "n": 2,
        "p50_ms": 250.0,
        "p95_ms": 500.0,
        "p99_ms": 500.0,
        "max_ms": 500.0,
    }
    assert result["/api/legacy"] == {
        "n": 1,
        "p50_ms": 7.5,
        "p95_ms": 7.5,
        "p99_ms": 7.5,
        "max_ms": 7.5,
    }


def test_monitoring_overview_defaults_and_host_guard(tmp_path):
    store = Store(str(tmp_path / "empty.db"))
    app = _make_app(store, perf_dir=tmp_path / "no-perf")

    local = TestClient(app, base_url="http://127.0.0.1")
    resp = local.get("/api/monitoring/overview")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["worker_health"] == {}
    assert body["provider_health"] == {
        "total_attempts": 0,
        "total_failures": 0,
        "total_rate_limited_429": 0,
        "by_route": [],
        "active_circuits": [],
    }
    assert body["scanner_funnel"] == {
        "pool_by_horizon": {},
        "pool_total": 0,
        "latest_cycle": None,
    }
    assert body["agent_accuracy"] == {
        "total_predictions": 0,
        "total_outcomes": 0,
        "by_horizon": {},
    }
    assert body["learning_validations"] == {
        "counts_by_outcome": {},
        "recent": [],
    }
    assert body["latency_percentiles"] == {}

    foreign = TestClient(app, base_url="http://evil.example")
    assert foreign.get("/api/monitoring/overview").status_code == 403


def test_monitoring_overview_aggregates_populated_tables(tmp_path):
    store = Store(str(tmp_path / "full.db"))
    now = int(time.time())
    with store.connect() as conn:
        conn.executescript(SHORTLIST_POOL_SCHEMA)
        init_shortlist_store(conn)
        ensure_learning_schema(conn)

        conn.execute(
            "INSERT INTO ai_router_attempts(created, day, provider, model, agent, work, status, reason, latency_ms) "
            "VALUES(?, '20261229', 'groq', 'llama', 'Momentum', 'w1', 'VALID', NULL, 120)",
            (now,),
        )
        conn.execute(
            "INSERT INTO ai_router_attempts(created, day, provider, model, agent, work, status, reason, latency_ms) "
            "VALUES(?, '20261229', 'groq', 'llama', 'News', 'w2', 'RATE_LIMITED', 'HTTP 429 rate limit', 80)",
            (now,),
        )
        conn.execute(
            "INSERT INTO ai_router_circuits(provider, model, failures, blocked_until, message) "
            "VALUES('groq', 'llama', 2, ?, 'cooldown')",
            (now + 120,),
        )
        conn.execute(
            "INSERT INTO ai_router_circuits(provider, model, failures, blocked_until, message) "
            "VALUES('gemini', 'old', 1, ?, 'expired')",
            (now - 60,),
        )

        conn.execute(
            "INSERT INTO shortlist_pool(horizon, instrument_key, symbol, isin, score, factors, stage, entered_at, updated_at) "
            "VALUES('intraday', 'NSE_EQ|1', 'INFY', 'INE009A01021', 80.0, '{}', 2, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO shortlist_pool(horizon, instrument_key, symbol, isin, score, factors, stage, entered_at, updated_at) "
            "VALUES('intraday', 'NSE_EQ|2', 'TCS', 'INE467B01029', 75.0, '{}', 2, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO shortlist_pool(horizon, instrument_key, symbol, isin, score, factors, stage, entered_at, updated_at) "
            "VALUES('swing', 'NSE_EQ|3', 'HDFCBANK', 'INE040A01034', 70.0, '{}', 2, ?, ?)",
            (now, now),
        )
        cycle_stats = {"horizon_coverage": {"intraday": 2, "swing": 1}, "scanned": 50}
        conn.execute(
            "INSERT INTO shortlist_cycles(id, window, trigger, started, ended, state, cursor, stats) "
            "VALUES('c1', 'intraday', 'scheduled', ?, ?, 'COMPLETED', '{}', ?)",
            (now - 10, now, json.dumps(cycle_stats)),
        )

        conn.execute(
            "INSERT INTO learning_agent_predictions(symbol, agent, direction, horizon, probability, abstain, "
            "realized_outcome, brier_score, data_source, created_at, scored_at) "
            "VALUES('INFY', 'Momentum', 'UP', 'intraday', 0.8, 0, 1.5, 0.04, 'SHADOW', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO learning_agent_predictions(symbol, agent, direction, horizon, probability, abstain, "
            "realized_outcome, brier_score, data_source, created_at, scored_at) "
            "VALUES('TCS', 'Momentum', 'UP', 'intraday', 0.6, 0, -0.5, 0.36, 'SHADOW', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO candidate_outcomes(symbol, candidate_id, horizon, ret_1d_pct, net_ret_1d_pct, labeled_at) "
            "VALUES('INFY', 'cand-1', 'intraday', 1.2, 0.9, ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO learning_validations(strategy_id, candidate_version, parent_version, holdout_key, outcome, "
            "data_source, sample_total, sample_holdout, seed, code_version, windows_json, parameters_json, report_json, created_at) "
            "VALUES('strat-a', 'v2', 'v1', 'hk-1', 'ACCEPT_FOR_REVIEW', 'SHADOW', 120, 40, 7, 'abc', '{}', '{}', '{}', ?)",
            (now,),
        )

    perf_dir = tmp_path / "perf-logs"
    perf_dir.mkdir()
    today_ist = perf_log._day(perf_log.clock())
    (perf_dir / f"perf-{today_ist}.jsonl").write_text(
        json.dumps({"kind": "http", "name": "/api/dashboard", "ms": 14.2}) + "\n",
        encoding="utf-8",
    )

    state = SimpleNamespace(worker_health={"shortlist": {"ok": True, "lag_s": 1.2}})
    app = _make_app(store, app_state=state, perf_dir=perf_dir)
    client = TestClient(app, base_url="http://127.0.0.1")
    body = client.get("/api/monitoring/overview").json()

    assert body["worker_health"] == {"shortlist": {"ok": True, "lag_s": 1.2}}
    ph = body["provider_health"]
    assert ph["total_attempts"] == 2
    assert ph["total_failures"] == 1
    assert ph["total_rate_limited_429"] == 1
    assert len(ph["active_circuits"]) == 1
    assert ph["active_circuits"][0]["provider"] == "groq"

    sf = body["scanner_funnel"]
    assert sf["pool_by_horizon"] == {"intraday": 2, "swing": 1}
    assert sf["pool_total"] == 3
    assert sf["latest_cycle"]["horizon_coverage"] == {"intraday": 2, "swing": 1}

    acc = body["agent_accuracy"]
    assert acc["total_predictions"] == 2
    assert acc["total_outcomes"] == 1
    intraday = acc["by_horizon"]["intraday"]
    assert intraday["scored"] == 2
    assert intraday["hits"] == 1
    assert intraday["accuracy"] == 0.5
    assert intraday["avg_probability"] == 0.7
    assert intraday["avg_brier"] == 0.2
    assert intraday["calibration_gap"] == 0.2
    assert intraday["candidate_outcomes"]["outcomes"] == 1
    assert intraday["candidate_outcomes"]["positive_rate"] == 1.0

    lv = body["learning_validations"]
    assert lv["counts_by_outcome"] == {"ACCEPT_FOR_REVIEW": 1}
    assert lv["recent"][0]["strategy_id"] == "strat-a"

    assert body["latency_percentiles"]["http:/api/dashboard"]["n"] == 1
    assert body["latency_percentiles"]["http:/api/dashboard"]["p50_ms"] == 14.2


def test_benchmark_fast_path_tick_evaluation():
    engine = FastPathEngine(queue_maxlen=500, tracer_maxlen=2048, bar_seconds=60)
    engine.protection.register(
        ProtectedPosition(
            symbol="INFY",
            qty=10,
            entry_price=1500.0,
            stop_loss=1480.0,
            target=1550.0,
            trailing_pct=1.0,
        )
    )
    base_ts = time.time()
    n = 50
    samples_ms: list[float] = []
    for i in range(n):
        snap = {
            "instrument_key": "NSE_EQ|INE009A01021",
            "price": 1500.0 + (i * 0.25),
            "trade_time": base_ts + i * 0.1,
            "received_at": base_ts + i * 0.1,
            "change_pct": 0.5 + i * 0.01,
            "volume": 1000 + i * 10,
            "depth": ((1500.0, 10, 1500.25, 10),),
        }
        t0 = time.perf_counter()
        status = engine.on_tick("INFY", snap)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert status == "UPDATED"
    p50, p95, mx = _percentiles(samples_ms)
    print(f"[SYNTHETIC] fast_path_tick_eval n={n} p50_ms={p50:.3f} p95_ms={p95:.3f} max_ms={mx:.3f}")
    assert n >= 20 and p95 < 100.0


def test_benchmark_cached_opportunity_read_path(tmp_path):
    store = Store(str(tmp_path / "bench_read.db"))
    now = int(time.time())
    with store.connect() as conn:
        conn.executescript(SHORTLIST_POOL_SCHEMA)
        init_shortlist_store(conn)
        for i in range(50):
            conn.execute(
                "INSERT INTO shortlist_pool(horizon, instrument_key, symbol, isin, score, factors, stage, entered_at, updated_at) "
                "VALUES('intraday', ?, ?, ?, ?, '{}', 2, ?, ?)",
                (f"NSE_EQ|{i}", f"SYM{i}", f"INE{i:05d}A0101", 50.0 + i * 0.5, now, now),
            )

    app = _make_app(store, perf_dir=tmp_path / "perf-logs")
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/api/monitoring/overview").status_code == 200  # warm up

    n = 30
    samples_ms: list[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        resp = client.get("/api/monitoring/overview")
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert resp.status_code == 200
        assert resp.json()["scanner_funnel"]["pool_total"] == 50
    p50, p95, mx = _percentiles(samples_ms)
    print(f"[SYNTHETIC] cached_overview_read n={n} p50_ms={p50:.3f} p95_ms={p95:.3f} max_ms={mx:.3f}")
    assert n >= 20 and p95 < 500.0


def test_benchmark_priority_queue_lease_recovery(tmp_path):
    store = Store(str(tmp_path / "bench_queue.db"))
    q = PriorityReviewQueue(store, settings=SchedulerSettings(lease_seconds=15, max_queue_size=200))
    n = 25
    base_ts = int(time.time())
    samples_ms: list[float] = []
    for i in range(n):
        sym = f"SYM{i}"
        ok, state = q.enqueue(sym, score=float(i % 30), now=base_ts, idempotency_key=f"k-{i}")
        assert ok and state == "QUEUED"
        leased = q.claim("worker-a", now=base_ts)
        assert leased is not None and leased["state"] == "LEASED"
        t0 = time.perf_counter()
        recovered = q.claim("worker-b", now=base_ts + 20)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert recovered is not None and recovered["idempotency_key"] == leased["idempotency_key"]
        q.complete(recovered["idempotency_key"])
    p50, p95, mx = _percentiles(samples_ms)
    print(f"[SYNTHETIC] queue_lease_recovery n={n} p50_ms={p50:.3f} p95_ms={p95:.3f} max_ms={mx:.3f}")
    assert n >= 20 and p95 < 500.0
