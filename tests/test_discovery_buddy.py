import asyncio
from time import time
from uuid import uuid4

from fastapi.testclient import TestClient

from backend import app as server
from backend.buddy import Buddy, symbols_for
from backend.core import Store
from backend.discovery_policy import coverage
from backend.lifecycle import day_key
from backend.market_board import independent_rankings
from backend.market_intelligence import MarketDiscovery, validate_candidate
from backend.upstox import MarketError, MarketSettings, UpstoxMarket


class Exchange(UpstoxMarket):
    def __init__(self):
        super().__init__()
        self.listings = {
            f"{'BSE:' if index % 2 else ''}ABC{index}": {
                "instrument_key": f"{'BSE' if index % 2 else 'NSE'}_EQ|IN{index:010d}",
                "name": f"Listing {index}",
            } for index in range(410)
        }
        self.calls = []
        self.winner = None

    def instrument_catalog(self, _settings, *, all_exchanges=False):
        return self.listings.copy()

    def get(self, _settings, path, params):
        assert path == "/v3/market-quote/quotes"
        keys = params["instrument_key"].split(",")
        self.calls.append(keys)
        return {key: {"instrument_token": key, "last_price": 100,
                      "last_trade_time": int(time() * 1000), "prev_close_price": 93 if key == self.winner else 99,
                      "volume": 45000, "lower_circuit_limit": 85, "upper_circuit_limit": 115,
                      "depth": {"buy": [{"price": 99.95, "quantity": 100}], "sell": [{"price": 100.05, "quantity": 100}]}}
                for key in keys}


def test_discovery_beyond_subscription_cap_resume_rank_and_new_listings(tmp_path):
    path = tmp_path / "discovery.db"
    store = Store(path)
    exchange = Exchange()
    settings = MarketSettings(scan_batch_size=250, universe_limit=300)
    exchange.subscribed = set(list(exchange.listings)[:300])
    asyncio.run(MarketDiscovery(exchange).perform(store, None, settings, opened={"NSE", "BSE"}))
    outside, listing = next((name, row) for name, row in exchange.listings.items()
                            if name not in exchange.subscribed and row["instrument_key"] not in exchange.calls[0])
    exchange.winner = listing["instrument_key"]
    store = Store(path)
    restarted = MarketDiscovery(exchange)
    asyncio.run(restarted.perform(store, None, settings, opened={"NSE", "BSE"}))
    with store.connect() as conn:
        stats = coverage(conn, exchange)
        ranked = independent_rankings(conn, exchange, exchange.listings, "preliminary", "", "BOTH", 0, 12, None, time())
        assert stats["eligible"] == stats["scanned"] == 410
        assert stats["coverage_pct"] == 100 and stats["last_full_at"]
        assert stats["subscribed"] == 300
        assert ranked["rows"][0]["symbol"] == outside
        assert ranked["rows"][0]["risk_state"] == "REVIEW_REQUIRED"
    assert [len(batch) for batch in exchange.calls] == [250, 160]
    assert not set(exchange.calls[0]) & set(exchange.calls[1])
    assert all(any(key.startswith(venue + "_EQ|") for key in exchange.calls[0]) for venue in ("NSE", "BSE"))
    assert exchange.calls[0] != sorted(exchange.calls[0])
    exchange.listings["BSE:NEWCO"] = {"instrument_key": "BSE_EQ|IN9999999999"}
    duplicate = exchange.listings["ABC0"]["instrument_key"].partition("|")[2]
    exchange.listings["BSE:SAMECO"] = {"instrument_key": "BSE_EQ|" + duplicate}
    exchange.listings.pop("ABC2")
    restarted.next_catalog = 0
    asyncio.run(restarted.perform(store, None, settings, opened={"NSE", "BSE"}))
    with store.connect() as conn:
        stats = coverage(conn, exchange)
        assert stats["eligible"] == stats["scanned"] == 411 and stats["companies"] == 410
        assert conn.execute("SELECT active FROM discovery_catalog WHERE symbol='ABC2'").fetchone()[0] == 0
    assert len(exchange.calls[-1]) == 2
    assert not store.orders()


