import csv
from datetime import date, datetime
from io import StringIO
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from backend import app as server, trade_plan, upstox
from backend.upstox import MarketError
from tests.gate_helpers import seed_pass
from backend.core import Store, execute
from backend.lifecycle import IST, SessionSettings, authorize


KEY = "NSE_EQ|INE009A01021"
BSE_KEY = "BSE_EQ|INE009A01021"


@pytest.fixture
def workstation(tmp_path, monkeypatch):
    store = Store(tmp_path / "workstation.sqlite")
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server.market, "catalog", {})
    monkeypatch.setattr(server.market, "segments", {})
    monkeypatch.setattr(server.market, "quote_snapshot", lambda: ({}, "WAITING"))
    return store, TestClient(server.app, base_url="http://localhost")


def test_watchlist_venue_identity_and_persistence(workstation, monkeypatch):
    store, client = workstation
    monkeypatch.setattr(server.market, "symbol_key", lambda _, symbol: BSE_KEY if symbol.startswith("BSE:") else KEY)
    created = client.post("/api/watchlists", json={"name": "Swing", "list_type": "strategy"})
    assert created.status_code == 201
    path = "/api/watchlists/" + str(created.json()["id"])
    for symbol in ("INFY", "BSE:INFY", "INFY"):
        assert client.post(path + "/members", json={"symbol": symbol, "thesis": "Quarterly evidence"}).status_code == 201
    assert client.post("/api/watchlists", json={"name": "swing"}).status_code == 409
    monkeypatch.setattr(server, "store", Store(store.path))
    rows = client.get(path).json()["members"]
    assert {row["instrument_key"] for row in rows} == {KEY, BSE_KEY}
    assert all(row["thesis"] == "Quarterly evidence" and row["quote_source"] == "UNAVAILABLE" for row in rows)
    assert client.delete(path).status_code == 409
    assert client.delete(path + "/members/" + BSE_KEY.replace("|", "%7C")).status_code == 200
    assert client.delete(path + "?confirm=true").status_code == 200
    assert client.get(path).status_code == 404


def test_journal_performance_stress_and_venue_markers(workstation, monkeypatch):
    store, client = workstation
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    seed_pass(store, "INFY")
    buy = execute(store, "INFY", "BUY", 2, 100)
    sell = execute(store, "INFY", "SELL", 1, 110)
    rows = client.get("/api/portfolio/journal/export?format=json").json()
    assert [row["order_id"] for row in rows] == [buy["id"], sell["id"]]
    assert rows[1]["gross_pnl_paise"] == 1000
    assert rows[1]["net_pnl_paise"] == 1000 - rows[1]["total_charges_paise"] - 4
    assert rows[1]["mfe_pct"] is None
    export = client.get("/api/portfolio/journal/export")
    assert "attachment" in export.headers["content-disposition"]
    assert list(csv.reader(StringIO(export.text)))[1][2] == "INFY"
    mirror = client.get("/api/portfolio/performance-mirror").json()
    assert mirror["summary"]["net_pnl_paise"] == rows[1]["net_pnl_paise"]
    assert mirror["summary"]["winning_trades"] == 1
    assert mirror["trades_analyzed"] == 0 and mirror["trades_needed"] == 10
    stress = client.post("/api/portfolio/stress-test", json={"scenario": "nifty_drop_10"}).json()
    assert stress["equity_loss"] == 18_500 and stress["positions"][0]["stressed_value"] == 166_500
    assert [row["type"] for row in client.get("/api/candles/INFY/markers").json()] == ["buy", "sell"]
    assert client.get("/api/candles/BSE:INFY/markers").json() == []
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    missing = client.post("/api/portfolio/stress-test", json={"scenario": "nifty_drop_10"}).json()
    assert missing["data_warnings"]
    execute(store, "INFY", "SELL", 1, 120)
    assert client.get("/api/portfolio/performance-mirror").json()["trades_analyzed"] == 1


