"""Batch 1 tests for core DB WAL/timeout, news sources hardening, auto-sized BUY rejections, and order flow stop validation."""

import sqlite3
from time import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import core, lifecycle, news_routes, news_sources, news_store, order_flow_store


def _make_store(tmp_path):
    return core.Store(str(tmp_path / "batch1_test.db"))


def test_sqlite_wal_and_busy_timeout_enforced(tmp_path):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000

    with news_store._conn(store) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000

    # Also verify news_store._conn enforces pragmas even when wrapping a plain connection stub.
    raw_path = tmp_path / "stub_news.db"

    class _StubStore:
        def connect(self):
            conn = sqlite3.connect(str(raw_path), factory=core.ClosingConnection)
            conn.row_factory = sqlite3.Row
            return conn

    with news_store._conn(_StubStore()) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000


def _news_client(store):
    app = FastAPI()
    app.include_router(news_routes.news_router(lambda: store))
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def test_news_sources_returns_degraded_on_corrupt_verify_report(tmp_path):
    store = _make_store(tmp_path)
    with news_sources._conn(store) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO news_feed_state(source, enabled, status, verify_report)
               VALUES ('bse_announcements', 1, 'VERIFIED', '{corrupt json')"""
        )

    client = _news_client(store)
    resp = client.get("/api/news/sources")
    assert resp.status_code == 200
    sources = {s["key"]: s for s in resp.json()["sources"]}
    bse = sources["bse_announcements"]
    assert bse["status"] == "DEGRADED"
    assert bse["verify_report"] is None
    assert "Corrupt verify_report JSON" in (bse["last_error"] or "")


def test_news_sources_returns_degraded_on_feed_state_error(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    real_feed_state = news_sources.feed_state

    def flaky_feed_state(st, key):
        if key == "sebi":
            raise sqlite3.OperationalError("database is locked")
        return real_feed_state(st, key)

    monkeypatch.setattr(news_sources, "feed_state", flaky_feed_state)

    client = _news_client(store)
    resp = client.get("/api/news/sources")
    assert resp.status_code == 200
    sources = {s["key"]: s for s in resp.json()["sources"]}
    sebi = sources["sebi"]
    assert sebi["status"] == "DEGRADED"
    assert sebi["enabled"] is False
    assert "OperationalError" in (sebi["last_error"] or "")
    assert "database is locked" in (sebi["last_error"] or "")


def test_auto_sized_buy_rejection_persists_intent_and_reconciles(tmp_path):
    store = _make_store(tmp_path)
    now = int(time())
    session_id = lifecycle.authorize(
        store,
        lifecycle.SessionSettings(mode="paper", end_policy="close_intraday", symbols=["INFY"]),
        close_at=now + 7200,
        now=now,
    )
    req_id = "auto-buy-reject-001"

    # quantity=None triggers auto-sizing; missing sizing_volume raises ValueError inside commit_paper_fill.
    with pytest.raises(ValueError, match="Verified intraday volume"):
        core.execute(
            store,
            "INFY",
            "BUY",
            None,
            1500.0,
            request_id=req_id,
            managed=(1450.0, 1600.0),
            session_id=session_id,
            sizing_volume=None,
        )

    with store.connect() as conn:
        intent = conn.execute(
            "SELECT id, session_id, symbol, side, quantity, price_paise, state, order_id FROM execution_intents WHERE id=?",
            (req_id,),
        ).fetchone()
        assert intent is not None
        assert intent["session_id"] == session_id
        assert intent["symbol"] == "INFY"
        assert intent["side"] == "BUY"
        assert intent["quantity"] == 0
        assert intent["price_paise"] == 150000
        assert intent["state"] == "REJECTED"
        assert intent["order_id"] is None

        rejection = conn.execute(
            "SELECT reason FROM paper_order_rejections WHERE intent_id=?",
            (req_id,),
        ).fetchone()
        assert rejection is not None
        assert "Verified intraday volume" in rejection["reason"]

        assert lifecycle.reconcile(conn)["unresolved"] == 0


def test_order_flow_stop_direction_validation(tmp_path, caplog):
    store = _make_store(tmp_path)
    now = int(time())
    with store.connect() as conn:
        # Inverted BULL stop (DRREDDY entry=1353.80, stop_reference=1414.91 > entry)
        with caplog.at_level("WARNING", logger="nexus.order_flow"):
            inv = order_flow_store.save_alert(
                conn,
                {
                    "id": "drreddy-inv-bull",
                    "dedup_key": "drreddy-inv-bull",
                    "symbol": "DRREDDY",
                    "alert_type": "OB_RETEST",
                    "side": "BULL",
                    "price": 1353.80,
                    "stop_reference": 1414.91,
                    "reason": "Simulated inverted BULL stop",
                    "data_source": "LIVE",
                },
                now=now,
            )
        assert inv is not None
        assert inv["stop_reference"] is None
        inv_outcome = conn.execute(
            "SELECT entry_price, stop_price, target_price FROM order_flow_alert_outcomes WHERE alert_id='drreddy-inv-bull'"
        ).fetchone()
        assert inv_outcome is not None
        assert inv_outcome["entry_price"] == 1353.80
        assert inv_outcome["stop_price"] is None
        assert inv_outcome["target_price"] is None
        assert any("inverted BULL stop_reference" in r.message for r in caplog.records)

        # Valid BULL (stop < entry -> target > entry)
        bull = order_flow_store.save_alert(
            conn,
            {
                "id": "tcs-valid-bull",
                "dedup_key": "tcs-valid-bull",
                "symbol": "TCS",
                "alert_type": "OB_RETEST",
                "side": "BULL",
                "price": 4000.0,
                "stop_reference": 3900.0,
                "reason": "Valid BULL stop",
                "data_source": "LIVE",
            },
            now=now,
        )
        assert bull["stop_reference"] == 3900.0
        bull_outcome = conn.execute(
            "SELECT entry_price, stop_price, target_price FROM order_flow_alert_outcomes WHERE alert_id='tcs-valid-bull'"
        ).fetchone()
        assert bull_outcome["stop_price"] == 3900.0
        assert bull_outcome["target_price"] == 4150.0
        assert bull_outcome["stop_price"] < bull_outcome["entry_price"] < bull_outcome["target_price"]

        # Valid BEAR (stop > entry -> target < entry)
        bear = order_flow_store.save_alert(
            conn,
            {
                "id": "infy-valid-bear",
                "dedup_key": "infy-valid-bear",
                "symbol": "INFY",
                "alert_type": "OB_RETEST",
                "side": "BEAR",
                "price": 1800.0,
                "stop_reference": 1850.0,
                "reason": "Valid BEAR stop",
                "data_source": "LIVE",
            },
            now=now,
        )
        assert bear["stop_reference"] == 1850.0
        bear_outcome = conn.execute(
            "SELECT entry_price, stop_price, target_price FROM order_flow_alert_outcomes WHERE alert_id='infy-valid-bear'"
        ).fetchone()
        assert bear_outcome["stop_price"] == 1850.0
        assert bear_outcome["target_price"] == 1725.0
        assert bear_outcome["target_price"] < bear_outcome["entry_price"] < bear_outcome["stop_price"]
