"""Regression tests for live reliability fixes: strict json_schema, fence stripping, 5m carry-over, multi-symbol session probe."""

from __future__ import annotations

import asyncio
from datetime import date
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
        return f"NSE_EQ|INE000000001"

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

    def quote_snapshot(self):
        return self.quotes, "LIVE"

    def symbol_key(self, config, symbol):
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
    assert fm.probed == ["TOP_EMPTY", "SECOND_OK"]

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


def test_no_news_neutral_pass_approves_only_when_other_four_unanimous_and_no_risk(tmp_path):
    from backend.engine import CriticalReview, EngineConfig, Review
    from backend.lifecycle import authorize, SessionSettings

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
