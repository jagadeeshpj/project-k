"""Regression tests for Task A2: enforce investor-gate expiry on manual and queued BUY paths."""

from __future__ import annotations

from time import time

import pytest

from backend import paper_execution as pe
from backend.core import Store, execute
from backend.investor_gate import require_investor_gate
from backend.paper_execution import PaperOrderRequest, evaluate_pending_orders, submit_paper_order


def _store(tmp_path, expires_offset: int):
    s = Store(tmp_path / "a2.db")
    now = int(time())
    with s.connect() as c:
        pe.init(c)
        c.execute("UPDATE settings SET value='10000' WHERE key='cash'")
        c.execute("UPDATE settings SET value='false' WHERE key='emergency_stop'")
        c.execute(
            "INSERT INTO investor_gate_verdicts(symbol,issuer,verdict,data_state,threshold_days,"
            "reporting_period_end,publication_at,source_retrieved_at,reasons,flags,warnings,"
            "original_reviews,forced,candidate_id,research_id,evaluated_at,expires_at) "
            "VALUES('INFY','INE009A01021','PASS','FRESH',135,'2026-09-30',NULL,'2026-12-27T00:00:00Z',"
            "'[]','[]','[]','{}',NULL,NULL,NULL,?,?)",
            (now - 600, now + expires_offset),
        )
    return s, now


class _FakeMarket:
    def __init__(self, price=100.0, now=None):
        import threading
        self.connection = "CONNECTED"
        self.auth_state = "VALID"
        self._now = now or time()
        self._price = price
        self.lock = threading.RLock()
        self.segments = {"NSE_EQ": "NORMAL_OPEN"}
        self.quotes = {
            "INFY": {
                "source": "LIVE",
                "segment": "NSE_EQ",
                "price": self._price,
                "volume": 100000,
                "trade_time": self._now,
                "fetched_at": self._now,
                "received_at": self._now,
                "lower_circuit": self._price * 0.8,
                "upper_circuit": self._price * 1.2,
                "spread": 0.001,
                "depth": [[self._price - 0.05, 100, self._price + 0.05, 100]],
                "instrument_key": "NSE_EQ|INE009A01021",
            }
        }

    def quote_snapshot(self, symbols=None):
        return self.quotes, "LIVE"

    def market_status(self):
        return {"connection": "CONNECTED", "auth_state": "VALID", "error": None}

    @property
    def enabled(self):
        return True

    def fee_instrument(self, symbol, tick):
        from backend.cash_equity_costs import EquityInstrument
        return EquityInstrument(exchange="NSE", isin="INE009A01021")

    def trading_dates(self, key, start, end):
        return [start]


def test_require_investor_gate_rejects_expired_pass_on_manual_buy(tmp_path):
    store, now = _store(tmp_path, expires_offset=-1)
    with store.connect() as c:
        with pytest.raises(ValueError, match="expired"):
            require_investor_gate(c, "INFY", "BUY", protective=False, autonomous=False, now=now)


def test_manual_execute_rejects_expired_pass(tmp_path):
    store, now = _store(tmp_path, expires_offset=-5)
    with pytest.raises(ValueError, match="expired"):
        execute(store, "INFY", "BUY", 2, 100.0, request_id="a2-manual-exp")


def test_queued_order_submit_rejects_expired_pass(tmp_path):
    store, now = _store(tmp_path, expires_offset=-5)
    mkt = _FakeMarket(100.0, now=now)
    with pytest.raises(ValueError, match="expired"):
        submit_paper_order(
            store, mkt,
            PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=2, limit_price=95.0, request_id="a2-q-sub"),
            fixture=True, now=now,
        )


def test_queued_order_fill_rejects_pass_expired_after_submit(tmp_path):
    store, now = _store(tmp_path, expires_offset=10)
    mkt = _FakeMarket(100.0, now=now)
    o = submit_paper_order(
        store, mkt,
        PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=2, limit_price=95.0, request_id="a2-q-fill"),
        fixture=False, now=now,
    )
    assert o["state"] == "PENDING"
    mkt2 = _FakeMarket(94.0, now=now + 20)
    evaluate_pending_orders(store, mkt2, fixture=False, now=now + 20)
    with store.connect() as c:
        row = c.execute("SELECT state, filled_quantity, reason FROM paper_pending_orders WHERE id='a2-q-fill'").fetchone()
        assert row["state"] == "PENDING"
        assert row["filled_quantity"] == 0
        assert "expired" in (row["reason"] or "").lower()
