import socket

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import real_broker, real_confirm
from backend.core import Store
from backend.trading_mode import RealTradingLocked

PREVIEW = {"symbol": "INFY", "side": "BUY", "qty": 2, "price": 1850.5, "plan_id": "p1"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network touched")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    return Store(str(tmp_path / "rc.db"))


def test_single_use_and_hashed_storage(store):
    with store.connect() as c:
        t = real_confirm.issue(c, PREVIEW)
        assert set(t) == {"token", "expires_at", "digest"} and len(t["digest"]) == 64
        stored = " ".join(k + v for k, v in c.execute("SELECT key,value FROM settings"))
        assert t["token"] not in stored  # only the hash is kept
        assert real_confirm.consume(c, t["token"], dict(PREVIEW))
        assert not real_confirm.consume(c, t["token"], PREVIEW)  # reused


def test_digest_mismatch_and_expiry(store):
    with store.connect() as c:
        t = real_confirm.issue(c, PREVIEW)
        assert not real_confirm.consume(c, t["token"], {**PREVIEW, "qty": 3})
        assert not real_confirm.consume(c, t["token"], PREVIEW)  # a failed attempt burns the token
        t = real_confirm.issue(c, PREVIEW, now=1000)
        assert t["expires_at"] == 1000 + real_confirm.TTL_SECONDS == 1060
        assert not real_confirm.consume(c, t["token"], PREVIEW, now=1061)
        assert not real_confirm.consume(c, "nope", PREVIEW)
        assert not real_confirm.consume(c, None, PREVIEW)
        # canonical: key order / symbol case / float vs paise representation do not change the digest
        assert real_confirm.digest(PREVIEW) == real_confirm.digest({"plan_id": "p1", "price": "1850.50", "qty": 2, "side": "BUY", "symbol": "infy"})


def test_place_order_locked_before_token_consumed(store):
    with store.connect() as c:
        t = real_confirm.issue(c, PREVIEW)
        with pytest.raises(RealTradingLocked):
            real_broker.place_order(c, "INFY", "BUY", 2, 1850.5, "p1", confirmation_token=t["token"])
        assert real_confirm.consume(c, t["token"], PREVIEW)  # place_order never touched it


def test_preview_route_issues_token_and_is_guarded(tmp_path):  # TestClient's loop needs a socketpair
    store = Store(str(tmp_path / 'r.db'))
    app = FastAPI()
    app.include_router(real_broker.real_orders_router(lambda: store))
    client = TestClient(app, base_url="http://localhost")
    r = client.post("/api/real-orders/preview", json={"symbol": "infy", "side": "BUY", "qty": 2, "price": 1850.5, "plan_id": "p1"})
    assert r.status_code == 200
    body = r.json()
    assert body["preview"]["transmitted"] is False and body["preview"]["blocked"]
    assert body["confirmation"]["digest"] == real_confirm.digest(PREVIEW) == body["preview"]["confirmation"]["digest"]
    by = {x["name"]: x for x in body["preview"]["checks"]}
    assert not by["Explicit per-order confirmation"]["ok"] and "locked" in by["Explicit per-order confirmation"]["detail"].lower()
    with store.connect() as c:
        assert real_confirm.consume(c, body["confirmation"]["token"], PREVIEW)
    assert client.post("/api/real-orders/preview", json={"symbol": "INFY", "side": "BUY", "qty": 1, "price": 1, "plan_id": None},
                       headers={"origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/real-orders/preview", json={"symbol": "INFY", "side": "X", "qty": 1, "price": 1}).status_code == 422
