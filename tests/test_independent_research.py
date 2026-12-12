from uuid import uuid4
import asyncio
from datetime import datetime, timedelta
import json
from threading import RLock
from time import time

from fastapi.testclient import TestClient
import httpx2
import pytest

from backend import app as server, research, research_state
from backend.ai_providers import ProviderConfig, ProviderError, Providers
from backend.ai_router import AIRouter, RouterSettings
from backend.core import Store
from backend.engine import Engine
from backend.lifecycle import IST, authorize, active_session, SessionSettings, transition, finish_session
from backend.research import ResearchService, market_phase
from backend.research_state import ResearchSettings, begin, control, recover_research


class ClosedMarket:
    catalog = {"INFY": {"instrument_key": "NSE_EQ|INE009A01021", "name": "Infosys"},
               "BSE:INFY": {"instrument_key": "BSE_EQ|INE009A01021", "name": "Infosys"}}
    connection = "DISCONNECTED"

    def __init__(self, reference):
        self.reference = reference
        self.requests = []

    def token(self, settings):
        assert settings.enabled
        return "fixture-only"

    def instrument_catalog(self, settings, *, all_exchanges=False):
        assert all_exchanges
        return self.catalog

    def symbol_key(self, settings, symbol):
        return self.catalog[symbol]["instrument_key"]

    def get(self, settings, path, params=None):
        assert settings.enabled
        if "timings" in path:
            return []
        if "key-ratios" in path:
            return [{"name": "P/E", "company_value": "18.5"}]
        raise AssertionError(path)

    def candles(self, settings, symbol, interval, start, end, *, store):
        assert settings.enabled and interval == "1d"
        self.requests.append((symbol, start, end))
        if symbol in {"NIFTY 50", "SENSEX"}:
            dates = [self.reference]
        else:
            assert end == self.reference.date()
            dates = [self.reference - timedelta(days=i) for i in range(30, -1, -1)]
        return [{"time": int(stamp.timestamp()), "open": 100+index, "high": 103+index, "low": 98+index,
                 "close": 100+index, "volume": 50000} for index, stamp in enumerate(dates)]

    def quote_snapshot(self):
        return {}, "DISCONNECTED"


class Analyst:
    active = {}
    router = None

    async def evidence(self, store, row, *, historical):
        return {"evidence": {"market": historical, "fundamental": {"source": "Verified test statements"},
                             "news": {"articles": [{"title": "Public company results", "ref": "https://example.org/public-results"}]}},
                "issuer": "INE009A01021"}


@pytest.mark.parametrize("day,reference", [(datetime(2026, 12, 6, 14, tzinfo=IST), datetime(2026, 12, 4, tzinfo=IST)),
                                          (datetime(2026, 1, 26, 13, tzinfo=IST), datetime(2026, 1, 23, tzinfo=IST))])
def test_weekend_and_weekday_holiday_use_completed_market_candles(tmp_path, monkeypatch, day, reference):
    store = Store(tmp_path / "research.db")
    timestamp = day.timestamp()
    monkeypatch.setattr(research, "time", lambda: timestamp)
    monkeypatch.setattr(research_state, "time", lambda: timestamp)
    service = ResearchService(ClosedMarket(reference), Analyst())
    identifier = begin(store, ResearchSettings(mode="historical_screen", ai_calls=0))
    assert service.status(store, identifier)["review_status"].startswith("Skipped by session settings")

    async def run():
        for _ in range(8):
            with store.connect() as conn:
                active = research_state.current_research(conn)
            if not active:
                return
            await service.step(store, dict(active))

    asyncio.run(run())
    view = service.status(store, identifier)
    assert view["run"]["state"] == "COMPLETED"
    assert view["counts"]["scanned"] == view["counts"]["eligible"] == 2
    assert view["counts"]["analysed"] == 2
    assert view["run"]["calendar"]["NSE"]["phase"] == "WEEKEND_HOLIDAY"
    assert view["leaders"][0]["metrics"]["session_date"] == reference.date().isoformat()
    assert view["leaders"][0]["metrics"].get("live_observation") is None
    assert len(view["leaders"]) == 2
    assert active_session(store) is None and store.positions() == [] and store.orders() == []
    persisted = Store(store.path)
    service = ResearchService(ClosedMarket(reference), Analyst())
    warm = begin(persisted, ResearchSettings(mode="historical_screen", ai_calls=0))
    asyncio.run(run())
    assert service.status(persisted, warm)["counts"]["cache_hits"] == 2
    assert [call[0] for call in service.market.requests] == ["SENSEX", "NIFTY 50"]
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "market", service.market)
    response = TestClient(server.app, base_url="http://localhost").post("/api/orders", json={"symbol": "INFY", "side": "BUY", "quantity": 1, "request_id": str(uuid4())})
    assert response.status_code == 409
    assert Store(store.path).orders() == []


