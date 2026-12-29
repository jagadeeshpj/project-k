"""S1 (Real Trading lock) reachability tests, MR-30. Tests only: no behaviour change (Q5, the OAuth market token, is undecided).

Upstox OAuth scopes are NOT VERIFIED: nothing here can prove what a stored token is permitted to do at Upstox.
These tests show that this codebase never builds an order request, not that a credential could not.
"""
import ast
import inspect
import re
import socket
import subprocess
from importlib import import_module
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient

from backend import real_broker, trading_mode
from backend.core import Store
from backend.trading_mode import RealTradingLocked

server = import_module("backend.app")
BACKEND = Path(server.__file__).parent
ORDER_PATH = re.compile(r"/(v\d/)?order(s)?(/|$|\?)", re.I)
UPSTOX_HOST = re.compile(r"(^|\.)upstox\.com$")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    instance = Store(str(tmp_path / "paper.db"))
    monkeypatch.setattr(server, "store", instance)
    monkeypatch.setattr(server, "worker", {"last_scan": None, "last_error": None})
    return instance


@pytest.fixture
def outbound(monkeypatch):
    """Record every request that reaches an httpx2 transport or a websocket; answer 503 and refuse raw sockets."""
    seen = []

    def sync(self, request):
        seen.append((request.method, str(request.url)))
        return httpx2.Response(503, request=request)

    async def asynchronous(self, request):
        seen.append((request.method, str(request.url)))
        return httpx2.Response(503, request=request)

    def refuse(*args, **kwargs):
        raise OSError("network is blocked in tests")

    real_connect = socket.socket.connect

    def guarded_connect(self, address, *args, **kwargs):
        if str(address[0]) not in {"127.0.0.1", "::1", "localhost"}:
            seen.append(("SOCKET", str(address)))
            raise OSError("network is blocked in tests")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", sync)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", asynchronous)
    monkeypatch.setattr("backend.upstox.connect", lambda url, *a, **k: seen.append(("WS", str(url))) or refuse())
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    return seen


def operations():
    """(method, concrete path) for every HTTP operation, from the OpenAPI schema (routers are nested in this FastAPI)."""
    for path, item in server.app.openapi()["paths"].items():
        for method, operation in item.items():
            if method.upper() not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                continue
            values = {p["name"]: "1" if p["schema"].get("type") == "integer" else "INFY"
                      for p in operation.get("parameters", []) + item.get("parameters", []) if p["in"] == "path"}
            yield method.upper(), path.format(**values)


def test_every_route_in_fixture_mode_only_reads_and_never_touches_orders(store, outbound, monkeypatch):
    placed = []
    monkeypatch.setattr(real_broker, "place_order", lambda *a, **k: placed.append(a))
    with TestClient(server.app, base_url="http://127.0.0.1", raise_server_exceptions=False) as client:
        calls = list(operations())
        assert len(calls) > 150  # the whole API is driven, not a sample
        for method, path in calls:
            client.request(method, path, json={} if method != "GET" else None)
    assert outbound  # the recorder is live: fixture mode still makes (blocked) public GETs
    assert not placed
    for method, url in outbound:
        host = httpx2.URL(url).host
        assert not ORDER_PATH.search(httpx2.URL(url).path), (method, url)
        assert method != "SOCKET", url  # nothing may bypass the httpx2 layer
        if UPSTOX_HOST.search(host or ""):
            assert method in {"GET", "WS"}, (method, url)


def test_upstox_fetch_layer_is_get_only(outbound):
    from backend import upstox
    for path in ("/v2/market-quote/ltp", "/v2/order/retrieve-all", "/v3/user/get-funds-and-margin"):
        with pytest.raises(upstox.MarketError):
            upstox.request_bytes(upstox.API + path, {"instrument_key": "NSE_EQ|X"}, token="t")
    assert [m for m, _ in outbound] == ["GET"] * 3
    source = inspect.getsource(upstox.request_bytes)
    assert 'client.stream("GET"' in source and not re.search(r"\.(post|put|delete|patch)\(", source)


def test_no_order_endpoint_or_write_verb_in_upstox_client_code():
    pattern = re.compile(r"/order/(place|modify|cancel|multi)|/v\d/order(?!/retrieve)|place_order|PlaceOrder|GTT|/order/gtt", re.I)
    hits = []
    for path in [*BACKEND.glob("*.py"), *BACKEND.glob("static/**/*.js")]:
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.name}:{number}")
    # the one allowed name is the locked stub; it is asserted to raise below
    assert {h.split(":")[0] for h in hits} <= {"real_broker.py"}, hits
    assert all(h.startswith("real_broker.py") for h in hits)
    for name in ("upstox.py", "upstox_routes.py", "holdings.py", "upstox_wire.py", "intelligence_sources.py",
                 "upstox_algo_data.py", "shortlist_data.py"):
        text = (BACKEND / name).read_text(encoding="utf-8")
        assert not re.search(r"(client|transport|session)\w*\.(post|put|delete|patch)\(|\.request\(\s*[\"'](POST|PUT|DELETE|PATCH)", text), name
    imports = {n for p in BACKEND.glob("*.py") for n in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
               if isinstance(n, (ast.Import, ast.ImportFrom))}
    modules = {a.name.split(".")[0] for n in imports if isinstance(n, ast.Import) for a in n.names}
    modules |= {n.module.split(".")[0] for n in imports if isinstance(n, ast.ImportFrom) and n.module and not n.level}
    assert not modules & {"requests", "aiohttp", "http", "urllib3"}, modules  # only httpx2 and websockets reach the network
    assert not [n for n in imports if isinstance(n, ast.ImportFrom) and n.module == "urllib.request"]


