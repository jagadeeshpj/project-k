from importlib import import_module

import pytest
from fastapi.testclient import TestClient

from backend.core import Store

server = import_module("backend.app")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.delenv("NEXUS_SHORTLIST_FIXTURES", raising=False)
    monkeypatch.setattr(server, "store", Store(str(tmp_path / "paper.db")))
    monkeypatch.setattr(server, "worker", {"last_scan": None, "last_error": None})
    calls = []
    real = server.shortlist_recovery.recover
    monkeypatch.setattr(server.shortlist_recovery, "recover", lambda store: calls.append(store) or real(store))
    started = []

    async def fake(store, shutdown):
        started.append(1)
        await shutdown.wait()
    monkeypatch.setattr(server.shortlist, "worker", fake)
    with TestClient(server.app, base_url="http://127.0.0.1") as c:
        c.calls, c.started = calls, started
        yield c


def test_router_mounted(client):
    assert client.get("/api/shortlist").status_code == 200


def test_recover_called_once_at_startup(client):
    assert len(client.calls) == 1


def test_fixture_mode_does_not_start_worker_without_flag(client):
    assert client.started == []


def test_fixture_flag_starts_worker(monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setenv("NEXUS_SHORTLIST_FIXTURES", "1")
    assert server.shortlist_worker_allowed()
    monkeypatch.delenv("NEXUS_MARKET_MODE")
    monkeypatch.delenv("NEXUS_SHORTLIST_FIXTURES")
    assert server.shortlist_worker_allowed()


def test_fixture_mode_never_reaches_live_upstox(tmp_path, monkeypatch):
    from backend.upstox import MarketError, MarketSettings, store_settings
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setenv("NEXUS_SHORTLIST_FIXTURES", "1")
    store = Store(str(tmp_path / "paper.db"))
    store_settings(store, MarketSettings(enabled=True))  # DB says Upstox is enabled
    settings = server.shortlist.market_settings(store)
    assert settings.enabled is False
    with pytest.raises(MarketError):  # disconnected: refused before any REST call
        server.market.get(settings, "/v2/market-quote/quotes", {"instrument_key": "NSE_EQ|X"})
    monkeypatch.delenv("NEXUS_MARKET_MODE")
    assert server.shortlist.market_settings(store).enabled is True
