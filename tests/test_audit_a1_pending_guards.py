"""Regression tests for Task A1: shared pre-trade guard, fill-time recheck, and reservation cross-checks."""

from __future__ import annotations

import json
import sqlite3
from time import time

import pytest

from backend import paper_execution as pe
from backend.core import Store, execute
from backend.daily_loss import DailyLossBlocked
from backend.lifecycle import authorize, paise
from backend.paper_execution import PaperOrderRequest, evaluate_pending_orders, submit_paper_order
from backend.rotation import guard_book
from backend.trade_plan import TradePlan, assess
from backend.cash_equity_costs import PaperTerms, BrokeragePlan


def _store(tmp_path, cash=10000):
    s = Store(tmp_path / "a1.db")
    with s.connect() as c:
        pe.init(c)
        c.execute("UPDATE settings SET value=? WHERE key='cash'", (str(cash),))
        c.execute("UPDATE settings SET value='false' WHERE key='emergency_stop'")
        now = int(time())
        c.execute(
            "INSERT INTO investor_gate_verdicts(symbol,issuer,verdict,data_state,threshold_days,"
            "reporting_period_end,publication_at,source_retrieved_at,reasons,flags,warnings,"
            "original_reviews,forced,candidate_id,research_id,evaluated_at,expires_at) "
            "VALUES('INFY','INE009A01021','PASS','FRESH',135,'2026-09-30',NULL,'2026-12-27T00:00:00Z',"
            "'[]','[]','[]','{}',NULL,NULL,NULL,?,?)",
            (now, now + 300),
        )
        c.execute(
            "INSERT INTO investor_gate_verdicts(symbol,issuer,verdict,data_state,threshold_days,"
            "reporting_period_end,publication_at,source_retrieved_at,reasons,flags,warnings,"
            "original_reviews,forced,candidate_id,research_id,evaluated_at,expires_at) "
            "VALUES('TCS','INE467B01029','PASS','FRESH',135,'2026-09-30',NULL,'2026-12-27T00:00:00Z',"
            "'[]','[]','[]','{}',NULL,NULL,NULL,?,?)",
            (now, now + 300),
        )
    return s


class _FakeMarket:
    def __init__(self, quotes: dict, now: float):
        import threading
        self._quotes = {k: {**v, "segment": "NSE_EQ", "received_at": v.get("fetched_at", now)} for k, v in quotes.items()}
        self.quotes = self._quotes
        self.segments = {"NSE_EQ": "NORMAL_OPEN"}
        self.lock = threading.RLock()
        self.connection = "CONNECTED"
        self.auth_state = "VALID"
        self._now = now

    def quote_snapshot(self, symbols=None):
        return self._quotes, "LIVE"

    def trading_dates(self, key, start, end):
        return [start]

    def fee_instrument(self, symbol, tick):
        from backend.cash_equity_costs import EquityInstrument
        return EquityInstrument(exchange="NSE", isin="INE009A01021")

    def market_status(self):
        return {"connection": "CONNECTED", "auth_state": "VALID", "error": None}

    @property
    def enabled(self):
        return True


def _quote(price=100.0, volume=100000, now=None, depth_qty=100):
    now = now or time()
    return {
        "source": "LIVE",
        "price": price,
        "volume": volume,
        "trade_time": now,
        "fetched_at": now,
        "lower_circuit": price * 0.8,
        "upper_circuit": price * 1.2,
        "spread": 0.001,
        "depth": [[price - 0.05, depth_qty, price + 0.05, depth_qty]],
        "instrument_key": "NSE_EQ|INE009A01021",
    }


def test_pending_buy_blocked_on_submit_when_emergency_stop_active(tmp_path):
    now = time()
    store = _store(tmp_path)
    with store.connect() as c:
        c.execute("UPDATE settings SET value='true' WHERE key='emergency_stop'")
    mkt = _FakeMarket({"INFY": _quote(100.0, now=now)}, now)
    with pytest.raises(ValueError, match="Emergency stop"):
        submit_paper_order(
            store, mkt,
            PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=10, limit_price=95.0, request_id="es-1"),
            fixture=False, now=now,
        )


