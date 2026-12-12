import json
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import shortlist_brain, shortlist_research, shortlist_store, shortlist_triggers, tracking
from backend.core import Store
from backend.shortlist_routes import shortlist_router
from backend.shortlist_types import HORIZONS

NOW = int(time.time())
KEYS = {"pipeline", "stage1", "data", "shortlist", "tracked", "ai", "decisions", "next", "last_ok", "speed", "usage",
        "delays", "blocked", "monitoring"}


class FakePipeline:
    """Stands in for ShortlistPipeline (Task 12): status() is the in-memory telemetry, wake() is rate limited."""

    def __init__(self, **extra):
        self.woken, self.allow = [], True
        self._status = {"pipeline": {"stage": "STAGE1", "window": "market", "modes": ["continuous"], "cycle_id": "c1"},
                        "stage1": {"universe": 600, "scanned": 250, "remaining": 350},
                        "speed": {"instruments_per_s": 40.0, "reviews_per_h": 12.0, "eta_s": 9, "samples": 3},
                        "pool": {"POOLCO": ["pool_stage"]}, "delays": [{"code": "QUOTA", "message": "cooling", "since": NOW}],
                        **extra}

    def status(self):
        return self._status

    def wake(self, reason):
        self.woken.append(reason)
        return self.allow


def make(tmp_path, pipeline=None):
    store = Store(str(tmp_path / "r.db"))
    conn = store.connect()  # not `with`: ClosingConnection closes on exit, and the store helpers use `with conn` themselves
    shortlist_store.init(conn)
    shortlist_triggers.init(conn)
    conn.executescript(shortlist_brain.SCHEMA + shortlist_research.SCHEMA)
    conn.execute(tracking.SCHEMA)
    market = SimpleNamespace(status=lambda s: {"websocket": "CONNECTED", "rate_limit_count": 0, "retry_after_seconds": 0,
                                               "read_budget": [{"window_seconds": 60, "used": 3, "limit": 100}]})
    app = FastAPI()
    pipe = pipeline or FakePipeline()
    app.include_router(shortlist_router(pipe, lambda: store, market, SimpleNamespace()))
    return store, pipe, TestClient(app, base_url="http://127.0.0.1")


def prow(sym, h="swing", rank=1, **kw):
    return {"horizon": h, "symbol": sym, "instrument_key": "K" + sym, "rank": rank, "score": 70.0, "status": "MONITOR",
            "freshness": "FRESH", "reasons": ["r"], "research": None, "cycle_id": "c", **kw}


def test_shapes(tmp_path):
    store, _, c = make(tmp_path)
    conn = store.connect()
    shortlist_store.publish(conn, [prow("INFY"), prow("TCS", rank=2), prow("SBIN", h="intraday")], now=NOW)
    body = c.get("/api/shortlist?horizon=swing").json()
    assert set(body) == {"revision", "monitoring", "rows", "snapshot_at"}
    # the T7 panel reads rank, symbol, score, status, freshness from a flat list of rows
    assert [r["symbol"] for r in body["rows"]] == ["INFY", "TCS"]
    assert all(k in body["rows"][0] for k in ("rank", "symbol", "score", "status", "freshness"))
    assert body["rows"][0]["freshness"] in ("FRESH", "AGING", "STALE", "UNAVAILABLE", "BLOCKED")
    assert body["revision"] == 1 and body["snapshot_at"] == NOW
    assert len(c.get("/api/shortlist").json()["rows"]) == 3
    assert c.get("/api/shortlist?since=1").json()["rows"] == []
    assert c.get("/api/shortlist/gaps").json() == {"gaps": []}
    cand = c.get("/api/shortlist/candidates/infy").json()
    assert cand["symbol"] == "INFY" and set(cand["dossiers"]) == {"swing"} and {"research", "outcomes", "triggers"} <= set(cand)


def test_freshness_computed_at_read_time(tmp_path):
    store, _, c = make(tmp_path)
    conn = store.connect()
    shortlist_store.publish(conn, [prow("OLD")], now=NOW - 10 * 86400)  # swing ttl is 1 day
    assert c.get("/api/shortlist?horizon=swing").json()["rows"][0]["freshness"] == "STALE"


