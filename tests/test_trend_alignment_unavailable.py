from importlib import import_module

import pytest
from fastapi.testclient import TestClient

from backend.core import Store

server = import_module("backend.app")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setattr(server, "store", Store(str(tmp_path / "paper.db")))
    monkeypatch.setattr(server, "worker", {"last_scan": None, "last_error": None})
    with TestClient(server.app, base_url="http://127.0.0.1") as client:
        yield client


def test_trend_alignment_in_fixture_mode_is_honest_not_a_500(client):
    r = client.get("/api/scanner/trend-alignment?symbol=INFY")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["overall"] == "INSUFFICIENT_DATA" and body["trade_direction_suggested"] == "WAIT"
    assert body["data_warnings"]


def test_fixture_mode_upstox_fetch_fails_closed_without_network(monkeypatch):
    from backend.upstox import MarketError, UpstoxMarket
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    with pytest.raises(MarketError, match="fixture mode"):
        UpstoxMarket().master("NSE")  # instrument master download: the real path behind trend alignment and focus


def test_trend_alignment_survives_a_history_provider_crash(client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("provider exploded")
    monkeypatch.setattr(server.market, "candles", boom)
    r = client.get("/api/scanner/trend-alignment?symbol=INFY")
    assert r.status_code == 200 and r.json()["overall"] == "INSUFFICIENT_DATA"
