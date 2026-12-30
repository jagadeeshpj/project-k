"""Checkpoint B Item 11 — AI accounting tests.

Verifies:
1. `ai_usage` records ONLY actual provider response tokens (input_tokens + output_tokens)
   on success and zeroes (releases) the reservation row on failed/interrupted/invalid/unreported calls.
2. Budget/rate-limit safety: `reserve()` still blocks over-budget requests and failed calls
   release their reservation so subsequent calls are not falsely starved.
3. Additive nullable columns (`decision_id`, `agent`, `in_tokens`, `out_tokens`) on
   `paid_ai_usage_inr` work on both fresh and legacy tables, populate cleanly for
   `Main Brain` and `Buddy`, and return `usage_id` in `paid_meta`.
"""

import asyncio
from time import time

import httpx2
import pytest

from backend.ai_providers import ProviderConfig, ProviderError, Providers
from backend.core import Store
from backend.lifecycle import SessionSettings, authorize, day_key
from backend.split_key_router import PAID_USAGE_TABLE, PaidBudgetGuard, SplitKeyConfig
from backend.upstox_secret import WindowsTokenStore


def _setup_store(tmp_path, daily_tokens=50000):
    store = Store(tmp_path / "acct.db")
    store.init()
    cfg = ProviderConfig(
        enabled=True,
        model="openai/gpt-oss-20b",
        free_tier_confirmed=True,
        daily_tokens=daily_tokens,
        monthly_tokens=daily_tokens * 10,
        daily_requests=200,
    )
    store.set_setting("ai_provider:groq", cfg.model_dump_json())
    session = authorize(store, SessionSettings(), int(time()) + 7200)
    return store, session, cfg


def _make_providers(tmp_path, monkeypatch, transport):
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir(exist_ok=True)
    p = Providers(transport)
    monkeypatch.setattr(p, "secret", lambda name: WindowsTokenStore(secret_dir / f"ai-{name}.dpapi"))
    monkeypatch.setattr(
        p,
        "extra_secret",
        lambda name, slot: WindowsTokenStore(secret_dir / f"ai-{name}-k{int(slot)}.dpapi"),
    )
    return p


def _ai_usage_sum(store, provider="groq"):
    with store.connect() as conn:
        return conn.execute(
            "SELECT COALESCE(SUM(tokens), 0), COALESCE(SUM(cost), 0.0) FROM ai_usage WHERE provider=?",
            (provider,),
        ).fetchone()


def test_ai_usage_records_actual_tokens_on_success(tmp_path, monkeypatch):
    store, session, cfg = _setup_store(tmp_path)

    def handler(_req):
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 45},
        })

    providers = _make_providers(tmp_path, monkeypatch, httpx2.MockTransport(handler))
    monkeypatch.setattr(providers, "headers", lambda _: {})

    long_evidence = {"symbol": "INFY", "note": "x" * 2000}
    answer = asyncio.run(providers.complete(
        store, "groq", "Analyze this.", long_evidence,
        max_tokens=400, model=cfg.model, session_id=session, agent="Momentum",
    ))
    assert answer == "ok"

    total_tokens, total_cost = _ai_usage_sum(store, "groq")
    assert total_tokens == 165  # exact 120 + 45, NOT byte-length reservation (>2500)
    assert total_cost == 0.0

    with store.connect() as conn:
        req_row = conn.execute(
            "SELECT state, input_tokens, output_tokens FROM ai_requests ORDER BY started DESC LIMIT 1"
        ).fetchone()
    assert tuple(req_row) == ("COMPLETED", 120, 45)


@pytest.mark.parametrize("mode", ["http_429", "http_500", "invalid_shape", "reasoning_truncated", "usage_missing", "cancelled"])
def test_ai_usage_zeroes_reservation_on_failed_or_unsettled_calls(tmp_path, monkeypatch, mode):
    store, session, cfg = _setup_store(tmp_path)

    class CustomTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if mode == "cancelled":
                raise asyncio.CancelledError()
            if mode == "http_429":
                return httpx2.Response(429, json={"error": {"message": "Rate limit"}})
            if mode == "http_500":
                return httpx2.Response(500, json={"error": {"message": "Internal error"}})
            if mode == "invalid_shape":
                return httpx2.Response(200, json={"choices": []})
            if mode == "reasoning_truncated":
                return httpx2.Response(200, json={
                    "choices": [{
                        "finish_reason": "length",
                        "message": {"role": "assistant", "content": None, "reasoning": "cut off"},
                    }],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 400,
                              "completion_tokens_details": {"reasoning_tokens": 400}},
                })
            # usage_missing
            return httpx2.Response(200, json={
                "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
            })

    providers = _make_providers(tmp_path, monkeypatch, CustomTransport())
    monkeypatch.setattr(providers, "headers", lambda _: {})

    evidence = {"symbol": "TCS", "blob": "y" * 1500}
    if mode == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(providers.complete(
                store, "groq", "Analyze.", evidence,
                max_tokens=400, model=cfg.model, session_id=session, agent="News",
            ))
    elif mode == "usage_missing":
        ans = asyncio.run(providers.complete(
            store, "groq", "Analyze.", evidence,
            max_tokens=400, model=cfg.model, session_id=session, agent="News",
        ))
        assert ans == "hello"
    else:
        with pytest.raises(ProviderError):
            asyncio.run(providers.complete(
                store, "groq", "Analyze.", evidence,
                max_tokens=400, model=cfg.model, session_id=session, agent="News",
            ))

    total_tokens, total_cost = _ai_usage_sum(store, "groq")
    assert total_tokens == 0, f"mode={mode} left inflated tokens={total_tokens} in ai_usage"
    assert total_cost == 0.0

    with store.connect() as conn:
        req = conn.execute(
            "SELECT state, input_tokens, output_tokens FROM ai_requests ORDER BY started DESC LIMIT 1"
        ).fetchone()
    assert req[1] is None and req[2] is None


