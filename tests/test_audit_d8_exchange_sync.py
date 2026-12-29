"""D8 exchange sync & A6 callback warning tests."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.core import Store, verify_audit_chain
from backend.discovery_policy import active_exchange, discovery_router, policy_for, set_active_exchange
from backend.research import research_router
from backend.upstox import MarketSettings, UpstoxMarket
from backend.upstox_routes import upstox_router


class _MemVault:
    def __init__(self, path: Path, value: str | None = None):
        self.path = path
        self._value = value
        if value is not None:
            self.path.write_text("present", encoding="utf-8")

    def save(self, secret: str) -> None:
        self._value = secret
        self.path.write_text("present", encoding="utf-8")

    def load(self) -> str | None:
        return self._value


def _make_store(tmp_path: Path, name: str = "d8.db") -> Store:
    s = Store(str(tmp_path / name))
    s.init()
    return s


def _make_market(tmp_path: Path, secret: str | None = None) -> UpstoxMarket:
    mkt = UpstoxMarket(token_store=_MemVault(tmp_path / "vault.tok", secret))

    async def noop(_cfg):
        return None

    mkt.change_connection = noop
    return mkt


def _read_layers(store: Store) -> tuple[str, str, dict]:
    with store.connect() as conn:
        focus = conn.execute("SELECT value FROM settings WHERE key='exchange_focus'").fetchone()[0]
        pol = json.loads(conn.execute("SELECT value FROM settings WHERE key='market_discovery_policy'").fetchone()[0])
        up = json.loads(conn.execute("SELECT value FROM settings WHERE key='upstox_market'").fetchone()[0])
    return focus, pol["exchange"], up


def _audit_rows(store: Store) -> list[dict]:
    with store.connect() as conn:
        return [
            {"event": r["event"], "actor": r["actor"], "detail": json.loads(r["detail"])}
            for r in conn.execute("SELECT event, actor, detail FROM audit_log ORDER BY id")
        ]


def test_set_active_exchange_normalizes_validates_and_preserves_fields(tmp_path):
    store = _make_store(tmp_path)
    store.set_setting(
        "upstox_market",
        json.dumps({"exchange": "BOTH", "universe_limit": 777, "scan_batch_size": 120, "custom_note": "keep-me"}),
    )

    assert set_active_exchange(store, " nse ", actor="operator", source="unit") == "NSE"
    focus, pol_ex, up_cfg = _read_layers(store)
    assert (focus, pol_ex, up_cfg["exchange"]) == ("NSE", "NSE", "NSE")
    assert up_cfg["universe_limit"] == 777
    assert up_cfg["scan_batch_size"] == 120
    assert up_cfg["custom_note"] == "keep-me"

    assert set_active_exchange(store, "bse", actor="user", source="unit2") == "BSE"
    focus, pol_ex, up_cfg = _read_layers(store)
    assert (focus, pol_ex, up_cfg["exchange"]) == ("BSE", "BSE", "BSE")

    with pytest.raises(ValueError, match="Unsupported exchange"):
        set_active_exchange(store, "NYSE")

    rows = _audit_rows(store)
    assert [(r["event"], r["actor"], r["detail"]) for r in rows] == [
        ("exchange_focus_updated", "operator", {"exchange": "NSE", "source": "unit"}),
        ("exchange_focus_updated", "user", {"exchange": "BSE", "source": "unit2"}),
    ]
    with store.connect() as conn:
        assert verify_audit_chain(conn, store.checkpoint_dir)["ok"]


def test_set_active_exchange_rolls_back_atomically_on_audit_failure(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    set_active_exchange(store, "NSE", source="seed")

    def boom(*_args, **_kwargs):
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(store, "audit", boom)
    with pytest.raises(RuntimeError, match="audit write failed"):
        set_active_exchange(store, "BSE", source="should-rollback")

    focus, pol_ex, up_cfg = _read_layers(store)
    assert (focus, pol_ex, up_cfg["exchange"]) == ("NSE", "NSE", "NSE")


def test_set_active_exchange_creates_missing_rows_and_warns_on_corrupt_upstox_json(tmp_path, caplog):
    store = _make_store(tmp_path, "missing.db")
    assert set_active_exchange(store, "both", source="fresh") == "BOTH"
    focus, pol_ex, up_cfg = _read_layers(store)
    assert (focus, pol_ex, up_cfg["exchange"]) == ("BOTH", "BOTH", "BOTH")

    store.set_setting("upstox_market", "{not-valid-json")
    with caplog.at_level(logging.WARNING, logger="backend.discovery_policy"):
        assert set_active_exchange(store, "NSE", source="corrupt") == "NSE"
    assert any("not valid JSON" in rec.getMessage() for rec in caplog.records)
    with store.connect() as conn:
        assert active_exchange(conn) == "NSE"
        assert policy_for(conn).exchange == "NSE"
        assert conn.execute("SELECT value FROM settings WHERE key='upstox_market'").fetchone()[0] == "{not-valid-json"


def test_all_three_routes_sync_exchange_and_audit_without_secrets(tmp_path):
    store = _make_store(tmp_path)
    store.set_setting("upstox_market", MarketSettings(exchange="BOTH", universe_limit=450).model_dump_json())
    mkt = _make_market(tmp_path)
    changed: list[str] = []

    app = FastAPI()
    app.include_router(discovery_router(lambda: store, mkt))
    app.include_router(research_router(None, lambda: store, on_exchange_change=changed.append))
    app.include_router(upstox_router(mkt, lambda: store))
    client = TestClient(app, base_url="http://127.0.0.1")

    # 1. PUT /api/research/exchange
    r = client.put("/api/research/exchange?exchange=NSE")
    assert r.status_code == 200 and r.json() == {"exchange": "NSE"}
    focus, pol_ex, up_cfg = _read_layers(store)
    assert (focus, pol_ex, up_cfg["exchange"]) == ("NSE", "NSE", "NSE")
    assert up_cfg["universe_limit"] == 450
    assert changed == ["NSE"]

    # 2. PUT /api/discovery/policy
    r = client.put("/api/discovery/policy", json={"exchange": "BSE", "sector": "IT", "min_price": 100})
    assert r.status_code == 200 and r.json()["exchange"] == "BSE"
    focus, pol_ex, up_cfg = _read_layers(store)
    assert (focus, pol_ex, up_cfg["exchange"]) == ("BSE", "BSE", "BSE")
    assert up_cfg["universe_limit"] == 450

    # 3. PUT /api/upstox/settings (with write-only secret token)
    secret = "super-secret-upstox-token-0123456789"
    r = client.put("/api/upstox/settings", json={"auth_type": "oauth", "exchange": "BOTH", "token": secret})
    assert r.status_code == 200
    assert secret not in r.text
    focus, pol_ex, up_cfg = _read_layers(store)
    assert (focus, pol_ex, up_cfg["exchange"]) == ("BOTH", "BOTH", "BOTH")

    rows = _audit_rows(store)
    events = [r["event"] for r in rows]
    assert events == [
        "exchange_focus_updated",
        "exchange_focus_updated",
        "discovery_policy_saved",
        "exchange_focus_updated",
        "upstox_settings_updated",
    ]
    sources = [r["detail"]["source"] for r in rows if r["event"] == "exchange_focus_updated"]
    assert sources == ["research_exchange", "discovery_policy", "upstox_settings"]

    up_audit = rows[-1]["detail"]
    assert up_audit["exchange"] == "BOTH"
    assert up_audit["credential_replaced"] is True
    assert "token" not in up_audit
    assert "secret" not in json.dumps(rows).lower()
    assert secret.encode() not in Path(store.path).read_bytes()

    with store.connect() as conn:
        assert verify_audit_chain(conn, store.checkpoint_dir)["ok"]


def test_callbacks_log_warnings_instead_of_silent_pass(tmp_path, caplog):
    store = _make_store(tmp_path)
    mkt = _make_market(tmp_path, secret="existing-token-abcdefghijklmnop")

    def bad_exchange(_ex):
        raise RuntimeError("exchange boom")

    def bad_reconnect():
        raise RuntimeError("reconnect boom")

    app = FastAPI()
    app.include_router(research_router(None, lambda: store, on_exchange_change=bad_exchange))
    app.include_router(upstox_router(mkt, lambda: store, on_reconnected=bad_reconnect))
    client = TestClient(app, base_url="http://127.0.0.1")

    with caplog.at_level(logging.WARNING, logger="backend.research"):
        r1 = client.put("/api/research/exchange?exchange=NSE")
    assert r1.status_code == 200
    assert any(
        rec.name == "backend.research" and "on_exchange_change" in rec.getMessage() and "exchange boom" in rec.getMessage()
        for rec in caplog.records
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="backend.upstox_routes"):
        r2 = client.put("/api/upstox/settings", json={"auth_type": "analytics", "exchange": "BSE"})
    assert r2.status_code == 200
    assert any(
        rec.name == "backend.upstox_routes" and "on_reconnected" in rec.getMessage() and "reconnect boom" in rec.getMessage()
        for rec in caplog.records
    )
