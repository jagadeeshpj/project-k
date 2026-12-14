import asyncio
import json
from time import time

from fastapi.testclient import TestClient
import pytest

from backend import app as server
from backend.activity import NotificationSettings, deliver_one, messages, publish
from backend.activity_routes import session_report
from backend.backtest import Candle
from tests.gate_helpers import seed_pass
from backend.core import Store, execute
from backend.external_evidence import cloud_bundle
from backend.lifecycle import SessionSettings, active_session, authorize, claim, enqueue, finish_session, transition
from backend.market_intelligence import MarketDiscovery, rank_quote, scan_view
from backend.recovery import backup, restore_isolated
from backend.upstox import MarketError, MarketSettings, UpstoxMarket
from backend.walkforward import WalkForwardRequest, estimated_delivery_charges, walk_forward


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "paper.db")


def test_additive_migration_preserves_ledger_and_verified_v1_restore(store):
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 100)
    with store.connect() as conn:
        conn.execute("PRAGMA user_version=1")
        conn.execute("DROP TABLE workstation_events")
    sealed = backup(store.path)
    before = store.orders()[0]
    reopened = Store(store.path)
    assert reopened.orders()[0] == before
    assert reopened.setting("cash") == store.setting("cash")
    with reopened.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 17
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
    isolated = Store(restore_isolated(store.path, sealed["name"]))
    assert isolated.orders()[0] == before


def test_actual_batch_counts_filters_pacing_inputs_and_rank(store):
    identifier = authorize(store, SessionSettings(), int(time()) + 7200)
    calls = []

    class Exchange:
        def instrument_catalog(self, settings, *, all_exchanges):
            assert all_exchanges
            return {("BSE:" if n % 2 else "") + f"EQ{n}": {"instrument_key": f"{'BSE' if n % 2 else 'NSE'}_EQ|{n}"} for n in range(14)}

        def get(self, settings, path, params):
            assert path == "/v3/market-quote/quotes"
            keys = params["instrument_key"].split(",")
            calls.append(keys)
            return {key: {"instrument_token": key, "last_price": 100, "last_trade_time": str(int(time() * 1000)),
                          "prev_close_price": 95 if key.endswith("|13") else 98, "lower_circuit_limit": 90,
                          "upper_circuit_limit": 110, "volume": 1000 if key.endswith("|1") else 10000,
                          "depth": {"buy": [{"price": 99.9, "quantity": 100}], "sell": [{"price": 100.1, "quantity": 100}]}}
                    for key in keys if not key.endswith("|0")}

    market = MarketDiscovery(Exchange())
    policy = MarketSettings(scan_batch_size=10)

    async def perform():
        for _ in range(2):
            await market.perform(store, active_session(store), policy)

    asyncio.run(perform())
    with store.connect() as conn:
        view = scan_view(conn, identifier)
    assert [len(batch) for batch in calls] == [10, 4]
    assert view["eligible"] == view["attempted"] == 14
    assert view["scanned"] == 13 and view["coverage"] == 92.9
    assert view["filters"] == {"Quote unavailable": 1, "Recorded turnover below ₹500,000": 1}
    assert market.candidates(store, identifier)[0]["symbol"] == "BSE:EQ13"
    assert any(event["metadata"].get("scanned") == 13 for event in messages(store)["events"])


