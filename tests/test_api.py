from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.gate_helpers import seed_pass
from backend.core import Store, execute
from backend.terminal import Preferences, candles, preferences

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


def test_health_and_scanner(client):
    assert client.get("/api/health").json() == {
        "status": "ok", "mode": "PAPER", "live_execution_enabled": False,
    }
    rows = client.get("/api/scanner").json()
    assert len(rows) == 5
    assert all(0 <= row["momentum_score"] <= 100 for row in rows)


def test_consensus_rejects_missing_evidence_and_persists_reports(client):
    data = client.post("/api/decisions/INFY").json()
    assert len({report["agent"] for report in data["reports"]}) == 5
    assert data["action"] == "HOLD"
    assert sum(report["source"] == "Unavailable" for report in data["reports"]) == 2
    assert client.get("/api/decisions").json()[0] == data


def test_risk_engine_blocks_over_cap_and_invalid_quote(client, store):
    seed_pass(store, "INFY")
    order = {"symbol": "INFY", "side": "BUY", "quantity": 2, "price": 1850}
    assert "cap" in client.post("/api/orders", json=order).json()["detail"]
    assert client.post("/api/orders", json={**order, "quantity": 1, "price": 1}).status_code == 422
    assert client.get("/api/dashboard").json()["orders"] == []


def test_emergency_stop_blocks_orders_and_records_transition(client, store):
    seed_pass(store, "ICICIBANK")
    client.post("/api/emergency-stop", json={"active": True})
    response = client.post("/api/orders", json={"symbol": "ICICIBANK", "side": "BUY", "quantity": 1})
    assert response.status_code == 422
    assert client.get("/api/activity").json()[0]["detail"]["active"] is True


def test_fill_roundtrip_and_idempotency(client, store):
    seed_pass(store, "ICICIBANK")
    order = {"symbol": "ICICIBANK", "side": "BUY", "quantity": 1, "request_id": str(uuid4())}
    first = client.post("/api/orders", json=order).json()
    assert client.post("/api/orders", json=order).json() == first
    assert client.post("/api/orders", json={**order, "quantity": 2}).status_code == 422
    assert Store(store.path).positions()[0]["quantity"] == 1
    sell = {**order, "side": "SELL", "request_id": str(uuid4())}
    assert client.post("/api/orders", json=sell).status_code == 200
    assert client.post("/api/orders", json={**sell, "request_id": str(uuid4())}).status_code == 422
    account = client.get("/api/dashboard").json()
    assert account["positions"] == []
    assert len(account["orders"]) == 2
    assert account["cash"] == 9999.04


def test_concurrent_sell_cannot_oversell(store):
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 1850)

    def sell(_):
        try:
            return execute(store, "INFY", "SELL", 1, 1850)["status"]
        except ValueError:
            return "REJECTED"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(sell, range(2))) == ["FILLED", "REJECTED"]
    assert store.positions() == []


def test_settings_apply_persist_and_record_previous_values(client, store):
    values = client.get("/api/preferences").json()["values"]
    assert client.put("/api/preferences", json={**values, "scan_seconds": 1}).status_code == 422
    assert preferences(Store(store.path)).theme == "dark"
    updated = client.put("/api/preferences", json={**values, "theme": "light"}).json()
    assert updated["theme"] == preferences(Store(store.path)).theme == "light"
    records = client.get("/api/preferences/history").json()
    assert records[0]["before"]["theme"] == "dark"
    client.put("/api/preferences", json=records[0]["before"]).raise_for_status()
    assert preferences(Store(store.path)).theme == "dark"


def test_aggregate_candles_and_provenance(client):
    bars = candles("INFY", "1m")
    response = client.get("/api/candles/INFY?interval=5m").json()
    assert response["source"] == "SIMULATED"
    assert len(bars) == 375
    assert len(response["candles"]) == 75
    first = response["candles"][0]
    assert first["volume"] == sum(bar["volume"] for bar in bars[:5])
    assert first["high"] == max(bar["high"] for bar in bars[:5])
    assert first["open"] == bars[0]["open"]
    assert first["close"] == bars[4]["close"]
    assert client.get("/api/candles/INFY?interval=1D").status_code == 404


