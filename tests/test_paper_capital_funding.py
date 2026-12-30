"""Regression tests for audited paper-wallet funding (POST /api/paper/capital)."""

from __future__ import annotations

from pathlib import Path
from time import time

from fastapi.testclient import TestClient

from backend import app as server
from backend.core import Store, set_paper_capital, verify_audit_chain
from backend.lifecycle import SessionSettings, authorize, reconcile


def test_paper_capital_funding_preserves_realized_pnl_and_audit_chain(tmp_path: Path, monkeypatch):
    db = tmp_path / "wallet.db"
    cp_dir = tmp_path / "checkpoints"
    store = Store(str(db))
    monkeypatch.setattr(server, "store", store)

    # Seed one historical realized loss (-₹58.77) matching live ledger semantics
    with store.connect() as conn:
        conn.execute("UPDATE settings SET value='9941.23' WHERE key='cash'")
        conn.execute(
            """INSERT INTO orders(symbol, side, quantity, price, fee, status, created_at,
                                  price_paise, fee_paise, realized_paise, trading_day)
               VALUES ('SYNCOMF','SELL',1,100.0,0.0,'FILLED','2026-12-29T06:00:00Z',10000,0,-5877,'2026-12-29')"""
        )

    client = TestClient(server.app, base_url="http://127.0.0.1")

    # Foreign host rejected
    r_foreign = client.post("/api/paper/capital", json={"cash_rupees": 50000}, headers={"host": "evil.example"})
    assert r_foreign.status_code == 403

    # Bounds enforced
    assert client.post("/api/paper/capital", json={"cash_rupees": 50}).status_code == 422
    assert client.post("/api/paper/capital", json={"cash_rupees": 99_999_999}).status_code == 422

    # Fund wallet to ₹50,000
    r_ok = client.post("/api/paper/capital", json={"cash_rupees": 50000})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["cash"] == 50000.0
    assert body["cash_paise"] == 5_000_000
    assert body["delta_paise"] == 4_005_877
    assert body["starting_capital_paise"] == 5_005_877

    # Dashboard & Guardian reflect exact wallet balance and shifted starting capital
    dash = client.get("/api/dashboard").json()
    assert dash["cash"] == 50000.0
    assert dash["equity"] == 50000.0
    assert dash["starting_capital"] == 50058.77
    assert dash["realized_net_paise"] == -5877

    gpos = client.get("/api/guardian/positions").json()
    assert gpos["starting_capital_paise"] == 5_005_877
    assert gpos["net_pnl_paise"] == -5877

    # Ledger reconciliation and audit chain stay clean
    with store.connect() as conn:
        assert reconcile(conn)["unresolved"] == 0
        assert verify_audit_chain(conn, cp_dir)["ok"] is True

    # Next session opens with ₹50,000 opening cash
    sid = authorize(store, SessionSettings(mode="monitor", ai_calls=0, capital_rupees=50000), int(time()) + 3600)
    with store.connect() as conn:
        opening = conn.execute("SELECT opening FROM trading_sessions WHERE id=?", (sid,)).fetchone()[0]
    assert '"cash_paise": 5000000' in opening

    # Cannot adjust wallet while a session is active
    r_active = client.post("/api/paper/capital", json={"cash_rupees": 75000})
    assert r_active.status_code == 400
    assert "active session" in r_active.json()["detail"].lower()


def test_set_paper_capital_rejects_below_reserved_cash(tmp_path: Path):
    from backend import paper_execution

    store = Store(str(tmp_path / "reserved.db"))
    with store.connect() as conn:
        paper_execution.init(conn)
        conn.execute("UPDATE settings SET value='10000.00' WHERE key='cash'")
        conn.execute(
            """INSERT INTO paper_pending_orders(
                   id, symbol, side, order_type, quantity, filled_quantity, remaining_quantity,
                   limit_price_paise, state, reserved_paise, created_at, updated_at, expires_at
               ) VALUES ('p1','INFY','BUY','LIMIT',1,0,1,500000,'PENDING',500000,1000,1000,9999999999)"""
        )
    try:
        set_paper_capital(store, 1000)
        raise AssertionError("Expected ValueError when capital < reserved cash")
    except ValueError as exc:
        assert "reserved" in str(exc).lower()
