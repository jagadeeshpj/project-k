"""Tests for Batch 1 latency improvements in engine_routes and session_routes."""

import asyncio
import threading
from time import time

from fastapi.testclient import TestClient
import pytest

from backend import app as server, engine_routes
from backend.ai_providers import ProviderConfig
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import Store
from backend.lifecycle import SessionSettings
from backend.session_routes import SessionService
from backend.upstox import MarketError, MarketSettings


def _make_client(tmp_path, monkeypatch, name="latency.db"):
    store = Store(tmp_path / name)
    monkeypatch.setattr(server, "store", store)
    client = TestClient(server.app, base_url="http://127.0.0.1")
    return store, client


def test_engine_route_ttl_cache_and_invalidation(tmp_path, monkeypatch):
    store, client = _make_client(tmp_path, monkeypatch, "engine_cache.db")
    calls = {"n": 0}
    orig_status = server.engine.status

    def counting_status(s):
        calls["n"] += 1
        return orig_status(s)

    monkeypatch.setattr(server.engine, "status", counting_status)

    r1 = client.get("/api/engine")
    r2 = client.get("/api/engine")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["cache-control"] == "no-store"
    assert r2.headers["cache-control"] == "no-store"
    assert r1.json() == r2.json()
    assert calls["n"] == 1

    # PUT /api/engine invalidates cache immediately
    r_put = client.put("/api/engine", json={"scan_seconds": 90})
    assert r_put.status_code == 200
    r3 = client.get("/api/engine")
    assert r3.status_code == 200
    assert r3.json()["settings"]["scan_seconds"] == 90
    assert calls["n"] == 3  # 1 initial + 1 inside PUT response + 1 fresh GET after invalidation


def test_readiness_route_ttl_cache_and_invalidation(tmp_path, monkeypatch):
    assert 1.5 <= engine_routes.READINESS_CACHE_TTL_SECONDS <= 2.0
    store, client = _make_client(tmp_path, monkeypatch, "readiness_cache.db")
    store.set_setting("ai_provider:ollama", ProviderConfig(enabled=True).model_dump_json())
    store.set_setting("ai_router", RouterSettings(
        profiles=[ModelProfile(provider="ollama", model="m1", tier="free", complex=True)]
    ).model_dump_json())

    calls = {"installed": 0, "spend": 0}

    async def fake_inv(*args, **kwargs):
        calls["installed"] += 1
        return [{"name": "m1", "size": 1000}]

    orig_spend = engine_routes._ai_spend_usd

    def counting_spend(s):
        calls["spend"] += 1
        return orig_spend(s)

    monkeypatch.setattr(server.providers, "installed_models", fake_inv)
    monkeypatch.setattr(engine_routes, "_ai_spend_usd", counting_spend)

    r1 = client.get("/api/ai-router/readiness")
    r2 = client.get("/api/ai-router/readiness")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["cache-control"] == "no-store"
    assert r2.headers["cache-control"] == "no-store"
    assert calls["installed"] == 1
    assert calls["spend"] == 1

    # PUT /api/ai-router invalidates immediately
    assert client.put("/api/ai-router", json=RouterSettings(profiles=[]).model_dump()).status_code == 200
    r3 = client.get("/api/ai-router/readiness")
    assert r3.status_code == 200
    assert r3.json()["eligible_models"] == 0
    assert calls["installed"] == 2
    assert calls["spend"] == 2

    # POST /api/ai-router/reset invalidates immediately
    assert client.post("/api/ai-router/reset").status_code == 200
    r4 = client.get("/api/ai-router/readiness")
    assert r4.status_code == 200
    assert calls["installed"] == 3
    assert calls["spend"] == 3


def test_research_metrics_cache_key_and_invalidation(tmp_path, monkeypatch):
    store, client = _make_client(tmp_path, monkeypatch, "metrics_cache.db")
    calls = {"spend": 0}
    orig_spend = engine_routes._ai_spend_usd

    def counting_spend(s):
        calls["spend"] += 1
        return orig_spend(s)

    monkeypatch.setattr(engine_routes, "_ai_spend_usd", counting_spend)

    # Same query params hit cache
    r1 = client.get("/api/metrics/research?since=2026-12-20T00:00:00Z&include_legacy=false")
    r2 = client.get("/api/metrics/research?since=2026-12-20T00:00:00Z&include_legacy=false")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["cache-control"] == "no-store"
    assert calls["spend"] == 1

    # Different `since` misses cache
    r3 = client.get("/api/metrics/research?since=2026-12-21T00:00:00Z&include_legacy=false")
    assert r3.status_code == 200
    assert r3.json()["metrics_epoch"] == "2026-12-21T00:00:00Z"
    assert calls["spend"] == 2

    # Different `include_legacy` misses cache
    r4 = client.get("/api/metrics/research?since=2026-12-21T00:00:00Z&include_legacy=true")
    assert r4.status_code == 200
    assert calls["spend"] == 3

    # Write route invalidates all cached metrics entries
    assert client.put("/api/engine", json={"scan_seconds": 120}).status_code == 200
    r5 = client.get("/api/metrics/research?since=2026-12-20T00:00:00Z&include_legacy=false")
    assert r5.status_code == 200
    assert calls["spend"] == 4


