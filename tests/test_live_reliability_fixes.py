"""Regression tests for live reliability fixes: strict json_schema, fence stripping, 5m carry-over, multi-symbol session probe."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from time import time

import httpx2
import pytest

from backend.ai_providers import ProviderConfig, Providers, _strip_json_fence
from backend.core import Store
from backend.engine import Engine, REVIEW_SCHEMA, review_schema
from backend.lifecycle import SessionSettings, active_session
from backend.session_routes import SessionService
from backend.upstox import MarketError, MarketSettings


class _FakeSecret:
    def __init__(self, path: Path):
        self.path = path

    def save(self, value: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("ENC:" + value, encoding="utf-8")

    def load(self) -> str:
        return self.path.read_text(encoding="utf-8").removeprefix("ENC:")


def _make_providers(tmp_path: Path, handler) -> Providers:
    sec_dir = tmp_path / "secrets"
    p = Providers(transport=httpx2.MockTransport(handler))
    p.secret = lambda name: _FakeSecret(sec_dir / f"ai-{name}.dpapi")
    p.extra_secret = lambda name, slot: _FakeSecret(sec_dir / f"ai-{name}-k{int(slot)}.dpapi")
    return p


def test_strip_json_fence():
    plain = '{"decision":"HOLD","evidence":["market"],"rationale":"ok","limitations":"ok","objections":[]}'
    assert _strip_json_fence(plain) == plain
    assert _strip_json_fence(f"```json\n{plain}\n```") == plain
    assert _strip_json_fence(f"```\n{plain}\n```") == plain
    assert _strip_json_fence("  ```json\n" + plain + "\n```  ") == plain


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("gemini", "gemini-3.5-flash"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("groq", "qwen/qwen3.8-27b"),
    ],
)
def test_strict_json_schema_and_single_fallback_to_json_object(tmp_path, provider, model):
    store = Store(str(tmp_path / f"{provider}_{model.replace('/', '_')}.db"))
    store.init()
    bodies = []
    valid_json = json.dumps({
        "decision": "HOLD",
        "evidence": ["fundamental"],
        "rationale": "Neutral.",
        "limitations": "Limited.",
        "objections": [],
    })

    def handler(req: httpx2.Request) -> httpx2.Response:
        body = json.loads(req.content.decode("utf-8"))
        bodies.append(body)
        if len(bodies) == 1:
            assert body["response_format"]["type"] == "json_schema"
            assert body["response_format"]["json_schema"]["strict"] is True
            assert body["max_tokens"] >= 560
            return httpx2.Response(400, json={"error": {"code": "json_validate_failed", "message": "schema unsupported"}})
        assert body["response_format"] == {"type": "json_object"}
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": f"```json\n{valid_json}\n```"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        })

    p = _make_providers(tmp_path, handler)
    p.secret(provider).save("test-key-0123456789abcdef")
    cfg = ProviderConfig(enabled=True, model=model, free_tier_confirmed=True, daily_tokens=100_000, monthly_tokens=1_000_000)
    ans = asyncio.run(p.complete(
        store, provider, "sys", {"symbol": "OLECTRA"}, max_tokens=260, model=model,
        model_config=cfg, json_mode=True, output_schema=review_schema({"fundamental"}, base=REVIEW_SCHEMA),
    ))
    assert len(bodies) == 2
    assert json.loads(ans)["decision"] == "HOLD"


class _FakeMarket:
    def __init__(self, today_bars, prior_bars=None):
        self.today_bars = today_bars
        self.prior_bars = prior_bars or []
        self.connection = "CONNECTED"
        self.prior_called = False

    def symbol_key(self, config, symbol):
        return "NSE_EQ|INE000000001"

    def candles(self, config, symbol, interval, start=None, end=None, *, store=None):
        if start is None:
            return self.today_bars
        self.prior_called = True
        return self.prior_bars

    def get(self, config, path, params=None):
        if "/news" in path:
            return []
        return {}


def _mk_store(tmp_path: Path) -> Store:
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = Store(str(tmp_path / "ev.db"))
    store.init()
    with store.connect() as conn:
        cfg = MarketSettings(enabled=True, auth_type="oauth")
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('upstox_market', ?)", (cfg.model_dump_json(),))
    return store


def test_evidence_early_morning_carry_over_and_fail_closed(tmp_path):
    store = _mk_store(tmp_path)
    now = int(time())
    fresh_bar_time = now - 360  # completed 60s ago, well within 900s
    prior = [
        {"time": fresh_bar_time - (i * 300), "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5 + i * 0.1, "volume": 1000}
        for i in range(12, 0, -1)
    ]
    today_one = [{"time": fresh_bar_time, "open": 102.0, "high": 103.0, "low": 101.5, "close": 102.5, "volume": 2000}]

    # Case 1: 1 fresh bar today + 12 prior-day verified 5m bars -> succeeds with >= 8 completed bars
    fm = _FakeMarket(today_one, prior)
    eng = Engine(fm, Providers())
    ev = asyncio.run(eng.evidence(store, {"symbol": "OLECTRA", "price": 102.5}))
    assert fm.prior_called is True
    assert "market" in ev["evidence"]
    assert ev["evidence"]["market"]["indicators"]["completed_bars"] == 13
    assert len(ev["evidence"]["market"]["bars"]) == 8

    # Case 2: 0 completed bars today -> still fails closed even with prior-day bars available
    fm_zero = _FakeMarket([], prior)
    eng_zero = Engine(fm_zero, Providers())
    ev_zero = asyncio.run(eng_zero.evidence(store, {"symbol": "OLECTRA", "price": 102.5}))
    assert fm_zero.prior_called is False
    assert "market" not in ev_zero["evidence"]
    assert ev_zero["issues"]["market"].startswith("0 completed 5-minute candles")

    # Case 3: latest bar stale (> 900s) -> still fails closed
    stale_bar_time = now - 1500
    fm_stale = _FakeMarket([{"time": stale_bar_time, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.2, "volume": 500}], prior)
    eng_stale = Engine(fm_stale, Providers())
    ev_stale = asyncio.run(eng_stale.evidence(store, {"symbol": "OLECTRA", "price": 100.2}))
    assert fm_stale.prior_called is False
    assert "market" not in ev_stale["evidence"]


class _FakeSessionMarket:
    def __init__(self, quotes, bars_by_sym):
        self.quotes = quotes
        self.bars_by_sym = bars_by_sym
        self.connection = "CONNECTED"
        self.probed = []
        self.selected = []

    def quote_snapshot(self):
        return self.quotes, "LIVE"

    def symbol_key(self, config, symbol):
        self.selected.append(symbol)
        return f"NSE_EQ|{symbol}"

    def candles(self, config, symbol, interval):
        self.probed.append(symbol)
        val = self.bars_by_sym.get(symbol)
        if isinstance(val, Exception):
            raise val
        return val

    def get(self, config, path, params=None):
        if "/v2/market/timings/" in path:
            now_ms = int(time() * 1000)
            return [{"exchange": "NSE", "start_time": now_ms - 600_000, "end_time": now_ms + 3_600_000}]
        return []


def test_session_create_probes_multiple_liquid_symbols_and_fails_closed(tmp_path):
    store = _mk_store(tmp_path)
    now = int(time())
    quotes = {
        "TOP_EMPTY": {"source": "LIVE", "segment": "NSE_EQ", "volume": 900_000, "price": 100.0},
        "SECOND_OK": {"source": "LIVE", "segment": "NSE_EQ", "volume": 500_000, "price": 200.0},
        "THIRD_ERR": {"source": "LIVE", "segment": "NSE_EQ", "volume": 100_000, "price": 50.0},
    }
    bars_ok = [{"time": now - 60, "open": 199.0, "high": 201.0, "low": 198.0, "close": 200.0, "volume": 5000}]
    fm = _FakeSessionMarket(quotes, {"TOP_EMPTY": [], "SECOND_OK": bars_ok, "THIRD_ERR": MarketError("boom")})
    svc = SessionService(fm, Providers(), None)
    settings = SessionSettings(mode="monitor", ai_calls=0, duration="30")
    session_id = asyncio.run(svc.create(store, settings, fixture=False))
    assert isinstance(session_id, str) and len(session_id) > 0
    assert active_session(store)["state"] == "ACTIVE"
    assert set(fm.probed) == {"TOP_EMPTY", "SECOND_OK", "THIRD_ERR"}
    assert fm.selected == ["SECOND_OK"]

    # Fail closed when every probed symbol lacks fresh 5m bars
    store2 = _mk_store(tmp_path / "fail")
    fm_fail = _FakeSessionMarket(quotes, {
        "TOP_EMPTY": [],
        "SECOND_OK": [{"time": now - 1500, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}],
        "THIRD_ERR": MarketError("boom"),
    })
    svc_fail = SessionService(fm_fail, Providers(), None)
    with pytest.raises(ValueError, match="Recent intraday history is unavailable"):
        asyncio.run(svc_fail.create(store2, settings, fixture=False))
    assert len(fm_fail.probed) == 3


def test_cloud_public_news_allows_news_approve_and_scrubs_secrets(tmp_path, monkeypatch):
    from backend.ai_router import AIRouter, ModelProfile, RouterSettings
    from backend.engine import EngineConfig, save_engine
    from backend.lifecycle import authorize, SessionSettings

    store = _mk_store(tmp_path)
    session_id = authorize(store, SessionSettings(mode="monitor", ai_calls=20, duration="30"), int(time()) + 3600)
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('ai_router', ?)", (RouterSettings(
            mode="free", automatic=True,
            profiles=[ModelProfile(provider="groq", model="openai/gpt-oss-20b", tier="free", complex=False, json_mode=True)],
        ).model_dump_json(),))
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('ai_provider:groq', ?)", (
            ProviderConfig(enabled=True, model="openai/gpt-oss-20b", free_tier_confirmed=True, daily_tokens=100_000, monthly_tokens=1_000_000).model_dump_json(),
        ))

    captured_payloads = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_msg = json.loads(body["messages"][1]["content"])
        captured_payloads.append(user_msg)
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": json.dumps({
                "decision": "APPROVE",
                "evidence": ["news"],
                "rationale": "Positive exchange filing verified.",
                "limitations": "Headline summary only.",
                "objections": [],
            })}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 30},
        })

    providers = _make_providers(tmp_path, handler)
    providers.secret("groq").save("gsk_testkey_0123456789abcdef")
    router = AIRouter(providers, pacing_seconds={"groq": 0.0})
    eng = Engine(None, providers, router)

    ev = {
        "symbol": "OLECTRA",
        "evidence": {
            "news": {
                "articles": [
                    {
                        "title": "Olectra wins Rs 500 Cr EV bus order from state transport",
                        "summary": "Confirmed BSE exchange filing.",
                        "published_at": "2026-12-28T03:00:00+00:00",
                        "ref": "https://www.bseindia.com/filing/1",
                        "kind": "filing",
                    },
                    {
                        "title": "Bearer sk-1234567890abcdef1234567890 leak",
                        "summary": "internal memo confidential",
                        "published_at": "2026-12-28T03:00:00+00:00",
                        "ref": "https://example.com/bad",
                        "kind": "headline",
                    },
                ],
                "headlines": {
                    "items": [
                        {"title": "Clean public filing headline", "link": "https://www.bseindia.com/h/1", "published_at": int(time()), "item_class": "exchange_filing", "category": "contracts"},
                        {"title": "confidential insider draft", "link": "https://example.com/h/2", "published_at": int(time()), "item_class": "media", "category": "news"},
                    ],
                },
            },
        },
    }

    # Opt-in ON: title sent (scrubbing secret/suspect), APPROVE accepted
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True, allow_cloud_public_news=True))
    res_on, _, err_on = asyncio.run(eng.review(store, "News", "groq", ev, 15, "openai/gpt-oss-20b", session_id=session_id))
    assert err_on is None and res_on is not None and res_on.decision == "APPROVE"
    sent_news = captured_payloads[-1]["evidence"]["news"]
    sent_dump = json.dumps(sent_news)
    assert "Olectra wins Rs 500 Cr EV bus order" in sent_dump
    assert "Clean public filing headline" in sent_dump
    assert "sk-1234567890abcdef1234567890" not in sent_dump
    assert "confidential insider draft" not in sent_dump

    # Default OFF: APPROVE rejected with existing privacy error
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True, allow_cloud_public_news=False))
    res_off, _, err_off = asyncio.run(eng.review(store, "News", "groq", ev, 15, "openai/gpt-oss-20b", session_id=session_id))
    assert res_off is None and err_off is not None


def test_no_news_neutral_pass_approves_only_when_other_four_unanimous_and_no_risk(tmp_path, monkeypatch):
    from datetime import datetime as _real_datetime
    import backend.engine as _eng_mod
    from backend.engine import CriticalReview, EngineConfig, Review
    from backend.lifecycle import IST as _IST, authorize, SessionSettings

    # Pin clock to 10:30 IST so the test is deterministic after the 14:00 IST intraday cutoff.
    class _MorningDatetime(_real_datetime):
        @classmethod
        def now(cls, tz=None):
            return _real_datetime(2026, 12, 29, 10, 30, tzinfo=tz or _IST)

    monkeypatch.setattr(_eng_mod, "datetime", _MorningDatetime)

    def _mk_ev(news_issue="No verified instrument articles in the past 72 hours"):
        return {
            "symbol": "CLEANCO",
            "issuer": "INE000000099",
            "evidence": {
                "market": {"indicators": {"completed_bars": 12, "return_pct": 1.2}},
                "fundamental": {"ratios": []},
            },
            "issues": {"news": news_issue},
            "investor_analysis": {"red_flags": []},
            "blocked": False,
        }

    class _DummyMkt:
        connection = "CONNECTED"
        def quote_snapshot(self):
            return {"CLEANCO": {"price": 100.0, "source": "LIVE"}}, "LIVE"

    def _mk_eng(tmp_path_sub, role_decisions, *, ev_issue="No verified instrument articles in the past 72 hours", open_risk=False):
        st = _mk_store(tmp_path_sub)
        sid = authorize(st, SessionSettings(mode="monitor", ai_calls=20, duration="30"), int(time()) + 3600)
        if open_risk:
            from backend import news_risk
            with st.connect() as conn:
                conn.executescript(news_risk.SCHEMA)
                conn.execute(
                    "INSERT INTO news_risks(isin, symbol, tier, topic, source_class, opened_at, next_review_at) "
                    "VALUES ('INE000000099', 'CLEANCO', 'CONFIRMED_CRITICAL', 'fraud', 'exchange_filing', unixepoch(), unixepoch()+3600)"
                )
        ev_obj = _mk_ev(ev_issue)
        eng = Engine(_DummyMkt(), Providers())

        async def fake_evidence(store, row, *, historical=None):
            return ev_obj

        async def fake_review(store, role, provider, evidence, timeout, model=None, session_id=None, work=None, research_id=None):
            dec = role_decisions[role]
            if role == "Critical Review":
                return CriticalReview(
                    decision=dec, evidence=["market"], rationale="checked", limitations="none",
                    objections=[] if dec == "APPROVE" else ["hold reason"],
                    objections_checked=["volume checked"] if dec == "APPROVE" else [],
                    unresolved_risks=[] if dec == "APPROVE" else ["open concern"],
                ), 10, None
            return Review(
                decision=dec, evidence=["market" if role != "Fundamental Research" else "fundamental"],
                rationale="ok", limitations="none", objections=[] if dec == "APPROVE" else ["hold reason"],
            ), 10, None

        eng.evidence = fake_evidence
        eng.review = fake_review
        eng.discovery = object()  # enables INCOMPLETE action on missing reviews
        cfg = EngineConfig(allow_no_news_neutral_pass=True, clarification_rounds=0)
        row = {"symbol": "CLEANCO", "price": 100.0, "momentum_score": 85.0, "strategy": "intraday"}
        out = asyncio.run(eng._evaluate_candidate_body(st, cfg, row, f"cand-{tmp_path_sub.name}", allow_entry=False, session_id=sid))
        return out

    # 1. All 4 others APPROVE + 0 news + 0 risk -> News neutral-pass APPROVE (no INCOMPLETE, no missing news)
    out1 = _mk_eng(tmp_path / "c1", {r: "APPROVE" for r in ("Momentum", "Fundamental Research", "Quantitative", "Critical Review")})
    news1 = next(r for r in out1["reports"] if r["agent"] == "News")
    assert news1["verdict"] == "BUY"
    assert "neutral-pass" in news1["rationale"].lower()
    assert out1["action"] in ("BUY", "HOLD")  # may be HOLD only if Investor Gate lacks financials

    # 2. One of 4 others HOLD -> News seals HOLD (NOT APPROVE)
    out2 = _mk_eng(tmp_path / "c2", {"Momentum": "APPROVE", "Fundamental Research": "HOLD", "Quantitative": "APPROVE", "Critical Review": "APPROVE"})
    news2 = next(r for r in out2["reports"] if r["agent"] == "News")
    assert news2["verdict"] == "HOLD"
    assert out2["action"] != "BUY"

    # 3. Open blocking news_risk -> News seals REJECT even if all 4 others APPROVE
    out3 = _mk_eng(tmp_path / "c3", {r: "APPROVE" for r in ("Momentum", "Fundamental Research", "Quantitative", "Critical Review")}, open_risk=True)
    news3 = next(r for r in out3["reports"] if r["agent"] == "News")
    assert news3["verdict"] == "REJECT"
    assert out3["action"] != "BUY"

    # 4. News API failure -> NEVER neutral-pass (stays INCOMPLETE)
    out4 = _mk_eng(tmp_path / "c4", {r: "APPROVE" for r in ("Momentum", "Fundamental Research", "Quantitative", "Critical Review")}, ev_issue="Upstox news request failed")
    news4 = next(r for r in out4["reports"] if r["agent"] == "News")
    assert news4["verdict"] == "INCOMPLETE"
    assert out4["action"] == "INCOMPLETE"


def test_news_approvability_reflects_cloud_public_news_opt_in(tmp_path):
    from backend.engine import EngineConfig
    from backend.engine_routes import _news_approvability

    store = _mk_store(tmp_path)
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('ai_provider:groq', ?)", (
            ProviderConfig(enabled=True, model="openai/gpt-oss-20b", free_tier_confirmed=True).model_dump_json(),
        ))
    default_diag = _news_approvability(store, EngineConfig(provider="groq", llm_enabled=True))
    assert default_diag["route_mode"] == "CLOUD_PROJECTED"
    assert default_diag["approvals_possible"] is False

    opt_in_diag = _news_approvability(store, EngineConfig(provider="groq", llm_enabled=True, allow_cloud_public_news=True, allow_no_news_neutral_pass=True))
    assert opt_in_diag["route_mode"] == "CLOUD_PUBLIC_NEWS"
    assert opt_in_diag["approvals_possible"] is True


def test_free_pool_failover_on_503_never_touches_paid_key(tmp_path):
    store = _mk_store(tmp_path)
    seen_auth = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        auth = req.headers.get("authorization", "")
        seen_auth.append(auth)
        if "FREE_KEY_ONE" in auth:
            return httpx2.Response(503, json={"error": {"message": "overloaded"}})
        if "PAID_KEY_SLOT1" in auth:
            raise AssertionError("Paid Slot #1 must never be touched by free-pool failover")
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": '{"ok":true}'}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        })

    p = _make_providers(tmp_path, handler)
    p.secret("gemini").save("AIzaFREE_KEY_ONE_000001")
    p.add_extra_key(store, "gemini", "AIzaPAID_KEY_SLOT1_0002", label="Paid", tier="paid", role_scope="main_agent", monthly_cap_inr=950.0)
    p.add_extra_key(store, "gemini", "AIzaFREE_KEY_TWO_000003", label="Free 2", tier="free")

    cfg = ProviderConfig(enabled=True, model="gemini-3.5-flash", free_tier_confirmed=True)
    before = time()
    res = asyncio.run(p.request("gemini", cfg, "/chat/completions", {"model": "gemini-3.5-flash", "messages": []}, store=store, key_tier="free"))
    assert res["choices"][0]["message"]["content"] == '{"ok":true}'
    assert any("FREE_KEY_ONE" in a for a in seen_auth)
    assert any("FREE_KEY_TWO" in a for a in seen_auth)
    assert not any("PAID_KEY_SLOT1" in a for a in seen_auth)
    # Short ~15s block (not 60s/3600s) on the 503'd key
    blocked = [v - before for k, v in p._key_blocked_until.items() if k[0] == "gemini"]
    assert len(blocked) == 1 and 10 <= blocked[0] <= 20


def test_free_pool_failover_on_timeout_and_model_scope(tmp_path):
    from backend.ai_providers import ProviderError

    store = _mk_store(tmp_path)
    seen_auth = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        auth = req.headers.get("authorization", "")
        seen_auth.append(auth)
        if "FREE_KEY_ONE" in auth:
            raise TimeoutError("simulated timeout")
        if "PAID_KEY_SLOT1" in auth:
            raise AssertionError("Paid Slot #1 must never be touched by free-pool failover")
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": '{"ok":true}'}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        })

    p = _make_providers(tmp_path, handler)
    p.secret("gemini").save("AIzaFREE_KEY_ONE_000001")
    p.add_extra_key(store, "gemini", "AIzaPAID_KEY_SLOT1_0002", label="Paid", tier="paid", role_scope="main_agent", monthly_cap_inr=950.0)
    p.add_extra_key(store, "gemini", "AIzaFREE_KEY_TWO_000003", label="Free 2", tier="free")

    cfg = ProviderConfig(enabled=True, model="gemini-3.5-flash", free_tier_confirmed=True)
    res = asyncio.run(p.request("gemini", cfg, "/chat/completions", {"model": "gemini-3.5-flash", "messages": []}, store=store, key_tier="free"))
    assert res["choices"][0]["message"]["content"] == '{"ok":true}'
    assert any("FREE_KEY_ONE" in a for a in seen_auth)
    assert any("FREE_KEY_TWO" in a for a in seen_auth)
    assert not any("PAID_KEY_SLOT1" in a for a in seen_auth)

    # When timeout exhausts the non-pool path, raised error is model-scoped transient
    def always_timeout(req: httpx2.Request) -> httpx2.Response:
        raise TimeoutError("simulated timeout")

    p_single = _make_providers(tmp_path / "single", always_timeout)
    p_single.secret("gemini").save("AIzaONLY_FREE_KEY_00001")
    with pytest.raises(ProviderError) as exc_info:
        asyncio.run(p_single.request("gemini", cfg, "/chat/completions", {"model": "gemini-3.5-flash", "messages": []}))
    assert exc_info.value.scope == "model"
    assert exc_info.value.kind == "transient"


def test_ai_router_finish_scopes_5xx_to_model_and_auth_openrouter429_to_provider(tmp_path):
    from backend.ai_providers import ProviderError
    from backend.ai_router import AIRouter, ModelProfile

    store = _mk_store(tmp_path)
    router = AIRouter(Providers())

    def _finish_case(provider, model, err):
        with store.connect() as conn:
            rowid = conn.execute(
                "INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status) VALUES(unixepoch(),'2026-12-28',?,?,'Momentum','w1','STARTED')",
                (provider, model),
            ).lastrowid
        router.finish(store, rowid, ModelProfile(provider=provider, model=model, tier="free"), "PROVIDER_ERROR", 100, error=err)

    _finish_case("gemini", "gemini-3.5-flash", ProviderError("overloaded", 503, kind="transient"))
    _finish_case("gemini", "gemini-3.5-flash-lite", ProviderError("timeout", 504))
    _finish_case("groq", "openai/gpt-oss-120b", ProviderError("unauthorized", 401))
    _finish_case("openrouter", "particle-ai/particle-1:free", ProviderError("rate limited", 429))

    with store.connect() as conn:
        rows = {(r[0], r[1]) for r in conn.execute("SELECT provider, model FROM ai_router_circuits")}
    assert ("gemini", "gemini-3.5-flash") in rows
    assert ("gemini", "gemini-3.5-flash-lite") in rows
    assert ("gemini", "") not in rows
    assert ("groq", "") in rows
    assert ("openrouter", "") in rows


def test_engine_review_prompt_requires_empty_objections_on_approve(tmp_path):
    from backend.ai_router import AIRouter, ModelProfile, RouterSettings
    from backend.engine import EngineConfig, save_engine
    from backend.lifecycle import authorize

    store = _mk_store(tmp_path)
    session_id = authorize(store, SessionSettings(mode="monitor", ai_calls=10, duration="30"), int(time()) + 3600)
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('ai_router', ?)", (RouterSettings(
            mode="free", automatic=True,
            profiles=[ModelProfile(provider="groq", model="openai/gpt-oss-20b", tier="free", complex=False, json_mode=True)],
        ).model_dump_json(),))
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('ai_provider:groq', ?)", (
            ProviderConfig(enabled=True, model="openai/gpt-oss-20b", free_tier_confirmed=True, daily_tokens=100_000, monthly_tokens=1_000_000).model_dump_json(),
        ))
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True))

    captured_prompts = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_prompts.append(body["messages"][0]["content"])
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": json.dumps({
                "decision": "APPROVE",
                "evidence": ["market"],
                "rationale": "Strong trend.",
                "limitations": "Minor volatility.",
                "objections": [],
            })}}],
            "usage": {"prompt_tokens": 15, "completion_tokens": 20},
        })

    providers = _make_providers(tmp_path, handler)
    providers.secret("groq").save("gsk_testkey_0123456789abcdef")
    router = AIRouter(providers, pacing_seconds={"groq": 0.0})
    eng = Engine(None, providers, router)

    ev = {"symbol": "OLECTRA", "evidence": {"market": {"indicators": {"completed_bars": 12, "return_pct": 1.2}}}}
    res, _, err = asyncio.run(eng.review(store, "Momentum", "groq", ev, 15, "openai/gpt-oss-20b", session_id=session_id))
    assert err is None and res is not None and res.decision == "APPROVE"
    assert len(captured_prompts) == 1
    assert "When decision is APPROVE, objections MUST be an empty array []" in captured_prompts[0]
