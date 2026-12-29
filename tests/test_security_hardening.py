import re
from importlib import import_module

import pytest
from fastapi.testclient import TestClient
from fastapi.routing import APIRoute
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from backend.core import Store
from backend.investor_gate import require_investor_gate
from tests.gate_helpers import seed_pass
from backend.recovery import backup, index_backups

server = import_module("backend.app")
EVIL = {"host": "attacker.example:8001"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    instance = Store(str(tmp_path / "sec.db"))
    monkeypatch.setattr(server, "store", instance)
    return instance


@pytest.fixture
def client(store):
    with TestClient(server.app, base_url="http://127.0.0.1") as client:
        yield client


def test_route_walk_rejects_foreign_host(client, store):
    seen = 0
    for route in server.app.routes:  # top-level websocket routes (routers are walked via the schema below)
        if isinstance(route, WebSocketRoute):
            with pytest.raises(WebSocketDisconnect) as info:
                with client.websocket_connect(route.path, headers=EVIL):
                    pass
            assert info.value.code == 1008, route.path
            seen += 1
    routes = {path: set(methods) for path, methods in server.app.openapi()["paths"].items()}
    # include_in_schema=False routes are absent from the schema: collect them from app.routes (incl. included routers)
    hidden = {}
    for top in server.app.routes:
        nested = top.original_router.routes if hasattr(top, "original_router") else [top]
        prefix = top.include_context.prefix if hasattr(top, "include_context") else ""
        for route in nested:
            if isinstance(route, APIRoute) and not route.include_in_schema:
                hidden[prefix + route.path] = {m.lower() for m in route.methods - {"HEAD", "OPTIONS"}}
    assert hidden == {"/api/providers/{name}": {"put"}, "/api/providers/{name}/keys": {"post"}, "/api/upstox/settings": {"put"},
                      "/favicon.ico": {"get"}, "/vendor/lightweight-charts.js": {"get"}}, hidden  # a new hidden route must be added here on purpose
    routes.update(hidden)
    for path, methods in routes.items():
        path = re.sub(r"\{[^}]+\}", "INFY", path)
        for method in methods:
            headers = {**EVIL, "origin": "http://attacker.example:8001"}
            response = client.request(method.upper(), path, headers=headers, json={"active": True})
            assert response.status_code == 403, (method, path, response.status_code)
            seen += 1
    assert seen > 100
    assert store.setting("emergency_stop") == "false"
    for path in ("/", "/favicon.ico", "/assets/terminal.js", "/vendor/lightweight-charts.js", "/api/health"):
        assert client.get(path, headers=EVIL).status_code == 403, path


@pytest.mark.parametrize("host", ["127.0.0.1:8001", "localhost", "[::1]:8001", "[::1]", "LOCALHOST:80"])
def test_local_hosts_allowed(client, host):
    assert client.get("/api/health", headers={"host": host}).status_code == 200


def test_duplicate_host_or_origin_headers_rejected(client):
    assert client.get("/api/health", headers=[("host", "evil.example"), ("host", "127.0.0.1")]).status_code == 403
    assert client.post("/api/emergency-stop", json={"active": False},
                       headers=[("origin", "http://evil.example"), ("origin", "http://127.0.0.1")]).status_code == 403


@pytest.mark.parametrize("host", ["127.0.0.1.evil.com", "localhost:8001@evil.com", "evil.com#localhost", "::1", "localhost.", "[::1]x", "localhost:abc", ""])
def test_tricky_hosts_rejected(client, host):
    assert client.get("/api/health", headers={"host": host}).status_code == 403


def test_origin_checked_on_unsafe_methods_only(client, store):
    stop = {"active": True}
    assert client.post("/api/emergency-stop", json=stop, headers={"origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/emergency-stop", json=stop, headers={"origin": "null"}).status_code == 403
    assert store.setting("emergency_stop") == "false"
    assert client.post("/api/emergency-stop", json={"active": False}, headers={"origin": "http://127.0.0.1"}).status_code == 200
    assert client.post("/api/emergency-stop", json={"active": False}).status_code == 200  # no Origin: local tools
    assert client.get("/api/health", headers={"origin": "http://evil.example"}).status_code == 200


def test_websocket_origin_checked(client):
    with pytest.raises(WebSocketDisconnect) as info:
        with client.websocket_connect("/api/stream", headers={"host": "127.0.0.1", "origin": "http://evil.example"}):
            pass
    assert info.value.code == 1008
    with client.websocket_connect("/api/stream", headers={"host": "127.0.0.1", "origin": "http://127.0.0.1"}) as socket:
        assert "equity" in socket.receive_json()


def test_stream_handler_checks_host_itself():
    # defence in depth: the handler must not rely on the middleware alone
    import inspect
    assert "hostname" in inspect.getsource(server.dashboard_stream)


def test_docs_off_by_default(client):
    assert client.get("/docs").status_code in (403, 404) and client.get("/openapi.json").status_code == 404
    assert server.app.docs_url is None and server.app.openapi_url is None


def test_anti_framing_headers_on_every_response(client):
    for path in ("/", "/assets/terminal.js", "/api/health", "/nope"):
        response = client.get(path)
        assert response.headers["x-frame-options"] == "DENY", path
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"], path
    assert client.get("/api/health", headers=EVIL).headers["x-frame-options"] == "DENY"


def test_order_requires_request_id_outside_fixture(tmp_path, monkeypatch):
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    monkeypatch.setattr(server, "store", Store(str(tmp_path / "o.db")))
    client = TestClient(server.app, base_url="http://127.0.0.1")
    response = client.post("/api/orders", json={"symbol": "INFY", "side": "BUY", "quantity": 1})
    assert response.status_code == 422 and "request_id" in response.text


def test_terminal_js_sends_request_id_and_copy():
    from pathlib import Path
    js = (Path(server.static) / "terminal.js").read_text(encoding="utf-8")
    assert "request_id: crypto.randomUUID()" in js
    assert "Pause all paper orders except protective exits." in js
    assert "Pause all manual paper fills" not in js


def test_pre_backups_survive_retention(store):
    first = backup(store.path, keep=2, min_free_mb=1, label="pre-schema-15")
    for _ in range(4):
        backup(store.path, keep=2, min_free_mb=1)
    names = [item["name"] for item in index_backups(store.path)]
    assert first["name"] in names
    assert sum(1 for item in index_backups(store.path) if not item["label"].startswith("pre-")) == 2


@pytest.mark.parametrize("autonomous", [True, False])
def test_gate_fails_closed_without_issuer_for_autonomous(store, autonomous):
    with store.connect() as conn:
        if autonomous:
            with pytest.raises(ValueError, match="issuer"):
                require_investor_gate(conn, "INFY", "BUY", protective=False, autonomous=True, now=1, issuer=None)
        else:  # manual: issuer optional, but a verdict is required (2026-12-11)
            with pytest.raises(ValueError, match="No investor analysis"):
                require_investor_gate(conn, "INFY", "BUY", protective=False, autonomous=False, now=1, issuer=None)
    seed_pass(store, "INFY")
    if not autonomous:
        with store.connect() as conn:
            require_investor_gate(conn, "INFY", "BUY", protective=False, autonomous=False, now=1, issuer=None)