def test_rotation_sends_unsubscribe_then_subscribe_for_actual_priority():
    class Feed(UpstoxMarket):
        def master(self, exchange):
            return [{"instrument_key": f"{exchange}_EQ|{index}", "trading_symbol": f"EQ{index}", "segment": exchange + "_EQ",
                     "instrument_type": "EQ"} for index in range(10)]

    calls = []

    class Socket:
        async def send(self, message):
            calls.append(json.loads(message))

    async def rotate():
        market = Feed()
        config = MarketSettings(universe_limit=5)
        reverse = {key: symbol for symbol, key in market.keys(config).items()}
        market.subscribed = set(reverse.values())
        market.prioritize(["EQ9", "BSE:EQ8"])
        task = asyncio.create_task(market.rotate_socket(Socket(), reverse, config))
        await asyncio.sleep(.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert {"EQ9", "BSE:EQ8"} <= market.subscribed
        assert market.subscription_count == 9

    asyncio.run(rotate())
    assert [notice["method"] for notice in calls] == ["unsub", "sub"]


def test_catalog_handles_bse_groups_and_suspensions(monkeypatch):
    market = UpstoxMarket()
    nse = [{"instrument_key": "NSE_EQ|N1", "trading_symbol": "N1", "instrument_type": "EQ", "segment": "NSE_EQ"}]
    bse = [{"instrument_key": f"BSE_EQ|{group}", "trading_symbol": f"S{group}", "instrument_type": group, "segment": "BSE_EQ"}
           for group in ("A", "B", "XT", "F", "X")]
    suspended = [{"instrument_key": "BSE_EQ|X", "instrument_type": "X"},
                 {"instrument_key": "NSE_EQ|N1", "instrument_type": "AF", "exchange_token": "500"}]
    monkeypatch.setattr(market, "master", lambda exchange: {"NSE": nse, "BSE": bse, "SUSPENDED": suspended}[exchange])
    catalog = market.instrument_catalog(MarketSettings(), all_exchanges=True)
    assert set(catalog) == {"N1", "BSE:SA", "BSE:SB", "BSE:SXT"}
    assert catalog["BSE:SA"]["autonomous_eligible"]
    assert not catalog["BSE:SXT"]["autonomous_eligible"]


def test_expired_duplicate_proposal_and_paper_events_match_ledger(store):
    session = authorize(store, SessionSettings(mode="paper"), int(time()) + 7200)
    enqueue(store, active_session(store), {"symbol": "INFY", "price": 100})
    task = claim(store, session)
    with store.connect() as conn:
        conn.execute("UPDATE research_tasks SET expires=unixepoch()-1 WHERE id=?", (task["id"],))
    with pytest.raises(ValueError, match="expired"):
        execute(store, "INFY", "BUY", 1, 100, task["id"], issuer="INE000TEST01", managed=(90, 120), session_id=session)
    assert not any(event["type"] == "PAPER_ORDER_FILLED" for event in messages(store)["events"])
    seed_pass(store, "INFY")
    order = execute(store, "INFY", "BUY", 1, 100, request_id="fill-id")
    assert execute(store, "INFY", "BUY", 1, 100, request_id="fill-id") == order
    execute(store, "INFY", "SELL", 1, 104)
    transition(store, session, "end")
    finish_session(store)
    history = messages(Store(store.path))["events"]
    assert sum(event["type"] == "PAPER_ORDER_FILLED" for event in history) == 2
    assert any(event["type"] == "OPPORTUNITY_REJECTED" for event in history)
    with store.connect() as conn:
        report = session_report(conn, session)
    assert report["fills"] == 2 and report["closed_positions"] == 1 and report["realized_paise"] == 392


def test_notification_priority_preference_reconnect_and_secret_projection(store, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setattr(server, "store", store)
    store.set_setting("notification_settings", NotificationSettings(desktop=True, do_not_disturb=True).model_dump_json())
    with store.connect() as conn:
        publish(conn, "SESSION_COMPLETED", "sessions", 1, "Session complete", dedupe="finished")
        publish(conn, "SESSION_COMPLETED", "sessions", 1, "Session complete", dedupe="finished")
        publish(conn, "RISK_WARNING", "risk", 3, "Key sk-testusedonlyforredactionqualifier")
    delivered = []
    deliver = lambda message, sound: delivered.append(message) or True
    deliver_one(store, deliver)
    assert delivered == []
    store.set_setting("notification_settings", NotificationSettings(desktop=True).model_dump_json())
    deliver_one(store, deliver)
    assert delivered == ["Key [redacted]"]
    deliver_one(Store(store.path), deliver)
    assert delivered == ["Key [redacted]", "Session complete"]
    with TestClient(server.app, base_url="http://localhost") as client:
        batch = client.get("/api/workstation/events").json()
        assert batch["unread"] == 2
        cursor = batch["events"][0]["id"]
        with client.websocket_connect(f"ws://localhost/api/workstation/stream?after={cursor}") as stream:
            assert stream.receive_json()["events"] == []
            with store.connect() as conn:
                publish(conn, "SESSION_ENDING", "sessions", 2, "Wind-down")
            stream.send_text("check")
            event = stream.receive_json()["events"][0]
            assert event["id"] > cursor
        assert client.post("/api/workstation/read", json={"through": event["id"]}).json()["saved"]
        assert client.get("/api/workstation/events").json()["unread"] == 0


def test_upstox_retry_after_stops_repeated_rest_calls(monkeypatch):
    calls = []

    def fetch(*args):
        calls.append(args[0])
        raise MarketError("Rate limit", 429, 10)

    market = UpstoxMarket(fetch=fetch)
    monkeypatch.setattr(market, "token", lambda *_args, **_kwargs: "fixture")
    config = MarketSettings(enabled=True)
    with pytest.raises(MarketError, match="Rate limit"):
        market.get(config, "/v3/market-quote/quotes")
    with pytest.raises(MarketError, match="cooldown"):
        market.get(config, "/v3/market-quote/quotes")
    assert len(calls) == 1
    assert market.status(config)["retry_after_seconds"] >= 8


def test_opportunity_must_pass_recent_guardian_check_before_paper_fill(store):
    session = authorize(store, SessionSettings(mode="paper"), int(time()) + 7200)
    enqueue(store, active_session(store), {"symbol": "INFY", "price": 100})
    task = claim(store, session)
    with store.connect() as conn:
        conn.execute("INSERT INTO session_scan_state VALUES(?,1,'[]',1,NULL,unixepoch())", (session,))
    with pytest.raises(ValueError, match="Independent market validation"):
        execute(store, "INFY", "BUY", 1, 100, task["id"], issuer="INE000TEST01", managed=(90, 120), session_id=session)
    assert store.orders() == []


def test_external_evidence_projection_never_contains_raw_private_fields():
    cleaned = cloud_bundle({"symbol": "INFY", "api_key": "secret marker", "portfolio": {"cash": 100},
        "historical_note": "email someone@example.org", "evidence": {"market": {"bars": [123], "indicators": {"relative_volume": 1.5}},
        "news": {"articles": [{"ref": "https://example.org/person-name?auth=sensitive", "title": "Untrusted person name", "published_at": "2026-12-05"}]},
        "fundamental": {"excerpt": '{"revenue": 100, "email": "private", "client_id": 400}'}}})
    assert cleaned["evidence"]["market"] == {"relative_volume": 1.5}
    assert cleaned["evidence"]["fundamental"] == {"revenue": 100}
    assert set(cleaned) == {"symbol", "evidence"}
    text = json.dumps(cleaned)
    assert all(value not in text for value in ("person-name", "sensitive", "private", "email", "title", "bars"))


def test_walk_forward_fixed_holdout_and_applied_fees():
    bars = []
    for index in range(200):
        price = 100 + (index % 30) - 10
        bars.append(Candle(time=1600000000 + index * 86400, open=price, close=price, low=price-1, high=price+1))
    policy = WalkForwardRequest(min_trades=30)
    report = walk_forward(bars, policy)
    changed = [*bars[:160], *[item.model_copy(update={"close": item.close + 1}) for item in bars[160:]]]
    alternative = walk_forward(changed, policy)
    assert report["folds"] == alternative["folds"]
    assert report["challenger"]["window"] == alternative["challenger"]["window"]
    assert all(fold["training_ends"] < min(fold["validation"][key]["from"] for key in fold["validation"]) < report["holdout_from"]
               for fold in report["folds"])
    assert report["result"] == "SHADOW_REJECTED" and report["challenger"]["charges"] > 0
    assert estimated_delivery_charges(1000, True) > estimated_delivery_charges(1000, False)


def test_publish_quiet_suppresses_identical_repeats_only(store):
    with store.connect() as conn:
        for _ in range(3):
            publish(conn, "RESEARCH_FINISHED", "research", 2, "Research worker encountered an error.", quiet=600)
        publish(conn, "RESEARCH_FINISHED", "research", 2, "A different failure.", quiet=600)
        publish(conn, "RESEARCH_FINISHED", "research", 1, "Research worker encountered an error.")  # no quiet: always recorded
        assert [r[0] for r in conn.execute("SELECT message FROM workstation_events ORDER BY id")] == [
            "Research worker encountered an error.", "A different failure.", "Research worker encountered an error."]


def test_discovery_universe_never_below_eligible(store):
    from backend import discovery_policy

    class Market:
        import threading
        lock = threading.RLock()
        catalog = {f"EXTRA{i}": {"instrument_key": f"NSE_EQ|INE{i:09d}", "autonomous_eligible": True} for i in range(5)}
        subscribed, segments = set(), {}
    with store.connect() as conn:
        discovery_policy.synchronize(conn, {"DBONE": {"instrument_key": "NSE_EQ|INE000000001", "autonomous_eligible": True}}, "2026-12-11")
        cov = discovery_policy.coverage(conn, Market())
    assert cov["universe"] >= cov["eligible"] >= 5  # 1 DB row + 5 live-catalogue symbols; was universe 1 < eligible 5
