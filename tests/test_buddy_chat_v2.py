"""Tests for NEXUS Buddy Chat v2 (intent routing, multi-turn context, stored-close fallback,
sentiment-clean catalysts vs risks, grounded public-data LLM context, ₹X simulation, and safety).
"""

from __future__ import annotations

import json
import socket
from time import time
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import backend.buddy as buddy_mod
import backend.buddy_analysis as ba
import backend.buddy_chat_v2 as bv2
from backend.ai_providers import ProviderConfig
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import Store
from backend.trading_mode import REAL_ORDERS_PERMITTED
from backend.upstox import MarketError
from tests.gate_helpers import seed_pass


class FakeMarketV2:
    def __init__(self, quotes=None, catalog=None, connection="DISCONNECTED"):
        self._quotes = quotes or {}
        self.catalog = catalog or {
            "TATAPOWER": {"instrument_key": "NSE_EQ|INE245A01021", "symbol": "TATAPOWER", "name": "Tata Power Company Limited"},
            "ITC": {"instrument_key": "NSE_EQ|INE154A01025", "symbol": "ITC", "name": "ITC Limited"},
            "CUPID": {"instrument_key": "NSE_EQ|INE509F01029", "symbol": "CUPID", "name": "Cupid Limited"},
            "ANJALILA": {"instrument_key": "NSE_EQ|INE999A01099", "symbol": "ANJALILA", "name": "Anjali Labs Limited"},
            "INFY": {"instrument_key": "NSE_EQ|INE009A01021", "symbol": "INFY", "name": "Infosys Limited"},
        }
        self.connection = connection
        self.lock = _NoopLock()

    def symbol_key(self, _cfg, symbol):
        row = self.catalog.get(symbol)
        if not row:
            raise MarketError("unknown", 404)
        return row["instrument_key"]

    def quote_snapshot(self, _syms=None):
        return self._quotes, self.connection


class _NoopLock:
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class FakeProvidersV2:
    def __init__(self, reply=None):
        self.reply = reply or (
            "### TATAPOWER — **WAIT**\n"
            "- Reference price is ₹412.50 with grounded public facts.\n"
            "- Paper-trading research support only."
        )
        self.calls = []
        self.paid_called = False

    def usage(self, _store, _name):
        return {"daily_tokens": 0, "monthly_tokens": 0}

    def key_count(self, _store, _name, tier="free"):
        return 1 if tier == "paid" else 0

    async def main_agent_paid_complete(self, *_a, **_k):
        self.paid_called = True
        raise AssertionError("Buddy v2 must NEVER invoke paid Gemini Slot #1!")

    async def complete(self, store, name, prompt, evidence, max_tokens=400, model=None, **_k):
        self.calls.append((name, prompt, evidence))
        return self.reply


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    real = socket.socket.connect

    def guard(sock, address):
        if str(address[0]) not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"non-loopback connect {address}")
        return real(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guard)