def test_independent_research_controls_survive_trading_end_and_restart(tmp_path):
    store = Store(tmp_path / "research.db")
    trading = authorize(store, SessionSettings(), int(time()) + 7200)
    running = begin(store, ResearchSettings(mode="individual", symbols=["INFY"], minutes=30))
    transition(store, trading, "end")
    assert finish_session(store) == trading
    with store.connect() as conn:
        assert research_state.current_research(conn)["id"] == running
    control(store, running, "pause")
    with store.connect() as conn:
        assert research_state.current_research(conn)["state"] == "PAUSED"
    control(store, running, "resume")
    recover_research(Store(store.path))
    with store.connect() as conn:
        assert research_state.current_research(conn) is None
        assert conn.execute("SELECT state FROM research_runs WHERE id=?", (running,)).fetchone()[0] == "INTERRUPTED"
    control(Store(store.path), running, "resume")
    with store.connect() as conn:
        assert research_state.current_research(conn)["id"] == running
    control(store, running, "stop")
    with pytest.raises(ValueError, match="already ended"):
        control(store, running, "resume")


def test_focused_job_can_run_and_cancel_during_broad_screen(tmp_path):
    store = Store(tmp_path / "research.db")
    service = ResearchService(None, Analyst())
    broad = begin(store, ResearchSettings(mode="historical_screen", ai_calls=0))
    focus_settings = ResearchSettings(mode="individual", symbols=["INFY"], ai_calls=0)
    focused = begin(store, focus_settings)
    assert begin(store, focus_settings) == focused
    queued = begin(store, ResearchSettings(mode="individual", symbols=["TCS"], ai_calls=0))
    assert service.status(store, queued)["run"]["state"] == "QUEUED"
    assert service.status(store, broad)["jobs"] == {"QUEUED": 1, "RUNNING": 2}

    async def run():
        gate = asyncio.Event()
        starts = {identifier: asyncio.Event() for identifier in (broad, focused, queued)}
        cancelled = set()

        async def blocked_step(_store, row):
            identifier = row["id"]
            starts[identifier].set()
            try:
                await gate.wait()
            except asyncio.CancelledError:
                cancelled.add(identifier)
                raise

        service.step = blocked_step
        shutdown = asyncio.Event()
        worker = asyncio.create_task(service.worker(store, shutdown))
        try:
            await asyncio.wait_for(asyncio.gather(starts[broad].wait(), starts[focused].wait()), 4)
            assert not starts[queued].is_set()
            control(store, focused, "stop")
            service.wake.set()
            await asyncio.wait_for(starts[queued].wait(), 4)
            assert focused in cancelled
            assert broad not in cancelled
            assert service.status(store, broad)["run"]["state"] == "RUNNING"
            assert service.status(store, focused)["run"]["state"] == "STOPPED"
            assert service.status(store, queued)["run"]["state"] == "RUNNING"
        finally:
            shutdown.set()
            service.wake.set()
            await asyncio.wait_for(worker, 4)

    asyncio.run(run())
    recovered = Store(store.path)
    recover_research(recovered)
    assert service.status(recovered, broad)["run"]["state"] == "INTERRUPTED"
    assert service.status(recovered, queued)["run"]["state"] == "INTERRUPTED"
    assert recovered.orders() == []


