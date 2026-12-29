import asyncio
from contextlib import asynccontextmanager
import json
import os
from time import monotonic, sleep, time
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx2
import pytest

from backend import app as server
from backend.ai_providers import ProviderConfig, ProviderError, Providers
from tests.gate_helpers import seed_pass
from backend.core import Store, execute
from backend.engine import Engine, EngineConfig, ROLES, Review, save_engine, unanimous
from backend.lifecycle import SessionSettings, authorize, transition
from backend.upstox import INDEX_KEYS, MarketError, MarketSettings, UpstoxMarket
from backend.upstox_secret import WindowsTokenStore
from backend.upstox_wire import FeedResponse

EQUITY_KEY = "NSE_EQ|INE009A01021"
EXAMPLE_SECRET = "test-only-credential-" + "0123456789"


def packet(traded=None, price=100):
    current = int(time() * 1000)
    data = FeedResponse(current_ts=current)
    data.market_info.segment_status["NSE_EQ"] = 2
    quote = data.feeds[EQUITY_KEY].ltpc
    quote.ltp, quote.cp, quote.ltt = price, 95, traded if traded is not None else current
    return data.SerializeToString()


def test_v3_binary_tick_and_freshness():
    market = UpstoxMarket()
    market.connection = "CONNECTED"
    market.accept_frame(packet(int(time() * 1000) - 61000), {EQUITY_KEY: "INFY"})
    assert market.quote_snapshot()[0]["INFY"]["source"] == "STALE"
    market.accept_frame(packet(), {EQUITY_KEY: "INFY"})
    assert market.quote_snapshot()[0]["INFY"]["source"] == "LIVE"
    assert market.tick_count == 2
    market.connection = "RECONNECTING"
    assert market.quote_snapshot() == ({}, "DISCONNECTED")


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_dpapi_does_not_store_plaintext(tmp_path):
    vault = WindowsTokenStore(tmp_path / "market.dpapi")
    assert vault.load() is None
    vault.save(EXAMPLE_SECRET)
    assert EXAMPLE_SECRET.encode() not in vault.path.read_bytes()
    assert vault.load() == EXAMPLE_SECRET


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_connection_routes_stream_disconnect_redaction_and_read_only_gate(tmp_path, monkeypatch):
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    database = Store(str(tmp_path / "nexus.db"))
    monkeypatch.setattr(server, "store", database)
    database.set_setting("corporate_intelligence", '{"enabled": false}')
    monkeypatch.setattr(server.market, "secrets", WindowsTokenStore(tmp_path / "market.dpapi"))
    monkeypatch.setattr(server.market, "masters", {})
    calls = []
    subscribed = []

    def fetch(url, params=None, token=None):
        calls.append((url, params))
        if url.endswith("NSE.json.gz"):
            assert token is None
            return json.dumps([{"segment": "NSE_EQ", "instrument_type": "EQ", "trading_symbol": "INFY",
                                "instrument_key": EQUITY_KEY, "name": "Infosys"}]).encode()
        assert token == EXAMPLE_SECRET
        if "/authorize" in url:
            body = {"authorized_redirect_uri": "wss://feed.upstox.com/stream?code=fake-one-time-key"}
        elif "/historical-candle/" in url:
            body = {"candles": [["2026-12-04T09:20:00+05:30", 99, 102, 98, 101, 500, 0],
                                ["2026-12-04T09:15:00+05:30", 98, 101, 97, 99, 300, 0]]}
        else:
            body = {"test": {"last_price": 100}}
        return json.dumps({"status": "success", "data": body}).encode()

    class Socket:
        async def send(self, frame):
            assert isinstance(frame, bytes)
            subscribed.extend(json.loads(frame)["data"]["instrumentKeys"])

        async def __aiter__(self):
            yield packet()
            await asyncio.Event().wait()

    @asynccontextmanager
    async def socket(url, **kwargs):
        yield Socket()

    monkeypatch.setattr(server.market, "fetch", fetch)
    monkeypatch.setattr(server.market, "socket", socket)
    with TestClient(server.app, base_url="http://localhost") as client:
        assert client.get("/api/dashboard").json()["quotes"] == {}
        order = {"symbol": "INFY", "quantity": 1, "side": "BUY", "request_id": str(uuid4())}
        assert client.post("/api/orders", json=order).status_code == 409
        before = len(calls)
        assert client.get("/api/upstox/data/funds-margin").status_code == 403
        assert len(calls) == before
        assert client.put("/api/upstox/settings", headers={"origin": "https://example.org"},
                          json={"token": EXAMPLE_SECRET}).status_code == 403
        invalid = client.put("/api/upstox/settings", json={"token": EXAMPLE_SECRET, "bad": EXAMPLE_SECRET})
        assert invalid.status_code == 422 and EXAMPLE_SECRET not in invalid.text
        response = client.put("/api/upstox/settings", json={"token": EXAMPLE_SECRET, "auth_type": "analytics"})
        assert response.status_code == 200 and EXAMPLE_SECRET not in response.text
        tested = client.post("/api/upstox/test").json()
        assert tested["ok"] is True
        server.market.last_test = None
        assert client.get("/api/upstox/status").json()["last_test"] == tested["checked_at"]
        deadline = monotonic() + 3
        while monotonic() < deadline and not client.get("/api/upstox/status").json()["tick_count"]:
            sleep(.025)
        assert INDEX_KEYS["NIFTY 50"] in subscribed
        assert client.get("/api/upstox/status").json()["tick_count"] == 1
        assert "No active authorization" in client.post("/api/orders", json=order).json()["detail"]
        authorize(database, SessionSettings(mode="paper", symbols=["INFY"], manual_buy=True), int(time()) + 3600)
        blocked = client.post("/api/orders", json={**order, "request_id": str(uuid4())})
        assert blocked.status_code == 422 and "checklist" in blocked.json()["detail"]
        seed_pass(database, "INFY")
        execute(database, "INFY", "BUY", 1, 100)
        assert "disabled" in client.post("/api/orders", json={**order, "side": "SELL", "request_id": str(uuid4())}).json()["detail"]
        bars = client.get("/api/candles/INFY?interval=5m&start=2026-12-04&end=2026-12-04").json()
        assert bars["source"] == "HISTORICAL"
        assert [row["close"] for row in bars["candles"]] == [99, 101]
        assert client.post("/api/upstox/connection/disconnect").json()["websocket"] == "DISCONNECTED"
        saved = client.get("/api/dashboard").json()
        assert saved["quotes"] == {} and saved["positions"][0]["mark"] is None
        assert saved["equity"] is None
        assert EXAMPLE_SECRET.encode() not in (tmp_path / "nexus.db").read_bytes()


