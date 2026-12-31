"""Offline tests for multi-API-key encrypted pool, round-robin rotation, failover, and routes."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx2
import pytest

from backend.ai_providers import ProviderConfig, ProviderError, Providers, extra_key_metadata
from backend.ai_router import AIRouter
from backend.core import Store
from backend.engine_routes import engine_router


class _FakeSecret:
    """In-memory stand-in for WindowsTokenStore so tests never touch real DPAPI files."""

    def __init__(self, path: Path):
        self.path = path

    def save(self, value: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("ENC:" + value, encoding="utf-8")

    def load(self) -> str:
        raw = self.path.read_text(encoding="utf-8")
        return raw.removeprefix("ENC:")


def _make_providers(tmp_path: Path, transport=None) -> Providers:
    sec_dir = tmp_path / "secrets"
    p = Providers(transport=transport)
    p.secret = lambda name: _FakeSecret(sec_dir / f"ai-{name}.dpapi")
    p.extra_secret = lambda name, slot: _FakeSecret(sec_dir / f"ai-{name}-k{int(slot)}.dpapi")
    return p


def _cfg(**kw) -> ProviderConfig:
    return ProviderConfig(enabled=True, free_tier_confirmed=True, daily_requests=100, daily_tokens=500_000, monthly_tokens=5_000_000, timeout=10, **kw)


def test_add_list_remove_extra_keys_never_stores_secret_in_sqlite(tmp_path):
    store = Store(str(tmp_path / "pool.db"))
    store.init()
    p = _make_providers(tmp_path)
    p.secret("gemini").save("AIzaPRIMARYKEY_1234567890")
    added = p.add_extra_key(store, "gemini", "AIzaSECONDKEY_0987654321", label="Gemini Key 2")
    assert added["slot"] == 1
    assert added["key_count"] == 2
    assert added["free_key_count"] == 2
    assert added["paid_key_count"] == 0
    assert extra_key_metadata(store, "gemini") == [{
        "slot": 1, "label": "Gemini Key 2", "endpoint": "", "model": "",
        "tier": "free", "role_scope": "any", "monthly_cap_inr": 0.0,
    }]

    with store.connect() as conn:
        dump = "\n".join(str(r[0]) for r in conn.execute("SELECT value FROM settings"))
    assert "AIzaSECONDKEY_0987654321" not in dump
    assert "AIzaPRIMARYKEY_1234567890" not in dump

    rm = p.remove_extra_key(store, "gemini", 1)
    assert rm == {"removed": True, "key_count": 1}
    assert extra_key_metadata(store, "gemini") == []


def test_round_robin_and_429_401_failover_across_multiple_gemini_keys(tmp_path):
    store = Store(str(tmp_path / "rr.db"))
    store.init()
    seen_auth = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        auth = req.headers.get("authorization", "")
        seen_auth.append(auth)
        if "KEY_ONE" in auth:
            return httpx2.Response(429, headers={"Retry-After": "60"}, json={"error": {"message": "rate limit"}})
        if "KEY_TWO" in auth:
            return httpx2.Response(401, json={"error": {"message": "invalid key"}})
        return httpx2.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}], "usage": {"prompt_tokens": 5, "completion_tokens": 5}})

    p = _make_providers(tmp_path, transport=httpx2.MockTransport(handler))
    p.secret("gemini").save("AIzaKEY_ONE_000000000001")
    p.add_extra_key(store, "gemini", "AIzaKEY_TWO_000000000002", label="Gemini 2")
    p.add_extra_key(store, "gemini", "AIzaKEY_THREE_0000000003", label="Gemini 3")

    res1 = asyncio.run(p.request("gemini", _cfg(), "/chat/completions", {"model": "gemini-3.5-flash", "messages": []}, store=store))
    assert res1["choices"][0]["message"]["content"] == '{"ok":true}'
    assert any("KEY_ONE" in a for a in seen_auth)
    assert any("KEY_TWO" in a for a in seen_auth)
    assert any("KEY_THREE" in a for a in seen_auth)

    # Next call skips cooled-down KEY_ONE and KEY_TWO, going directly to healthy KEY_THREE
    seen_auth.clear()
    res2 = asyncio.run(p.request("gemini", _cfg(), "/chat/completions", {"model": "gemini-3.5-flash", "messages": []}, store=store))
    assert res2["choices"][0]["message"]["content"] == '{"ok":true}'
    assert len(seen_auth) == 1
    assert "KEY_THREE" in seen_auth[0]


def test_compatible_custom_endpoint_validation_and_rejection(tmp_path):
    store = Store(str(tmp_path / "compat.db"))
    store.init()
    p = _make_providers(tmp_path)
    out = p.add_extra_key(store, "compatible", "sk-valid-compatible-key-12345", label="Cerebras", endpoint="https://api.cerebras.ai/v1")
    assert out["endpoint"] == "https://api.cerebras.ai/v1"

    with pytest.raises(ProviderError):
        p.add_extra_key(store, "gemini", "AIzaVALID_KEY_1234567890", endpoint="https://example.com/v1")
    with pytest.raises(ProviderError):
        p.add_extra_key(store, "compatible", "sk-valid-compatible-key-99999", endpoint="http://insecure.example.com/v1")
    with pytest.raises(ProviderError):
        p.add_extra_key(store, "gemini", "short")


def test_provider_key_pool_routes_and_no_secret_leak(tmp_path):
    store = Store(str(tmp_path / "routes.db"))
    store.init()
    p = _make_providers(tmp_path)
    router = AIRouter(p)

    class _DummyEngine:
        pass

    app = FastAPI()
    app.include_router(engine_router(_DummyEngine(), p, lambda: store, router))
    client = TestClient(app, base_url="http://127.0.0.1:8001")

    r_add = client.post(
        "/api/providers/gemini/keys",
        json={"token": "AIzaSECRET_ROUTE_KEY_123456", "label": "Backup Gemini"},
        headers={"Origin": "http://127.0.0.1:8001"},
    )
    assert r_add.status_code == 200
    body = r_add.json()
    assert body["saved"] is True and body["slot"] == 1 and body["key_count"] == 1
    assert "AIzaSECRET_ROUTE_KEY_123456" not in r_add.text

    r_list = client.get("/api/providers")
    assert r_list.status_code == 200
    gem = r_list.json()["gemini"]
    assert gem["key_count"] == 1
    assert gem["free_key_count"] == 1
    assert gem["paid_key_count"] == 0
    assert gem["extra_keys"] == [{
        "slot": 1, "label": "Backup Gemini", "endpoint": "", "model": "",
        "tier": "free", "role_scope": "any", "monthly_cap_inr": 0.0,
    }]
    assert "AIzaSECRET_ROUTE_KEY_123456" not in r_list.text

    # PATCH to paid Main Agent with ₹950/mo cap
    r_patch = client.patch(
        "/api/providers/gemini/keys/1",
        json={"tier": "paid", "role_scope": "main_agent", "monthly_cap_inr": 950},
        headers={"Origin": "http://127.0.0.1:8001"},
    )
    assert r_patch.status_code == 200
    pb = r_patch.json()
    assert pb["updated"] is True
    assert pb["tier"] == "paid"
    assert pb["role_scope"] == "main_agent"
    assert pb["monthly_cap_inr"] == 950.0
    assert pb["free_key_count"] == 0 and pb["paid_key_count"] == 1
    assert "AIzaSECRET_ROUTE_KEY_123456" not in r_patch.text

    # Foreign origin rejected on PATCH
    r_patch_bad = client.patch(
        "/api/providers/gemini/keys/1",
        json={"tier": "free"},
        headers={"Origin": "https://evil.example"},
    )
    assert r_patch_bad.status_code == 403

    with store.connect() as conn:
        audit_text = "\n".join(str(r[0]) for r in conn.execute("SELECT detail FROM audit_log"))
    assert "AIzaSECRET_ROUTE_KEY_123456" not in audit_text

    # Remote origin rejected
    r_bad = client.post(
        "/api/providers/gemini/keys",
        json={"token": "AIzaREMOTE_KEY_1234567890", "label": "Bad"},
        headers={"Origin": "https://evil.example"},
    )
    assert r_bad.status_code == 403

    r_del = client.delete("/api/providers/gemini/keys/1", headers={"Origin": "http://127.0.0.1:8001"})
    assert r_del.status_code == 200
    assert r_del.json() == {"removed": True, "key_count": 0}


def test_paid_slot_strictly_isolated_from_free_pool_even_on_429(tmp_path):
    store = Store(str(tmp_path / "iso.db"))
    store.init()
    seen_auth = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        auth = req.headers.get("authorization", "")
        seen_auth.append(auth)
        return httpx2.Response(429, headers={"Retry-After": "60"}, json={"error": {"message": "quota exhausted"}})

    p = _make_providers(tmp_path, transport=httpx2.MockTransport(handler))
    p.secret("gemini").save("AIzaFREE_PRIMARY_00000001")
    p.add_extra_key(store, "gemini", "AIzaPAID_SLOT1_0000000002", label="Paid Main", tier="paid", role_scope="main_agent", monthly_cap_inr=950)
    p.add_extra_key(store, "gemini", "AIzaFREE_SLOT2_0000000003", label="Free Backup", tier="free")

    assert p.key_count(store, "gemini") == 3
    assert p.key_count(store, "gemini", tier="free") == 2
    assert p.key_count(store, "gemini", tier="paid") == 1

    with pytest.raises(ProviderError) as exc_info:
        asyncio.run(p.request("gemini", _cfg(), "/chat/completions", {"model": "gemini-3.5-flash-lite", "messages": []}, store=store, key_tier="free", role="Momentum"))
    assert exc_info.value.status == 429
    assert len(seen_auth) == 2
    assert all("PAID_SLOT1" not in a for a in seen_auth)
    assert any("FREE_PRIMARY" in a for a in seen_auth)
    assert any("FREE_SLOT2" in a for a in seen_auth)


def test_main_agent_paid_complete_records_inr_and_enforces_950_cap(tmp_path):
    store = Store(str(tmp_path / "paid.db"))
    store.init()
    seen_auth = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen_auth.append(req.headers.get("authorization", ""))
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": "Consensus is cautious due to mixed signals."}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "completion_tokens_details": {"reasoning_tokens": 50}},
        })

    p = _make_providers(tmp_path, transport=httpx2.MockTransport(handler))
    p.secret("gemini").save("AIzaFREE_PRIMARY_00000001")
    p.add_extra_key(store, "gemini", "AIzaPAID_SLOT1_0000000002", label="Paid Main", tier="paid", role_scope="main_agent", monthly_cap_inr=950)

    # FREE_ONLY enforced globally: main_agent_paid_complete never invokes paid HTTP.
    res = asyncio.run(p.main_agent_paid_complete(store, "Summarize.", {"symbol": "INFY"}, model="gemini-3.5-flash", agent="Main Brain"))
    assert res is None
    assert seen_auth == []

    # Verify PaidBudgetGuard records INR math and enforces 950 cap directly.
    from backend.split_key_router import PaidBudgetGuard, SplitKeyConfig, SplitKeyRoleRouter
    guard = PaidBudgetGuard(SplitKeyConfig(paid_monthly_cap_inr=950.0, paid_daily_cap_inr=950.0))
    cost_inr, _usage_id = guard.record_usage_row(
        store, model="gemini-3.5-flash",
        input_tokens=1000, output_tokens=200, thoughts_tokens=50, agent="Main Brain",
    )
    assert cost_inr > 0
    with store.connect() as conn:
        row = conn.execute("SELECT tokens, cost_inr FROM paid_ai_usage_inr").fetchone()
    assert row is not None and row[0] == 1250 and row[1] > 0

    # Verify split_key_router.status reports FREE_ONLY enforcement with zero secret leak.
    st = SplitKeyRoleRouter().status(store, providers=p)
    assert st["paid_key_configured"] is True
    assert st["free_key_configured"] is True
    assert st["paid_monthly_cap_inr"] == 950.0
    assert st["paid_budget_locked"] is True
    assert st["free_only_enforced"] is True
    assert st["active_in_engine_review"] is False
    assert "AIzaPAID_SLOT1_0000000002" not in str(st)

    # Seed spend to ₹950.0 -> hard stop blocks further paid HTTP calls
    from backend.lifecycle import day_key
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO paid_ai_usage_inr(provider, model, day_ist, tokens, cost_inr, currency, created_at) "
            "VALUES ('gemini_paid', 'gemini-3.5-flash', ?, 10000, 950.0, 'INR', unixepoch())",
            (day_key(),),
        )
    seen_auth.clear()
    blocked = asyncio.run(p.main_agent_paid_complete(store, "Summarize.", {"symbol": "TCS"}, model="gemini-3.5-flash", agent="Buddy"))
    assert blocked is None
    assert seen_auth == []
    st_locked = SplitKeyRoleRouter().status(store, providers=p)
    assert st_locked["paid_budget_locked"] is True
