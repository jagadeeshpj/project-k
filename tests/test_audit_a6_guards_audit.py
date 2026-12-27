"""Tests for Task A6 localhost guards, settings audit logs, and exception warnings."""
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.app as nexus_app
from backend.activity_routes import activity_router
from backend.core import Store, verify_audit_chain
from backend.investment import investment_router
from backend.order_flow_service import OrderFlowService


def test_a6_notifications_settings_writes_audit_log(tmp_path):
    store = Store(str(tmp_path / "notif.db"))
    app = FastAPI()
    app.include_router(activity_router(lambda: store, type("M", (), {"lock": __import__("threading").Lock(), "catalog": {}})(), lambda: True))
    client = TestClient(app, base_url="http://127.0.0.1:8001")

    res = client.put("/api/workstation/notifications", json={"desktop": False, "sound": False, "do_not_disturb": True, "muted": []})
    assert res.status_code == 200
    with store.connect() as conn:
        events = [r[0] for r in conn.execute("SELECT event FROM audit_log").fetchall()]
        chain = verify_audit_chain(conn, store.checkpoint_dir)
    assert "notification_settings_updated" in events
    assert chain == {"ok": True, "problems": []}


def test_a6_investment_settings_writes_audit_log(tmp_path):
    store = Store(str(tmp_path / "inv.db"))
    app = FastAPI()
    app.include_router(investment_router(None, lambda: store))
    client = TestClient(app, base_url="http://127.0.0.1:8001")

    res = client.put("/api/investment/settings", json={})
    assert res.status_code == 200
    with store.connect() as conn:
        events = [r[0] for r in conn.execute("SELECT event FROM audit_log").fetchall()]
        chain = verify_audit_chain(conn, store.checkpoint_dir)
    assert "ipo_research_preferences_updated" in events or any("ipo" in e or "investment" in e for e in events)
    assert chain == {"ok": True, "problems": []}


def test_a6_app_preferences_and_backtests_enforce_localhost_guard(tmp_path, monkeypatch):
    client = TestClient(nexus_app.app, base_url="http://evil.example:8001")
    r_pref = client.put("/api/preferences", json={"symbol": "INFY"})
    assert r_pref.status_code == 403
    r_bt = client.post("/api/backtests", json={})
    assert r_bt.status_code == 403


def test_a6_app_perf_settings_writes_audit_log(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "perf.db"))
    monkeypatch.setattr(nexus_app, "store", store)
    client = TestClient(nexus_app.app, base_url="http://127.0.0.1:8001")
    res = client.put("/api/perf/settings", json={"enabled": True})
    assert res.status_code == 200
    with store.connect() as conn:
        events = [r[0] for r in conn.execute("SELECT event FROM audit_log").fetchall()]
        chain = verify_audit_chain(conn, store.checkpoint_dir)
    assert "perf_settings_updated" in events
    assert chain == {"ok": True, "problems": []}


def test_a6_order_flow_service_logs_exception_instead_of_swallowing(tmp_path, caplog):
    class _BrokenStore:
        def connect(self):
            raise RuntimeError("boom db")

    svc = OrderFlowService(lambda: _BrokenStore(), None, lambda: False)
    with caplog.at_level(logging.WARNING, logger="backend.order_flow_service"):
        out = svc.symbol_ai_evidence("INFY")
    assert out is None
    assert any("order_flow summary failed" in r.message for r in caplog.records)