def test_consensus_and_blocking_objection():
    good = Review(decision="APPROVE", evidence=["market"], rationale="Observed", limitations="Limited", objections=[])
    reviews = {role: good for role in ROLES}
    assert unanimous(reviews)
    assert not unanimous({**reviews, "News": None})
    assert not unanimous({**reviews, "News": good.model_copy(update={"decision": "REJECT"})})
    assert not unanimous({**reviews, "News": good.model_copy(update={"objections": ["Unverified"]})})


def test_missing_news_runs_other_specialists_and_cannot_approve_entry(tmp_path, monkeypatch):
    from backend.lifecycle import active_session, enqueue

    store = Store(tmp_path / "partial.db")
    session = authorize(store, SessionSettings(), int(time()) + 3600)
    stock = {"symbol": "INFY", "price": 100, "momentum_score": 92}
    task = enqueue(store, active_session(store), stock)
    engine = Engine(UpstoxMarket(), Providers(), discovery=object())
    invoked = []

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "evidence": {"market": {"source": "fixture"}, "fundamental": {"source": "fixture"}},
                "issues": {"news": "No verified instrument articles in the past 72 hours"}}

    async def review(_store, role, *_):
        invoked.append(role)
        return Review(decision="APPROVE", evidence=["market"], rationale="Fixture", limitations="Fixture", objections=[]), 1, None

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine, "review", review)
    result = asyncio.run(engine.candidate(store, EngineConfig(), stock, task, session_id=session))
    assert set(invoked) == set(ROLES) - {"News"}
    assert result["action"] == "INCOMPLETE"
    news = next(row for row in result["reports"] if row["agent"] == "News")
    assert news["verdict"] == "INCOMPLETE" and "past 72 hours" in news["rationale"]
    with store.connect() as conn:
        assert conn.execute("SELECT reason FROM opportunity_records WHERE id=?", (task,)).fetchone()[0] == "Missing recent verified news"
    assert not store.orders()


