import json
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.buddy_analysis as ba
from backend.ai_providers import ProviderConfig, ProviderError
from backend.core import Store
from backend.upstox import MarketError
from tests.gate_helpers import seed_pass


class FakeMarket:
    def symbol_key(self, _c, _s):
        raise MarketError("fixture", 503)

    def quote_snapshot(self, _s=None):
        return {"INFY": {"price": 1500.0, "change_pct": -3.0, "source": "LIVE"}}, "CONNECTED"


class FakeProviders:
    reply, error, seen = "Looks mixed. Target ₹1,800 and Rs 2000 are possible.", None, None

    async def complete(self, store, name, prompt, evidence, max_tokens=400, **_k):
        FakeProviders.seen = (name, evidence)
        if self.error:
            raise self.error
        return self.reply


def make(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "b.db"))
    monkeypatch.setattr(ba, "collect_alignment", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no candles")))
    app = FastAPI()
    app.include_router(ba.buddy_analysis_router(lambda: store, FakeMarket(), FakeProviders(), lambda: False))
    chat = str(uuid4())
    with store.connect() as conn:
        conn.execute("INSERT INTO buddy_chats VALUES(?,?,unixepoch(),unixepoch())", (chat, "New research"))
    return store, TestClient(app, base_url="http://127.0.0.1"), chat


def enable(store, name="ollama"):
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                     (f"ai_provider:{name}", ProviderConfig(enabled=True, model="m").model_dump_json()))


def test_analysis_assembles_real_data_and_marks_missing(tmp_path, monkeypatch):
    store, client, _ = make(tmp_path, monkeypatch)
    seed_pass(store, "INFY")
    body = client.get("/api/buddy-analysis/infy").json()
    assert body["price"]["value"] == 1500.0 and body["price"]["provenance"] == "V"
    assert body["gate"]["verdict"] == "PASS"
    assert body["trend"] == {"state": "unavailable", "reason": "trend data could not be loaded"}
    assert "no candles" not in json.dumps(body)
    assert body["financials"]["state"] == "unavailable" and body["intelligence"]["events"] == []
    assert any("Investor gate PASS" in r["text"] for r in body["reasons_to_buy"])
    assert any("Down 3.00%" in r["text"] for r in body["downside_risks"])


def test_ask_ai_ok_redacts_money_and_persists(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store)
    ident = str(uuid4())
    body = client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": ident, "question": "Analyse INFY", "symbol": "INFY"}).json()
    assert body["status"] == "COMPLETE" and body["result"]["ai"]["label"] == "AI"
    assert "1,800" not in body["result"]["summary"] and "2000" not in body["result"]["summary"]
    assert FakeProviders.seen[1]["facts"]["price"]["value"] == 1500.0
    with store.connect() as conn:
        row = conn.execute("SELECT status,result FROM buddy_turns WHERE id=?", (ident,)).fetchone()
    assert row["status"] == "COMPLETE" and json.loads(row["result"])["analysis"]["symbol"] == "INFY"
    assert client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": ident, "question": "x"}).status_code == 409


def test_ask_provider_failure_and_unconfigured_are_reported(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    out = client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": str(uuid4()), "question": "q", "symbol": "INFY"}).json()
    assert out["status"] == "PARTIAL" and out["result"]["ai"]["state"] == "unavailable" and "text" not in out["result"]["ai"]
    enable(store)
    FakeProviders.error = ProviderError("quota exhausted")
    try:
        out = client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": str(uuid4()), "question": "q"}).json()
    finally:
        FakeProviders.error = None
    assert out["status"] == "FAILED" and out["result"]["ai"]["reason"] == "The AI provider failed" and "quota" not in json.dumps(out)


def test_origin_forbidden_and_bad_symbol(tmp_path, monkeypatch):
    _, client, _ = make(tmp_path, monkeypatch)
    assert client.get("/api/buddy-analysis/INFY", headers={"origin": "http://evil.example"}).status_code == 403
    assert client.get("/api/buddy-analysis/bad symbol!").status_code == 422


def test_every_number_in_ai_text_is_redacted(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store)
    FakeProviders.reply = "target 3000, near 2,980, got \u20b91,234.50, up 12.5% with 3 risks"
    try:
        out = client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": str(uuid4()), "question": "q"}).json()
    finally:
        FakeProviders.reply = "Looks mixed. Target \u20b91,800 and Rs 2000 are possible."
    text = out["result"]["summary"]
    for leaked in ("3000", "2,980", "1,234", "50", "12", ".5"):
        assert leaked not in text
    assert text.count("[number removed") == 4 and "3 risks" in text


def test_duplicate_turn_race_is_409(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store)
    ident = str(uuid4())
    orig = FakeProviders.complete

    async def racing(self, *a, **k):
        with store.connect() as conn:
            conn.execute("INSERT INTO buddy_turns VALUES(?,?,?,?,?,?,?,?,?,?)", (ident, chat, "q", "smart", "{}", "COMPLETE", 1, 2, 1, "{}"))
        return await orig(self, *a, **k)

    monkeypatch.setattr(FakeProviders, "complete", racing)
    r = client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": ident, "question": "q"})
    assert r.status_code == 409 and "IntegrityError" not in r.text and "UNIQUE" not in r.text


def seed_news(store):
    from time import time
    from backend.news_match import build_index
    from backend.news_risk import SCHEMA, open_risk
    from backend.news_sources import RawItem
    from backend.news_store import store_items
    now = int(time())
    index = build_index({"NSE:INFY": {"name": "Infosys Limited", "isin": "INE009A01021", "exchange": "NSE"}})
    store_items(store, "bse_announcements", [RawItem("g1", "Infosys Limited wins contract award ZQMARKPOS", "", "https://www.bseindia.com/a/1", now - 60, {})], index, now=now)
    store_items(store, "livemint", [RawItem("g2", "Infosys Limited faces alleged fraud probe ZQMARKFLAG", "", "https://www.livemint.com/b", now - 30, {})], index, now=now)
    with store.connect() as conn:
        conn.executescript(SCHEMA)
    open_risk(store, isin="INE009A01021", symbol="INFY", topic="fraud", story_id=2, source_class="media", now=now)


def test_news_catalysts_risks_and_cloud_never_sees_headlines(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    seed_news(store)
    body = client.get("/api/buddy-analysis/INFY").json()
    assert body["news"]["state"] == "ok" and len(body["news"]["stories"]) == 2
    assert [c["title"] for c in body["catalysts"]] == ["Infosys Limited wins contract award ZQMARKPOS"] and body["catalysts"][0]["verified"]
    assert body["risks"] and body["risks"][0]["topic"] == "fraud" and body["risks"][0]["tier"] != "CLEARED"
    assert any("Open news risk" in r["text"] for r in body["downside_risks"])
    enable(store, "openai")
    client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": str(uuid4()), "question": "q", "symbol": "INFY"})
    assert FakeProviders.seen[0] == "openai" and "ZQMARK" not in json.dumps(FakeProviders.seen[1])
    assert FakeProviders.seen[1]["facts"]["news"]["stories"][0]["publisher_domain"]
    with store.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key='ai_provider:openai'")
    enable(store)
    client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": str(uuid4()), "question": "q", "symbol": "INFY"})
    assert FakeProviders.seen[0] == "ollama" and "ZQMARKPOS" in json.dumps(FakeProviders.seen[1])