def test_sector_summary_uses_only_verified_classifications_and_live_quotes(workstation, monkeypatch):
    from time import time

    _, client = workstation
    stamp = int(time())
    monkeypatch.setitem(server.market.segments, "NSE_EQ", "NORMAL_OPEN")
    monkeypatch.setitem(server.market.catalog, "INFY", {"instrument_key": KEY, "sector": "Technology"})
    monkeypatch.setattr(server.market, "quote_snapshot", lambda: ({
        "INFY": {"segment": "NSE_EQ", "source": "LIVE", "change_pct": 2.0, "volume": 100, "trade_time": stamp},
        "TCS": {"segment": "NSE_EQ", "source": "LIVE", "change_pct": -9.0, "trade_time": stamp},
    }, "LIVE"))
    result = client.get("/api/scanner/sector-summary").json()
    assert result["source"] == "LIVE" and result["unclassified"] == 1
    assert result["rows"][0]["avg_change_pct"] == 2.0 and result["rows"][0]["total_volume"] == 100


@pytest.mark.parametrize("has_daily_pair", [True, False])
def test_sector_refresh_can_load_closes_without_a_trading_session(workstation, monkeypatch, has_daily_pair):
    from datetime import timedelta

    _, client = workstation
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    monkeypatch.setattr(server.market, "instruments", {})
    monkeypatch.setattr(server.market, "token", lambda *_: "fixture")
    monkeypatch.setattr(server.market, "instrument_catalog", lambda *_: {"INFY": {"instrument_key": KEY}})
    now = datetime.now(IST)
    last = int((now - timedelta(days=1)).timestamp())
    prior = int((now - timedelta(days=2)).timestamp())

    def get(_, path, params=None):
        if path.endswith("/profile"):
            return {"sector": "Technology"}
        if path.startswith("/v2/market/timings/"):
            return []
        assert params == {"instrument_key": KEY, "interval": "1d"}
        quote = {"instrument_token": KEY, "live_ohlc": {"close": 102, "volume": 500, "ts": last * 1000}}
        if has_daily_pair:
            quote["prev_ohlc"] = {"close": 100, "ts": prior * 1000}
        return {"NSE_EQ:INFY": quote}

    def candles(*args, **kwargs):
        assert not has_daily_pair
        return [{"time": prior, "close": 100, "volume": 200}, {"time": last, "close": 102, "volume": 500}]

    monkeypatch.setattr(server.market, "get", get)
    monkeypatch.setattr(server.market, "candles", candles)
    assert client.get("/api/scanner/sector-summary").json()["source"] == "UNAVAILABLE"
    refresh = client.post("/api/scanner/sector-summary/refresh")
    assert refresh.status_code == 200 and refresh.json()["completed_quotes"] == 1
    report = client.get("/api/scanner/sector-summary").json()
    assert report["source"] == "COMPLETED_CLOSE" and report["reference_date"] == (now - timedelta(days=1)).date().isoformat()
    sector = report["rows"][0]
    assert sector["sector"] == "Technology" and sector["avg_change_pct"] == 2.0
    assert sector["members"][0]["symbol"] == "INFY" and sector["total_volume"] == 500