def test_place_order_raises_locked_before_any_io(outbound, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("place_order must not read the confirmation store or the database")
    monkeypatch.setattr(real_broker.real_confirm, "issue", forbidden, raising=False)
    monkeypatch.setattr(real_broker.real_confirm, "digest", forbidden, raising=False)
    for call in (lambda: real_broker.place_order(), lambda: real_broker.place_order(object(), "INFY", "BUY", 1, 100.0, token="x")):
        with pytest.raises(RealTradingLocked):
            call()
    assert outbound == []


def test_lifespan_workers_never_reach_order_code():
    text = inspect.getsource(server.lifespan)
    workers = ["scan_worker", "engine.scanner", "engine.protection_worker", "discovery.run", "desktop_worker",
               "intelligence.run(", "intelligence.run_market", "sessions.worker", "buddy.worker", "activity_worker",
               "research.worker", "research.reopen_worker", "ipo_worker", "nse_mcp_keepalive", "shortlist.worker", "EventLoopLagMonitor"]
    assert all(name in text for name in workers)
    assert text.count("create_task(") == len(workers)  # a new worker forces this list to be reviewed
    assert not re.search(r"real_broker|place_order|real_orders|real_confirm", text)

    def imports(module):
        tree = ast.parse((BACKEND / f"{module}.py").read_text(encoding="utf-8"))
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("backend."):
                found.add(node.module.split(".")[1])
                found |= {a.name for a in node.names if (BACKEND / f"{a.name}.py").exists()}
            elif isinstance(node, ast.Import):
                found |= {a.name.split(".")[1] for a in node.names if a.name.startswith("backend.")}
        return found

    reach, todo = set(), ["engine", "activity", "activity_routes", "market_intelligence", "intelligence_sources", "intelligence",
                          "session_routes", "buddy", "research", "investment", "nse_mcp", "shortlist_pipeline", "upstox", "upstox_algo_data", "shortlist_data",
                          "hop_timing", "dq_gate", "recorder"]
    while todo:
        module = todo.pop()
        if module in reach or module == "app" or not (BACKEND / f"{module}.py").exists():
            continue
        reach.add(module)
        todo += imports(module)
    assert "real_broker" not in reach, reach


def test_real_orders_flag_is_false_and_not_overridable(store, monkeypatch):
    assert trading_mode.REAL_ORDERS_PERMITTED is False
    monkeypatch.setenv("REAL_ORDERS_PERMITTED", "true")
    monkeypatch.setenv("TRADING_MODE", "REAL")
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('REAL_ORDERS_PERMITTED','true')")
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('trading_mode','REAL')")
        assert trading_mode.mode(conn) == "PAPER"
    assert trading_mode.REAL_ORDERS_PERMITTED is False
    source = (BACKEND / "trading_mode.py").read_text(encoding="utf-8")
    assert len(re.findall(r"^REAL_ORDERS_PERMITTED\s*=\s*False\s*$", source, re.M)) == 1
    assert "environ" not in source and "getenv" not in source
    for path in BACKEND.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"REAL_ORDERS_PERMITTED\s*=(?!=)", text) or path.name == "trading_mode.py", path.name
    with TestClient(server.app, base_url="http://127.0.0.1") as client:
        assert client.put("/api/trading-mode", json={"mode": "REAL"}).status_code == 423


def test_algo_data_credential_is_isolated_from_execution_code():
    """The lock must not depend on token scopes: the Algo credential is simply unreachable from order/broker code."""
    execution = [*BACKEND.glob("real_*.py"), BACKEND / "broker_config.py", BACKEND / "trading_mode.py"]
    assert BACKEND / "real_broker.py" in execution
    for path in execution:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"upstox_algo_data|algo_vault|algo-data|AlgoDataRoute|algo_route", text), path.name
    source = (BACKEND / "upstox_algo_data.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert imported <= {"backend.upstox", "backend.upstox_secret", "pathlib", "urllib.parse"}, imported
    importers = {p.name for p in BACKEND.glob("*.py") if p.name != "upstox_algo_data.py"
                 and re.search(r"upstox_algo_data", p.read_text(encoding="utf-8"))}
    assert importers == {"shortlist_data.py", "upstox_routes.py"}, importers  # a new importer must be reviewed here
    from backend import upstox_algo_data as algo
    for path in ("/v2/order/place", "/v3/order/place", "/order", "/v2/order/gtt/place", "/v3/order/multi/place",
                 "/v2/order/positions/exit", "/v3/user/kill-switch"):
        assert not any(rule.fullmatch(path) for rule in algo.ALLOWED), path
    assert not re.search(r"order|gtt|exit|kill", " ".join(r.pattern for r in algo.ALLOWED), re.I)
