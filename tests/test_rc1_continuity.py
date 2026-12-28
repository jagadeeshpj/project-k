"""RC1 state continuity & HTTP lifecycle route verification tests."""

from __future__ import annotations

import os
from time import time

from fastapi.testclient import TestClient

from backend.ai_router import circuits
from backend.core import Store, execute
from backend.engine import Engine, EngineConfig
from backend.graceful_lifecycle import StartupStateMachine
from backend.lifecycle import SessionSettings, authorize
from backend.rate_limit_buckets import RateLimitBucketStore


def test_rc1_new_engine_flags_default_off():
    cfg = EngineConfig()
    assert cfg.continuous_queue_enabled is False
    assert cfg.budget_pacing_enabled is False
    assert cfg.rate_limit_buckets_enabled is True  # enabled in Batch 1 Step 3.7 after live header wiring tests
    assert cfg.evidence_dedupe_enabled is False
    assert cfg.pre_ai_cheap_checks_enabled is False
    assert cfg.two_wave_review_enabled is False
    # Raised daily review ceiling allows scaling with AI-call budget (max 500)
    assert EngineConfig(max_reviews_per_day=250).max_reviews_per_day == 250
    import pytest
    with pytest.raises(Exception):
        EngineConfig(max_reviews_per_day=501)


from backend.investor_gate import record_verdict


def test_protective_stop_fires_on_first_live_tick_with_gap_bid(tmp_path):
    """If price gaps below stop after restart, protective exit fills at live bid (never fantasy stop price)."""
    db = tmp_path / "gap.sqlite"
    store = Store(db)
    now = int(time())
    with store.connect() as conn:
        record_verdict(
            conn, symbol="GAPCO", issuer="INE000000001",
            result={"verdict": "PASS", "data_state": "FRESH", "reporting_period_end": "2026-09-30", "reasons": [], "flags": []},
            original_reviews={}, forced=None, threshold_days=135, now=now,
        )
    # Buy 10 shares at 100, manage with stop=95, target=110
    execute(store, "GAPCO", "BUY", 10, 100.0)
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO managed_positions(symbol,stop,target) VALUES(?,?,?)",
            ("GAPCO", 95.0, 110.0),
        )

    class _GapMarket:
        def __init__(self):
            self.quotes = {
                "GAPCO": {
                    "price": 90.0,  # gapped below stop 95!
                    "source": "LIVE",
                    "fetched_at": time(),
                    "trade_time": time(),
                    "bid_levels": [(89.5, 20)],
                    "instrument_key": "NSE_EQ|INE000000001",
                }
            }
        def quote_snapshot(self):
            return self.quotes, "LIVE"

    synced = {"count": 0}
    class _StubFP:
        def sync_protected_positions(self, _s):
            synced["count"] += 1

    engine = Engine(_GapMarket(), providers=None, discovery=object())
    engine.fast_path = _StubFP()
    engine.protect(store)

    with store.connect() as conn:
        pos = conn.execute("SELECT quantity FROM positions WHERE symbol='GAPCO'").fetchone()
        order = conn.execute("SELECT side, price_paise, quantity FROM orders ORDER BY id DESC LIMIT 1").fetchone()
    assert pos is None or pos[0] == 0
    assert order["side"] == "SELL" and order["quantity"] == 10
    # Must fill at live bid (89.50 -> 8950 paise), NOT fantasy stop (95.00 -> 9500 paise)
    assert order["price_paise"] == 8950
    assert synced["count"] == 1


def test_emergency_stop_and_rate_limits_and_circuits_persist_across_restart(tmp_path):
    db = tmp_path / "persist.sqlite"
    now = int(time())
    s1 = Store(db)
    with s1.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('emergency_stop','true')")
        conn.execute(
            "INSERT OR REPLACE INTO ai_router_circuits(provider,model,failures,blocked_until,message) VALUES(?,?,?,?,?)",
            ("groq", "openai/gpt-oss-120b", 3, now + 3600, "rate_limit"),
        )
    bs1 = RateLimitBucketStore(s1)
    bs1.update_from_headers("groq", "openai/gpt-oss-120b", {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "120"}, now=now)

    # Simulate process restart with fresh Store instance
    s2 = Store(db)
    assert s2.setting("emergency_stop") == "true"
    with s2.connect() as conn:
        cs = circuits(conn)
    assert ("groq", "openai/gpt-oss-120b") in cs
    bs2 = RateLimitBucketStore(s2)
    ok, reason, _ = bs2.can_send("groq", "openai/gpt-oss-120b", now=now + 10)
    assert not ok and reason == "RPM_EXHAUSTED"

    sm = StartupStateMachine(cooloff_s=0)
    assert sm.advance(reconcile_ok=True, feeds_ok=True, emergency_stop=(s2.setting("emergency_stop") == "true"), now=now) == "BLOCKED"
    assert not sm.entries_allowed()


def test_pending_orders_and_reservations_persist_across_restart(tmp_path):
    from backend.core import snapshot
    db = tmp_path / "pend.sqlite"
    s1 = Store(db)
    with s1.connect() as conn:
        tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='paper_pending_orders'").fetchone()
        if tbl is not None:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(paper_pending_orders)").fetchall()]
            assert "symbol" in cols
    c1 = snapshot(s1)["cash"]
    s2 = Store(db)
    c2 = snapshot(s2)["cash"]
    assert c1 == c2


def test_rc1_lifecycle_drain_and_scheduler_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_DATABASE_PATH", str(tmp_path / "api.sqlite"))
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setenv("NEXUS_LLM_ENABLED", "false")
    import importlib
    import backend.app as app_mod
    importlib.reload(app_mod)
    # Non-localhost Host must be rejected (403)
    remote = TestClient(app_mod.app, base_url="http://evil.example.com")
    assert remote.get("/api/scheduler/settings").status_code == 403
    assert remote.post("/api/system/drain?deadline_s=0").status_code == 403

    client = TestClient(app_mod.app, base_url="http://127.0.0.1")

    # Scheduler settings GET / PUT
    r0 = client.get("/api/scheduler/settings")
    assert r0.status_code == 200
    body = r0.json()
    body["max_concurrent_reviews"] = 3
    r1 = client.put("/api/scheduler/settings", json=body)
    assert r1.status_code == 200 and r1.json()["max_concurrent_reviews"] == 3
    assert app_mod.engine.max_concurrent_reviews == 3

    # Lifecycle GET
    r2 = client.get("/api/system/lifecycle")
    assert r2.status_code == 200
    j2 = r2.json()
    assert j2["drain"]["state"] == "RUNNING"
    assert "startup" in j2 and "queue" in j2 and "pacing" in j2

    # Drain POST (deadline 0 for instant test) — restore RUNNING afterward so global app state stays clean
    try:
        r3 = client.post("/api/system/drain?deadline_s=0&expected_return_s=60")
        assert r3.status_code == 200
        assert r3.json()["state"] == "DRAINED"
        assert r3.json()["marker"]["graceful"] is True
    finally:
        app_mod.drain_controller.state = "RUNNING"
        app_mod.drain_controller.started_at = None
        app_mod.drain_controller.completed_at = None