def _seed_candles(store: Store, key: str, closes: list[float]) -> None:
    base_ts = int(time()) - len(closes) * 86400
    with store.connect() as conn:
        for i, c in enumerate(closes):
            ts = base_ts + i * 86400
            day = f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}"
            conn.execute(
                """INSERT OR REPLACE INTO candle_cache_bars(instrument_key, interval, trade_date, time, open, high, low, close, volume)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (key, "1d", day, ts, c, c * 1.01, c * 0.99, c, 100000),
            )


def _enable_free_groq(store: Store) -> None:
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
            ("ai_provider:groq", ProviderConfig(enabled=True, model="llama-free", free_tier_confirmed=True).model_dump_json()),
        )
        cfg = RouterSettings(
            mode="quality",
            paid_authorized=True,
            profiles=[ModelProfile(provider="groq", model="llama-free", tier="free", context_tokens=100000)],
        )
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('ai_router',?)", (cfg.model_dump_json(),))


def _make_app(tmp_path, monkeypatch, quotes=None, reply=None):
    store = Store(str(tmp_path / "bv2.db"))
    market = FakeMarketV2(quotes=quotes)
    providers = FakeProvidersV2(reply=reply)
    monkeypatch.setattr(bv2, "collect_alignment", lambda *_a, **_k: {
        "overall": "HIGH_PROBABILITY_LONG",
        "stock": {"weekly": {"state": "UP"}, "daily": {"state": "UP"}, "hourly": {"state": "UP"}, "rsi_14_daily": 55.0},
        "data_warnings": [],
    })
    monkeypatch.setattr(ba, "collect_alignment", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no candles")))
    app = FastAPI()
    app.include_router(buddy_mod.buddy_router(type("S", (), {"market": market, "wake": None})(), lambda: store))
    app.include_router(ba.buddy_analysis_router(lambda: store, market, providers, lambda: False))
    app.include_router(bv2.buddy_chat_v2_router(lambda: store, market, providers, lambda: False))
    chat = str(uuid4())
    with store.connect() as conn:
        conn.execute("INSERT INTO buddy_chats VALUES(?,?,unixepoch(),unixepoch())", (chat, "New research"))
    return store, TestClient(app, base_url="http://127.0.0.1"), chat, providers, market


def test_generic_invest_question_never_resolves_to_anjalila(tmp_path, monkeypatch):
    _, client, chat, _, market = _make_app(tmp_path, monkeypatch)
    q = "if i invest 15k todaay how much return i will get by end of the day"

    # Legacy buddy.symbols_for must NOT match ANJALILA
    names, options, unknown = buddy_mod.symbols_for(q, [], [], market.catalog)
    assert "ANJALILA" not in names and "ANJALILA" not in options

    # Buddy v2 must return clarification (never ANJALILA) when no symbol is in context
    r = client.post(f"/api/buddy-v2/chats/{chat}/ask", json={"id": str(uuid4()), "question": q})
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "CLARIFY"
    assert body["result"]["symbols"] == []
    assert "ANJALILA" not in json.dumps(body)
    assert body["result"]["intent"] == "return_simulation"


def test_tata_power_grounded_prose_and_stored_close_no_redaction(tmp_path, monkeypatch):
    store, client, chat, providers, _ = _make_app(
        tmp_path,
        monkeypatch,
        quotes={},  # simulate missing WS quote -> must fall back to stored daily candle!
        reply="### TATAPOWER — **BUY**\nCurrent reference price is ₹412.50 with clean trend alignment.",
    )
    _seed_candles(store, "NSE_EQ|INE245A01021", [400.0 + i * 0.5 for i in range(25)])
    seed_pass(store, "TATAPOWER")
    _enable_free_groq(store)

    r = client.post(
        f"/api/buddy-v2/chats/{chat}/ask",
        json={"id": str(uuid4()), "question": "tell me about tata power stock"},
    )
    assert r.status_code == 201
    res = r.json()["result"]
    assert res["symbols"] == ["TATAPOWER"]
    assert res["analysis"]["price"]["state"] == "ok"
    assert res["analysis"]["price"]["value"] == 412.0
    assert "Last close" in res["analysis"]["price"]["source"]
    assert "[number removed" not in res["markdown"]
    assert "not shared with this model" not in json.dumps(providers.calls)
    assert "₹412.50" in res["markdown"]
    assert providers.paid_called is False


def test_cupid_then_buy_or_not_inherits_context_and_gives_verdict(tmp_path, monkeypatch):
    store, client, chat, _, _ = _make_app(
        tmp_path,
        monkeypatch,
        quotes={"CUPID": {"price": 125.0, "change_pct": 1.8, "source": "LIVE"}},
    )
    _seed_candles(store, "NSE_EQ|INE509F01029", [100.0 + i * 1.0 for i in range(25)])
    seed_pass(store, "CUPID")

    # Turn 1: just "cupid"
    r1 = client.post(f"/api/buddy-v2/chats/{chat}/ask", json={"id": str(uuid4()), "question": "cupid"})
    assert r1.status_code == 201
    assert r1.json()["result"]["symbols"] == ["CUPID"]

    # Turn 2: follow-up "buy or not" inherits CUPID
    r2 = client.post(f"/api/buddy-v2/chats/{chat}/ask", json={"id": str(uuid4()), "question": "buy or not"})
    assert r2.status_code == 201
    res2 = r2.json()["result"]
    assert res2["symbols"] == ["CUPID"]
    assert res2["inherited_context"] is True
    assert res2["stance"]["verdict"] in ("BUY SETUP", "WAIT FOR TRIGGER", "AVOID")
    assert res2["stance"]["entry_price"] == 125.0
    assert res2["stance"]["stop_loss"] < 125.0 < res2["stance"]["target_price"]
    assert res2["stance"]["research_only"] is True

    # Turn 3: follow-up return simulation inherits CUPID & computes ₹15,000 ranges + NSE costs
    r3 = client.post(
        f"/api/buddy-v2/chats/{chat}/ask",
        json={"id": str(uuid4()), "question": "if i invest 15k todaay how much return i will get by end of the day"},
    )
    assert r3.status_code == 201
    res3 = r3.json()["result"]
    assert res3["symbols"] == ["CUPID"]
    sim = res3["simulation"]
    assert sim["status"] == "ok"
    assert sim["amount_inr"] == 15000.0
    assert sim["quantity"] == 120
    assert set(sim["horizons"]) == {"1D", "5D", "3M"}
    assert sim["intraday_round_trip_cost_inr"] > 0


def test_positive_news_never_appears_under_downside_risks(tmp_path, monkeypatch):
    store, client, chat, _, _ = _make_app(
        tmp_path,
        monkeypatch,
        quotes={"ITC": {"price": 297.20, "change_pct": 1.2, "source": "LIVE"}},
    )
    # Seed positive corporate events matching live report ("dividend darlings", "bullish chart set-up")
    from backend.intelligence import events as _ev  # noqa: F401
    monkeypatch.setattr(
        bv2,
        "intel_events",
        lambda *_a, **_k: [
            {"id": 1, "title": "ITC among top dividend darlings to watch", "category": "media", "published_at": int(time()), "materiality": 4},
            {"id": 2, "title": "Bullish chart set-up spotted on ITC", "category": "technical", "published_at": int(time()), "materiality": 3},
            {"id": 3, "title": "Regulator issues penalty notice over compliance lapse", "category": "regulatory", "published_at": int(time()), "materiality": 4},
        ],
    )
    monkeypatch.setattr(ba, "intel_events", bv2.intel_events)

    # Check buddy_analysis.derive directly too (Bug 4 fix)
    v1_body = client.get("/api/buddy-analysis/ITC").json()
    v1_risks = " | ".join(x["text"] for x in v1_body["downside_risks"])
    assert "dividend darlings" not in v1_risks.lower()
    assert "bullish chart set-up" not in v1_risks.lower()
    assert "penalty notice" in v1_risks.lower()

    # Check buddy-v2
    r = client.post(f"/api/buddy-v2/chats/{chat}/ask", json={"id": str(uuid4()), "question": "ITC news and risks"})
    assert r.status_code == 201
    risks_txt = " | ".join(x["text"] for x in r.json()["result"]["analysis"]["downside_risks"])
    assert "dividend darlings" not in risks_txt.lower()
    assert "bullish chart set-up" not in risks_txt.lower()
    assert "penalty notice" in risks_txt.lower()


def test_itc_stored_close_fallback_in_v1_analysis(tmp_path, monkeypatch):
    store, client, _, _, _ = _make_app(tmp_path, monkeypatch, quotes={})
    _seed_candles(store, "NSE_EQ|INE154A01025", [295.0, 297.20])
    body = client.get("/api/buddy-analysis/ITC").json()
    assert body["price"]["state"] == "ok"
    assert body["price"]["value"] == 297.20
    assert "Last close" in body["price"]["source"]


def test_emergency_stop_blocks_llm_and_real_orders_locked(tmp_path, monkeypatch):
    store, client, chat, providers, _ = _make_app(
        tmp_path,
        monkeypatch,
        quotes={"ITC": {"price": 297.20, "change_pct": 0.5, "source": "LIVE"}},
    )
    _enable_free_groq(store)
    store.set_setting("emergency_stop", "true")
    r = client.post(f"/api/buddy-v2/chats/{chat}/ask", json={"id": str(uuid4()), "question": "tell me about ITC"})
    assert r.status_code == 201
    assert providers.calls == []
    assert providers.paid_called is False
    assert r.json()["result"]["ai"]["reason"] == "Emergency Stop"
    assert REAL_ORDERS_PERMITTED is False


def test_ask_and_analyse_both_use_v2_and_never_call_paid_gemini(tmp_path, monkeypatch):
    from pathlib import Path
    drawer_js = (Path(__file__).resolve().parent.parent / "backend" / "static" / "ws" / "buddy-drawer.js").read_text(encoding="utf-8")
    assert "/api/buddy-v2/chats/" in drawer_js
    assert "/api/buddy-analysis" not in drawer_js
    assert 'id: "bd-analyse"' in drawer_js

    store, client, chat, providers, _ = _make_app(
        tmp_path,
        monkeypatch,
        quotes={"TATAPOWER": {"price": 412.50, "change_pct": 0.9, "source": "LIVE"}},
        reply="### TATAPOWER — **BUY**\nGrounded free/local response at ₹412.50.",
    )
    _seed_candles(store, "NSE_EQ|INE245A01021", [400.0 + i * 0.5 for i in range(25)])
    seed_pass(store, "TATAPOWER")
    _enable_free_groq(store)

    # Conversational Ask (open_data=False)
    r_ask = client.post(
        f"/api/buddy-v2/chats/{chat}/ask",
        json={"id": str(uuid4()), "question": "tell me about tata power", "symbol": "", "open_data": False},
    )
    assert r_ask.status_code == 201
    assert providers.paid_called is False
    assert r_ask.json()["result"]["ai"]["tier"] == "free"

    # #bd-analyse click path (open_data=True)
    r_ana = client.post(
        f"/api/buddy-v2/chats/{chat}/ask",
        json={"id": str(uuid4()), "question": "Analyse TATAPOWER", "symbol": "TATAPOWER", "open_data": True},
    )
    assert r_ana.status_code == 201
    assert providers.paid_called is False
    assert r_ana.json()["result"]["ai"]["tier"] == "free"
    assert r_ana.json()["result"]["open_data"] is True
    assert len(providers.calls) == 2


def test_desk_telemetry_ipo_prismoyo_and_oyo_alias(tmp_path, monkeypatch):
    from datetime import datetime
    from backend.lifecycle import IST
    import backend.buddy_desk_metrics as bdm

    store, client, chat, providers, market = _make_app(tmp_path, monkeypatch, quotes={})
    market.catalog["PRISMOYO"] = {
        "instrument_key": "NSE_EQ|INE561T01021",
        "symbol": "PRISMOYO",
        "name": "Prism Oyo Limited",
    }
    # Seed only 6 daily bars (recent IPO) + 2 days of 5m bars
    ipo_closes = [110.0, 114.0, 112.0, 118.0, 115.0, 120.0]
    with store.connect() as conn:
        for i, c in enumerate(ipo_closes):
            day = f"2026-12-{18 + i:02d}"
            ts = int(datetime(2026, 12, 18 + i, 15, 30, tzinfo=IST).timestamp())
            conn.execute(
                """INSERT OR REPLACE INTO candle_cache_bars(instrument_key, interval, trade_date, time, open, high, low, close, volume)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                ("NSE_EQ|INE561T01021", "1d", day, ts, c * 0.99, c * 1.03, c * 0.97, c, 200000),
            )
            # Nifty 50 benchmark bars
            conn.execute(
                """INSERT OR REPLACE INTO candle_cache_bars(instrument_key, interval, trade_date, time, open, high, low, close, volume)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (bdm.NIFTY_KEY, "1d", day, ts, 24000.0, 24100.0, 23900.0, 24000.0 + i * 20.0, 0),
            )
        # Seed 5m bars for 2 sessions including 09:15-09:45 opening range
        for d in (22, 23):
            for k in range(12):
                mins = 9 * 60 + 15 + k * 5
                hh, mm = divmod(mins, 60)
                ts = int(datetime(2026, 12, d, hh, mm, tzinfo=IST).timestamp())
                px = 116.0 + k * 0.4
                conn.execute(
                    """INSERT OR REPLACE INTO candle_cache_bars(instrument_key, interval, trade_date, time, open, high, low, close, volume)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    ("NSE_EQ|INE561T01021", "5m", f"2026-12-{d:02d}", ts, px, px + 0.5, px - 0.5, px + 0.1, 10000 if d == 22 else 20000),
                )

    r = client.post(
        f"/api/buddy-v2/chats/{chat}/ask",
        json={"id": str(uuid4()), "question": "can i buy oyo today how muuch i will get eod"},
    )
    assert r.status_code == 201
    res = r.json()["result"]
    assert res["symbols"] == ["PRISMOYO"]
    assert "ANJALILA" not in json.dumps(res)
    desk = res["analysis"]["desk_telemetry"]
    assert desk["regime"]["ipo_short_history"] is True
    assert desk["levels"]["anchored_vwap_type"] == "listing_date_ipo"
    assert desk["levels"]["vwap"] is not None
    assert desk["levels"]["orh"] is not None and desk["levels"]["orl"] is not None
    assert desk["levels"]["rvol"] is not None and desk["levels"]["rvol"] >= 1.5
    assert desk["levels"]["rvol_state"] == "institutional_participation"
    assert desk["regime"]["relative_strength_vs_nifty"]["rs_label"] == "OUTPERFORMING"
    plan = desk["trade_plan"]
    assert plan["status"] == "ok"
    assert plan["amount_inr"] == 15000.0
    assert plan["eod_range"]["method"] == "atr_volatility_proxy_ipo"
    assert plan["intraday_round_trip_cost_inr"] > 0
    assert plan["hard_stop"] < plan["trigger_entry"] < plan["target_1"] < plan["target_2"]
    assert providers.paid_called is False