def test_checklist_token_matches_one_order_and_rechecks_compliance(tmp_path, monkeypatch):
    class ClockStore(Store):
        stamp = int(datetime(2026, 12, 4, 10, 15, tzinfo=IST).timestamp())

        def connect(self):
            conn = super().connect()
            conn.create_function("unixepoch", -1, lambda *_: self.stamp)
            return conn

    store = ClockStore(tmp_path / "paper-plan.sqlite")
    monkeypatch.setattr(server, "store", store)
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    monkeypatch.setattr(trade_plan, "collect_setup", lambda *args: {"score": 8, "conditions": []})
    tick = {"price": 500, "source": "LIVE", "segment": "NSE_EQ", "trade_time": store.stamp, "instrument_key": KEY}
    monkeypatch.setattr(server.market, "quote_snapshot", lambda: ({"INFY": tick}, "LIVE"))
    session = authorize(store, SessionSettings(mode="paper", manual_buy=True, max_position_risk_rupees=100),
                        store.stamp + 7200, now=store.stamp)
    client = TestClient(server.app, base_url="http://localhost")
    seed_pass(store, "INFY")
    order = {"symbol": "INFY", "side": "BUY", "quantity": 2, "price": 500, "request_id": str(uuid4())}
    assert client.post("/api/orders", json=order).status_code == 422
    plan = {"symbol": "INFY", "exchange": "NSE", "side": "BUY", "quantity": 2, "entry_price": 50_000,
            "stop_price": 49_800, "target_price": 65_000, "trade_reason": "Verified setup survived all blocking checks.",
            "session_id": session}
    denied = client.post("/api/paper/validate-trade-plan", json={**plan, "target_price": 50_010}).json()
    assert not denied["trade_allowed"] and "plan_id" not in denied
    report = client.post("/api/paper/validate-trade-plan", json=plan).json()
    assert report["trade_allowed"], report
    assert len(report["checks"]) == 10
    order["plan_id"] = report["plan_id"]
    mismatch = client.post("/api/orders", json={**order, "quantity": 1, "request_id": str(uuid4())})
    assert mismatch.status_code == 422 and "no longer matches" in mismatch.json()["detail"]
    store.stamp += 46
    assert "expired" in client.post("/api/orders", json={**order, "request_id": str(uuid4())}).json()["detail"]
    tick["trade_time"] = store.stamp
    order["plan_id"] = client.post("/api/paper/validate-trade-plan", json=plan).json()["plan_id"]
    from backend.intelligence import set_hold

    set_hold(store, "INFY", "test compliance hold", KEY.split("|")[1])
    assert "compliance hold" in client.post("/api/orders", json={**order, "request_id": str(uuid4())}).json()["detail"]
    with store.connect() as conn:
        conn.execute("UPDATE intel_holds SET cleared_at=?", (store.stamp,))
    order["request_id"] = str(uuid4())
    fill = client.post("/api/orders", json=order)
    assert fill.status_code == 200, fill.text
    assert client.post("/api/orders", json=order).json()["id"] == fill.json()["id"]
    assert client.post("/api/orders", json={**order, "request_id": str(uuid4())}).status_code == 422
    with store.connect() as conn:
        assert tuple(conn.execute("SELECT stop,target FROM managed_positions WHERE symbol='INFY'").fetchone()) == (498, 650)
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    store.set_setting("emergency_stop", "true")
    exit_fill = execute(store, "INFY", "SELL", 2, 497, protective=True)
    assert exit_fill["status"] == "FILLED"


def test_completed_candle_ranges_fetch_only_missing_dates(workstation, monkeypatch):
    store, client = workstation
    market = upstox.UpstoxMarket()
    today = date(2026, 12, 7)
    monkeypatch.setattr(upstox, "market_day", lambda: today)
    monkeypatch.setattr(market, "symbol_key", lambda *_: KEY)
    calls = []

    def get(_, path):
        calls.append(path)
        return {"candles": [[f"{path.rsplit('/', 1)[1]}T09:15:00+05:30", 99, 102, 98, 101, 500, 0]]}

    monkeypatch.setattr(market, "get", get)
    config = upstox.MarketSettings(enabled=True)
    first = date(2026, 12, 2)
    middle = date(2026, 12, 3)
    last = date(2026, 12, 4)
    market.candles(config, "INFY", "1d", first, middle, store=store)
    extended = market.candles(config, "INFY", "1d", first, last, store=Store(store.path))
    assert len(extended) == 2 and calls[-1].endswith("/2026-12-04/2026-12-04")
    assert market.candles(config, "INFY", "1d", middle, last, store=Store(store.path)) == extended[1:]
    assert len(calls) == 2
    stats = client.get("/api/candles/cache-stats").json()
    assert stats["total_bars"] == 2 and stats["total_instruments_cached"] == stats["api_calls_saved"] == 1


def test_trend_timeframes_use_closed_bars(workstation, monkeypatch):
    from datetime import timedelta

    from backend.trend_alignment import collect_alignment

    store, client = workstation
    now = datetime(2026, 12, 7, 10, tzinfo=IST)

    def candles(_, symbol, interval, start=None, end=None, **kwargs):
        if interval == "1d":
            return [{"time": int((now - timedelta(days=i)).timestamp()), "close": 1000 - i}
                    for i in range(180, 0, -1)]
        if start:
            return [{"time": int((now - timedelta(hours=i)).timestamp()), "close": 1000 - i}
                    for i in range(40, 1, -1)]
        return [{"time": int(now.timestamp()), "close": 10_000}]

    monkeypatch.setattr(server.market, "candles", candles)
    value = collect_alignment(store, server.market, "INFY", now=now)
    assert value["overall"] == "HIGH_PROBABILITY_LONG"
    assert value["stock"]["hourly"]["close"] == 998
    assert value["sector"]["daily"]["state"] == "INSUFFICIENT_DATA"
    assert client.get("/api/scanner/trend-alignment?symbol=INFY&side=SELL").status_code == 409