class _FakeMarket:
    def __init__(self, quotes, timings_fn, candles_fn):
        self.connection = "CONNECTED"
        self.enabled = True
        self._quotes = quotes
        self._timings_fn = timings_fn
        self._candles_fn = candles_fn
        self.news_calls = []

    def quote_snapshot(self):
        return self._quotes, int(time())

    def prioritize(self, symbols):
        pass

    def get(self, config, path, params=None):
        if path.startswith("/v2/market/timings/"):
            return self._timings_fn(path)
        if path == "/v2/news":
            self.news_calls.append(params)
            return []
        raise AssertionError(f"Unexpected path: {path}")

    def candles(self, config, symbol, interval):
        return self._candles_fn(symbol, interval)

    def symbol_key(self, config, symbol):
        return f"NSE_EQ|{symbol}"


def _enable_upstox(store):
    store.set_setting("upstox_market", MarketSettings(enabled=True).model_dump_json())


def test_session_create_runs_timings_and_candles_concurrently(tmp_path):
    store = Store(tmp_path / "session_conc.db")
    _enable_upstox(store)
    now = int(time())
    quotes = {
        "INFY": {"source": "LIVE", "segment": "NSE_EQ", "volume": 1000, "price": 100.0},
        "TCS": {"source": "LIVE", "segment": "NSE_EQ", "volume": 2000, "price": 200.0},
    }
    # Barrier of 3 proves timings + both candle probes execute concurrently!
    barrier = threading.Barrier(3, timeout=3.0)

    def timings_fn(path):
        barrier.wait()
        return [{"exchange": "NSE", "start_time": (now - 3600) * 1000, "end_time": (now + 3600) * 1000}]

    def candles_fn(symbol, interval):
        barrier.wait()
        if symbol == "TCS":
            raise MarketError("temporary candle error")
        return [{"time": now - 60, "close": 100.0}]

    market = _FakeMarket(quotes, timings_fn, candles_fn)
    service = SessionService(market, providers=None, ai_router=None)
    settings = SessionSettings(mode="monitor", ai_calls=0, symbols=["TCS", "INFY"])

    session_id = asyncio.run(service.create(store, settings, fixture=False))
    assert session_id
    assert len(market.news_calls) == 1
    assert market.news_calls[0]["instrument_keys"] == "NSE_EQ|INFY"


def test_session_create_closed_market_error_semantics(tmp_path):
    store = Store(tmp_path / "session_closed.db")
    _enable_upstox(store)
    now = int(time())
    quotes = {
        "INFY": {"source": "LIVE", "segment": "NSE_EQ", "volume": 1000, "price": 100.0},
    }
    market = _FakeMarket(
        quotes,
        timings_fn=lambda path: [{"exchange": "NSE", "start_time": (now - 7200) * 1000, "end_time": (now - 3600) * 1000}],
        candles_fn=lambda symbol, interval: [{"time": now - 60, "close": 100.0}],
    )
    service = SessionService(market, providers=None, ai_router=None)
    settings = SessionSettings(mode="monitor", ai_calls=0, symbols=["INFY"])

    with pytest.raises(ValueError, match="Official cash market timing is unavailable or closed"):
        asyncio.run(service.create(store, settings, fixture=False))


def test_session_create_unavailable_candles_error_semantics(tmp_path):
    store = Store(tmp_path / "session_nocandles.db")
    _enable_upstox(store)
    now = int(time())
    quotes = {
        "INFY": {"source": "LIVE", "segment": "NSE_EQ", "volume": 1000, "price": 100.0},
    }
    market = _FakeMarket(
        quotes,
        timings_fn=lambda path: [{"exchange": "NSE", "start_time": (now - 3600) * 1000, "end_time": (now + 3600) * 1000}],
        candles_fn=lambda symbol, interval: [],
    )
    service = SessionService(market, providers=None, ai_router=None)
    settings = SessionSettings(mode="monitor", ai_calls=0, symbols=["INFY"])

    with pytest.raises(ValueError, match="Recent intraday history is unavailable"):
        asyncio.run(service.create(store, settings, fixture=False))
