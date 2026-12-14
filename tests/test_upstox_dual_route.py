"""Second Upstox app (Algo Execution) as a read-only market-data route. No network: fake fetchers only."""
import logging
import socket
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import shortlist_data as sd
from backend import shortlist_fixtures as fx
from backend import upstox_algo_data as algo
from backend.core import Store
from backend.shortlist_types import Priority
from backend.upstox import MarketError, UpstoxMarket
from backend.upstox_routes import algo_data_router
from backend.upstox_secret import WindowsTokenStore
from tests.test_shortlist_data import END, NOW, SETTINGS, new_store, run

TOKEN = "SECRET-ALGO-DATA-TOKEN-0123456789"


class _Path:
    def __init__(self, present=True):
        self.present = present

    def is_file(self):
        return self.present

    def stat(self):
        return type("S", (), {"st_mtime_ns": 0})()


class Tokens:
    def __init__(self, present=True):
        self.path = _Path(present)

    def load(self):
        return "fixture-token"


class Boom(Tokens):
    def load(self):
        raise AssertionError("the token must not be read for a blocked request")


def quotes_of(f):
    return [p["instrument_key"].split(",")[0] for u, p in f.calls if u.endswith("/v3/market-quote/quotes")]


def rig(tmp_path, *, n=5000, flag=True, algo_present=True, fetch_a=None, fetch_b=None):
    u = fx.make_universe(n, 3, end=END)
    a, b = fetch_a or fx.fixture_fetch(u), fetch_b or fx.fixture_fetch(u)
    market = UpstoxMarket(fetch=a, token_store=Tokens())
    market.algo = algo.AlgoDataRoute(Tokens(algo_present), fetch=b)
    store = new_store(tmp_path)
    store.set_setting(algo.FLAG, "true" if flag else "false")
    return u, a, b, market, store


def bulk(market, store, keys, max_age_s=0):
    return run(lambda s: sd.bulk_quotes(market, SETTINGS, s, keys, priority=Priority.P3_PROMOTION, now=NOW,
                                        max_age_s=max_age_s, store=store))


# ---------------------------------------------------------------- allowlist (before any I/O)
ORDERISH = ["/v2/order/place", "/v3/order/place", "/v2/order/retrieve-all", "/order", "/v3/order/gtt/place", "/v2/order/multi/place",
            "/v2/order/positions/exit", "/v3/order/slice", "/v2/user/kill-switch", "/v3/market-quote/../order/place",
            "/v3/historical-candle/../order/place/x/y", "/v3/historical-candle/%2e%2e/order/x/y", "/v3/user/get-funds-and-margin",
            "/v3/market-quote/quotes?x=1", "/v3/market-quote/ltp/extra", "/v2/charges/brokerage"]


@pytest.mark.parametrize("path", ORDERISH)
def test_allowlist_blocks_order_like_paths_before_io(path):
    calls = []
    route = algo.AlgoDataRoute(Boom(), fetch=lambda *a, **k: calls.append(a))
    with pytest.raises(MarketError) as e:
        route.get(path)
    assert e.value.status == 403 and calls == []


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "get", "HEAD"])
def test_non_get_raises_before_io(method):
    calls = []
    route = algo.AlgoDataRoute(Boom(), fetch=lambda *a, **k: calls.append(a))
    with pytest.raises(MarketError):
        route.request(method, "/v3/market-quote/quotes", {"instrument_key": "NSE_EQ|INE000000001"})
    assert calls == []
    assert not hasattr(route, "post") and not hasattr(route, "put") and not hasattr(route, "delete")


@pytest.mark.parametrize("path", ["/v3/market-quote/quotes", "/v3/market-quote/ltp", "/v2/market-quote/ltp",
                                  "/v3/historical-candle/NSE_EQ%7CINE002A01018/days/1/2026-12-04/2026-12-01",
                                  "/v3/historical-candle/intraday/NSE_EQ%7CINE002A01018/minutes/5",
                                  "/v3/feed/market-data-feed/authorize"])
def test_allowlisted_paths_pass_and_reach_the_fetcher(path):
    seen = []

    def fetch(url, params=None, token=None, **k):
        seen.append((url, token))
        return b'{"status":"success","data":{}}'
    assert algo.AlgoDataRoute(Tokens(), fetch=fetch).get(path) == {}
    assert seen == [("https://api.upstox.com" + path, "fixture-token")]


