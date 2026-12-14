import json
import socket

import pytest

from scripts import benchmark_shortlist as bench

ARGS = ["--symbols", "300", "--sessions", "130", "--stage1", "--rerank", "--latency-ms", "5", "--runs", "1"]


@pytest.fixture(autouse=True)
def restore_sockets(monkeypatch):
    # the benchmark installs a process-wide network guard; undo it after each test
    for name in ("getaddrinfo",):
        monkeypatch.setattr(socket, name, getattr(socket, name))
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, getattr(socket.socket, name))


def generate(tmp_path):
    paths = bench.main([*ARGS, "--out", str(tmp_path)])
    return [p for p in paths if p.suffix == ".json"][0], [p for p in paths if p.suffix == ".md"][0]


def test_small_run_shape(tmp_path):
    js, _ = generate(tmp_path)
    data = json.loads(js.read_text())
    assert (data["dataset"]["symbols"], data["dataset"]["sessions"]) == (300, 130)
    assert data["targets"] == {"t2": 15, "t3": 60}
    for key in ("cpu_count", "ram_mib", "python", "sqlite", "git_sha"):
        assert key in data["machine"]
    t2 = data["t2"]
    for series in (t2["cold_s"], t2["warm_s"]):
        assert len(series) == 1 and all(isinstance(v, float) and v > 0 for v in series)
    assert isinstance(t2["instruments_per_s"], float) and t2["instruments_per_s"] > 0
    assert isinstance(t2["pass"], bool) and t2["pass"] == (max(t2["cold_s"]) <= 15)
    t3 = data["t3"]
    assert list(t3["latency_ms"]) == ["5"]
    assert all(isinstance(v, float) and v > 0 for v in t3["latency_ms"]["5"])
    assert isinstance(t3["pass"], bool) and t3["pass"] == (max(t3["latency_ms"]["5"]) <= 60)
    assert js.name.startswith("proactive-shortlisting-") and js.name.endswith(f"-{data['machine']['git_sha']}.json")


def test_refuses_network(tmp_path):
    generate(tmp_path)
    with pytest.raises(OSError):
        socket.getaddrinfo("example.com", 443)
    with pytest.raises(OSError):
        socket.socket().connect(("93.184.216.34", 443))


def test_md_values_equal_json(tmp_path):
    js, md = generate(tmp_path)
    data, text = json.loads(js.read_text()), md.read_text()
    assert text == bench.render_md(data)
    expected = [data["t2"]["cold_s"], data["t2"]["warm_s"], [data["t2"]["instruments_per_s"]], *data["t3"]["latency_ms"].values()]
    for series in expected:
        for value in series:
            assert f"{value:.3f}" in text
    assert str(data["machine"]["git_sha"]) in text
    assert ("PASS" if data["t2"]["pass"] else "FAIL") in text


def test_python_features_match_reference_sql(tmp_path):
    import json
    from datetime import date

    from backend import shortlist_features as sf
    from backend import shortlist_fixtures as fx
    from backend.core import Store

    universe = fx.make_universe(500, 270, end=date(2026, 12, 4))
    store = Store(str(tmp_path / "parity.db"))
    fx.write_bars(store, universe)
    keys = sorted(universe.instruments)
    with store.connect() as conn:
        sf.init(conn)
        # a prior-close mismatch mid-series drives the corporate-action truncation path
        conn.execute("UPDATE exchange_archive_bars SET prior=prior*2 WHERE instrument_key=? AND session_date=?",
                     (keys[0], universe.sessions[-100]))
        cur = conn.execute(sf._FEATURES_SQL, {"keys": json.dumps(keys)})
        names = [c[0] for c in cur.description]
        want = {r[0]: dict(zip(names, r)) for r in cur}
        got = sf.feature_rows(conn, keys)
    assert got.keys() == want.keys() and len(got) > 400
    assert want[keys[0]]["bd"] == universe.sessions[-100]
    for key, row in want.items():
        for col, value in row.items():
            if isinstance(value, float):
                assert got[key][col] == pytest.approx(value, rel=1e-9, abs=1e-9), (key, col)
            else:
                assert got[key][col] == value, (key, col)


AI_ARGS = ["--symbols", "300", "--sessions", "130", "--ai", "--ai-latency", "0.05", "--ai-mode", "cloud",
           "--ai-top", "5", "--ai-poll-s", "1", "--ai-timeout-s", "240"]


def generate_ai(tmp_path):
    paths = bench.main([*AI_ARGS, "--out", str(tmp_path)])
    return [p for p in paths if p.suffix == ".json"][0], [p for p in paths if p.suffix == ".md"][0]