def test_evidence_excludes_partial_live_candles_and_keeps_real_ratios(tmp_path, monkeypatch):
    from backend import engine as engine_module

    store = Store(tmp_path / "evidence.db")
    stamp = 1796626800
    monkeypatch.setattr(engine_module, "time", lambda: stamp)
    feed = UpstoxMarket()
    monkeypatch.setattr(feed, "symbol_key", lambda *_: "NSE_EQ|INE009A01021")
    bars = [{"time": stamp - 300 * step, "close": 100 + step, "volume": 10000} for step in range(8, 0, -1)]
    bars.append({"time": stamp, "close": 10000, "volume": 1000000})
    monkeypatch.setattr(feed, "candles", lambda *_: bars)
    def get(_config, path, _params=None):
        if path.endswith("/key-ratios"):
            return [{"name": "P/E", "company_value": "18.2"}]
        if path.endswith("/news"):
            return {"NSE_EQ|INE009A01021": [{"heading": "Published item", "article_link": "https://example.com/filing",
                                             "published_time": str((stamp - 3600) * 1000)}]}
        return {}
    monkeypatch.setattr(feed, "get", get)
    evidence = asyncio.run(Engine(feed, Providers()).evidence(store, {"symbol": "INFY", "price": 101}))["evidence"]
    assert evidence["market"]["bars"][-1]["close"] == 101
    assert evidence["market"]["indicators"]["completed_bars"] == 8
    assert evidence["fundamental"]["ratios"][0]["company_value"] == 18.2
    assert "news" in evidence


def test_shortlist_worker_keeps_scanning_during_slow_research(tmp_path, monkeypatch):
    from itertools import count
    from backend import engine as engine_module

    store = Store(tmp_path / "scheduler.db")
    authorize(store, SessionSettings(mode="monitor"), int(time()) + 3600)
    save_engine(store, EngineConfig(scan_seconds=15, shortlist=1))
    feed = UpstoxMarket()
    engine = Engine(feed, Providers())
    reviews = []
    passes = []
    ticks = count(0, 20)
    monkeypatch.setattr(engine_module, "monotonic", lambda: next(ticks))

    async def run():
        shutdown = asyncio.Event()
        continued = asyncio.Event()
        waiting = asyncio.Event()

        def scan():
            passes.append(True)
            if waiting.is_set():
                continued.set()
            return [{"symbol": "INFY", "price": 100, "source": "LIVE", "momentum_score": 95}]

        async def slow(*args, **kwargs):
            reviews.append(True)
            waiting.set()
            await asyncio.Future()

        monkeypatch.setattr(feed, "scanner", scan)
        monkeypatch.setattr(engine, "candidate", slow)
        worker = asyncio.create_task(engine.scanner(store, shutdown))
        try:
            await asyncio.wait_for(continued.wait(), 6)
            assert len(passes) >= 2 and reviews == [True] and not engine.review_job.done()
        finally:
            shutdown.set()
            await worker
    asyncio.run(run())