@pytest.mark.parametrize("configure_local,missing_news,outcome,expected_reviews", [
    (True, False, "COMPLETE", 5), (True, True, "PARTIAL", 4), (False, False, "FAILED", 0),
])
def test_real_research_pipeline_counts_validated_outcomes_not_attempts(tmp_path, configure_local, missing_news, outcome, expected_reviews):
    store = Store(tmp_path / "research.db")
    sent = []

    def inference(request):
        assert request.url.host in {"127.0.0.1", "localhost"}
        if request.method == "GET":
            return httpx2.Response(200, json={"models": [{"name": "research-local", "size": 8192}]})
        assert request.url.path == "/api/chat"
        body = json.loads(request.content)
        bundle = json.loads(body["messages"][1]["content"])
        sent.append(bundle["symbol"])
        reply = {"decision": "HOLD", "evidence": [next(iter(bundle["evidence"]))], "rationale": "Fixture evidence evaluated.",
                 "limitations": "Controlled test.", "objections": []}
        return httpx2.Response(200, json={"message": {"content": json.dumps(reply)}, "prompt_eval_count": 10, "eval_count": 5})

    providers = Providers(httpx2.MockTransport(inference))
    router = AIRouter(providers)
    if configure_local:
        store.set_setting("ai_provider:ollama", ProviderConfig(enabled=True, model="research-local").model_dump_json())
        store.set_setting("ai_router", RouterSettings(profiles=[{"provider": "ollama", "model": "research-local", "tier": "free",
                                                                "complex": True}]).model_dump_json())
    reference = datetime(2026, 12, 4, tzinfo=IST)
    market = ClosedMarket(reference)
    engine = Engine(market, providers, router)

    async def evidence(_store, row, *, historical):
        items = {"market": historical, "fundamental": {"source": "Controlled disclosure"}}
        if not missing_news:
            items["news"] = {"articles": []}
        return {"symbol": row["symbol"], "evidence": items}

    engine.evidence = evidence
    service = ResearchService(market, engine)
    identifier = begin(store, ResearchSettings(mode="individual", symbols=["INFY"]))
    with store.connect() as conn:
        conn.execute("""INSERT INTO historical_screen(run_id,symbol,instrument_key,name,state,score,metrics)
                     VALUES(?,'INFY','NSE_EQ|INE009A01021','Infosys','RANKED',60,'{"close":100,"session_date":"2026-12-04"}')""", (identifier,))
        row = conn.execute("SELECT * FROM research_runs WHERE id=?", (identifier,)).fetchone()
        item = conn.execute("SELECT * FROM historical_screen WHERE run_id=?", (identifier,)).fetchone()
    asyncio.run(service.analyse(store, row, item))
    report = service.status(store, identifier)
    assert report["leaders"][0]["review_state"] == outcome
    assert report["counts"]["validated_reviews"] == expected_reviews
    assert report["counts"]["ai_complete"] == int(outcome == "COMPLETE")
    assert report["counts"]["ai_failed"] == int(outcome == "FAILED")
    assert report["counts"]["risk_approved"] == 0
    assert sum(item["dispatched"] for item in report["usage"]) == len(sent) == expected_reviews
    assert sum(item["responses"] for item in report["usage"]) == expected_reviews
    if not configure_local:
        with store.connect() as conn:
            reasons = conn.execute("SELECT reports FROM historical_findings WHERE run_id=?", (identifier,)).fetchone()[0]
        assert "No model profiles are registered" in reasons and "Ollama or loopback-compatible model" in reasons
    assert store.orders() == []


def test_market_phases_use_exchange_timings_not_week_number():
    start = datetime(2026, 11, 8, 18, tzinfo=IST).timestamp()
    periods = [{"exchange": "NSE", "start_time": int(start * 1000), "end_time": int((start + 3600) * 1000)}]
    assert market_phase(periods, "NSE", start-1) == ("PRE_MARKET", False)
    assert market_phase(periods, "NSE", start+1) == ("LIVE", False)
    assert market_phase(periods, "NSE", start+3601) == ("AFTER_MARKET", True)
    assert market_phase(periods, "BSE", start+1) == ("WEEKEND_HOLIDAY", False)