def test_instrument_master_allowed_other_hosts_and_http_not():
    algo.check_url("https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz")
    for url in ("http://api.upstox.com/v3/market-quote/ltp", "https://evil.example/v3/market-quote/ltp",
                "https://assets.upstox.com/other/NSE.json.gz", "https://api.upstox.com/v2/order/place"):
        with pytest.raises(MarketError):
            algo.check_url(url)


def test_fixture_mode_still_refuses_network(monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    with pytest.raises(MarketError, match="fixture mode"):
        algo.AlgoDataRoute(Tokens()).get("/v3/market-quote/ltp", {"instrument_key": "NSE_INDEX|Nifty 50"})


# ---------------------------------------------------------------- load split
def test_round_robin_splits_batches_across_routes(tmp_path):
    u, a, b, market, store = rig(tmp_path)
    out = bulk(market, store, list(u.instruments))
    assert len(out) == 5000
    ka, kb = quotes_of(a), quotes_of(b)
    assert len(ka) == len(kb) == 5 and not set(ka) & set(kb)
    keys = list(u.instruments)
    assert [x for pair in zip(ka, kb) for x in pair] == [keys[i * 500] for i in range(10)]  # strict alternation


def test_disabled_flag_is_identical_to_today(tmp_path):
    u, a, b, market, store = rig(tmp_path, flag=False)
    out = bulk(market, store, list(u.instruments))
    base = fx.fixture_fetch(u)
    other = tmp_path / "base"
    other.mkdir()
    base_out = bulk(UpstoxMarket(fetch=base, token_store=Tokens()), new_store(other), list(u.instruments))
    assert b.calls == [] and out.keys() == base_out.keys()
    assert [(x, y) for x, y in a.calls] == [(x, y) for x, y in base.calls]


def test_missing_algo_token_behaves_as_today(tmp_path):
    u, a, b, market, store = rig(tmp_path, algo_present=False)
    assert len(bulk(market, store, list(u.instruments))) == 5000
    assert b.calls == [] and len(quotes_of(a)) == 10


def test_missing_analytics_token_does_not_use_algo(tmp_path):
    u, a, b, market, store = rig(tmp_path)
    market.secrets = Tokens(False)
    assert algo.active_route(market, store) is None


def test_failing_route_falls_back_to_the_other(tmp_path):
    u = fx.make_universe(5000, 3, end=END)
    inner = fx.fixture_fetch(u)

    def dead(url, params=None, token=None, **k):
        raise MarketError("boom", 502)
    for broken in ("a", "b"):
        (tmp_path / broken).mkdir()
        _, a, b, market, store = rig(tmp_path / broken, fetch_a=dead if broken == "a" else inner,
                                     fetch_b=dead if broken == "b" else inner)
        assert len(bulk(market, store, list(u.instruments))) == 5000


def test_both_routes_failing_keeps_partial_contract(tmp_path):
    u = fx.make_universe(1200, 3, end=END)
    inner, keys = fx.fixture_fetch(u), list(u.instruments)
    bad = keys[:500]

    def flaky(url, params=None, token=None, **k):
        if params["instrument_key"].split(",")[0] == bad[0]:
            raise MarketError("boom", 500)
        return inner(url, params, token, **k)
    _, a, b, market, store = rig(tmp_path, n=1200, fetch_a=flaky, fetch_b=flaky)
    with pytest.raises(sd.PartialQuoteError) as ei:
        bulk(market, store, keys)
    assert set(ei.value.failed) == set(bad) and set(ei.value.records) == set(keys) - set(bad)


def test_429_is_backed_off_per_route_and_other_route_serves(tmp_path):
    u = fx.make_universe(5000, 3, end=END)
    inner = fx.fixture_fetch(u)
    hits = {"b": 0}

    def limited(url, params=None, token=None, **k):
        hits["b"] += 1
        raise MarketError("slow down", 429, 30)
    _, a, b, market, store = rig(tmp_path, fetch_a=inner, fetch_b=limited)
    out = bulk(market, store, list(u.instruments))
    assert len(out) == 5000 and hits["b"] == 1  # one 429, then the Algo route is in cooldown and skipped
    assert market.algo.market.limited_until > time.time() and market.limited_until == 0  # Analytics untouched


def test_candle_jobs_use_both_routes_and_cache_first(tmp_path):
    import dataclasses as dc
    u = fx.make_universe(40, 120, end=END)
    picked = [k for k, i in u.instruments.items() if i["exchange"] == "NSE" and not u.traits[k]][:4]
    cut = set(u.sessions[-3:])
    trunc = dc.replace(u, bars={k: {d: v for d, v in s.items() if not (k in picked and d in cut)} for k, s in u.bars.items()})
    store = Store(str(tmp_path / "c.db"))
    fx.write_bars(store, trunc, archive_sessions=60)
    with store.connect() as c:
        sd.init(c)
        missing = sd.missing_sessions(c, picked, sessions=u.sessions)
    a, b = fx.fixture_fetch(u), fx.fixture_fetch(u)
    market = UpstoxMarket(fetch=a, token_store=Tokens())
    market.algo = algo.AlgoDataRoute(Tokens(), fetch=b)
    store.set_setting(algo.FLAG, "true")
    symbols = {k: u.instruments[k]["symbol"] for k in picked}
    rep = run(lambda s: sd.backfill(market, SETTINGS, s, store, missing, first=set(), symbols=symbols))
    hist = lambda f: [url for url, _ in f.calls if "/historical-candle/" in url]
    assert len(hist(a)) == len(hist(b)) == 2 and rep["ranges"] == 4 and not rep["failed"] and rep["bars"] == 12
    before = len(a.calls) + len(b.calls)  # rerun: the cache already holds the closed sessions
    with store.connect() as c:
        again = sd.missing_sessions(c, picked, sessions=u.sessions)
    assert not any(again.values()) and len(a.calls) + len(b.calls) == before


# ---------------------------------------------------------------- settings API
@pytest.fixture
def ctx(tmp_path, monkeypatch):
    real = socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: real(self, address)
                        if address[0] in {"127.0.0.1", "::1", "localhost"} else (_ for _ in ()).throw(AssertionError("network used")))
    vault = WindowsTokenStore(tmp_path / "upstox-algo-data.dpapi")
    monkeypatch.setattr(algo, "algo_vault", lambda: vault)
    market = UpstoxMarket(fetch=lambda *a, **k: b"", token_store=Tokens())
    market.algo = algo.AlgoDataRoute(vault, fetch=lambda *a, **k: b"")
    store = Store(str(tmp_path / "t.db"))
    app = FastAPI()
    app.include_router(algo_data_router(lambda: store))
    with TestClient(app, base_url="http://localhost") as client:
        yield client, store, vault, tmp_path