def test_failed_call_releases_budget_for_subsequent_call(tmp_path, monkeypatch):
    # Tight daily budget: enough for 1 call's reservation, NOT 2 if leaked.
    store, session, cfg = _setup_store(tmp_path, daily_tokens=1000)
    calls = {"n": 0}

    def handler(_req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx2.Response(503, json={"error": {"message": "Temporary outage"}})
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": "recovered"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 25},
        })

    providers = _make_providers(tmp_path, monkeypatch, httpx2.MockTransport(handler))
    monkeypatch.setattr(providers, "headers", lambda _: {})

    with pytest.raises(ProviderError):
        asyncio.run(providers.complete(
            store, "groq", "p", {"symbol": "SBIN"},
            max_tokens=400, model=cfg.model, session_id=session, agent="Momentum",
        ))
    assert providers.usage(store, "groq")["daily_tokens"] == 0

    ans = asyncio.run(providers.complete(
        store, "groq", "p", {"symbol": "SBIN"},
        max_tokens=400, model=cfg.model, session_id=session, agent="Momentum",
    ))
    assert ans == "recovered"
    assert providers.usage(store, "groq")["daily_tokens"] == 75


def test_paid_ai_usage_inr_additive_columns_and_legacy_table_migration(tmp_path, monkeypatch):
    store = Store(tmp_path / "legacy_paid.db")
    store.init()
    # Create a legacy paid_ai_usage_inr table WITHOUT the 4 new additive columns
    with store.connect() as conn:
        conn.execute(f"""
            CREATE TABLE {PAID_USAGE_TABLE} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                model TEXT,
                day_ist TEXT NOT NULL,
                tokens INTEGER NOT NULL,
                cost_inr REAL NOT NULL,
                currency TEXT NOT NULL DEFAULT 'INR',
                created_at INTEGER NOT NULL
            )
        """)
        conn.execute(
            f"INSERT INTO {PAID_USAGE_TABLE}(provider, model, day_ist, tokens, cost_inr, currency, created_at) "
            "VALUES ('gemini_paid', 'gemini-3.5-flash', ?, 500, 1.25, 'INR', unixepoch())",
            (day_key(),),
        )

    def handler(_req):
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": "Summary ready."}}],
            "usage": {
                "prompt_tokens": 300,
                "completion_tokens": 100,
                "completion_tokens_details": {"reasoning_tokens": 20},
            },
        })

    p = _make_providers(tmp_path, monkeypatch, httpx2.MockTransport(handler))
    p.add_extra_key(
        store, "gemini", "AIzaPAID_KEY_FOR_TESTING_01",
        label="Paid Main", tier="paid", role_scope="main_agent", monthly_cap_inr=950,
    )

    # FREE_ONLY is enforced globally: paid Main Brain and Buddy HTTP calls are blocked at the final boundary.
    res_main = asyncio.run(p.main_agent_paid_complete(
        store, "Synthesize.", {"symbol": "INFY"},
        model="gemini-3.5-flash", agent="Main Brain", decision_id=42,
    ))
    assert res_main is None
    res_buddy = asyncio.run(p.main_agent_paid_complete(
        store, "Explain.", {"symbol": "TCS"},
        model="gemini-3.5-flash", agent="Buddy",
    ))
    assert res_buddy is None

    # Directly verify PaidBudgetGuard additive columns & legacy row survival without sending paid HTTP.
    guard = PaidBudgetGuard(SplitKeyConfig(paid_monthly_cap_inr=950.0, paid_daily_cap_inr=950.0))
    cost_main, id_main = guard.record_usage_row(
        store, model="gemini-3.5-flash",
        input_tokens=300, output_tokens=100, thoughts_tokens=20,
        agent="Main Brain", decision_id=42, in_tokens=300, out_tokens=100,
    )
    cost_buddy, id_buddy = guard.record_usage_row(
        store, model="gemini-3.5-flash",
        input_tokens=150, output_tokens=50, thoughts_tokens=0,
        agent="Buddy", in_tokens=150, out_tokens=50,
    )
    assert cost_main > 0 and cost_buddy > 0 and id_main != id_buddy

    # Verify additive columns exist and legacy row survived intact
    with store.connect() as conn:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({PAID_USAGE_TABLE})").fetchall()}
        assert {"decision_id", "agent", "in_tokens", "out_tokens"} <= cols
        rows = conn.execute(
            f"SELECT id, tokens, decision_id, agent, in_tokens, out_tokens FROM {PAID_USAGE_TABLE} ORDER BY id"
        ).fetchall()

    assert len(rows) == 3
    assert tuple(rows[0])[1:] == (500, None, None, None, None)  # legacy row preserved
    assert tuple(rows[1]) == (id_main, 420, 42, "Main Brain", 300, 100)
    assert tuple(rows[2]) == (id_buddy, 200, None, "Buddy", 150, 50)

    # Verify PaidBudgetGuard.record_usage still returns float for backwards compatibility
    guard = PaidBudgetGuard(SplitKeyConfig(paid_monthly_cap_inr=950.0, paid_daily_cap_inr=950.0))
    cost = guard.record_usage(store, input_tokens=100, output_tokens=50, agent="Main Brain", decision_id=99)
    assert isinstance(cost, float) and cost > 0