def test_existing_router_inferences_use_independent_research_budget(tmp_path, monkeypatch):
    store = Store(tmp_path / "research.db")
    intent = begin(store, ResearchSettings(ai_calls=1))
    config = ProviderConfig(enabled=True, free_tier_confirmed=True, model="gemini-fixture")
    store.set_setting("ai_provider:gemini", config.model_dump_json())
    store.set_setting("ai_router", RouterSettings(profiles=[{"provider": "gemini", "model": "gemini-fixture", "tier": "free"}]).model_dump_json())
    transmitted = []

    def request(req):
        transmitted.append(json.loads(req.content)["model"])
        return httpx2.Response(200, json={"choices": [{"message": {"content": '{"findings":"historical"}'}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    providers = Providers(httpx2.MockTransport(request))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers)

    async def run():
        answer, _ = await router.complete(store, "Momentum", "Review", {"symbol": "INFY"}, json.loads, research_id=intent)
        assert answer["findings"] == "historical"
        with pytest.raises(ProviderError, match="budget"):
            await router.complete(store, "Momentum", "Review", {"symbol": "INFY"}, json.loads, research_id=intent)
        control(store, intent, "pause")
        with pytest.raises(ProviderError, match="No active research request window"):
            await router.complete(store, "Momentum", "Review", {"symbol": "INFY"}, json.loads, research_id=intent)

    asyncio.run(run())
    assert transmitted == ["gemini-fixture"]
    with store.connect() as conn:
        measured = conn.execute("SELECT input_tokens,output_tokens FROM research_ai_requests WHERE session_id=?", (intent,)).fetchone()
        assert tuple(measured) == (10, 5)
        assert not conn.execute("SELECT 1 FROM trading_sessions").fetchone()


def test_reopening_revalidates_read_only_and_preserves_order_authorization(tmp_path):
    store = Store(tmp_path / "research.db")
    identifier = begin(store, ResearchSettings(ai_calls=0))
    with store.connect() as conn:
        conn.execute("""INSERT INTO historical_screen(run_id,symbol,instrument_key,name,score,metrics)
                        VALUES(?, 'INFY', 'NSE_EQ|INE009A01021', 'Infosys', 61, '{"close":100}')""", (identifier,))
        conn.execute("""INSERT INTO historical_findings(run_id,symbol,started,completed,state,reopen_state)
                        VALUES(?,'INFY',unixepoch()-20,unixepoch()-10,'COMPLETE','PENDING')""", (identifier,))

    class OpeningMarket:
        connection = "CONNECTED"
        lock = RLock()
        segments = {"NSE_EQ": "NORMAL_OPEN"}

        def get(self, settings, endpoint, params):
            assert endpoint == "/v3/market-quote/quotes"
            return {"fixture": {"instrument_token": "NSE_EQ|INE009A01021", "last_price": 101,
                                "prev_close_price": 100, "last_trade_time": int(time() * 1000), "volume": 30000,
                                "lower_circuit_limit": 91, "upper_circuit_limit": 110,
                                "depth": {"buy": [{"price": 100.95, "quantity": 10}],
                                          "sell": [{"price": 101.05, "quantity": 11}]}}}

    class Evidence:
        async def evidence(self, store, row):
            assert row["price"] == 101
            return {"evidence": {"market": {}, "news": {"checked": True}, "fundamental": {"checked": True}}}

    asyncio.run(ResearchService(OpeningMarket(), Evidence()).recheck(store))
    with store.connect() as conn:
        checked = conn.execute("SELECT reopen_state,reopen_reason FROM historical_findings").fetchone()
        assert checked["reopen_state"] == "FRESH_REVIEW_REQUIRED"
        assert "Independent trading approval" in checked["reopen_reason"]
    assert store.orders() == [] and active_session(store) is None


def test_research_paid_candidates_require_router_permission_and_explicit_caps(tmp_path, monkeypatch):
    store = Store(tmp_path / "research.db")
    identifier = begin(store, ResearchSettings(ai_calls=3, ai_paid_usd=1, ai_daily_usd=1, ai_monthly_usd=1))
    store.set_setting("ai_provider:openai", ProviderConfig(enabled=True, model="paid-fixture").model_dump_json())
    profile = {"provider": "openai", "model": "paid-fixture", "tier": "paid", "input_rate": 1, "output_rate": 1}
    transmitted = []

    def request(req):
        transmitted.append(True)
        return httpx2.Response(200, json={"choices": [{"message": {"content": '{"analysis":"complete"}'}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    providers = Providers(httpx2.MockTransport(request))
    monkeypatch.setattr(providers, "headers", lambda _: {})
    router = AIRouter(providers)

    async def run():
        for config in [RouterSettings(profiles=[profile], paid_authorized=True), RouterSettings(profiles=[profile], mode="balanced")]:
            store.set_setting("ai_router", config.model_dump_json())
            with pytest.raises(ProviderError, match="No eligible model"):
                await router.complete(store, "Momentum", "Review", {"symbol": "INFY"}, json.loads, research_id=identifier)
        store.set_setting("ai_router", RouterSettings(profiles=[profile], mode="balanced", paid_authorized=True).model_dump_json())
        result, _ = await router.complete(store, "Momentum", "Review", {"symbol": "INFY"}, json.loads, research_id=identifier)
        assert result["analysis"] == "complete"

    asyncio.run(run())
    assert len(transmitted) == 1
    with store.connect() as conn:
        assert conn.execute("SELECT estimated_microusd FROM research_ai_requests").fetchone()[0] == 15


def test_workers_clear_wake_before_scanning():
    import inspect
    from backend.buddy import Buddy
    from backend.research import ResearchService
    for cls in (Buddy, ResearchService):
        src = inspect.getsource(cls.worker)
        assert src.count("self.wake.clear()") == 1
        assert src.index("self.wake.clear()") < src.index("wake.wait()")


def test_emergency_stop_blocks_research_start_and_dispatch(tmp_path, monkeypatch):
    """Handover verification: manual research must not dispatch AI while Emergency Stop is engaged."""
    store = Store(tmp_path / "estop.db")
    with store.connect() as conn:
        conn.execute("UPDATE settings SET value='true' WHERE key='emergency_stop'")
    monkeypatch.setattr(server, "store", store)
    response = TestClient(server.app, base_url="http://localhost").post("/api/research/sessions", json={})
    assert response.status_code == 409 and "Emergency stop" in response.json()["detail"]
    service = object.__new__(ResearchService)
    service.activities = {}
    asyncio.run(service.step(store, {"id": "r1", "calendar": None}))  # returns before any initialize or AI dispatch
    assert service.activities["r1"]["kind"].startswith("Held: Emergency Stop")