def test_ai_small_run_shape(tmp_path):
    js, md = generate_ai(tmp_path)
    data = json.loads(js.read_text())
    assert "t2" not in data and "t3" not in data
    assert data["targets"] == {"t4": 180, "t5": 900}
    assert "cpu_busy_pct" in data["machine"] and data["machine"]["calibration_s"] > 0
    t4, t5 = data["t4"], data["t5"]
    assert list(t4["cases"]) == ["0.05s_cloud"] and list(t5["cases"]) == ["0.05s_cloud"]
    c4, c5 = t4["cases"]["0.05s_cloud"], t5["cases"]["0.05s_cloud"]
    for key in ("first_new_s", "first_reused_s", "first_dispatch_s", "first_research_done_s", "cycles"):
        assert key in c4
    assert c4["pass"] == (c4["first_new_s"] is not None and c4["first_new_s"] <= 180)
    assert t4["pass"] == c4["pass"] and t5["pass"] == c5["pass"]
    assert t5["top_n"] == 5 and c5["stopped"] in ("target", "exhausted", "timeout")
    assert c5["pass"] == (c5["top5_s"] is not None and c5["top5_s"] <= 900)
    assert c5["completed"] >= 1, "a real ResearchService lane must complete at least one job with the mock reviewer"
    # five specialist reviews per job; jobs on the same evidence reuse research_cache, and up to 2 jobs may be in flight
    assert 5 <= c5["mock_review_calls"] <= 5 * (c5["completed"] + 2)
    if c5["stopped"] == "target":
        assert c5["completed"] >= 5 and c5["top5_s"] > 0
    # the first outcome built on a new review cannot precede that review's research completing
    assert c4["first_research_done_s"] is not None and c4["first_new_s"] is not None
    assert c4["first_new_s"] >= c4["first_dispatch_s"]
    assert "mock provider latencies; real-provider results require a user-run benchmark" in md.read_text().lower()
    assert md.read_text() == bench.render_md(data)
    for value in (c4["first_new_s"], c4["first_reused_s"]):
        if value is not None:
            assert f"{value:.3f}" in md.read_text()


def test_api_small_run_shape(tmp_path):
    paths = bench.main(["--symbols", "300", "--sessions", "130", "--api", "--api-runs", "10", "--out", str(tmp_path)])
    data = json.loads([p for p in paths if p.suffix == ".json"][0].read_text())
    api = data["t1_backend"]
    assert set(api) >= {"p50_ms", "p95_ms", "cold_start_s", "rows", "requests", "pass"}
    assert api["rows"] == 200 and api["requests"] == 10
    assert 0 < api["p50_ms"] <= api["p95_ms"] <= api["max_ms"]
    assert api["cold_start_s"] > 0
    assert api["pass"] == (api["p95_ms"] <= 2000)
    assert "t4" not in data and "t2" not in data


@pytest.mark.parametrize("extra,env", [([], {}), (["--i-have-user-approval"], {"CI": "1"}), (["--i-have-user-approval"], {})])
def test_real_provider_flag_refused_without_approval(tmp_path, monkeypatch, extra, env):
    monkeypatch.delenv("CI", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as raised:
        bench.main(["--ai", "--provider", "real", *extra, "--out", str(tmp_path)])
    assert raised.value.code == 2
    assert list(tmp_path.iterdir()) == []  # nothing ran, nothing was written


def test_percentile_nearest_rank():
    values = [5, 1, 4, 2, 3, 10, 9, 8, 7, 6]
    assert bench.percentile(values, 0.95) == 10 and bench.percentile(values, 0.5) == 5


def test_merge_ui_appends_t1_ui_and_regenerates_md(tmp_path):
    js, md = generate(tmp_path)
    ui = tmp_path / "ui.json"
    ui.write_text(json.dumps({"samples_ms": [900, 950, 1000, 1100, 1900], "p50_ms": 1000, "p95_ms": 1900, "pass": True}))
    bench.main(["--merge-ui", str(ui), "--out", str(tmp_path)])
    data = json.loads(js.read_text())
    assert data["t1_ui"] == {"samples_ms": [900, 950, 1000, 1100, 1900], "p50_ms": 1000, "p95_ms": 1900, "pass": True, "target_ms": 2000}
    assert data["t2"] and data["t3"]  # earlier sections are kept untouched
    text = md.read_text()
    assert text == bench.render_md(data) and "T1 first shortlist row" in text and "1900" in text


def test_merge_ui_pass_is_recomputed_not_trusted(tmp_path):
    js, _ = generate(tmp_path)
    ui = tmp_path / "ui.json"
    ui.write_text(json.dumps({"samples_ms": [100, 3000], "p50_ms": 1550, "p95_ms": 3000, "pass": True}))
    bench.main(["--merge-ui", str(ui), "--out", str(tmp_path)])
    assert json.loads(js.read_text())["t1_ui"]["pass"] is False


def test_resident_small_run_shape(tmp_path):
    paths = bench.main(["--symbols", "300", "--sessions", "130", "--resident", "--runs", "2", "--out", str(tmp_path)])
    js, md = [p for p in paths if p.suffix == ".json"][0], [p for p in paths if p.suffix == ".md"][0]
    data = json.loads(js.read_text())
    r = data["resident"]
    assert js.name.startswith("resident-shortlist-") and "t2" not in data and data["targets"] == {"resident_p95_s": 1.0}
    for name in ("current", "resident"):
        assert len(r[name]["raw_s"]) == 2 and 0 < r[name]["p50_s"] <= r[name]["p95_s"] <= r[name]["p99_s"]
    assert r["keys"] == 300 and r["parity_top_n"] is True and r["pass"] == (r["resident"]["p95_s"] < 1.0)
    assert md.read_text() == bench.render_md(data)