def test_below_vwap_chop_downgrades_to_wait_for_trigger():
    analysis = {
        "symbol": "CUPID",
        "blocked": False,
        "price": {"state": "ok", "value": 100.0, "source": "LIVE"},
        "gate": {"state": "ok", "verdict": "PASS"},
        "trend": {"state": "ok", "overall": "HIGH_PROBABILITY_LONG"},
        "risks": [],
        "catalysts": [],
        "desk_telemetry": {
            "regime": {"regime_label": "QUIET_CHOP", "adx_14": 14.2, "atr_pct_daily": 2.1, "relative_strength_vs_nifty": {"rs_label": "INLINE"}},
            "levels": {"vwap": 102.0, "vwap_state": "below_vwap", "vwap_dist_pct": -1.96, "rvol": 0.55, "rvol_state": "thin_drift", "exhaustion_wick_flag": True, "exhaustion_note": "Upper rejection wick"},
            "trade_plan": {"status": "ok", "trigger_entry": 102.1, "trigger_rule": "Reclaim VWAP", "hard_stop": 100.0, "target_1": 106.3, "target_2": 108.4, "net_rr_t1": 1.8, "invalidation_rule": "5m close below ₹100.00"},
        },
    }
    st = bv2.compute_research_stance(analysis)
    assert st["verdict"] == "WAIT FOR TRIGGER"
    assert st["trigger_entry"] == 102.1
    assert "₹100.00" in st["invalidation"]
    assert any("below intraday VWAP" in b for b in st["blockers"])
    assert any("QUIET_CHOP" in b for b in st["blockers"])