def test_agent_fails_closed_on_timeout_unavailable_and_invalid_output(tmp_path):
    database = Store(str(tmp_path / "agents.db"))

    current = {"mode": None}

    class Models:
        async def complete(self, _store, _provider, *args):
            if current["mode"] == "timeout":
                await asyncio.sleep(1)
            if current["mode"] == "unavailable":
                raise ProviderError("Provider unavailable")
            return "invalid JSON"

    engine = Engine(UpstoxMarket(), Models())
    evidence = {"symbol": "INFY", "evidence": {"news": {}}}

    async def scenario():
        # Task A3 requires a router for cloud inference; exercise timeout/error/invalid via local provider.
        for name, expected in [("timeout", "deadline"), ("unavailable", "unavailable"), ("invalid", "structured")]:
            current["mode"] = name
            report, _, error = await engine.review(database, "News", "ollama", evidence, .01)
            assert report is None and expected in error

    asyncio.run(scenario())


def test_automatic_paper_entry_duplicate_and_protective_exit_while_paused(tmp_path, monkeypatch):
    database = Store(str(tmp_path / "engine.db"))
    from backend.strategy_book import authorize as authorize_strategy
    authorize_strategy(database, "intraday")  # decision 1: autonomous entries need the strategy authorized
    config = EngineConfig(running=True, entries_paused=False, mode="paper")
    save_engine(database, config)
    provider = Providers()
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, provider)

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "evidence": {
            "market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]}, "fundamental": {}, "news": {},
        }, "investor_analysis": {"earnings": {"data_state": "FRESH", "age_days": 40, "reporting_period_end": "2026-09-30"},
                                 "red_flags": []}}

    async def review(_store, role, *_):
        key = {"News": "news", "Fundamental Research": "fundamental"}.get(role, "market")
        return Review(decision="APPROVE", evidence=[key], rationale="Test", limitations="Test", objections=[]), 1, None

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine, "review", review)
    candidate = {"symbol": "INFY", "price": 100, "momentum_score": 90}
    proposal = str(uuid4())
    session = authorize(database, SessionSettings(mode="paper"), int(time()) + 7200)

    async def scenario():
        await engine.candidate(database, config, candidate, proposal, session_id=session)
        await engine.candidate(database, config, candidate, proposal, session_id=session)

    asyncio.run(scenario())
    assert [row["side"] for row in database.orders()] == ["BUY"]
    save_engine(database, config.model_copy(update={"entries_paused": True, "running": False}))
    transition(database, session, "pause")
    database.set_setting("emergency_stop", "true")
    feed.accept_frame(packet(price=97), {EQUITY_KEY: "INFY"})
    feed.connection = "DISCONNECTED"
    engine.protect(database)
    assert len(database.positions()) == 1
    feed.connection = "CONNECTED"
    engine.protect(database)
    assert [row["side"] for row in database.orders()] == ["SELL", "BUY"]
    assert database.positions() == []


def test_persisted_budget_prevents_overspend(tmp_path):
    database = Store(str(tmp_path / "usage.db"))
    provider = Providers()
    config = ProviderConfig(daily_tokens=1000)
    provider.reserve(database, "ollama", config, 900)
    with pytest.raises(ProviderError, match="budget"):
        provider.reserve(database, "ollama", config, 101)


@pytest.mark.parametrize("name,path", [("openai", "/v1/chat/completions"), ("anthropic", "/v1/messages")])
def test_model_transport_uses_role_input_and_separate_auth(tmp_path, monkeypatch, name, path):
    database = Store(str(tmp_path / "provider.db"))
    config = ProviderConfig(enabled=True, model="tested-model", input_usd_per_million=1)
    database.set_setting("ai_provider:" + name, config.model_dump_json())

    async def respond(request):
        assert request.url.path == path
        assert request.method == "POST"
        body = json.loads(request.content)
        assert body["model"] == "role-model"
        assert EXAMPLE_SECRET not in request.content.decode()
        if name == "anthropic":
            assert request.headers["x-api-key"] == EXAMPLE_SECRET
            return httpx2.Response(200, json={"content": [{"type": "text", "text": "{}"}],
                                            "usage": {"input_tokens": 400, "output_tokens": 25}})
        assert request.headers["authorization"] == "Bearer " + EXAMPLE_SECRET
        assert body["max_completion_tokens"] == 400
        return httpx2.Response(200, json={"choices": [{"message": {"content": "{}"}}],
                                        "usage": {"prompt_tokens": 400, "completion_tokens": 25}})

    provider = Providers(transport=httpx2.MockTransport(respond))
    monkeypatch.setattr(provider, "headers", lambda selected: {"x-api-key": EXAMPLE_SECRET} if selected == "anthropic"
                        else {"Authorization": "Bearer " + EXAMPLE_SECRET})
    result = asyncio.run(provider.complete(database, name, "Analyse evidence", {"evidence": {}}, model="role-model"))
    assert result == "{}"
    assert provider.usage(database, name)["daily_tokens"] == 425
    assert provider.usage(database, name)["estimated_monthly_usd"] == .0004