def test_default_off_and_token_never_echoed(ctx, caplog):
    client, store, vault, tmp = ctx
    caplog.set_level(logging.DEBUG)
    first = client.get("/api/upstox-algo-data").json()
    assert first["enabled"] is False and first["token_set"] is False and first["active"] is False
    assert "Orders are locked" in first["label"]
    r = client.put("/api/upstox-algo-data", json={"token": TOKEN, "enabled": True})
    assert r.status_code == 200 and TOKEN not in r.text and r.json()["active"] is True
    assert vault.load() == TOKEN and b"SECRET-ALGO" not in vault.path.read_bytes()
    assert vault.path.name == "upstox-algo-data.dpapi" and not (tmp / "upstox-market.dpapi").exists()
    assert TOKEN not in client.get("/api/upstox-algo-data").text and TOKEN not in caplog.text
    with store.connect() as c:
        audits = [r[0] for r in c.execute("SELECT detail FROM audit_log WHERE event='algo_data_config_saved'")]
        assert audits and all(TOKEN not in x for x in audits)
        assert algo.enabled(c)
    assert store.setting("mode") == "PAPER"


def test_cannot_enable_without_token_and_validation(ctx):
    client, _, vault, _ = ctx
    assert client.put("/api/upstox-algo-data", json={"enabled": True}).status_code == 422
    for body in ({"token": "short"}, {"token": "has space in token 0123456789"}, {"token": 5}, {"enabled": "yes"}, {"x": 1}):
        r = client.put("/api/upstox-algo-data", json=body)
        assert r.status_code == 422 and "short" not in r.text and "has space" not in r.text
    assert not vault.path.exists()


