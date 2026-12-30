"""Regression tests for NEXUS PRO coordinated audit remediation (`feat/audit-remediation-free-only`)."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
from unittest.mock import MagicMock

import httpx2
import pytest

from backend.ai_providers import ProviderConfig, Providers, is_free_only_enforced
from backend.ai_router import (
    AIRouter,
    DEFAULT_MODEL_PACING,
    DEFAULT_MODEL_RPM_CAPS,
    DEFAULT_PROVIDER_CONCURRENCY,
    DEFAULT_PROVIDER_PACING,
    ModelProfile,
    RouterSettings,
    circuits,
)
from backend.core import Store
from backend.graceful_lifecycle import GRACEFUL_MARKER_KEY, StartupStateMachine, handle_open_session_on_startup
from backend.learning.distributed_learning import recover_distributed_learning_queue, run_distributed_learning_cycle
from backend.learning.distributed_schema import ensure_distributed_learning_schema
from backend.learning.scheduler import can_run_advisory_learning_job, can_run_learning_job
from backend.lifecycle import IST, SessionSettings
from backend.main_brain_allocator import build_state_payload
from backend.news_sources import verify_source
from backend.split_key_router import SplitKeyConfig, SplitKeyRoleRouter
from backend.strategy_book import load as load_strategy_book, save as save_strategy_book


def _make_store(tmp_path: Path) -> Store:
    s = Store(str(tmp_path / "audit_rem.db"))
    s.init()
    return s


def test_free_only_blocks_paid_at_final_http_boundary(tmp_path: Path):
    store = _make_store(tmp_path)
    assert is_free_only_enforced(store) is True

    called = 0

    def handler(_req: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called += 1
        return httpx2.Response(200, json={"choices": [{"message": {"content": "should never happen"}}]})

    pm = Providers(transport=httpx2.MockTransport(handler))
    pm.add_extra_key(
        store, "gemini", "AIzaPAID_TEST_KEY_000000001", label="Paid", tier="paid",
        role_scope="main_agent", monthly_cap_inr=950,
    )
    cfg = ProviderConfig(enabled=True, model="gemini-3.5-flash", timeout=5)

    with pytest.raises(PermissionError, match="FREE_ONLY"):
        asyncio.run(pm.request("gemini", cfg, "/chat/completions", {"model": "gemini-3.5-flash"}, store=store, key_tier="paid", role="main_agent"))

    res = asyncio.run(pm.main_agent_paid_complete(store, "sys", {"x": 1}, model="gemini-3.5-flash"))
    assert res is None
    assert called == 0


def test_split_key_router_defaults_to_free_only_and_never_invokes_paid(tmp_path: Path):
    store = _make_store(tmp_path)
    cfg = SplitKeyConfig(paid_api_key="PAID-SECRET", free_api_key="FREE-SECRET")
    assert cfg.free_only is True
    router = SplitKeyRoleRouter(cfg)

    main_route = router.select_route("MAIN_BRAIN", store)
    assert main_route.tier == "FREE"
    assert router.api_key_for_tier("PAID") == ""

    paid_called = False

    async def paid_factory():
        nonlocal paid_called
        paid_called = True
        return {}

    async def free_factory():
        return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 5}}

    out = asyncio.run(router.execute_main_brain_call(
        store,
        paid_coro_factory=paid_factory,
        free_coro_factory=free_factory,
        deterministic_fallback=lambda: {"fallback": True},
    ))
    assert paid_called is False
    assert out["source"] == "free_tier_ai"
    st = router.status(store)
    assert st["free_only_enforced"] is True
    assert st["active_in_engine_review"] is False
    assert st["paid_budget_locked"] is True


def test_ai_router_blocks_paid_profile_and_tightens_groq_limits(tmp_path: Path):
    store = _make_store(tmp_path)
    pm = MagicMock()
    pm.usage.return_value = {"daily_tokens": 0, "monthly_tokens": 0}
    pm.rate_limits = {}
    router = AIRouter(pm)

    assert DEFAULT_PROVIDER_CONCURRENCY["groq"] == 1
    assert DEFAULT_PROVIDER_PACING["groq"] >= 1.5
    assert DEFAULT_MODEL_PACING[("groq", "qwen/qwen3.8-27b")] >= 4.0
    assert DEFAULT_MODEL_RPM_CAPS[("groq", "qwen/qwen3.8-27b")] <= 12

    settings = RouterSettings(
        mode="balanced",
        paid_authorized=True,
        automatic=True,
        profiles=[
            ModelProfile(provider="openai", model="gpt-4o", tier="paid", complex=True, json_mode=True, context_tokens=32768, daily_requests=100, input_rate=5.0, output_rate=15.0),
            ModelProfile(provider="groq", model="openai/gpt-oss-20b", tier="free", complex=False, json_mode=True, context_tokens=8192, daily_requests=95, input_rate=0.0, output_rate=0.0),
        ],
    )
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings VALUES('ai_router', ?)", (settings.model_dump_json(),))
        conn.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider:groq', ?)", (ProviderConfig(enabled=True, free_tier_confirmed=True).model_dump_json(),))
        conn.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider:openai', ?)", (ProviderConfig(enabled=True).model_dump_json(),))
        conn.execute("INSERT OR REPLACE INTO ai_router_circuits VALUES('groq','openai/gpt-oss-20b',1,100,'expired')")

    rejections = []
    ranked = router.ranked(store, "News", 500, rejections=rejections)
    assert all(r.profile.tier != "paid" for r in ranked)
    assert any("FREE_ONLY" in msg for _id, msg in rejections)
    # Expired circuit row was pruned automatically.
    with store.connect() as conn:
        assert ("groq", "openai/gpt-oss-20b") not in circuits(conn)


def test_startup_state_machine_advances_while_paused_and_blocks_entries(tmp_path: Path):
    store = _make_store(tmp_path)
    now_ts = int(datetime(2026, 12, 30, 10, 0, tzinfo=IST).timestamp())
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) VALUES(?,?,?,?,?,?,?,?)",
            ("sess-1", "2026-12-30", "ACTIVE", now_ts - 60, now_ts + 3600, now_ts + 3600, "{}", "{}"),
        )
    marker = {"graceful": True, "drained_at": now_ts - 5, "expected_return_at": now_ts + 120, "checkpointed_tasks": 0, "wal_checkpoint_clean": True}
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (GRACEFUL_MARKER_KEY, json.dumps(marker)))
    resumed = handle_open_session_on_startup(store, now=now_ts)
    assert resumed["action"] == "RESUMED_PAUSED"
    with store.connect() as conn:
        assert conn.execute("SELECT state FROM trading_sessions WHERE id='sess-1'").fetchone()[0] == "PAUSED"

    sm = StartupStateMachine(cooloff_s=180, health_timeout_s=300)
    assert sm.advance(reconcile_ok=True, feeds_ok=True, emergency_stop=False, now=now_ts) == "FEED_WAIT"
    assert sm.entries_allowed() is False
    assert sm.advance(reconcile_ok=True, feeds_ok=True, emergency_stop=False, now=now_ts + 180) == "READY"
    assert sm.entries_allowed() is True


def test_advisory_learning_allowed_during_market_hours_and_yields_when_busy(tmp_path: Path):
    store = _make_store(tmp_path)
    market_ts = datetime(2026, 12, 30, 11, 0, tzinfo=IST).timestamp()

    # Offline batch gate still blocks market hours (preserves P11/P12 invariants).
    assert can_run_learning_job(store, now_ts=market_ts) == (False, "MARKET_HOURS_BLOCKED")

    # Continuous advisory gate allows market hours when trading path is idle.
    assert can_run_advisory_learning_job(store, now_ts=market_ts, engine_busy=False) == (True, "READY")
    assert can_run_advisory_learning_job(store, now_ts=market_ts, engine_busy=True) == (False, "TRADING_PATH_BUSY")

    # Queue recovery resets orphaned RUNNING tasks back to PENDING.
    with store.connect() as conn:
        ensure_distributed_learning_schema(conn)
        conn.execute(
            "INSERT INTO learning_task_queue(task_id, task_type, evidence_hash, payload_json, priority, state, attempts, created_at) VALUES('t1','EVALUATE_PREDICTIONS','h1','{}',2,'RUNNING',1,?)",
            (int(market_ts - 60),),
        )
    assert recover_distributed_learning_queue(store, now_ts=market_ts) == 1
    with store.connect() as conn:
        assert conn.execute("SELECT state FROM learning_task_queue WHERE task_id='t1'").fetchone()[0] == "PENDING"

    out = run_distributed_learning_cycle(store, now_ts=market_ts, advisory_mode=True)
    assert out["ran"] is True
    assert out["deterministic_completed"] >= 1


def test_risk_ceiling_pct_matches_rupees_and_session_default_is_250(tmp_path: Path):
    store = _make_store(tmp_path)
    assert SessionSettings().max_position_risk_rupees == 250

    with store.connect() as conn:
        conn.execute("UPDATE settings SET value='50000' WHERE key='cash'")
        book = load_strategy_book(conn)
        sw = book.strategies["swing"].model_copy(update={"max_trade_risk_rupees": 250, "risk_per_trade_pct": 0.95})
        book.strategies["swing"] = sw
    save_strategy_book(store, book)
    with store.connect() as conn:
        payload = build_state_payload(conn)

    # Effective % for current ₹250 ceiling at ₹50,000 equity MUST be 0.5%, not 0.95%.
    assert payload["current_effective_risk_pct"]["swing"] == 0.5
    assert payload["current_effective_risk_pct"]["multibagger"] == 0.0
    # Recommended ceiling percentage also matches its rupee amount.
    for hz in ("intraday", "swing", "short_term", "long_term"):
        rec = payload["recommended_config"]["strategies"][hz]
        expected = round((rec["max_trade_risk_rupees"] / 50000.0) * 100.0, 3)
        assert rec["risk_per_trade_pct"] == expected
    assert payload["recommended_config"]["strategies"]["multibagger"]["max_trade_risk_rupees"] == 0
    assert payload["recommended_config"]["strategies"]["multibagger"]["research_only"] is True


def test_moneycontrol_html_response_marked_disabled_upstream_blocked(tmp_path: Path):
    store = _make_store(tmp_path)
    report = verify_source(
        store,
        "moneycontrol",
        lambda _u, _h: (200, {}, b"<!DOCTYPE html><html><body>Access Denied</body></html>"),
        lambda _u, _h: (200, {}, b"User-agent: *\nAllow: /\n"),
    )
    assert report["status"] == "DISABLED:upstream_blocked"


def test_backfill_stale_nse_selects_only_missing_symbols(tmp_path: Path):
    from datetime import date
    from scripts.backfill_trading_day_bars import collect_symbols_for_day

    store = _make_store(tmp_path)
    with store.connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS discovery_catalog (instrument_key TEXT PRIMARY KEY, symbol TEXT, exchange TEXT, active INTEGER)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS candle_cache_bars (instrument_key TEXT, interval TEXT, time INTEGER, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER, PRIMARY KEY(instrument_key, interval, time))"
        )
        conn.executemany(
            "INSERT OR REPLACE INTO discovery_catalog(instrument_key, symbol, exchange, eligible, active, first_seen, last_seen) VALUES(?,?,?,?,?,?,?)",
            [
                ("NSE_EQ|FRESH", "FRESHSYM", "NSE", 1, 1, "2026-12-01", "2026-12-29"),
                ("NSE_EQ|STALE1", "STALESYM1", "NSE", 1, 1, "2026-12-01", "2026-12-29"),
                ("NSE_EQ|STALE2", "STALESYM2", "NSE", 1, 1, "2026-12-01", "2026-12-29"),
                ("BSE_EQ|OTHER", "BSESYM", "BSE", 1, 1, "2026-12-01", "2026-12-29"),
            ],
        )
        conn.execute(
            "INSERT INTO candle_cache_bars VALUES('NSE_EQ|FRESH','1d',1798502400,'2026-12-29',100,105,99,102,1000)"
        )
        stale = collect_symbols_for_day(conn, date(2026, 12, 29), 10, universe="stale-nse")
    assert stale == ["STALESYM1", "STALESYM2"]

