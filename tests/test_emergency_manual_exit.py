"""MR-29 Emergency Stop manual Sell/Hold and MR-33 manual BUY ledger reconciliation."""
from importlib import import_module
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.core import Store, execute
from tests.gate_helpers import seed_pass

server = import_module("backend.app")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    instance = Store(str(tmp_path / "paper.db"))
    monkeypatch.setattr(server, "store", instance)
    monkeypatch.setattr(server, "worker", {"last_scan": None, "last_error": None})
    return instance


@pytest.fixture
def client(store):
    with TestClient(server.app, base_url="http://127.0.0.1") as client:
        yield client


@pytest.fixture
def held(client, store):
    seed_pass(store, "ICICIBANK")
    assert client.post("/api/orders", json={"symbol": "ICICIBANK", "side": "BUY", "quantity": 1}).status_code == 200
    client.post("/api/emergency-stop", json={"active": True})


def events(store):
    return [row["event"] for row in store.activity()]


def test_sell_during_stop_asks_sell_or_hold(client, store, held):
    response = client.post("/api/orders", json={"symbol": "ICICIBANK", "side": "SELL", "quantity": 1})
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "EMERGENCY_STOP_CONFIRM_REQUIRED",
        "message": "Emergency Stop is active. Choose Sell to reduce risk or Hold to keep the position.",
        "symbol": "ICICIBANK", "quantity": 1, "held": 1}
    assert store.positions()[0]["quantity"] == 1


def test_estimate_stays_read_only_and_available_during_stop(client, store, held):
    sell = client.post("/api/orders/estimate", json={"symbol": "ICICIBANK", "side": "SELL", "quantity": 1})
    assert sell.status_code == 200 and sell.json()["net_paise"] > 0  # the ticket reaches the Sell/Hold dialog
    buy = client.post("/api/orders/estimate", json={"symbol": "ICICIBANK", "side": "BUY", "quantity": 1})
    assert buy.status_code == 200  # unchanged: estimates never fill; the BUY order itself stays blocked
    assert store.positions()[0]["quantity"] == 1 and len(store.orders()) == 1


def test_confirmed_sell_fills_with_same_request_and_audits(client, store, held):
    order = {"symbol": "ICICIBANK", "side": "SELL", "quantity": 1, "request_id": str(uuid4())}
    assert client.post("/api/orders", json=order).status_code == 409  # Hold: nothing recorded, retry stays possible
    filled = client.post("/api/orders", json={**order, "emergency_exit_confirmed": True})
    assert filled.status_code == 200 and filled.json()["status"] == "FILLED"
    assert store.positions() == []
    confirmed = [row for row in store.activity() if row["event"] == "emergency_manual_exit_confirmed"]
    assert confirmed and confirmed[0]["actor"] == "user" and confirmed[0]["detail"]["held"] == 1
    assert store.setting("emergency_stop") == "true"


def test_confirmation_never_allows_short_or_buy(client, store, held):
    over = {"symbol": "ICICIBANK", "side": "SELL", "quantity": 2, "emergency_exit_confirmed": True}
    assert client.post("/api/orders", json=over).status_code == 422
    assert client.post("/api/orders", json={**over, "emergency_exit_confirmed": False}).status_code == 422
    buy = client.post("/api/orders", json={"symbol": "ICICIBANK", "side": "BUY", "quantity": 1, "emergency_exit_confirmed": True})
    assert buy.status_code == 422 and "Emergency stop" in buy.json()["detail"]
    unheld = client.post("/api/orders", json={"symbol": "TCS", "side": "SELL", "quantity": 1, "emergency_exit_confirmed": True})
    assert unheld.status_code == 422
    assert store.positions()[0]["quantity"] == 1 and "emergency_manual_exit_confirmed" not in events(store)


def test_manual_buy_reconciles_ledger_before_fill(store):
    seed_pass(store, "INFY")
    with store.connect() as conn:
        conn.execute("""INSERT INTO execution_intents(id,session_id,symbol,side,quantity,price_paise,created,state)
                        VALUES ('orphan',NULL,'TCS','BUY',1,412500,0,'PENDING')""")
    with pytest.raises(ValueError, match="reconciliation"):
        execute(store, "INFY", "BUY", 1, 1850)
    assert store.positions() == []