def test_get_writes_nothing(tmp_path):
    store, _, c = make(tmp_path)
    conn = store.connect()
    shortlist_store.publish(conn, [prow("INFY")], now=NOW)
    seen, real = [], store.connect

    def connect():
        conn = real()
        conn.set_trace_callback(seen.append)
        return conn
    store.connect = connect
    for path in ("", "?horizon=swing", "/telemetry", "/gaps", "/candidates/INFY", "/settings"):
        assert c.get("/api/shortlist" + path).status_code == 200
    assert seen
    assert not [s for s in seen if s.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP", "REPLACE"}]


def test_horizon_all_is_422(tmp_path):
    _, _, c = make(tmp_path)
    assert c.get("/api/shortlist?horizon=all").status_code == 422


def test_put_rejects_bad_sizes_422(tmp_path):
    _, _, c = make(tmp_path)
    cur = c.get("/api/shortlist/settings").json()
    assert c.put("/api/shortlist/settings", json={**cur, "pool_size": 20, "detail_size": 50}).status_code == 422
    assert c.put("/api/shortlist/settings", json={**cur, "ai_size": 500}).status_code == 422
    assert c.put("/api/shortlist/settings", json={**cur, "bogus": 1}).status_code == 422
    assert c.put("/api/shortlist/settings", json={**cur, "pool_size": 300}).status_code == 200
    assert c.get("/api/shortlist/settings").json()["pool_size"] == 300


def test_wake_requires_local_origin(tmp_path):
    _, pipe, c = make(tmp_path)
    assert c.post("/api/shortlist/wake", headers={"origin": "http://evil.example"}).status_code == 403
    assert pipe.woken == []
    assert c.post("/api/shortlist/wake").json() == {"accepted": True, "reason": "woken"}
    pipe.allow = False
    assert c.post("/api/shortlist/wake").json() == {"accepted": False, "reason": "rate_limited"}
    assert c.put("/api/shortlist/settings", json={}, headers={"origin": "http://evil.example"}).status_code == 403


def test_telemetry_has_all_keys_and_tracked_reasons(tmp_path):
    store, _, c = make(tmp_path)
    conn = store.connect()
    tracking.track(conn, "USERCO", "my thesis")
    conn.execute("INSERT INTO positions(symbol,quantity,average_price,updated_at) VALUES ('HELDCO',5,100,'x')")
    shortlist_store.publish(conn, [prow("INFY")], now=NOW)
    with store.connect() as conn:  # publish() closed the first connection
        shortlist_brain.record_outcome(conn, shortlist_brain.Outcome("INFY", "swing", "BLOCKED", ["news risk block"], {"k": 1}), "fp", now=NOW)
    t = c.get("/api/shortlist/telemetry").json()
    assert set(t) == KEYS
    items = {i["symbol"]: i["reasons"] for i in t["tracked"]["items"]}
    assert t["tracked"]["count"] == 3
    assert items["USERCO"] == ["user: my thesis"] and items["HELDCO"] == ["open_position"] and items["POOLCO"] == ["pool_stage"]
    assert set(t["shortlist"]) == set(HORIZONS) and t["shortlist"]["swing"][0]["symbol"] == "INFY"
    # the T7 panel reads decisions[].outcome and blocked[].reasons
    assert t["decisions"][0]["outcome"] == "BLOCKED" and t["blocked"] == [{"symbol": "INFY", "horizon": "swing", "reasons": ["news risk block"]}]
    assert t["usage"]["upstox"]["reads_60s"] == "3/100" and t["usage"]["ai"]["calls"] == 0
    assert t["stage1"]["remaining"] == 350 and t["delays"][0]["code"] == "QUOTA"
    assert t["monitoring"]["state"] == "INACTIVE"  # no heartbeat file


def test_monitoring_active_with_fresh_heartbeat(tmp_path):
    store, _, c = make(tmp_path)
    shortlist_store.write_heartbeat(shortlist_store.heartbeat_path(store), pid=1, started_at=NOW, now=time.time())
    assert c.get("/api/shortlist").json()["monitoring"]["state"] == "ACTIVE"
    shortlist_store.write_heartbeat(shortlist_store.heartbeat_path(store), pid=1, started_at=NOW, now=time.time(), stopped_at=time.time())
    assert c.get("/api/shortlist").json()["monitoring"]["state"] == "INACTIVE"


@pytest.mark.parametrize("samples,expect_null", [(2, True), (3, False)])
def test_telemetry_speed_null_until_3_samples(tmp_path, samples, expect_null):
    pipe = FakePipeline()
    pipe._status["speed"]["samples"] = samples
    _, _, c = make(tmp_path, pipe)
    sp = c.get("/api/shortlist/telemetry").json()["speed"]
    assert set(sp) == {"instruments_per_s", "reviews_per_h", "eta_s"}
    assert (sp["instruments_per_s"] is None) is expect_null and (sp["eta_s"] is None) is expect_null


def test_get_shortlist_fast(tmp_path):
    store, _, c = make(tmp_path)
    conn = store.connect()
    shortlist_store.publish(conn, [prow(f"S{i}", h=HORIZONS[i % 5], rank=i) for i in range(200)], now=NOW)
    c.get("/api/shortlist")
    t0 = time.perf_counter()
    r = c.get("/api/shortlist")
    assert len(r.json()["rows"]) == 200 and time.perf_counter() - t0 < 0.2


def test_ai_current_has_five_roles_while_a_job_runs_and_is_null_otherwise(tmp_path):
    from backend import research_state
    store, _, client = make(tmp_path)
    assert client.get("/api/shortlist/telemetry").json()["ai"]["current"] is None
    rid = research_state.begin(store, research_state.ResearchSettings(mode="individual", symbols=["INFY"]))
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET state='RUNNING' WHERE id=?", (rid,))
        conn.execute("INSERT INTO shortlist_research(symbol,horizon,fingerprint,research_id,state,queued_at,dispatched_at) "
                     "VALUES ('INFY','swing','fp',?,'DISPATCHED',?,?)", (rid, NOW, NOW))
    cur = client.get("/api/shortlist/telemetry").json()["ai"]["current"]
    assert cur["symbol"] == "INFY" and cur["horizon"] == "swing" and cur["research_id"] == rid
    assert [r["role"] for r in cur["roles"]] == ["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"]