def test_stale_snapshot_fails_entry_before_any_provider_call(tmp_path):
    assert validate_candidate(None, Store(tmp_path / "stale.db"), {}, {}, {
        "source": "LIVE", "trade_time": time() - 61}) == "Streaming price expired"


def test_buddy_reuses_verified_data_records_history_and_cannot_order(tmp_path, monkeypatch):
    db = tmp_path / "buddy.db"
    store = Store(db)
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    listings = {
        "INFY": {"name": "Infosys Limited", "trading_symbol": "INFY", "instrument_key": "NSE_EQ|INE009A01021"},
        "BSE:500209": {"name": "Infosys Limited", "trading_symbol": "500209", "instrument_key": "BSE_EQ|INE009A01021"},
        "BSE:NEWCO": {"name": "Newco Limited", "trading_symbol": "NEWCO", "instrument_key": "BSE_EQ|IN9999999999"},
    }
    monkeypatch.setattr(server.market, "instrument_catalog", lambda *_args, **_options: listings)
    monkeypatch.setattr(server.market, "quote_snapshot", lambda: ({
        "INFY": {"source": "STALE", "price": 777, "trade_time": int(time()) - 500}}, "STALE"))
    calls = []
    def denied(_settings):
        calls.append(1)
        raise MarketError("Credential unavailable", 401)
    monkeypatch.setattr(server.market, "token", denied)
    earlier = int(time()) - 86400
    with store.connect() as conn:
        conn.execute("INSERT INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
                     (listings["INFY"]["instrument_key"], "1d", earlier, day_key(earlier), 100, 110, 95, 106, 1000))

    with TestClient(server.app, base_url="http://localhost") as client:
        assert client.get("/api/buddy/chats", headers={"Origin": "https://example.com"}).status_code == 403
        chat = client.post("/api/buddy/chats", json={"title": "Verified holdings research"}).json()["id"]
        def ask(question, mode="quick"):
            identifier = str(uuid4())
            body = {"id": identifier, "question": question, "mode": mode}
            path = f"/api/buddy/chats/{chat}/turns"
            assert client.post(path, json=body).status_code == 202
            assert client.post(path, json=body).status_code == 202
            assert client.post(path, json={**body, "question": "Conflict"}).status_code == 409
            stream = client.get(f"/api/buddy/turns/{identifier}/events")
            assert "event: result" in stream.text
            return next(turn for turn in client.get(f"/api/buddy/chats/{chat}").json()["turns"] if turn["id"] == identifier)

        named = ask("Analyse Infosys")
        assert named["status"] == "COMPLETE"
        assert named["result"]["symbols"] == ["INFY"]
        resolved = ask("Compare NSE:INFY with BSE:NEWCO")
        assert resolved["status"] == "PARTIAL"
        assert resolved["result"]["symbols"] == ["INFY", "BSE:NEWCO"]
        assert resolved["result"]["cards"][0]["mark"]["price"] == 106
        assert resolved["result"]["cards"][1]["mark"]["price"] is None
        assert resolved["result"]["cards"][0]["horizons"][-2]["assessment"] == "Insufficient evidence"
        assert ask("What changed in the previous thesis?")["result"]["symbols"] == ["INFY", "BSE:NEWCO"]
        assert ask("Could I research NSE:DOESNOTEXIST?")["status"] == "CLARIFY"
        assert ask("What could ₹10,000 become in five years at 10%?")["result"]["scenario"][0]["value"] == "16105.10"
        assert not ask("Analyze my paper portfolio")["result"]["portfolio"]["positions"]
        portfolio_scenario = ask("What if my paper portfolio drops by 10%?")
        assert portfolio_scenario["result"]["stress"]["stressed_equity"] == 1_000_000
        assert portfolio_scenario["result"]["stress"]["equity_loss"] == 0
        failed = ask("Review NSE:INFY", "smart")
        assert failed["status"] == "PARTIAL"
        assert "credentials were unavailable" in failed["result"]["notes"][0]
        assert failed["result"]["cards"][0]["reports"] == []
        assert len(calls) == 1
        assert client.get("/api/buddy/chats?q=thesis").json()[0]["id"] == chat
    monkeypatch.setattr(server, "store", Store(db))
    with TestClient(server.app, base_url="http://localhost") as client:
        active = client.get(f"/api/buddy/chats/{chat}").json()
        assert len(active["turns"]) == 8
        assert active["turns"][1]["result"]["cards"][0]["mark"]["price"] == 106
    assert not Store(db).orders()


