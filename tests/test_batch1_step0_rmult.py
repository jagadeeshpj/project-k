import json

from fastapi.testclient import TestClient

from backend import app as server
from backend.cash_equity_costs import compute_r_multiple
from backend.core import Store, execute
from tests.gate_helpers import seed_pass


def _install_marks(monkeypatch, marks: dict[str, float | None]):
    def _position_marks(symbols):
        out = {}
        for sym in symbols:
            price = marks.get(sym)
            if price is not None:
                out[sym] = {"price": price, "valid": True, "quote_source": "STUB"}
            else:
                out[sym] = {"price": None, "valid": False, "quote_source": "NONE"}
        return out

    monkeypatch.setattr(server.market, "quote_snapshot", lambda: ({}, "STALE"))
    monkeypatch.setattr(server.market, "position_marks", _position_marks)


def test_compute_r_multiple_edge_cases():
    assert compute_r_multiple(0, 1000) == 0.0
    assert compute_r_multiple(1500, 1000) == 1.5
    assert compute_r_multiple(-292, 4162) == -0.07
    assert compute_r_multiple(-545, 1721) == -0.32
    assert compute_r_multiple(-75, 3505) == -0.02
    assert compute_r_multiple(100, 0) is None
    assert compute_r_multiple(100, -500) is None
    assert compute_r_multiple(100, None) is None


def test_guardian_reproduces_qpower_and_orienthot_r_multiples(tmp_path, monkeypatch):
    store = Store(tmp_path / "rmult.db")
    monkeypatch.setattr(server, "store", store)

    # Seed ORIENTHOT: qty=4, entry=180.18, stop=176.58, target=187.39, fee=89p, net_risk=1721p
    seed_pass(store, "ORIENTHOT")
    orient = execute(store, "ORIENTHOT", "BUY", 4, 180.18, request_id="test-orient-buy")
    # Seed QPOWER: qty=1, entry=1750.75, stop=1715.70, target=1820.80, fee=217p, net_risk=4162p
    seed_pass(store, "QPOWER")
    qpower = execute(store, "QPOWER", "BUY", 1, 1750.75, request_id="test-qpower-buy")

    with store.connect() as conn:
        conn.execute(
            "INSERT INTO managed_positions(symbol, stop, target) VALUES (?, ?, ?)",
            ("ORIENTHOT", 176.58, 187.39),
        )
        conn.execute("UPDATE orders SET fee_paise=89, fee=0.89 WHERE id=?", (orient["id"],))
        conn.execute(
            "INSERT INTO paper_order_sizing(order_id, details) VALUES (?, ?)",
            (orient["id"], json.dumps({"net_risk_paise": 1721})),
        )

        conn.execute(
            "INSERT INTO managed_positions(symbol, stop, target) VALUES (?, ?, ?)",
            ("QPOWER", 1715.70, 1820.80),
        )
        conn.execute("UPDATE orders SET fee_paise=217, fee=2.17 WHERE id=?", (qpower["id"],))
        conn.execute(
            "INSERT INTO paper_order_sizing(order_id, details) VALUES (?, ?)",
            (qpower["id"], json.dumps({"net_risk_paise": 4162})),
        )

    _install_marks(monkeypatch, {"ORIENTHOT": 179.04, "QPOWER": 1750.00})
    resp = TestClient(server.app, base_url="http://localhost").get("/api/guardian/positions")
    assert resp.status_code == 200
    by_sym = {row["symbol"]: row for row in resp.json()["positions"]}

    qp_rr = by_sym["QPOWER"]["risk_reward"]
    assert qp_rr["r_multiple_current"] == -0.07
    assert qp_rr["r_multiple_gross"] == -0.02

    oh_rr = by_sym["ORIENTHOT"]["risk_reward"]
    assert oh_rr["r_multiple_current"] == -0.32
    assert oh_rr["r_multiple_gross"] == -0.32


def test_guardian_r_multiple_fallback_without_sizing_and_missing_mark(tmp_path, monkeypatch):
    store = Store(tmp_path / "rmult_fb.db")
    monkeypatch.setattr(server, "store", store)

    seed_pass(store, "INFY")
    infy = execute(store, "INFY", "BUY", 2, 100.00, request_id="test-infy-buy")
    seed_pass(store, "TCS")
    tcs = execute(store, "TCS", "BUY", 1, 200.00, request_id="test-tcs-buy")

    with store.connect() as conn:
        conn.execute("INSERT INTO managed_positions(symbol, stop, target) VALUES (?, ?, ?)", ("INFY", 95.00, 115.00))
        conn.execute("UPDATE orders SET fee_paise=50, fee=0.50 WHERE id=?", (infy["id"],))
        conn.execute("INSERT INTO managed_positions(symbol, stop, target) VALUES (?, ?, ?)", ("TCS", 190.00, 220.00))
        conn.execute("UPDATE orders SET fee_paise=100, fee=1.00 WHERE id=?", (tcs["id"],))

    # Fallback net_risk_paise for INFY = 2 * (10000 - 9500) + 50 = 1050p
    # At mark 99.00: unrl = -200p, net_pnl = -200 - 50 = -250p => -250 / 1050 = -0.24R
    # Gross = (99 - 100) / (100 - 95) = -0.2R
    _install_marks(monkeypatch, {"INFY": 99.00, "TCS": None})
    resp = TestClient(server.app, base_url="http://localhost").get("/api/guardian/positions")
    assert resp.status_code == 200
    by_sym = {row["symbol"]: row for row in resp.json()["positions"]}

    assert by_sym["INFY"]["risk_reward"]["r_multiple_current"] == -0.24
    assert by_sym["INFY"]["risk_reward"]["r_multiple_gross"] == -0.2
    assert by_sym["TCS"]["risk_reward"]["r_multiple_current"] is None
    assert by_sym["TCS"]["risk_reward"]["r_multiple_gross"] is None