def test_stream_delivers_real_snapshot(client):
    with client.websocket_connect("/api/stream", headers={"host": "127.0.0.1"}) as socket:
        snapshot = socket.receive_json()
    assert snapshot["quote_source"] == "SIMULATED"
    assert snapshot["equity"] == 10000


def test_background_scan_runs_without_browser_and_holds(client):
    settings = Preferences(auto_scan=True, scan_seconds=10, minimum_score=100, shortlist=1)
    client.put("/api/preferences", json=settings.model_dump()).raise_for_status()
    deadline = monotonic() + 5
    while monotonic() < deadline and not server.worker["last_scan"]:
        sleep(0.05)
    assert server.worker["last_scan"] is not None
    assert [decision["symbol"] for decision in client.get("/api/decisions").json()] == ["INFY"]
    assert client.get("/api/decisions").json()[0]["action"] == "HOLD"
    assert client.get("/api/dashboard").json()["orders"] == []


def test_backtest_fills_next_bar_without_touching_paper_account(client):
    start = 1760000000
    closes = [100, 110, 85, 80, 82]
    bars = [{"time": start + index * 60, "open": close, "high": close, "low": close, "close": close}
            for index, close in enumerate(closes)]
    request = {"strategy": "sma", "window": 2, "bars": bars, "slippage_bps": 0}
    response = client.post("/api/backtests", json=request)
    assert response.status_code == 200
    result = response.json()
    assert result["source"] == "USER-SUPPLIED · UNVERIFIED"
    assert [(fill["side"], fill["time"], fill["price"]) for fill in result["fills"]] == [
        ("BUY", bars[2]["time"], 85), ("SELL", bars[3]["time"], 80),
    ]
    assert result["max_drawdown_pct"] > 0
    assert client.post("/api/backtests", json={**request, "bars": bars[::-1]}).status_code == 422
    assert client.get("/api/dashboard").json()["orders"] == []


def test_emergency_stop_cancels_open_rotations(tmp_path, monkeypatch):
    # S8: activating Emergency Stop releases every open rotation reservation; protection is unaffected.
    from datetime import datetime
    from backend import rotation, strategy_book
    from backend.cash_equity_costs import EquityInstrument
    from backend.lifecycle import IST, SessionSettings, authorize

    stamp = int(datetime(2026, 12, 7, 10, 15, tzinfo=IST).timestamp())

    class ClockStore(Store):
        def connect(self):
            conn = super().connect()
            conn.create_function("unixepoch", -1, lambda *_: stamp)
            return conn

    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    clock = ClockStore(tmp_path / "rot.db")
    monkeypatch.setattr(server, "store", clock)
    monkeypatch.setattr(server, "worker", {"last_scan": None, "last_error": None})
    session = authorize(clock, SessionSettings(mode="paper", end_policy="close_intraday", manual_buy=True, manual_sell=True),
                        stamp + 7200, now=stamp)
    strategy_book.authorize(clock, "intraday", capital_rupees=10000, max_positions=3, max_trade_risk_rupees=250)
    seed_pass(clock, "INFY", "es-rot-infy")
    execute(clock, "INFY", "BUY", 8, 250, "es-rot-infy", issuer="INE000TEST01", managed=(245, 260), session_id=session,
            instrument=EquityInstrument(exchange="NSE", isin="INE009A01021"))
    created = rotation.reserve(clock, rotation.RotationRequest(id=uuid4(), session_id=session, source_symbol="INFY",
                                                               replacement_symbol="TCS", quantity=3))
    with clock.connect() as conn:
        assert conn.execute("SELECT status FROM paper_rotations WHERE id=?", (created["id"],)).fetchone()[0] == "EXIT_RESERVED"
    with TestClient(server.app, base_url="http://127.0.0.1") as client:
        assert client.post("/api/emergency-stop", json={"active": True}).status_code == 200
    with clock.connect() as conn:
        status, reserved = conn.execute("SELECT status,reserved_paise FROM paper_rotations WHERE id=?", (created["id"],)).fetchone()
    assert (status, reserved) == ("CANCELLED", 0)
