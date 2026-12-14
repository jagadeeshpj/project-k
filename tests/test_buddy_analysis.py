import asyncio
import json
import socket
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.buddy_analysis as ba
from backend.ai_providers import ProviderConfig, ProviderError
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import Store
from backend.upstox import MarketError
from tests.gate_helpers import seed_pass


class FakeMarket:
    def symbol_key(self, _c, _s):
        raise MarketError("fixture", 503)

    def quote_snapshot(self, _s=None):
        return {"INFY": {"price": 1500.0, "change_pct": -3.0, "source": "LIVE"}}, "CONNECTED"


class FakeProviders:
    reply, error, seen, calls, delay = "Looks mixed. Target ₹1,800 and Rs 2000 are possible.", None, None, [], 0

    def usage(self, _store, _name):
        return {"daily_tokens": 0, "monthly_tokens": 0}

    async def complete(self, store, name, prompt, evidence, max_tokens=400, model=None, **_k):
        FakeProviders.seen = (name, evidence)
        FakeProviders.calls.append((name, evidence))
        if FakeProviders.delay:
            await asyncio.sleep(FakeProviders.delay)
        if self.error:
            raise self.error
        return self.reply


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    real = socket.socket.connect

    def guard(sock, address):
        if str(address[0]) not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"non-loopback connect {address}")
        return real(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guard)


def make(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "b.db"))
    FakeProviders.calls, FakeProviders.seen, FakeProviders.delay = [], None, 0
    monkeypatch.setattr(ba, "collect_alignment", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no candles")))
    app = FastAPI()
    app.include_router(ba.buddy_analysis_router(lambda: store, FakeMarket(), FakeProviders(), lambda: False))
    chat = str(uuid4())
    with store.connect() as conn:
        conn.execute("INSERT INTO buddy_chats VALUES(?,?,unixepoch(),unixepoch())", (chat, "New research"))
    return store, TestClient(app, base_url="http://127.0.0.1"), chat


def enable(store, name="ollama", tier=None):
    """Enable a provider AND register a router profile (the drawer now routes through ai_router)."""
    tier = tier or ("free" if name in ("gemini", "groq", "ollama") else "paid")
    paid = {"input_rate": 1, "output_rate": 1} if tier == "paid" else {}
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                     (f"ai_provider:{name}", ProviderConfig(enabled=True, model="m", free_tier_confirmed=True).model_dump_json()))
        row = conn.execute("SELECT value FROM settings WHERE key='ai_router'").fetchone()
        config = RouterSettings.model_validate_json(row[0]) if row else RouterSettings(mode="quality", paid_authorized=True)
        config.profiles.append(ModelProfile(provider=name, model="m", tier=tier, context_tokens=100000, **paid))
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('ai_router',?)", (config.model_dump_json(),))


def ask(client, chat, question="q", symbol="", ident=None):
    return client.post(f"/api/buddy-analysis/chats/{chat}/ask", json={"id": ident or str(uuid4()), "question": question, "symbol": symbol})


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


def test_same_id_different_payload_is_409_without_a_call(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store)
    ident = str(uuid4())
    assert ask(client, chat, "a", ident=ident).status_code == 201 and len(FakeProviders.calls) == 1
    r = ask(client, chat, "b", ident=ident)
    assert r.status_code == 409 and "UNIQUE" not in r.text and len(FakeProviders.calls) == 1
    again = ask(client, chat, "a", ident=ident)
    assert again.status_code == 201 and len(FakeProviders.calls) == 1 and again.json()["status"] == "COMPLETE"


