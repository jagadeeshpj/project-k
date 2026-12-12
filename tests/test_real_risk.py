import json
import re
import socket

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import daily_loss, real_risk
from backend.core import Store, utcnow
from backend.real_risk import real_risk_router, validate_real

PAPER = re.compile(r"\b(positions|orders|order_requests|managed_positions|paper_\w+)\b")


@pytest.fixture
def store(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network touched")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    # contract stub for daily_loss.marks_for_holdings: held shares marked flat at their average price
    monkeypatch.setattr(daily_loss, "marks_for_holdings", lambda conn, ledger, now: (
        {r[0]: r[1] for r in conn.execute("SELECT symbol,average_price_paise FROM real_positions WHERE quantity>0")}, []), raising=False)
    return Store(str(tmp_path / "rr.db"))


def deposit(c, paise):
    c.execute("INSERT INTO real_cash_events(kind,amount_paise,created_at) VALUES ('DEPOSIT',?,?)", (paise, utcnow()))


def hold(c, symbol, qty, avg_paise):
    c.execute("INSERT INTO real_positions(symbol,quantity,average_price_paise,updated_at) VALUES (?,?,?,?)", (symbol, qty, avg_paise, utcnow()))


def test_no_paper_table_reads_and_paper_cash_ignored(store):
    with store.connect() as c:
        c.execute("UPDATE settings SET value='99999999' WHERE key='cash'")  # huge paper cash must not count
        c.execute("INSERT INTO positions(symbol,quantity,average_price,updated_at) VALUES ('TCS',100,10,'t')")
        statements = []
        c.set_trace_callback(statements.append)
        buy = validate_real(c, "INFY", "BUY", 1, 10000)
        sell = validate_real(c, "TCS", "SELL", 1, 10000, protective=True)
        c.set_trace_callback(None)
    assert not buy["ok"] and any("cash" in r.lower() for r in buy["reasons"])
    assert not sell["ok"] and any("held" in r.lower() for r in sell["reasons"])
    assert statements and not [s for s in statements if PAPER.search(s.replace("real_positions", "").replace("real_orders", ""))]
    assert all("key='cash'" not in s for s in statements)


def test_buy_limits_enforced(store):
    with store.connect() as c:
        deposit(c, 1_000_000_00)  # Rs 10 lakh
        assert validate_real(c, "INFY", "BUY", 1, 500_00)["ok"]
        r = validate_real(c, "INFY", "BUY", 100, 500_00)  # Rs 50,000 > default order cap
        assert not r["ok"] and any("order value" in x.lower() for x in r["reasons"])
        assert r["limits"]["max_order_paise"] == real_risk.RealRiskLimits().max_order_rupees * 100
        for s in ("A", "B", "C"):
            hold(c, s, 1, 100_00)
        r = validate_real(c, "INFY", "BUY", 1, 500_00)
        assert not r["ok"] and any("open positions" in x.lower() for x in r["reasons"])
        assert validate_real(c, "A", "BUY", 1, 500_00)["ok"]  # adding to held name is not a new position


def test_position_pct_daily_loss_and_order_count(store):
    with store.connect() as c:
        deposit(c, 50_000_00)  # Rs 50k capital -> 10% = Rs 5,000
        r = validate_real(c, "INFY", "BUY", 6, 1000_00)
        assert not r["ok"] and any("% of capital" in x for x in r["reasons"])
        assert validate_real(c, "INFY", "BUY", 4, 1000_00)["ok"]
        for side, price in (("BUY", 1000_00), ("SELL", 750_00)):  # Rs 2,500 realized loss today (IST), from fills
            oid = c.execute("INSERT INTO real_orders(symbol,side,quantity,price_paise,status,created_at) VALUES ('Y',?,10,?,'FILLED',?)",
                            (side, price, utcnow())).lastrowid
            c.execute("INSERT INTO real_fills(real_order_id,quantity,price_paise,filled_at,created_at) VALUES (?,10,?,?,?)",
                      (oid, price, utcnow(), utcnow()))
        r = validate_real(c, "INFY", "BUY", 1, 100_00)
        assert not r["ok"] and any("daily loss" in x.lower() for x in r["reasons"])
    with store.connect() as c:
        c.execute("DELETE FROM real_fills")
        c.execute("DELETE FROM settings WHERE key LIKE 'daily_loss_breach:%'")  # the breach otherwise persists all IST day
        for i in range(3):
            c.execute("INSERT INTO real_orders(symbol,side,quantity,price_paise,status,created_at) VALUES ('X','BUY',1,1,'FILLED',?)", (utcnow(),))
        r = validate_real(c, "INFY", "BUY", 1, 100_00)
        assert not r["ok"] and any("orders today" in x.lower() for x in r["reasons"])


def test_sells_and_protective_exits(store):
    with store.connect() as c:
        deposit(c, 10_000_00)
        hold(c, "INFY", 10, 1000_00)
        assert not validate_real(c, "INFY", "SELL", 11, 1000_00, protective=True)["ok"]
        assert not validate_real(c, "TCS", "SELL", 1, 1000_00)["ok"]
        r = validate_real(c, "INFY", "SELL", 10, 1000_00)  # Rs 10,000 at cap -> ok; check over-cap below
        assert r["ok"]
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('real_risk_limits',?)",
                  (json.dumps({"max_order_rupees": 1000, "max_orders_per_day": 0}),))
        assert not validate_real(c, "INFY", "SELL", 10, 1000_00)["ok"]
        assert validate_real(c, "INFY", "SELL", 10, 1000_00, protective=True)["ok"]  # exit past exposure limits
        assert not validate_real(c, "INFY", "BUY", 1, 1_00, protective=True)["ok"]


@pytest.mark.parametrize("args", [("", "BUY", 1, 100), ("INFY", "HOLD", 1, 100), ("INFY", "BUY", 0, 100),
                                  ("INFY", "BUY", True, 100), ("INFY", "BUY", 1, 1.5), ("INFY", "BUY", 1, -1)])
def test_bad_input_refused(store, args):
    with store.connect() as c:
        deposit(c, 10_000_00)
        assert not validate_real(c, *args)["ok"]


def test_routes_guard_validate_and_audit(tmp_path):  # TestClient's loop needs a socketpair
    store = Store(str(tmp_path / 'r.db'))
    app = FastAPI()
    app.include_router(real_risk_router(lambda: store))
    client = TestClient(app, base_url="http://localhost")
    assert client.get("/api/real-risk-limits").json() == real_risk.RealRiskLimits().model_dump()
    body = {**real_risk.RealRiskLimits().model_dump(), "max_order_rupees": 5000}
    assert client.put("/api/real-risk-limits", json=body).json()["max_order_rupees"] == 5000
    assert client.put("/api/real-risk-limits", json={**body, "bogus": 1}).status_code == 422
    assert client.put("/api/real-risk-limits", json={**body, "max_order_rupees": -1}).status_code == 422
    assert client.put("/api/real-risk-limits", json=body, headers={"origin": "http://evil.example"}).status_code == 403
    assert client.get("/api/real-risk-limits", headers={"origin": "http://evil.example"}).status_code == 403
    with store.connect() as c:
        rows = c.execute("SELECT detail FROM audit_log WHERE event='real_risk_limits_updated'").fetchall()
        assert len(rows) == 1 and json.loads(rows[0][0])["max_order_rupees"] == 5000
        assert real_risk.load(c).max_order_rupees == 5000