def test_discovery_search_disambiguates_and_preserves_listing_symbols():
    listings = {"BSE:NEWCO": {"name": "Newco Industries", "trading_symbol": "NEWCO", "instrument_key": "BSE_EQ|IN0000000001"},
                "PENNY": {"name": "Penny Manufacturing", "trading_symbol": "PENNY", "instrument_key": "NSE_EQ|IN0000000002"}}
    assert symbols_for("Penny Manufacturing vs BSE:NEWCO", [], [], listings)[0] == ["BSE:NEWCO", "PENNY"]
    assert symbols_for("Penny Manufacturing", [], [], listings)[0] == ["PENNY"]
    assert symbols_for("What if I hold this for five years?", [], ["PENNY"], listings)[0] == ["PENNY"]


def test_discovery_exchange_param_scopes_coverage_without_mutating_policy(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.discovery_policy import discovery_router, policy_for, synchronize

    store = Store(tmp_path / "disc.db")
    market = UpstoxMarket()
    with store.connect() as conn:
        synchronize(conn, {
            "INFY": {"instrument_key": "NSE_EQ|INE009A01021", "autonomous_eligible": True},
            "RESTRICT": {"instrument_key": "NSE_EQ|INE999A01001", "autonomous_eligible": False},
            "BSE:TCS": {"instrument_key": "BSE_EQ|INE467B01029", "autonomous_eligible": True},
        }, "2026-12-27")
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('market_discovery_policy','{\"exchange\":\"NSE\"}')")
    app = FastAPI()
    app.include_router(discovery_router(lambda: store, market))
    client = TestClient(app, base_url="http://localhost")

    nse = client.get("/api/discovery?exchange=NSE").json()["coverage"]
    assert nse["exchange"] == "NSE" and nse["universe"] == 3 and nse["scope_universe"] == 2
    assert nse["eligible"] == 2 and nse["eligible_tradable_universe"] == 1
    assert nse["catalog_by_exchange"] == {"BSE": 1, "NSE": 2}
    assert nse["eligible_by_exchange"] == {"BSE": 1, "NSE": 1}

    bse = client.get("/api/discovery?exchange=BSE").json()["coverage"]
    assert bse["exchange"] == "BSE" and bse["scope_universe"] == 1 and bse["eligible"] == 1
    assert bse["eligible_tradable_universe"] == 1

    both = client.get("/api/discovery?exchange=BOTH").json()["coverage"]
    assert both["exchange"] == "BOTH" and both["scope_universe"] == 3 and both["eligible"] == 3
    with store.connect() as conn:
        assert policy_for(conn).exchange == "NSE"


def test_buddy_resolves_tata_power_and_values_stated_holding_without_ai(tmp_path, monkeypatch):
    store = Store(tmp_path / "tata.db")
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setattr(server, "store", store)
    listings = {
        "TATAPOWER": {"name": "TATA POWER CO LTD", "instrument_key": "NSE_EQ|INE245A01021"},
        "BSE:TATAPOWER": {"name": "TATA POWER CO.LTD.", "instrument_key": "BSE_EQ|INE245A01021"},
        "TATACHEM": {"name": "TATA CHEMICALS LTD", "instrument_key": "NSE_EQ|INE092A01019"},
        "JISLDVREQS": {"name": "JAIN DVR EQUITY SHARES", "instrument_key": "NSE_EQ|IN9175A01010"},
    }
    assert symbols_for("Tata Power on BSE", [], [], listings)[0] == ["BSE:TATAPOWER"]
    assert symbols_for("I have 54 shares of Unknown Co invested at 183.20", [], ["TATAPOWER"], listings)[0] == []
    monkeypatch.setattr(server.market, "instrument_catalog", lambda *_a, **_kw: listings)
    monkeypatch.setattr(server.market, "quote_snapshot", lambda: ({}, "DISCONNECTED"))
    monkeypatch.setattr(server.market, "token", lambda _settings: "test-access")
    earlier = int(time()) - 86400
    with store.connect() as conn:
        conn.execute("INSERT INTO candle_cache_bars VALUES(?,?,?,?,?,?,?,?,?)",
                     ("NSE_EQ|INE245A01021", "1d", earlier, day_key(earlier), 325, 330, 321, 323, 123000))
    with TestClient(server.app, base_url="http://localhost") as client:
        chat = client.post("/api/buddy/chats", json={"title": "Tata fixture"}).json()["id"]
        def ask(question):
            identifier = str(uuid4())
            assert client.post(f"/api/buddy/chats/{chat}/turns", json={
                "id": identifier, "question": question}).status_code == 202
            assert "event: result" in client.get(f"/api/buddy/turns/{identifier}/events").text
            return client.get(f"/api/buddy/chats/{chat}").json()["turns"][-1]["result"]

        company = ask("tell me about tata power stock")
        assert company["symbols"] == ["TATAPOWER"]
        assert company["workspace"] == "/?symbol=TATAPOWER#market-research"
        assert "No eligible AI model" in company["notes"][0]
        holding = ask("i have 54 shares invested at 183.27")
        assert holding["symbols"] == ["TATAPOWER"]
        assert holding["position"] == {"symbol": "TATAPOWER", "quantity": 54, "average": "183.27", "invested": "9896.58",
                                       "value": "17442.00", "pnl": "7545.42", "return_pct": "76.24"}
        updated = ask("i have 54 shares of tata power invested at 183.2")
        assert updated["position"]["pnl"] == "7549.20"
        assert ask("What is my profit?")["position"] == updated["position"]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM research_runs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM recorded_holdings").fetchone()[0] == 0
    assert not store.orders()


def test_price_alert_ignores_stale_quotes_and_notifies_once(tmp_path, monkeypatch):
    store = Store(tmp_path / "alerts.db")
    market = UpstoxMarket()
    issued = int(time()) - 10
    identifier = str(uuid4())
    with store.connect() as conn:
        conn.execute("INSERT INTO buddy_alerts VALUES(?,?,?,?,?,NULL,NULL)", (identifier, "PENNY", "above", 10, issued))
    quote = {"source": "STALE", "price": 12, "trade_time": int(time()), "instrument_key": "NSE_EQ|IN0000000001"}
    monkeypatch.setattr(market, "quote_snapshot", lambda: ({"PENNY": quote}, quote["source"]))
    buddy = Buddy(market, None)
    buddy.check_alerts(store)
    with store.connect() as conn:
        assert conn.execute("SELECT triggered FROM buddy_alerts WHERE id=?", (identifier,)).fetchone()[0] is None
    quote["source"] = "LIVE"
    buddy.check_alerts(store)
    buddy.check_alerts(store)
    with store.connect() as conn:
        assert conn.execute("SELECT triggered FROM buddy_alerts WHERE id=?", (identifier,)).fetchone()[0] == quote["trade_time"]
        assert conn.execute("SELECT COUNT(*) FROM workstation_events WHERE type='BUDDY_ALERT'").fetchone()[0] == 1
    assert not store.orders()
