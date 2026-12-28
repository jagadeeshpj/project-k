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