def test_blank_token_keeps_and_delete_clears(ctx):
    client, store, vault, _ = ctx
    client.put("/api/upstox-algo-data", json={"token": TOKEN})
    client.put("/api/upstox-algo-data", json={"enabled": True})
    assert vault.load() == TOKEN
    r = client.delete("/api/upstox-algo-data/token")
    assert r.status_code == 200 and r.json()["token_set"] is False and r.json()["active"] is False and not vault.path.exists()
    with store.connect() as c:
        assert c.execute("SELECT 1 FROM audit_log WHERE event='algo_data_token_cleared'").fetchone()


def test_rejects_non_local_and_non_json(ctx):
    client, *_ = ctx
    assert client.put("/api/upstox-algo-data", content="x", headers={"content-type": "text/plain"}).status_code == 415
    for call in (lambda: client.get("/api/upstox-algo-data", headers={"origin": "http://evil.example"}),
                 lambda: client.put("/api/upstox-algo-data", json={}, headers={"origin": "http://evil.example"}),
                 lambda: client.delete("/api/upstox-algo-data/token", headers={"origin": "http://evil.example"})):
        assert call().status_code == 403


# ---------------------------------------------------------------- benchmark script: refusal paths + arg parsing only
def _bench():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_upstox_routes.py"
    spec = importlib.util.spec_from_file_location("benchmark_upstox_routes", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_benchmark_parse_args_defaults(tmp_path):
    b = _bench()
    a = b.parse_args(["--out", str(tmp_path / "r.json")])
    assert a.approved is False and a.reps == 20 and a.sizes == (10, 50, 100, 250, 500) and a.pause == 1.0
    assert b.parse_args(["--i-have-approval", "--out", "x", "--sizes", "10,50", "--reps", "25"]).sizes == (10, 50)
    with pytest.raises(SystemExit):
        b.parse_args([])  # --out is mandatory


@pytest.mark.parametrize("extra,kw,expect", [
    ([], {}, "--i-have-approval"),
    (["--i-have-approval", "--reps", "19"], {}, "20 measured reps"),
    (["--i-have-approval", "--pause", "0.01"], {}, "pause"),
    (["--i-have-approval", "--sizes", "501"], {}, "sizes"),
    (["--i-have-approval"], {"algo_token": None}, "both"),
    (["--i-have-approval"], {"analytics_token": ""}, "both"),
])
def test_benchmark_refuses_without_approval_or_tokens(tmp_path, extra, kw, expect):
    b = _bench()
    args = b.parse_args([*extra, "--out", str(tmp_path / "r.json")])
    tokens = {"analytics_token": "a", "algo_token": "b", **kw}
    assert expect in b.refusal(args, **tokens)
    assert b.refusal(b.parse_args(["--i-have-approval", "--out", str(tmp_path / "r.json")]), analytics_token="a", algo_token="b") is None


def test_benchmark_refuses_out_inside_repo_and_fixture_mode(tmp_path, monkeypatch):
    b = _bench()
    inside = b.parse_args(["--i-have-approval", "--out", str(b.REPO / "bench.json")])
    assert "outside the repository" in b.refusal(inside, analytics_token="a", algo_token="b")
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    ok = b.parse_args(["--i-have-approval", "--out", str(tmp_path / "r.json")])
    assert "fixture" in b.refusal(ok, analytics_token="a", algo_token="b")


def test_benchmark_main_refuses_before_any_network_or_token_read(tmp_path, monkeypatch, capsys):
    b = _bench()
    monkeypatch.setattr(b, "run", lambda *a, **k: pytest.fail("must not run"))
    assert b.main(["--out", str(tmp_path / "r.json")]) == 2  # no approval flag: tokens are not even unlocked
    assert "--i-have-approval" in capsys.readouterr().err


def test_benchmark_stats():
    b = _bench()
    s = b.summarize([{"ms": float(i), "status": 200 if i % 10 else 429, "requested": 10, "returned": 9, "headers": {}}
                     for i in range(1, 21)])
    assert s["median_ms"] == 10.5 and s["p95_ms"] == 19 and s["p99_ms"] == 20 and s["429s"] == 2 and s["requested"] == 200
