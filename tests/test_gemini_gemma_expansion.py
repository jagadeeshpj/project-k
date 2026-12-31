"""Regression tests for Gemini + Gemma model expansion, Main Brain PAID ONLY, and model-pinned API keys."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from time import time

import httpx2
import pytest
from backend import app as server
from backend.ai_providers import ProviderConfig, ProviderError, Providers, extra_key_metadata
from backend.ai_router import (
    AIRouter,
    DEFAULT_MODEL_PACING,
    DEFAULT_MODEL_RPM_CAPS,
    ModelProfile,
    RouterSettings,
)
from backend.core import SCHEMA_VERSION, Store
from backend.engine import CriticalReview, Engine, EngineConfig, Review, ROLES, save_engine
from backend.learning.schema import TABLE_NAMES
from backend.lifecycle import SessionSettings, authorize, day_key
from backend.trading_mode import REAL_ORDERS_PERMITTED
from scripts.apply_gemini_gemma_model_catalog import apply_catalog


def _make_store(tmp_path: Path, name: str = "exp.db") -> Store:
    s = Store(str(tmp_path / name))
    s.init()
    return s


def test_main_brain_is_paid_only_never_falls_back_to_free_router(tmp_path: Path, monkeypatch):
    store = _make_store(tmp_path, "mb_paid_only.db")
    router_called = False

    class _NoFreeRouter:
        async def complete(self, *_a, **_k):
            nonlocal router_called
            router_called = True
            raise AssertionError("Main Brain MUST NEVER call free router fallback!")

    class _StubMarket:
        def quote_snapshot(self):
            return ({"TESTCO": {"source": "LIVE", "price": 500.0, "volume": 100000}}, 0)

    providers = Providers(httpx2.MockTransport(lambda _: pytest.fail("Unexpected paid HTTP call")))
    eng = Engine(_StubMarket(), providers, _NoFreeRouter())

    async def fake_evidence(_store, _row, **_kw):
        return {
            "symbol": "TESTCO",
            "issuer": "INE222A01011",
            "evidence": {
                "market": {"indicators": {"completed_bars": 20}},
                "news": {"articles": [{"title": "Q3 results beat"}]},
                "fundamental": {"revenue": 500},
                "ownership": {"promoter_pct": 60},
            },
            "issues": {},
            "blocked": False,
        }

    async def fake_review(_store, role, _prov, _ev, _to, _model, _sid, cid):
        eng._review_assignments[(cid, role)] = {"provider": "gemini", "model": "gemini-3.5-flash-lite", "attempts": 1}
        if role == "Critical Review":
            return (
                CriticalReview(
                    decision="APPROVE",
                    evidence=["market"],
                    rationale="Verified evidence",
                    limitations="None",
                    objections=[],
                    objections_checked=["liquidity"],
                    unresolved_risks=[],
                ),
                300,
                None,
            )
        return (
            Review(decision="APPROVE", evidence=["market"], rationale="Verified evidence", limitations="None", objections=[]),
            300,
            None,
        )

    monkeypatch.setattr(eng, "evidence", fake_evidence)
    monkeypatch.setattr(eng, "review", fake_review)
    cfg = EngineConfig(cost_feasibility_prescreen=False, allow_no_news_neutral_pass=False)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) "
            "VALUES('s-mb','2026-12-31','ACTIVE',unixepoch()-60,unixepoch()+3600,unixepoch()+3600,'{}','{}')"
        )
        conn.execute(
            "INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,attempts,state,evidence_version,payload,idempotency_key,available_at) "
            "VALUES('cid-mb-only','s-mb','Main Brain','TESTCO','EVALUATE',1,unixepoch(),unixepoch()+3600,1,'LEASED','v1','{}','k-mb',unixepoch())"
        )
        conn.execute(
            "INSERT INTO opportunity_records(id,session_id,symbol,discovered,expires,reference_paise,strategy,state,evidence_links) "
            "VALUES('cid-mb-only','s-mb','TESTCO',unixepoch(),unixepoch()+3600,50000,'intraday','DISCOVERED','[]')"
        )

    res = asyncio.run(
        eng.evaluate_candidate(
            store, cfg, {"symbol": "TESTCO", "price": 500.0, "momentum_score": 88.0, "strategy": "intraday"},
            "cid-mb-only", allow_entry=False, session_id=None,
        )
    )
    assert router_called is False
    assert res["main_brain_synthesis"].startswith("Consensus action ")

    # AIRouter.ranked() must reject free profiles for Main Brain.
    store.set_setting(
        "ai_provider:gemini",
        ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=500000, daily_requests=2000).model_dump_json(),
    )
    store.set_setting(
        "ai_router",
        RouterSettings(
            mode="free",
            profiles=[ModelProfile(provider="gemini", model="gemini-3.5-flash-lite", tier="free", complex=True, json_mode=True, daily_requests=1000)],
        ).model_dump_json(),
    )
    router = AIRouter(providers)
    rejections = []
    assert router.ranked(store, "Main Brain", 256, rejections=rejections) == []
    assert any("PAID ONLY" in reason for _id, reason in rejections)


def test_specialists_never_touch_paid_keys_even_when_main_brain_paid_enabled(tmp_path: Path):
    store = _make_store(tmp_path, "spec_free.db")
    store.set_setting("main_brain_paid_enabled", "true")
    called = 0

    def handler(_req: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called += 1
        return httpx2.Response(200, json={"choices": [{"message": {"content": "bad"}}]})

    pm = Providers(httpx2.MockTransport(handler))
    pm.add_extra_key(store, "gemini", "AIzaPAID_ONLY_KEY_000000001", label="Paid MB", tier="paid", role_scope="main_agent", monthly_cap_inr=950)
    cfg = ProviderConfig(enabled=True, model="gemini-3.5-flash", timeout=5)
    for role in ROLES:
        with pytest.raises(PermissionError, match="FREE_ONLY"):
            asyncio.run(pm.request("gemini", cfg, "/chat/completions", {"model": "gemini-3.5-flash"}, store=store, key_tier="paid", role=role))
    assert called == 0


def test_additional_api_keys_model_field_backward_compat_routing_and_ui(tmp_path: Path, monkeypatch):
    store = _make_store(tmp_path, "keys_model.db")
    # Backward compatibility: legacy metadata without 'model' loads cleanly with model="".
    store.set_setting(
        "ai_provider_keys:gemini",
        json.dumps([{"slot": 1, "label": "Legacy", "endpoint": "", "tier": "free", "role_scope": "any", "monthly_cap_inr": 0.0}]),
    )
    legacy = extra_key_metadata(store, "gemini")
    assert legacy[0]["model"] == ""

    pm = Providers(httpx2.MockTransport(lambda _: httpx2.Response(200, json={})))
    # Isolate DPAPI secret storage inside tmp_path
    from backend.upstox_secret import WindowsTokenStore
    monkeypatch.setattr(pm, "secret", lambda name: WindowsTokenStore(tmp_path / f"ai-{name}.dpapi"))
    monkeypatch.setattr(pm, "extra_secret", lambda name, slot: WindowsTokenStore(tmp_path / f"ai-{name}-k{slot}.dpapi"))

    pm.extra_secret("gemini", 1).save("AIzaLEGACY_FREE_KEY_0000001")
    added = pm.add_extra_key(
        store, "gemini", "AIzaPINNED_31_KEY_000000002",
        label="Flash 3.1 Key", model="models/gemini-3.1-flash-lite", tier="free",
    )
    assert added["model"] == "gemini-3.1-flash-lite"

    # Secret inside model field is rejected.
    with pytest.raises(ProviderError):
        pm.add_extra_key(store, "gemini", "AIzaANOTHER_FREE_000000003", label="Bad", model="AIzaSECRET_KEY_1234567890", tier="free")

    # Model-pinned key sorts FIRST for its model and is EXCLUDED for a different model.
    for_31 = pm.key_entries(store, "gemini", tier="free", model="gemini-3.1-flash-lite")
    assert [e["id"] for e in for_31] == ["k2", "k1"]
    for_35 = pm.key_entries(store, "gemini", tier="free", model="gemini-3.5-flash-lite")
    assert [e["id"] for e in for_35] == ["k1"]

    upd = pm.update_extra_key(store, "gemini", 2, model="gemini-3-flash-preview")
    assert upd["model"] == "gemini-3-flash-preview"

    # UI markers check
    html = Path(server.__file__).with_name("static").joinpath("index.html").read_text(encoding="utf-8")
    js = Path(server.__file__).with_name("static").joinpath("terminal.js").read_text(encoding="utf-8")
    assert 'id="provider-extra-model"' in html and 'list="provider-models"' in html
    assert "provider-extra-model" in js and "Set model" in js
    # Ensure route handlers accept and forward optional model field cleanly
    routes_src = Path(server.__file__).with_name("engine_routes.py").read_text(encoding="utf-8")
    assert 'model_val = body.get("model", "")' in routes_src
    assert 'model_val = body.get("model")' in routes_src
    assert '"model": result["model"]' in routes_src


def test_explicit_priority_fallback_model_isolation_and_gemma_rpm_cap(tmp_path: Path):
    assert DEFAULT_MODEL_RPM_CAPS[("gemini", "gemma-4-26b-a4b-it")] == 30
    assert DEFAULT_MODEL_RPM_CAPS[("gemini", "gemma-4-31b-it")] == 30
    assert DEFAULT_MODEL_PACING[("gemini", "gemma-4-26b-a4b-it")] >= 2.0
    assert DEFAULT_MODEL_PACING[("gemini", "gemma-4-31b-it")] >= 2.0

    store = _make_store(tmp_path, "priority_chain.db")
    store.set_setting(
        "ai_provider:gemini",
        ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=5_000_000, daily_requests=5000).model_dump_json(),
    )
    profiles = [
        ModelProfile(provider="gemini", model="gemma-4-26b-a4b-it", enabled=True, tier="free", complex=False, json_mode=True, daily_requests=500, priority=7),
        ModelProfile(provider="gemini", model="gemini-3.1-flash-lite", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=1000, priority=2),
        ModelProfile(provider="gemini", model="gemini-3.5-flash-lite", enabled=True, tier="free", complex=True, json_mode=True, daily_requests=1000, priority=1),
    ]
    store.set_setting("ai_router", RouterSettings(mode="free", automatic=True, profiles=profiles).model_dump_json())
    router = AIRouter(Providers(httpx2.MockTransport(lambda _: pytest.fail("Unexpected HTTP"))))

    # Order follows explicit priority 1 -> 2 -> 7
    ranked = router.ranked(store, "Quantitative", 256)
    assert [r.profile.model for r in ranked] == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-26b-a4b-it"]

    # 503 on gemma-4-26b-a4b-it cools down ONLY gemma-4-26b-a4b-it — never blocks healthy Gemini models!
    class _R:
        profile = profiles[0]
        config = ProviderConfig(enabled=True, free_tier_confirmed=True, daily_tokens=5_000_000, daily_requests=5000)

    rid = router.begin(store, _R(), "Quantitative", "w-gemma-503")
    router.finish(store, rid, profiles[0], "FAILED", 900, ProviderError("Service unavailable", 503, kind="transient"))
    ranked_after = router.ranked(store, "Quantitative", 256)
    assert [r.profile.model for r in ranked_after] == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    # Exhausting gemini-3.5-flash-lite daily_requests falls straight over to gemini-3.1-flash-lite.
    now = int(time())
    day = day_key(now)
    with store.connect() as conn:
        conn.executemany(
            "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status,latency_ms) VALUES(?,?,?,?,?,?,?,?)",
            [(now - 600, day, "gemini", "gemini-3.5-flash-lite", "Quantitative", f"ex-{i}", "VALID", 1200) for i in range(1000)],
        )
    ranked_exhaust = router.ranked(store, "Quantitative", 256)
    assert [r.profile.model for r in ranked_exhaust] == ["gemini-3.1-flash-lite"]


def test_catalog_script_dry_run_readonly_and_apply_enables_only_flash_lites(tmp_path: Path):
    db_file = tmp_path / "cat.db"
    store = Store(str(db_file))
    store.init()
    save_engine(store, EngineConfig())
    store.set_setting(
        "ai_router",
        RouterSettings(
            mode="free",
            profiles=[
                ModelProfile(provider="gemini", model="gemini-3.5-flash", enabled=False, tier="free", complex=True, json_mode=True, daily_requests=1000),
            ],
        ).model_dump_json(),
    )

    dry = apply_catalog(str(db_file), dry_run=True)
    assert dry["dry_run"] is True and dry["before_count"] == 1 and dry["after_count"] == 9
    # Dry-run MUST NOT mutate DB
    with store.connect() as conn:
        assert len(json.loads(conn.execute("SELECT value FROM settings WHERE key='ai_router'").fetchone()[0])["profiles"]) == 1

    applied = apply_catalog(str(db_file), dry_run=False)
    assert applied["dry_run"] is False and applied["after_count"] == 9
    with store.connect() as conn:
        stored = RouterSettings.model_validate_json(conn.execute("SELECT value FROM settings WHERE key='ai_router'").fetchone()[0])
    enabled = sorted(f"{p.provider}/{p.model}" for p in stored.profiles if p.enabled)
    disabled = sorted(f"{p.provider}/{p.model}" for p in stored.profiles if not p.enabled)
    assert enabled == ["gemini/gemini-3.1-flash-lite", "gemini/gemini-3.5-flash-lite"]
    assert "gemini/gemini-3-flash-preview" in disabled
    assert "gemini/gemini-3.8-flash" in disabled
    assert "gemini/gemini-4-hydrogen" in disabled
    assert "gemini/gemma-4-26b-a4b-it" in disabled
    assert "gemini/gemma-4-31b-it" in disabled
    assert "compatible/nexus-local-qwen" in disabled

    assert REAL_ORDERS_PERMITTED is False
    assert SCHEMA_VERSION == 18
    assert len(TABLE_NAMES) == 12
    # Keep unused imports referenced for clarity
    assert authorize and SessionSettings