def test_free_reasoning_rank_prefers_strong_free_over_lite():
    class _R:
        def __init__(self, provider, model):
            self.profile = ModelProfile(provider=provider, model=model, tier="free", context_tokens=100000)

    routes = [
        _R("gemini", "gemini-3.5-flash-lite"),
        _R("groq", "openai/gpt-oss-20b"),
        _R("groq", "openai/gpt-oss-120b"),
        _R("gemini", "gemini-3.5-flash"),
        _R("compatible", "nexus-local-qwen"),
    ]
    ordered = [f"{r.profile.provider}/{r.profile.model}" for r in sorted(routes, key=bv2._free_reasoning_rank)]
    assert ordered[0] in ("gemini/gemini-3.5-flash", "groq/openai/gpt-oss-120b")
    assert ordered[1] in ("gemini/gemini-3.5-flash", "groq/openai/gpt-oss-120b")
    assert ordered[-1] == "gemini/gemini-3.5-flash-lite"


def test_truncated_ai_reply_falls_back_to_4part_desk_markdown(tmp_path, monkeypatch):
    store, client, chat, providers, _ = _make_app(
        tmp_path,
        monkeypatch,
        quotes={"CUPID": {"price": 392.0, "change_pct": -1.5, "source": "LIVE"}},
        reply="CUPID — WAIT FOR TRIGGER: Price is trading below intraday VWAP inside a HIGH_VOL_ST",
    )
    _seed_candles(store, "NSE_EQ|INE509F01029", [380.0 + i * 0.5 for i in range(25)])
    seed_pass(store, "CUPID")
    _enable_free_groq(store)

    r = client.post(
        f"/api/buddy-v2/chats/{chat}/ask",
        json={"id": str(uuid4()), "question": "cupid buy or not"},
    )
    assert r.status_code == 201
    res = r.json()["result"]
    assert res["symbols"] == ["CUPID"]
    assert res["ai"]["state"] == "error"
    assert providers.paid_called is False
    md = res["markdown"]
    assert "### Setup & Institutional Read" in md
    assert "### Bull vs Bear Stress Test" in md
    assert "### Actionable Paper Trade Plan & EOD Math" in md
    assert not md.endswith("HIGH_VOL_ST")