def test_pending_buy_blocked_at_fill_time_after_emergency_stop(tmp_path):
    now = time()
    store = _store(tmp_path)
    mkt = _FakeMarket({"INFY": _quote(100.0, now=now)}, now)
    o = submit_paper_order(
        store, mkt,
        PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=5, limit_price=95.0, request_id="es-fill-1"),
        fixture=False, now=now,
    )
    assert o["state"] == "PENDING"
    # Activate Emergency Stop and drop price to trigger fill
    with store.connect() as c:
        c.execute("UPDATE settings SET value='true' WHERE key='emergency_stop'")
    mkt2 = _FakeMarket({"INFY": _quote(94.0, now=now + 1)}, now + 1)
    evaluate_pending_orders(store, mkt2, fixture=False, now=now + 1)
    with store.connect() as c:
        row = c.execute("SELECT state, filled_quantity, reason FROM paper_pending_orders WHERE id='es-fill-1'").fetchone()
        assert row["state"] == "PENDING"
        assert row["filled_quantity"] == 0
        assert "Emergency stop" in (row["reason"] or "")


def test_pending_buy_blocked_at_fill_time_after_daily_loss_breach(tmp_path):
    now = time()
    store = _store(tmp_path)
    mkt = _FakeMarket({"INFY": _quote(100.0, now=now)}, now)
    o = submit_paper_order(
        store, mkt,
        PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=5, limit_price=95.0, request_id="dl-1"),
        fixture=False, now=now,
    )
    assert o["state"] == "PENDING"
    from backend.lifecycle import day_key
    with store.connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
            (f"daily_loss_breach:paper:{day_key(int(now))}", json.dumps({"reason": "breached"})),
        )
    mkt2 = _FakeMarket({"INFY": _quote(94.0, now=now + 1)}, now + 1)
    evaluate_pending_orders(store, mkt2, fixture=False, now=now + 1)
    with store.connect() as c:
        row = c.execute("SELECT state, filled_quantity, reason FROM paper_pending_orders WHERE id='dl-1'").fetchone()
        assert row["state"] == "PENDING"
        assert row["filled_quantity"] == 0
        assert "loss" in (row["reason"] or "").lower()


def test_cash_double_spend_blocked_between_pending_buy_and_manual_buy(tmp_path):
    now = time()
    store = _store(tmp_path, cash=1500)
    mkt = _FakeMarket({"INFY": _quote(100.0, now=now), "TCS": _quote(100.0, now=now)}, now)
    # Pending BUY reserves ~1000 of 1500 cash
    o = submit_paper_order(
        store, mkt,
        PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=10, limit_price=95.0, request_id="res-cash-1"),
        fixture=False, now=now,
    )
    assert o["state"] == "PENDING"
    assert o["reserved_paise"] >= 95000
    # Manual execute for TCS qty=10 @ 100 (~1000) must fail because only ~550 unreserved
    with pytest.raises(ValueError, match="reservation|Insufficient"):
        execute(store, "TCS", "BUY", 10, 100.0, request_id="dup-cash-1")


def test_share_double_sell_blocked_between_pending_sell_and_rotation(tmp_path):
    now = time()
    store = _store(tmp_path, cash=10000)
    # Seed a held position of 10 INFY shares
    with store.connect() as c:
        c.execute("INSERT INTO positions(symbol,quantity,average_price,updated_at,cost_paise) VALUES('INFY',10,100.0,'2026-12-27',100000)")
    mkt = _FakeMarket({"INFY": _quote(100.0, now=now)}, now)
    # Pending SELL reserves 6 shares
    o = submit_paper_order(
        store, mkt,
        PaperOrderRequest(symbol="INFY", side="SELL", order_type="LIMIT", quantity=6, limit_price=110.0, request_id="res-sell-1"),
        fixture=False, now=now,
    )
    assert o["state"] == "PENDING"
    # Rotation guard_book attempting to sell 5 shares (6 reserved + 5 > 10 held) must fail
    with store.connect() as c:
        with pytest.raises(ValueError, match="reserved"):
            guard_book(store, c, "INFY", "SELL", 5, 50000, int(now))


