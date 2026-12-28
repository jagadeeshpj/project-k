"""Tests for multi-provider parallel AI fan-out, Gemini 3.x thinking budget, and parallel multi-stock promotion."""

from __future__ import annotations

import asyncio
import json
from time import time
from unittest.mock import AsyncMock

import httpx2

from backend.ai_providers import ProviderConfig, Providers
from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.core import Store
from backend.lifecycle import SessionSettings, authorize
from backend.research_state import MAX_CONCURRENT_INDIVIDUAL, ResearchSettings, begin, promote


def _ok_response(payload: dict | None = None):
    body = {"choices": [{"message": {"content": json.dumps(payload or {"valid": True})}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10}}
    return httpx2.Response(200, json=body)


def _setup_three_provider_store(tmp_path):
    store = Store(str(tmp_path / "multi_provider.db"))
    store.init()
    for name in ("groq", "gemini", "openrouter"):
        cfg = ProviderConfig(
            enabled=True,
            free_tier_confirmed=True,
            daily_requests=100,
            daily_tokens=500_000,
            monthly_tokens=5_000_000,
            timeout=10,
        )
        store.set_setting("ai_provider:" + name, cfg.model_dump_json())
    settings = RouterSettings(
        mode="free",
        automatic=True,
        paid_authorized=False,
        priority=["groq", "ollama", "compatible", "openrouter", "gemini", "openai", "anthropic"],
        profiles=[
            ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", complex=True, json_mode=True, context_tokens=16384, daily_requests=95, input_rate=0.0, output_rate=0.0),
            ModelProfile(provider="groq", model="openai/gpt-oss-20b", enabled=True, tier="free", complex=False, json_mode=True, context_tokens=8192, daily_requests=95, input_rate=0.0, output_rate=0.0),
            ModelProfile(provider="gemini", model="gemini-3.5-flash", enabled=True, tier="free", complex=True, json_mode=True, context_tokens=8192, daily_requests=95, input_rate=0.0, output_rate=0.0),
            ModelProfile(provider="openrouter", model="particle-ai/particle-1:free", enabled=True, tier="free", complex=True, json_mode=True, context_tokens=8192, daily_requests=50, input_rate=0.0, output_rate=0.0),
        ],
    )
    store.set_setting("ai_router", settings.model_dump_json())
    return store


def test_five_concurrent_specialists_fan_out_across_all_three_providers(tmp_path, monkeypatch):
    store = _setup_three_provider_store(tmp_path)
    session = authorize(store, SessionSettings(), int(time()) + 7200)
    used_providers = []

    async def fake_post(url, headers=None, json=None, **_kwargs):
        host = str(url)
        if "groq" in host:
            used_providers.append("groq")
        elif "generativelanguage" in host:
            used_providers.append("gemini")
        elif "openrouter" in host:
            used_providers.append("openrouter")
        await asyncio.sleep(0.08)
        return _ok_response({"ok": True})

    providers = Providers(AsyncMock())
    monkeypatch.setattr(providers, "headers", lambda _: {})

    async def fake_request(name, config, suffix, body=None, **_kwargs):
        used_providers.append(name)
        await asyncio.sleep(0.08)
        return {"choices": [{"message": {"content": '{"ok":true}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10}}

    monkeypatch.setattr(providers, "request", fake_request)
    router = AIRouter(providers, pacing_seconds={"groq": 0.0, "gemini": 0.0, "openrouter": 0.0})

    async def run():
        roles = ["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"]
        results = await asyncio.gather(*(
            router.complete(store, role, "p", {"symbol": "INFY"}, json.loads, session_id=session)
            for role in roles
        ))
        return results

    results = asyncio.run(run())
    assert len(results) == 5
    # All 3 distinct free cloud providers ran in the same concurrent wave!
    assert set(used_providers) == {"groq", "gemini", "openrouter"}
    assert all(count == 0 for count in router._active_by_provider.values())


def test_gemini_3_and_groq_qwen_structured_json_settings(tmp_path, monkeypatch):
    store = _setup_three_provider_store(tmp_path)
    sent_bodies = {}

    providers = Providers(AsyncMock())
    monkeypatch.setattr(providers, "headers", lambda _: {})

    async def capture_request(name, config, suffix, body=None, **_kwargs):
        sent_bodies[(name, body["model"])] = body
        return {"choices": [{"message": {"content": '{"ok":true}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10}}

    monkeypatch.setattr(providers, "request", capture_request)

    async def run():
        await providers.complete(store, "gemini", "sys", {"symbol": "INFY"}, max_tokens=300, model="gemini-3.5-flash", json_mode=True)
        await providers.complete(store, "groq", "sys", {"symbol": "INFY"}, max_tokens=300, model="qwen/qwen3.8-27b", json_mode=True)

    asyncio.run(run())
    gem_body = sent_bodies[("gemini", "gemini-3.5-flash")]
    assert gem_body["reasoning_effort"] == "low"
    assert gem_body["max_tokens"] >= 560
    assert gem_body["response_format"] == {"type": "json_object"}

    qwen_body = sent_bodies[("groq", "qwen/qwen3.8-27b")]
    assert qwen_body["max_tokens"] >= 560
    assert qwen_body["response_format"] == {"type": "json_object"}


def test_promote_runs_multiple_individual_stocks_in_parallel(tmp_path):
    assert MAX_CONCURRENT_INDIVIDUAL >= 2
    store = Store(str(tmp_path / "parallel_research.db"))
    store.init()
    ids_ind = [
        begin(store, ResearchSettings(mode="individual", symbols=[sym], minutes=10, ai_calls=10))
        for sym in ("INFY", "TCS", "RELIANCE", "HDFCBANK")
    ]
    ids_scr = [
        begin(store, ResearchSettings(mode="auto", minutes=10, ai_calls=10)),
        begin(store, ResearchSettings(mode="auto", minutes=10, ai_calls=10)),
    ]
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        promote(conn, int(time()))
        running_ind = [r[0] for r in conn.execute("SELECT id FROM research_runs WHERE state='RUNNING' AND (settings->>'mode'='individual')")]
        running_scr = [r[0] for r in conn.execute("SELECT id FROM research_runs WHERE state='RUNNING' AND (settings->>'mode'!='individual')")]
        queued_ind = [r[0] for r in conn.execute("SELECT id FROM research_runs WHERE state='QUEUED' AND (settings->>'mode'='individual')")]
    assert len(running_ind) == MAX_CONCURRENT_INDIVIDUAL
    assert len(queued_ind) == len(ids_ind) - MAX_CONCURRENT_INDIVIDUAL
    assert len(running_scr) == 1
    assert ids_scr[0] in running_scr


def test_store_init_replaces_legacy_single_lane_index_on_existing_v18_db(tmp_path):
    db = tmp_path / "v18_legacy.db"
    store = Store(str(db))
    store.init()
    with store.connect() as conn:
        conn.execute("DROP INDEX IF EXISTS one_running_screening_research")
        conn.execute(
            "CREATE UNIQUE INDEX one_running_research_per_lane ON research_runs((settings->>'mode'='individual')) WHERE state='RUNNING'"
        )
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
    # Re-initializing an existing v18 DB swaps the index cleanly without changing user_version
    store2 = Store(str(db))
    store2.init()
    with store2.connect() as conn:
        idxs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='research_runs'")}
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
    assert "one_running_research_per_lane" not in idxs
    assert "one_running_screening_research" in idxs