def test_managed_sizing_records_exact_risk_and_settlement(workstation):
    store, client = workstation
    session = authorize(store, SessionSettings(mode="paper"), int(datetime.now(IST).timestamp()) + 7200)
    seed_pass(store, "INFY", "ws-infy")  # seed: test bypasses engine evaluation
    fill = execute(store, "INFY", "BUY", None, 1000, "ws-infy", issuer="INE000TEST01", managed=(995, 1250), session_id=session, sizing_volume=10000)
    sizing = fill["sizing"]
    assert sizing["quantity"] == 2
    assert sizing["gross_paise"] == 200_000 and sizing["settlement_paise"] == 200_000 + round(fill["fee"] * 100)
    assert sizing["estimated_stop_loss_paise"] <= sizing["loss_budget_paise"] == 25_000
    assert client.get("/api/dashboard").json()["orders"][0]["sizing"] == sizing


def test_upgrade_and_verified_backup_preserve_existing_ledger(workstation):
    from backend.recovery import backup, restore_isolated

    store, _ = workstation
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 100)
    before = (store.orders(), store.setting("cash"))
    with store.connect() as conn:
        for table in ("paper_order_rejections", "paper_rotations", "watchlist_members", "watchlists", "paper_trade_plans", "paper_order_sizing",
                      "candle_cache_usage", "candle_cache_meta", "candle_cache_ranges", "candle_cache_bars"):
            conn.execute("DROP TABLE " + table)
        conn.execute("PRAGMA user_version=9")
    sealed = backup(store.path)
    upgraded = Store(store.path)
    restored = Store(restore_isolated(store.path, sealed["name"]))
    for database in (upgraded, restored):
        assert (database.orders(), database.setting("cash")) == before
        with database.connect() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
            assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
            assert conn.execute("SELECT COUNT(*) FROM paper_trade_plans").fetchone()[0] == 0


def test_stress_scenarios_only_move_eligible_marks_and_preserve_cash(workstation, monkeypatch):
    store, client = workstation
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 500)
    seed_pass(store, "TCS")
    execute(store, "TCS", "BUY", 1, 600)
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    monkeypatch.setattr(server.market, "quote_snapshot", lambda: ({
        "INFY": {"price": 500, "source": "LIVE"}, "TCS": {"price": 600, "source": "LIVE"},
    }, "LIVE"))
    monkeypatch.setitem(server.market.catalog, "INFY", {"instrument_key": KEY, "sector": "Technology"})
    monkeypatch.setitem(server.market.catalog, "TCS", {"sector": "Services"})
    scenarios = [({"scenario": "nifty_drop_5"}, 5_500), ({"scenario": "nifty_drop_20"}, 22_000),
                 ({"scenario": "custom", "custom_pct": 3}, -3_300),
                 ({"scenario": "sector_drop", "sector": "Technology", "custom_pct": -10}, 5_000)]
    for input_values, loss in scenarios:
        actual = client.post("/api/portfolio/stress-test", json=input_values).json()
        assert actual["equity_loss"] == loss
        assert actual["current_equity"] - actual["cash_paise"] == 110_000
    assert client.post("/api/portfolio/stress-test", json={"scenario": "sector_drop", "custom_pct": 5}).status_code == 422


@pytest.mark.parametrize("failure", [RuntimeError("boom"), MarketError("Invalid Upstox instrument master", 502)])
def test_watchlist_member_add_reports_unavailable_master(workstation, monkeypatch, failure):
    store, client = workstation
    monkeypatch.setattr(server.market, "instruments", {})

    def broken(_exchange):
        raise failure

    monkeypatch.setattr(server.market, "master", broken)
    created = client.post("/api/watchlists", json={"name": "Swing", "list_type": "strategy"}).json()
    path = f"/api/watchlists/{created['id']}"
    response = client.post(path + "/members", json={"symbol": "INFY"})
    assert response.status_code == 502
    assert response.json() == {"detail": "Instrument list unavailable; try again later"}
    assert client.get(path).json()["members"] == []