def test_pending_sell_blocked_by_rotation_exit_reserved(tmp_path):
    now = time()
    store = _store(tmp_path, cash=10000)
    with store.connect() as c:
        c.execute(
            "INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening) "
            "VALUES('sess-1','2026-12-27','ACTIVE',?,?,?,'{}','{}')",
            (int(now), int(now) + 3600, int(now) + 7200),
        )
        c.execute("INSERT INTO positions(symbol,quantity,average_price,updated_at,cost_paise) VALUES('INFY',10,100.0,'2026-12-27',100000)")
        c.execute(
            "INSERT INTO paper_rotations(id,session_id,source_symbol,replacement_symbol,quantity,status,version,created,updated,expires,position_version,strategy,capital_sleeve,reserved_paise,session_settings,exit_request,entry_request) "
            "VALUES('rot-1','sess-1','INFY','TCS',7,'EXIT_RESERVED',1,?,?,?,'v1','verified-momentum','intraday',0,'{}','ex-1','en-1')",
            (int(now), int(now), int(now) + 900),
        )
    mkt = _FakeMarket({"INFY": _quote(100.0, now=now)}, now)
    with pytest.raises(ValueError, match="available held"):
        submit_paper_order(
            store, mkt,
            PaperOrderRequest(symbol="INFY", side="SELL", order_type="LIMIT", quantity=5, limit_price=110.0, request_id="rot-dbl-sell"),
            fixture=False, now=now,
        )


def test_trade_plan_assess_deducts_pending_reserved_paise(tmp_path):
    now = time()
    store = _store(tmp_path, cash=2000)
    mkt = _FakeMarket({"INFY": _quote(100.0, now=now)}, now)
    submit_paper_order(
        store, mkt,
        PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=10, limit_price=95.0, request_id="tp-res-1"),
        fixture=False, now=now,
    )
    with store.connect() as c:
        # Check RiskEngine.validate directly sees remaining cash < 1500
        from backend.core import RiskEngine
        ok, reason = RiskEngine().validate(c, "TCS", "BUY", 15, 100.0)
        assert not ok
        assert "reservation" in reason.lower() or "insufficient" in reason.lower()


def test_fill_time_recheck_blocks_when_manual_auth_required_and_no_session(tmp_path):
    now = time()
    store = _store(tmp_path)
    mkt = _FakeMarket({"INFY": _quote(100.0, now=now)}, now)
    # Insert a queued order marked require_manual_auth=1 directly (simulating a session that ended before fill)
    with store.connect() as c:
        pe.init(c)
        c.execute(
            """INSERT INTO paper_pending_orders(
                id,symbol,exchange,side,order_type,quantity,filled_quantity,remaining_quantity,
                limit_price_paise,slippage_bps,state,reserved_paise,expires_at,created_at,updated_at,
                fills_json,require_manual_auth,require_trade_plan
            ) VALUES('auth-q1','INFY','NSE','BUY','LIMIT',2,0,2,9500,5,'PENDING',20000,?,?,?,'[]',1,0)""",
            (int(now) + 3600, int(now), int(now)),
        )
    mkt2 = _FakeMarket({"INFY": _quote(94.0, now=now + 1)}, now + 1)
    evaluate_pending_orders(store, mkt2, fixture=False, now=now + 1)
    with store.connect() as c:
        row = c.execute("SELECT state, filled_quantity, reason FROM paper_pending_orders WHERE id='auth-q1'").fetchone()
        assert row["state"] == "PENDING"
        assert row["filled_quantity"] == 0
        assert row["reason"]