def test_status_reports_catalog_exchange_breakdown(tmp_path):
    nse_rows = [
        {"segment": "NSE_EQ", "instrument_type": "EQ", "trading_symbol": "INFY", "instrument_key": EQUITY_KEY},
    ]
    bse_rows = [
        {"segment": "BSE_EQ", "instrument_type": "A", "trading_symbol": "TCS", "instrument_key": "BSE_EQ|INE467B01029"},
        {"segment": "BSE_EQ", "instrument_type": "A", "trading_symbol": "WIPRO", "instrument_key": "BSE_EQ|INE075A01022"},
    ]

    def fetch(url, params=None, token=None):
        if url.endswith("NSE.json.gz"):
            return json.dumps(nse_rows).encode()
        if url.endswith("BSE.json.gz"):
            return json.dumps(bse_rows).encode()
        if url.endswith("suspended-instrument.json.gz"):
            return b"[]"
        raise AssertionError(f"unexpected URL: {url}")

    market = UpstoxMarket(token_store=WindowsTokenStore(tmp_path / "market.dpapi"), fetch=fetch)
    settings = MarketSettings(exchange="NSE")
    market.instrument_catalog(settings)
    nse_status = market.status(settings)
    assert nse_status["catalog_size"] == 1
    assert nse_status["catalog_exchanges"] == ["NSE"]
    assert nse_status["catalog_by_exchange"] == {"NSE": 1}

    market.instrument_catalog(settings, all_exchanges=True)
    merged_status = market.status(settings)
    assert merged_status["catalog_size"] == 3
    assert merged_status["catalog_exchanges"] == ["BSE", "NSE"]
    assert merged_status["catalog_by_exchange"] == {"BSE": 2, "NSE": 1}


def test_chart_data_keeps_multiple_daily_bars_on_default_period(tmp_path, monkeypatch):
    market = UpstoxMarket(token_store=WindowsTokenStore(tmp_path / "market.dpapi"))
    sample = [
        {"time": 1796269500, "open": 100, "high": 102, "low": 99, "close": 101, "volume": 100},
        {"time": 1796355900, "open": 101, "high": 103, "low": 100, "close": 102, "volume": 120},
    ]
    monkeypatch.setattr(market, "candles", lambda *a, **k: sample)
    source, resolution, bars = market.chart_data(Store(str(tmp_path / "c.db")), MarketSettings(), "INFY", "1d")
    assert source == "HISTORICAL" and resolution == "1d" and len(bars) == 2

    intraday = [
        {"time": 1796269500, "open": 100, "high": 101, "low": 99, "close": 100.5, "volume": 50},
        {"time": 1796355900, "open": 101, "high": 102, "low": 100, "close": 101.5, "volume": 60},
    ]
    monkeypatch.setattr(market, "candles", lambda *a, **k: intraday)
    _, _, intra_bars = market.chart_data(Store(str(tmp_path / "c.db")), MarketSettings(), "INFY", "5m")
    # Default 5m/1D without live intraday returns historical fallback or intraday directly; ensure explicit non-empty works.
    assert len(intra_bars) == 2