def test_concurrent_identical_asks_make_one_call_and_one_terminal_row(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store)
    FakeProviders.delay = .4
    ident = str(uuid4())
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(ask, client, chat, "q", "", ident)
        for _ in range(100):  # wait until the claim row exists, then race the duplicate
            with store.connect() as conn:
                claim = conn.execute("SELECT status FROM buddy_turns WHERE id=?", (ident,)).fetchone()
                worker = conn.execute("SELECT 1 FROM buddy_turns WHERE status IN ('QUEUED','RUNNING')").fetchone()
            if claim:
                break
            asyncio.run(asyncio.sleep(.02))
        second = pool.submit(ask, client, chat, "q", "", ident)
        results = [first.result(), second.result()]
    assert claim["status"] not in ("QUEUED", "RUNNING", "COMPLETE", "PARTIAL", "FAILED") and worker is None
    assert [r.status_code for r in results] == [201, 201] and len(FakeProviders.calls) == 1
    assert {r.json()["status"] for r in results} == {"COMPLETE"}
    with store.connect() as conn:
        rows = conn.execute("SELECT status FROM buddy_turns WHERE id=?", (ident,)).fetchall()
    assert [r["status"] for r in rows] == ["COMPLETE"]


def test_in_flight_claim_with_other_payload_is_409_and_stale_claim_is_recovered(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store)
    ident = str(uuid4())
    def claim(fp, expires):
        with store.connect() as conn:
            conn.execute("DELETE FROM buddy_turns WHERE id=?", (ident,))
            conn.execute("INSERT INTO buddy_turns VALUES(?,?,?,?,?,?,?,?,NULL,NULL)", (ident, chat, "q", "smart",
                         json.dumps({"fingerprint": fp}), ba.CLAIM, 1, expires))
    claim(ba.fingerprint(chat, "other", ""), 2 ** 31)
    assert ask(client, chat, "q", ident=ident).status_code == 409 and not FakeProviders.calls
    claim(ba.fingerprint(chat, "q", ""), 5)  # crashed owner: claim long expired
    r = ask(client, chat, "q", ident=ident)
    assert r.status_code == 201 and r.json()["status"] == "COMPLETE" and len(FakeProviders.calls) == 1


def test_emergency_stop_makes_no_provider_call(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store)
    store.set_setting("emergency_stop", "true")
    out = ask(client, chat, "q", "INFY").json()
    assert not FakeProviders.calls
    assert out["result"]["ai"]["state"] == "unavailable" and out["result"]["ai"]["reason"] == "Emergency Stop"
    assert out["status"] == "PARTIAL" and out["result"]["analysis"]["symbol"] == "INFY"


def test_non_local_provider_never_gets_question_holdings_or_price(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store, "groq")
    enable(store)  # ollama local; groq outranks it in router priority
    ask(client, chat, "my holdings ZQPRIV valuation of INFY?", "INFY")
    name, payload = FakeProviders.calls[0]
    assert name == "groq" and len(FakeProviders.calls) == 1
    blob = json.dumps(payload)
    assert "ZQPRIV" not in blob and "holdings" not in blob and "1500" not in blob and "1400" not in blob
    assert payload["intent"] == "valuation" and "question" not in payload
    assert not {"price", "blocked", "gate", "trend", "financials", "reasons_to_buy"} & payload["facts"].keys()


def test_local_provider_gets_full_context(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store)
    ask(client, chat, "ZQPRIV question", "INFY")
    name, payload = FakeProviders.calls[0]
    assert name == "ollama" and payload["question"] == "ZQPRIV question" and payload["facts"]["price"]["value"] == 1500.0


def test_free_only_never_uses_paid_model(tmp_path, monkeypatch):
    store, client, chat = make(tmp_path, monkeypatch)
    enable(store, "openai")  # paid profile; router settings even say paid_authorized + quality
    out = ask(client, chat, "q", "INFY").json()
    assert not FakeProviders.calls and out["result"]["ai"]["state"] == "unavailable"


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
    enable(store, "groq")
    ask(client, chat, "q", "INFY")
    assert FakeProviders.seen[0] == "groq" and "ZQMARK" not in json.dumps(FakeProviders.seen[1])
    assert FakeProviders.seen[1]["facts"]["news"]["stories"][0]["publisher_domain"]
    with store.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key IN ('ai_provider:groq','ai_router')")
    enable(store)
    ask(client, chat, "q", "INFY")
    assert FakeProviders.seen[0] == "ollama" and "ZQMARKPOS" in json.dumps(FakeProviders.seen[1])
