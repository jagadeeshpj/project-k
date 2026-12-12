import json
from datetime import datetime, timedelta, timezone
import socket
import urllib.request

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import real_broker, trading_mode
from backend.core import Store, utcnow
from backend.engine import ROLES
from backend.trading_mode import RealTradingLocked, mode, readiness, trading_mode_router


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "tm.db"))


@pytest.fixture
def client(store):
    app = FastAPI()
    app.include_router(trading_mode_router(lambda: store))
    return TestClient(app, base_url="http://localhost")


def seed_decision(store, symbol, buys, *, votes=None, created=None):
    votes = votes or [{"agent": role, "verdict": "BUY" if i < buys else "HOLD", "objections": [], "source": "x"}
                      for i, role in enumerate(ROLES)]
    with store.connect() as c:
        c.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES (?,?,?,?,?)",
                  (symbol, 70, "BUY" if buys == len(ROLES) else "HOLD", json.dumps(votes), created or utcnow()))


def approval_ok(store):
    with store.connect() as c:
        return real_broker.approvals(c, "INFY")["ok"]


def full_votes():
    return [{"agent": role, "verdict": "BUY", "objections": [], "source": "x"} for role in ROLES]


def test_approval_strictness(store):
    seed_decision(store, "INFY", len(ROLES), votes=full_votes() + [full_votes()[0]])
    assert not approval_ok(store)  # duplicate role, 6 reports
    bad = full_votes(); bad[0]["source"] = ""
    seed_decision(store, "INFY", len(ROLES), votes=bad)
    assert not approval_ok(store)  # missing source
    old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    seed_decision(store, "INFY", len(ROLES), created=old)
    assert not approval_ok(store)  # stale
    seed_decision(store, "INFY", len(ROLES))
    assert approval_ok(store)


def test_lock_constant_and_settings_row(store, monkeypatch):
    assert trading_mode.REAL_ORDERS_PERMITTED is False
    monkeypatch.setenv("REAL_ORDERS_PERMITTED", "true")
    monkeypatch.setenv("TRADING_MODE", "REAL")
    with store.connect() as c:
        assert mode(c) == "PAPER"
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('trading_mode','REAL')")
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('REAL_ORDERS_PERMITTED','true')")
        assert mode(c) == "PAPER"
        r = readiness(c)
    assert r["mode"] == "REAL" and r["effective_mode"] == "PAPER" and r["real_locked"] is True
    assert not next(x for x in r["checks"] if x["name"] == "Build lock")["ok"]


def test_put_real_is_423_with_audit_and_paper_ok(client, store):
    r = client.put("/api/trading-mode", json={"mode": "REAL"})
    assert r.status_code == 423 and "locked" in r.json()["detail"].lower()
    with store.connect() as c:
        rows = c.execute("SELECT detail FROM audit_log WHERE event='trading_mode_request'").fetchall()
        assert len(rows) == 1 and json.loads(rows[0][0])["granted"] is False
        assert mode(c) == "PAPER"
    r = client.put("/api/trading-mode", json={"mode": "PAPER"})
    assert r.status_code == 200 and r.json()["effective_mode"] == "PAPER"
    assert client.get("/api/trading-mode").json()["real_locked"] is True
    assert client.get("/api/trading-mode", headers={"origin": "http://evil.example"}).status_code == 403
    assert client.put("/api/trading-mode", json={"mode": "BOGUS"}).status_code == 422


def test_put_rejects_non_local_origin(client):
    r = client.put("/api/trading-mode", json={"mode": "PAPER"}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403


def test_place_order_raises_without_io(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network touched")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(RealTradingLocked):
        real_broker.place_order(None, "INFY", "BUY", 1, 100.0, "plan")
    with pytest.raises(RealTradingLocked):
        real_broker.place_order()


def test_preview_four_of_five_blocked_no_io(store, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network touched")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    seed_decision(store, "INFY", len(ROLES) - 1)
    with store.connect() as c:
        r = real_broker.preview_order(c, "infy", "BUY", 1, 100.0, "no-plan")
    by = {x["name"]: x for x in r["checks"]}
    assert r["blocked"] and r["transmitted"] is False and r["can_place"] is False and r["dry_run"]
    assert not by["Five-specialist approval"]["ok"]
    for name in ("Build lock", "Investor gate", "Explicit per-order confirmation", "Trade plan"):
        assert not by[name]["ok"] and name in r["blocked_by"]


def test_preview_five_of_five_still_blocked_by_lock(store):
    seed_decision(store, "INFY", len(ROLES))
    with store.connect() as c:
        c.execute("UPDATE settings SET value='99999999' WHERE key='cash'")
        assert not {x["name"]: x for x in real_broker.preview_order(c, "INFY", "BUY", 1, 100.0, None)["checks"]}["Independent risk validation"]["ok"]  # paper cash is not real cash
        c.execute("INSERT INTO real_cash_events(kind,amount_paise,created_at) VALUES ('DEPOSIT',100000000,?)", (utcnow(),))
        r = real_broker.preview_order(c, "INFY", "BUY", 1, 100.0, None)
    by = {x["name"]: x for x in r["checks"]}
    assert by["Five-specialist approval"]["ok"] and by["Independent risk validation"]["ok"]
    assert by["Emergency Stop"]["ok"] and r["blocked"] and r["confirmation"]["digest"]


def test_readiness_reports_realrisk_and_confirmation_implemented_but_locked(store):
    with store.connect() as c:
        by = {x["name"]: x for x in readiness(c)["checks"]}
    for name in ("Real-ledger risk engine", "Per-order confirmation"):
        assert by[name]["ok"] is False and "implemented" in by[name]["detail"].lower() and "locked" in by[name]["detail"].lower()


def test_preview_emergency_stop_and_bad_input(store):
    with store.connect() as c:
        c.execute("UPDATE settings SET value='true' WHERE key='emergency_stop'")
        r = real_broker.preview_order(c, "INFY", "BUY", "x", float("nan"), None)
    by = {x["name"]: x for x in r["checks"]}
    assert not by["Emergency Stop"]["ok"] and not by["Independent risk validation"]["ok"] and r["blocked"]


def test_paper_mode_unaffected(store):
    from backend.core import execute
    from tests.gate_helpers import seed_pass
    seed_pass(store, "INFY")
    with store.connect() as c:
        assert mode(c) == "PAPER"
    execute(store, "INFY", "BUY", 1, 100, "paper-1")
    assert any(o["symbol"] == "INFY" for o in store.orders())
