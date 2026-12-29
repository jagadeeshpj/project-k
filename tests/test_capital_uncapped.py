"""Regression tests verifying capital_rupees has no artificial 10,000 INR cap
and supports None (uncapped) while strictly preserving available-cash,
PAPER_BUY_CAP, reservation, and Risk Guardian limits.
"""

from __future__ import annotations

from time import time

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from backend import app as server
from backend import strategy_book as sb
from backend.cash_equity_costs import EquityInstrument, horizon_cost_feasibility
from backend.core import (
    PAPER_BUY_CAP,
    Store,
    paper_order_terms,
    precheck_paper_costs,
    size_managed_buy,
)
from backend.lifecycle import SessionSettings, authorize, day_key, guard_entry, paise, settings_of


def _instrument() -> EquityInstrument:
    return EquityInstrument(exchange="NSE", isin="INE009A01021")


def test_put_strategies_accepts_large_and_null_capital(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "strat.db"))
    monkeypatch.setattr(server, "store", store)
    client = TestClient(server.app, base_url="http://127.0.0.1")

    # Large INR value (500,000) succeeds
    body = client.get("/api/strategies").json()
    body["strategies"]["intraday"]["authorized"] = True
    body["strategies"]["intraday"]["capital_rupees"] = 500_000
    r = client.put("/api/strategies", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["strategies"]["intraday"]["capital_rupees"] == 500_000

    # null (uncapped) succeeds
    body["strategies"]["intraday"]["capital_rupees"] = None
    r2 = client.put("/api/strategies", json=body)
    assert r2.status_code == 200, r2.text
    assert r2.json()["strategies"]["intraday"]["capital_rupees"] is None


def test_session_settings_accepts_large_and_none_capital():
    high = SessionSettings(mode="paper", capital_rupees=500_000)
    assert high.capital_rupees == 500_000

    uncapped = SessionSettings(mode="paper", capital_rupees=None)
    assert uncapped.capital_rupees is None

    with pytest.raises(ValidationError):
        SessionSettings(mode="paper", capital_rupees=50)


@pytest.mark.parametrize("cap", [None, 500_000])
def test_sizing_and_guards_still_enforce_real_cash_and_risk_limits(tmp_path, cap):
    store = Store(str(tmp_path / "cap.db"))
    now = int(time())
    sid = authorize(
        store,
        SessionSettings(mode="paper", capital_rupees=cap, max_position_risk_rupees=250, end_policy="close_intraday"),
        now + 3600,
    )
    sb.authorize(store, "intraday", capital_rupees=cap, max_positions=3, max_trade_risk_rupees=250)

    with store.connect() as conn:
        cash_paise = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
        assert sb.capital_room(conn, "intraday") >= cash_paise
        # Guard allows affordable amount and does not raise TypeError for None
        s = sb.guard(conn, "intraday", 1000 * 100, risk_paise=20 * 100)
        assert s.authorized is True
        # Guard still blocks per-trade risk limit even when capital is uncapped
        with pytest.raises(ValueError, match="risk limit"):
            sb.guard(conn, "intraday", 1000 * 100, risk_paise=300 * 100)
        # Session entry guard does not crash when capital_rupees is None
        guard_entry(conn, sid, "INFY", 1000 * 100, now=now)

        # Sizing strictly respects live cash, PAPER_BUY_CAP, and stop-risk budget
        session = conn.execute("SELECT * FROM trading_sessions WHERE id=?", (sid,)).fetchone()
        cfg = settings_of(session)
        terms = paper_order_terms(conn, "INFY", _instrument(), managed=True, session=session, strategy="intraday")
        sized = size_managed_buy(
            conn, session, cfg, paise(100.0), paise(98.0), 10_000_000,
            terms, day_key(), strategy="intraday", marks={},
        )
        assert sized["settlement_paise"] <= cash_paise
        assert sized["gross_paise"] <= PAPER_BUY_CAP * 100
        assert sized["quantity"] >= 1

    # precheck_paper_costs works cleanly with None / high capital
    with store.connect() as conn:
        session = conn.execute("SELECT * FROM trading_sessions WHERE id=?", (sid,)).fetchone()
    check = precheck_paper_costs(store, session, "INFY", _instrument(), paise(100.0), 10)
    assert "conclusion" in check


def test_prescreen_handles_none_capital_using_live_cash(tmp_path):
    store = Store(str(tmp_path / "feas.db"))
    sb.authorize(store, "intraday", capital_rupees=None, stop_pct=2.0, target_pct=4.5, min_reward_risk=1.5)
    with store.connect() as conn:
        plan = sb.load(conn).strategies["intraday"]
        cash_row = conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()
        cash_paise = paise(cash_row[0])
    assert plan.capital_rupees is None
    feas = horizon_cost_feasibility(
        "intraday", paise(100.0), cash_paise, 10,
        stop_pct=plan.stop_pct, target_pct=plan.target_pct, min_reward_risk=plan.min_reward_risk,
        slippage_bps=5, impact_bps=5,
    )
    assert "feasible" in feas and feas["net_reward_risk"] > 0
