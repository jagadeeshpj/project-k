import json
import queue
from importlib import import_module

import pytest
from fastapi.testclient import TestClient

from backend import perf_log
from backend.core import Store

server = import_module("backend.app")
T0 = 1_800_000_000.0  # 2027-01-15 ~08:00 UTC


@pytest.fixture
def log(tmp_path, monkeypatch):
    now = [T0]
    monkeypatch.setattr(perf_log, "clock", lambda: now[0])
    perf_log.start(tmp_path / "perf-logs")
    yield tmp_path / "perf-logs", now
    perf_log.stop()


def lines(folder):
    perf_log.flush()
    return [json.loads(x) for f in sorted(folder.glob("perf-*.jsonl")) for x in f.read_text().splitlines()]


def test_record_writes_only_allowlisted_fields(log):
    folder, _ = log
    perf_log.record("stage", "stage1", 12.345, symbols=40, cache_hit=True, body="{secret}", price=101.5,
                    route="/api/x?token=abc", question="what to buy")
    perf_log.record("ai", "gsk_abcdefghijklmnop1234", 1)
    first, second = lines(folder)
    assert set(first) == {"ts", "kind", "name", "ms", "symbols", "cache_hit", "route"}
    assert first["ms"] == 12.35 and first["route"] == "/api/x" and first["ts"].endswith("+00:00")
    assert "gsk_" not in json.dumps(second)
    perf_log.record("bogus", "x", 1)
    assert len(lines(folder)) == 2


def test_timed_context_and_decorator_record_ok_flag(log):
    folder, _ = log
    with perf_log.timed("stage", "a"):
        pass
    with pytest.raises(ValueError), perf_log.timed("stage", "b"):
        raise ValueError
    @perf_log.timed("provider", "c", symbols=3)
    def work():
        return 7
    assert work() == 7
    assert [(e["name"], e["ok"]) for e in lines(folder)] == [("a", True), ("b", False), ("c", True)]


def test_full_queue_drops_and_counts_without_blocking(log, monkeypatch):
    monkeypatch.setattr(perf_log, "_q", queue.Queue(maxsize=1))
    monkeypatch.setitem(perf_log._s, "thread", None)  # nothing drains
    for _ in range(5):
        perf_log.record("stage", "x", 1)
    assert perf_log.dropped() == 4


def test_toggle_off_writes_nothing(log):
    folder, _ = log
    perf_log.set_enabled(False)
    perf_log.record("stage", "x", 1)
    assert lines(folder) == [] and perf_log.summary()["rows"] == []


def test_daily_rotation_ist_and_seven_day_retention(log):
    folder, now = log
    for d in range(1, 10):  # ancient files
        (folder / f"perf-2026010{d}.jsonl").write_text("{}\n")
    perf_log.record("stage", "x", 1)
    now[0] += 86400
    perf_log.record("stage", "x", 1)
    perf_log.flush()
    names = sorted(p.name for p in folder.glob("perf-*.jsonl"))
    assert names == ["perf-20270115.jsonl", "perf-20270116.jsonl"]
    now[0] += 86400 * 6  # first day now older than 7 days
    perf_log.record("stage", "x", 1)
    perf_log.flush()
    assert "perf-20270115.jsonl" not in {p.name for p in folder.glob("perf-*.jsonl")}


def test_summary_percentiles_and_errors(log):
    for ms in range(1, 101):
        perf_log.record("http", "/api/a", ms, status=500 if ms == 100 else 200, ok=ms != 100)
    perf_log.record("http", "/api/b", 5000)
    rows = perf_log.summary(15)["rows"]
    assert rows[0]["name"] == "/api/b"  # slowest first
    a = rows[1]
    assert (a["count"], a["p50"], a["p95"], a["p99"], a["max"], a["errors"]) == (100, 50, 95, 99, 100, 1)


def test_summary_window_excludes_old_events(log):
    _, now = log
    perf_log.record("stage", "old", 1)
    now[0] += 3600
    perf_log.record("stage", "new", 1)
    assert [r["name"] for r in perf_log.summary(15)["rows"]] == ["new"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setattr(server, "store", Store(str(tmp_path / "paper.db")))
    with TestClient(server.app, base_url="http://127.0.0.1") as c:
        yield c


def test_middleware_uses_route_templates_and_drops_query(client):
    client.post("/api/decisions/INFY?token=abc")
    client.get("/api/does-not-exist-9?q=holdings")
    rows = client.get("/api/perf/summary?minutes=5").json()["rows"]
    names = {r["name"] for r in rows}
    assert "/api/decisions/{symbol}" in names and "unmatched" in names
    assert not any("INFY" in n or "token" in n or "holdings" in n for n in names)
    assert not any(n.startswith("/api/perf") for n in names)
    assert client.get("/api/perf/summary").json()["enabled"] is True


def test_client_endpoint_validates_caps_and_is_local_only(client):
    ok = client.post("/api/perf/client", json={"events": [{"name": "route#shortlist", "ms": 120.5}]})
    assert ok.json() == {"accepted": 1}
    assert any(r["kind"] == "client" and r["name"] == "route#shortlist" for r in client.get("/api/perf/summary").json()["rows"])
    for bad in ({"events": [{"name": "x y?z", "ms": 1}]}, {"events": [{"name": "a", "ms": -1}]},
                {"events": [{"name": "a", "ms": 1, "body": "x"}]}, {"events": [{"name": "a", "ms": 1}] * 51}):
        assert client.post("/api/perf/client", json=bad).status_code == 422
    assert client.post("/api/perf/client", content=b"x" * 9000).status_code == 413
    if True:
        other = TestClient(server.app, base_url="http://evil.example")
        assert other.post("/api/perf/client", json={"events": []}).status_code == 403
        assert other.get("/api/perf/summary").status_code == 403


def test_settings_toggle_persists_and_stops_logging(client):
    assert client.put("/api/perf/settings", json={"enabled": False}).json() == {"enabled": False}
    client.get("/api/health")
    assert client.get("/api/perf/summary").json() == {"enabled": False, "minutes": 15, "dropped": 0, "rows": []}
    assert server.perf_enabled() is False
    client.put("/api/perf/settings", json={"enabled": True})
    assert server.perf_enabled() is True


def test_day_rolls_at_ist_midnight():
    assert perf_log._day(T0) == "20270115" and perf_log._day(T0 + 11 * 3600) == "20270116"  # 19:00 UTC = 00:30 IST
