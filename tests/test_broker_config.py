import socket

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import broker_config
from backend.core import Store
from backend.upstox_secret import WindowsTokenStore

TOKEN = "SECRET-ORDER-TOKEN-0123456789"


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    real_connect = socket.socket.connect

    def no_net(self, address):  # loopback only (asyncio self-pipe); anything else is a failure
        if not (isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1", "localhost"}):
            raise AssertionError(f"network used: {address!r}")
        return real_connect(self, address)
    monkeypatch.setattr(socket.socket, "connect", no_net)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(AssertionError("dns used")))
    vault = WindowsTokenStore(tmp_path / "upstox-order.dpapi")
    monkeypatch.setattr(broker_config, "vault", lambda: vault)
    store = Store(str(tmp_path / "t.db"))
    app = FastAPI()
    app.include_router(broker_config.broker_config_router(lambda: store))
    with TestClient(app, base_url="http://localhost") as client:
        yield client, store, vault, tmp_path


def test_default_status_unconfigured(ctx):
    client, *_ = ctx
    body = client.get("/api/broker-config").json()
    assert body["configured"] is False and body["missing"] == ["client_id", "order_token"]


def test_save_never_echoes_secret_and_is_separate(ctx):
    client, store, vault, tmp = ctx
    market = WindowsTokenStore(tmp / "market.dpapi")
    r = client.put("/api/broker-config", json={"client_id": "AB12", "product": "MIS", "order_token": TOKEN})
    assert r.status_code == 200 and TOKEN not in r.text
    body = r.json()
    assert body["configured"] and body["product"] == "MIS" and body["order_token_set"]
    assert vault.load() == TOKEN and not market.path.exists()
    assert TOKEN not in client.get("/api/broker-config").text
    with store.connect() as c:
        stored = [r[0] for r in c.execute("SELECT value FROM settings WHERE key='broker_config'")]
        audits = [r[0] for r in c.execute("SELECT detail FROM audit_log WHERE event='broker_config_saved'")]
    assert stored and audits and all(TOKEN not in x for x in stored + audits)
    assert b"SECRET-ORDER" not in vault.path.read_bytes()  # DPAPI-encrypted at rest


def test_delete_token(ctx):
    client, store, vault, _ = ctx
    client.put("/api/broker-config", json={"client_id": "AB12", "order_token": TOKEN})
    r = client.delete("/api/broker-config/token")
    assert r.status_code == 200 and r.json()["order_token_set"] is False and r.json()["missing"] == ["order_token"]
    assert not vault.path.exists()
    with store.connect() as c:
        assert c.execute("SELECT 1 FROM audit_log WHERE event='broker_order_token_cleared'").fetchone()


def test_blank_token_keeps_existing(ctx):
    client, _, vault, _ = ctx
    client.put("/api/broker-config", json={"client_id": "AB12", "order_token": TOKEN})
    client.put("/api/broker-config", json={"client_id": "AB12", "product": "MIS"})
    assert vault.load() == TOKEN


@pytest.mark.parametrize("body", [
    {"product": "NRML"}, {"exchange": "MCX"}, {"client_id": "bad id!"}, {"unknown": 1},
    {"order_token": "short"}, {"order_token": "has space in token 0123456789"}, {"order_token": 5},
    {"static_ip_note": "x" * 301},
])
def test_validation_rejects_without_echo(ctx, body):
    client, _, vault, _ = ctx
    r = client.put("/api/broker-config", json=body)
    assert r.status_code == 422 and "short" not in r.text and "has space" not in r.text
    assert not vault.path.exists()


def test_does_not_enable_real_trading(ctx):
    client, store, *_ = ctx
    client.put("/api/broker-config", json={"client_id": "AB12", "order_token": TOKEN})
    assert store.setting("mode") == "PAPER"


def test_rejects_non_local_and_non_json(ctx):
    client, *_ = ctx
    assert client.put("/api/broker-config", content="x", headers={"content-type": "text/plain"}).status_code == 415
    assert client.get("/api/broker-config", headers={"origin": "http://evil.example"}).status_code == 403
