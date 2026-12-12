from concurrent.futures import ThreadPoolExecutor
from time import time

from fastapi.testclient import TestClient
import pytest

from backend import app as server
from tests.gate_helpers import seed_pass
from backend.core import Store, execute, snapshot
from backend.lifecycle import SessionSettings, authorize
from backend.upstox import MarketError, MarketSettings, store_settings


@pytest.fixture
def desk(tmp_path, monkeypatch):
    store = Store(tmp_path / "holdings.db")
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server.market, "quote_snapshot", lambda: ({
        "INFY": {"source": "STALE", "price": 150, "trade_time": 1796371200},
        "BSE:INFY": {"source": "LIVE", "price": 155, "trade_time": 1796371300},
    }, "LIVE"))
    return store, TestClient(server.app, base_url="http://localhost")


def test_recorded_holdings_are_atomic_persistent_and_separate_from_paper(desk):
    store, client = desk
    manual = {"symbol": "INFY", "quantity": 2, "average_price": "100.12", "thesis": "Original thesis"}
    assert client.put("/api/holdings/recorded", json=manual).status_code == 200
    csv = 'symbol,quantity,average_price,company\nBSE:INFY,3,120.50,"Infosys, BSE"\n'
    assert client.post("/api/holdings/recorded/import", json={"csv": csv}).json()["saved"] == 1
    assert client.post("/api/holdings/recorded/import", json={"csv": csv + "TCS,-1,100,TCS\n"}).status_code == 422
    assert client.post("/api/holdings/recorded/import", json={"csv": csv + "bse:INFY,2,100,Duplicate\n"}).status_code == 422
    response = client.get("/api/holdings")
    assert response.headers["cache-control"] == "no-store"
    recorded = response.json()["recorded"]
    assert (recorded["invested_paise"], recorded["value_paise"]) == (56174, 76500)
    by_symbol = {row["symbol"]: row for row in recorded["rows"]}
    assert by_symbol["BSE:INFY"]["company"] == "Infosys, BSE"
    assert by_symbol["INFY"]["price_source"] == "STALE"
    assert by_symbol["BSE:INFY"]["unrealized_paise"] == 10350
    assert snapshot(Store(store.path), {})["positions"] == []
    assert snapshot(store, {})["cash"] == 10_000
    with pytest.raises(ValueError, match="Cannot sell more than held"):
        execute(store, "INFY", "SELL", 1, 150)
    assert client.delete("/api/holdings/recorded/INFY").status_code == 200
    assert client.get("/api/holdings").json()["recorded"]["rows"][0]["symbol"] == "BSE:INFY"


def test_account_access_requires_static_ip_and_projects_only_allowed_fields(desk, monkeypatch):
    store, client = desk
    calls = []

    def read(settings, path, params):
        calls.append((path, params))
        if path.endswith("get-funds-and-margin"):
            return {"available_to_trade": {"total": 539, "cash_available_to_trade": {"total": 220.50}}}
        if path.endswith("historical-trades"):
            assert params["segment"] == "EQ" and params["page_number"] == 2
            return [{"exchange": "NSE", "symbol": "INFY", "quantity": 5, "transaction_type": "SELL"}]
        return [{"exchange": "NSE", "trading_symbol": "INFY", "quantity": 5, "average_price": 30,
                 "last_price": 42, "user_id": "not-for-the-browser"}]

    monkeypatch.setattr(server.market, "get", read)
    store_settings(store, MarketSettings(enabled=True))
    assert client.get("/api/holdings").json()["broker"]["status"] == "STATIC_IP_REQUIRED"
    assert client.post("/api/holdings/broker/holdings/refresh").status_code == 403
    assert client.get("/api/holdings", headers={"origin": "https://example.org"}).status_code == 403
    assert not calls
    store_settings(store, MarketSettings(enabled=True, static_ip_registered=True))
    response = client.post("/api/holdings/broker/holdings/refresh")
    retained = response.json()
    assert retained["status"] == "SYNCED" and retained["rows"][0]["snapshot_mark_paise"] == 4200
    assert "not-for-the-browser" not in response.text
    assert client.post("/api/holdings/broker/positions/refresh").json()["status"] == "SYNCED"
    assert client.post("/api/holdings/broker/orders/refresh").json()["status"] == "SYNCED"
    assert client.post("/api/holdings/broker/funds/refresh").json()["rows"][0]["cash_paise"] == 22050
    assert client.post("/api/holdings/broker/trades/refresh?page=2").json()["scope"]["page_number"] == 2
    assert calls[0][0] == "/v2/portfolio/long-term-holdings"

    def rejected(*args):
        raise MarketError("Upstox denied permission for this endpoint", 403)

    monkeypatch.setattr(server.market, "get", rejected)
    failed = client.post("/api/holdings/broker/holdings/refresh").json()
    assert failed["status"] == "FAILED" and failed["last_success"] == retained["last_success"]
    assert failed["rows"] == retained["rows"]
    assert snapshot(store, {})["positions"] == []
    store_settings(store, MarketSettings(enabled=True, static_ip_registered=True), credential_replaced=True)
    assert client.get("/api/holdings").json()["broker"]["status"] == "NOT_SYNCED"


def test_manual_permissions_and_sizing_preserve_managed_protection(desk):
    store, _ = desk
    session = authorize(store, SessionSettings(mode="paper", capital_rupees=500, max_position_risk_rupees=5,
                                                manual_sell=True), int(time()) + 3600)
    with pytest.raises(ValueError, match="side is disabled"):
        execute(store, "INFY", "BUY", 1, 100, require_manual_authorization=True)
    with pytest.raises(ValueError, match="One share"):
        execute(store, "TCS", "BUY", None, 100, issuer="INE000TEST01", managed=(98, 104), session_id=session, sizing_volume=999)
    seed_pass(store, "INFY", "sized")  # seed: test bypasses engine evaluation
    fill = execute(store, "INFY", "BUY", None, 100, "sized", issuer="INE000TEST01", managed=(98, 104), session_id=session, sizing_volume=10_000)
    assert fill["quantity"] == 2
    assert fill == execute(store, "INFY", "BUY", None, 100, "sized", issuer="INE000TEST01", managed=(98, 104), session_id=session, sizing_volume=10_000)
    with pytest.raises(ValueError, match="existing protection"):
        execute(store, "INFY", "SELL", 2, 100, require_manual_authorization=True)
    store.set_setting("emergency_stop", "true")
    exit_fill = execute(store, "INFY", "SELL", 2, 97, protective=True)
    assert exit_fill["status"] == "FILLED"
    assert snapshot(store, {})["positions"] == []


def test_concurrent_managed_orders_share_authorized_cash_and_stop_risk(desk):
    store, _ = desk
    session = authorize(store, SessionSettings(mode="paper", capital_rupees=500, max_daily_loss_rupees=5), int(time()) + 3600)

    for symbol in ("INFY", "TCS"):
        seed_pass(store, symbol, f"c-{symbol}")  # seed: test bypasses engine evaluation

    def attempt(symbol):
        try:
            return execute(store, symbol, "BUY", None, 100, f"c-{symbol}", issuer="INE000TEST01", managed=(98, 104), session_id=session, sizing_volume=10_000)
        except ValueError as error:
            assert "One share exceeds" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        fills = [fill for fill in pool.map(attempt, ["INFY", "TCS"]) if fill]
    assert len(fills) == 1 and fills[0]["quantity"] == 2
    assert snapshot(store, {})["cash"] == 9799.93
