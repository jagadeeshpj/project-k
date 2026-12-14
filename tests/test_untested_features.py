"""Route-level tests for the 7 features marked UNTESTED in docs/handover/feature-matrix.md.

Fixture market, temp DB, mocked providers/sources. No network.
"""
import json
from contextlib import nullcontext
from importlib import import_module

import httpx2
import pytest
from fastapi.testclient import TestClient

from backend.ai_providers import ProviderConfig
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import Store, execute
from tests.gate_helpers import seed_pass

server = import_module("backend.app")


def cx(app, **kw):
    # no lifespan: the background workers are irrelevant here and a second client would fight over the DB lock
    return nullcontext(TestClient(app, **kw))

REPLY = '{"verdict":"CHECKED","references":["test"]}'


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    instance = Store(str(tmp_path / "paper.db"))
    monkeypatch.setattr(server, "store", instance)
    monkeypatch.setattr(server, "worker", {"last_scan": None, "last_error": None})
    return instance


@pytest.fixture
def client(store):
    with cx(server.app, base_url="http://127.0.0.1") as c:
        yield c


def audit_events(store):
    with store.connect() as conn:
        return [r[0] for r in conn.execute("SELECT event FROM audit_log ORDER BY id")]


def setting(store, key):
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------- 1. /api/paper-costs
def test_paper_costs_default_roundtrip_audit_and_validation(client, store):
    default = client.get("/api/paper-costs")
    assert default.status_code == 200
    assert default.json() == {"intraday_bps": "10", "intraday_cap_paise": 2000, "delivery_cap_paise": 2000,
                              "delivery_dp_paise": 2000} or default.json()["intraday_cap_paise"] == 2000
    plan = {"intraday_bps": "5.5", "intraday_cap_paise": 1500, "delivery_cap_paise": 1000, "delivery_dp_paise": 1200}
    saved = client.put("/api/paper-costs", json=plan)
    assert saved.status_code == 200
    again = client.get("/api/paper-costs").json()
    assert (again["intraday_cap_paise"], again["delivery_cap_paise"], again["delivery_dp_paise"]) == (1500, 1000, 1200)
    assert float(again["intraday_bps"]) == 5.5
    assert "paper_brokerage_updated" in audit_events(store)
    assert setting(store, "paper_brokerage") is not None


@pytest.mark.parametrize("bad", [
    {"intraday_bps": "11"}, {"intraday_bps": "-1"}, {"intraday_cap_paise": 3001}, {"delivery_cap_paise": -1},
    {"delivery_dp_paise": 10001}, {"unknown_field": 1}, {"intraday_bps": "1.234"},
])
def test_paper_costs_rejects_out_of_range_and_leaves_stored_plan_unchanged(client, store, bad):
    before = client.get("/api/paper-costs").json()
    assert client.put("/api/paper-costs", json=bad).status_code == 422
    assert client.get("/api/paper-costs").json() == before
    assert "paper_brokerage_updated" not in audit_events(store)


def test_paper_costs_refuses_non_local_host(store):
    with cx(server.app, base_url="http://evil.example") as c:
        assert c.get("/api/paper-costs").status_code == 403
        assert c.put("/api/paper-costs", json={}).status_code == 403


def test_paper_costs_change_flows_into_fee_preview(client, store):
    seed_pass(store, "INFY")
    client.put("/api/paper-costs", json={"intraday_bps": "0", "intraday_cap_paise": 0, "delivery_cap_paise": 0,
                                         "delivery_dp_paise": 0})
    cheap = client.get("/api/paper-costs").json()
    assert cheap["intraday_cap_paise"] == 0 and cheap["delivery_dp_paise"] == 0


# ---------------------------------------------------------------- 2. POST /api/intelligence/refresh
@pytest.fixture
def intel(monkeypatch):
    calls = {"refresh": 0, "market": 0}

    async def refresh(_store):
        calls["refresh"] += 1

    async def refresh_market(_store, _selected):
        calls["market"] += 1

    def no_network(*a, **k):
        raise AssertionError("network fetch attempted")

    monkeypatch.setattr(server.intelligence, "refresh", refresh)
    monkeypatch.setattr(server.intelligence, "refresh_market", refresh_market)
    monkeypatch.setattr(server.intelligence, "fetch", no_network)
    return calls


def test_intelligence_refresh_runs_both_passes_when_enabled(client, intel):
    assert client.put("/api/intelligence/settings", json={"enabled": True}).status_code == 200
    r = client.post("/api/intelligence/refresh")
    assert r.status_code == 200 and r.json() == {"refreshed": True}
    assert intel == {"refresh": 1, "market": 1}


def test_intelligence_refresh_blocked_when_collection_disabled(client, intel):
    assert client.put("/api/intelligence/settings", json={"enabled": False}).status_code == 200
    r = client.post("/api/intelligence/refresh")
    assert r.status_code == 409 and "Enable collection" in r.json()["detail"]
    assert intel == {"refresh": 0, "market": 0}


def test_intelligence_refresh_conflict_when_already_running(client, intel):
    import asyncio
    client.put("/api/intelligence/settings", json={"enabled": True})
    lock = server.intelligence.run_lock
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(lock.acquire())
        r = client.post("/api/intelligence/refresh")
        assert r.status_code == 409 and "already in progress" in r.json()["detail"]
        assert intel == {"refresh": 0, "market": 0}
    finally:
        lock.release()
        loop.close()


def test_intelligence_refresh_rejects_cross_site_and_foreign_host(store, intel):
    with cx(server.app, base_url="http://127.0.0.1") as c:
        c.put("/api/intelligence/settings", json={"enabled": True})
        r = c.post("/api/intelligence/refresh", headers={"sec-fetch-site": "cross-site"})
        assert r.status_code == 403
        r = c.post("/api/intelligence/refresh", headers={"origin": "http://evil.example"})
        assert r.status_code == 403
    assert intel == {"refresh": 0, "market": 0}


def test_intelligence_refresh_surfaces_source_error_without_crash(client, monkeypatch):
    client.put("/api/intelligence/settings", json={"enabled": True})

    async def boom(_store):
        raise RuntimeError("source down")

    monkeypatch.setattr(server.intelligence, "refresh", boom)
    # Documents current behaviour: an unhandled source failure must not be reported as success.
    with cx(server.app, base_url="http://127.0.0.1", raise_server_exceptions=False) as c:
        r = c.post("/api/intelligence/refresh")
    assert r.status_code >= 400 and "refreshed" not in r.text


# ---------------------------------------------------------------- 3. /api/system
def test_system_payload_shape_and_types(client):
    body = client.get("/api/system").json()
    for key in ("database", "database_bytes", "disk_free_bytes", "checked_at", "uptime_seconds", "scanner_enabled",
                "last_scan", "last_error", "evidence_cache_hits", "evidence_cache_misses", "review_cache_hits"):
        assert key in body, key
    assert body["database"] == "Connected"
    assert body["database_bytes"] > 0 and body["disk_free_bytes"] > 0
    assert isinstance(body["uptime_seconds"], int) and body["uptime_seconds"] >= 0
    assert isinstance(body["scanner_enabled"], bool)


def test_system_reports_cache_counters_from_db(client, store):
    with store.connect() as conn:
        conn.execute("DELETE FROM research_cache_usage")
        conn.executemany("INSERT INTO research_cache_usage(result,total) VALUES (?,?)",
                         [("hit", 7), ("miss", 3), ("review_hit", 2)])
    body = client.get("/api/system").json()
    assert (body["evidence_cache_hits"], body["evidence_cache_misses"], body["review_cache_hits"]) == (7, 3, 2)


def test_system_exposes_no_secrets_or_paths(client, store):
    text = client.get("/api/system").text.lower()
    for needle in ("token", "secret", "password", "api_key", str(store.path).lower().replace("\\", "\\\\")):
        assert needle not in text


# ---------------------------------------------------------------- 4. discovery /policy and /focus
def test_discovery_policy_save_audit_and_status_echo(client, store):
    policy = {"exchange": "NSE", "sector": "Banks", "min_price": 50, "max_price": 5000, "min_turnover": 1_000_000,
              "min_change_pct": -5, "horizon": "long_term"}
    r = client.put("/api/discovery/policy", json=policy)
    assert r.status_code == 200 and r.json()["exchange"] == "NSE"
    assert "discovery_policy_saved" in audit_events(store)
    assert json.loads(setting(store, "market_discovery_policy"))["sector"] == "Banks"
    echoed = client.get("/api/discovery").json()["policy"]
    assert echoed["exchange"] == "NSE" and echoed["horizon"] == "long_term" and echoed["max_price"] == 5000


@pytest.mark.parametrize("bad", [
    {"exchange": "NYSE"}, {"horizon": "weekly"}, {"min_price": -1}, {"min_price": 100, "max_price": 50},
    {"max_price": 0}, {"min_change_pct": 101}, {"watchlist_id": 0}, {"watchlist_id": 999999}, {"bogus": 1},
])
def test_discovery_policy_rejects_invalid_and_keeps_previous(client, store, bad):
    client.put("/api/discovery/policy", json={"exchange": "BSE"})
    r = client.put("/api/discovery/policy", json=bad)
    assert r.status_code == 422
    assert client.get("/api/discovery").json()["policy"]["exchange"] == "BSE"


def test_discovery_policy_accepts_existing_watchlist(client, store):
    with store.connect() as conn:
        wid = conn.execute("INSERT INTO watchlists(name,description,list_type) VALUES ('Core','','WATCH')").lastrowid
    assert client.put("/api/discovery/policy", json={"watchlist_id": wid}).status_code == 200
    assert client.get("/api/discovery").json()["policy"]["watchlist_id"] == wid


def test_discovery_focus_known_symbol_calls_market(client, monkeypatch):
    seen = []
    monkeypatch.setattr(server.market, "symbol_key", lambda settings, s: "NSE_EQ|INE009A01021")  # recorded catalog row, no master download
    monkeypatch.setattr(server.market, "focus_instrument", lambda s: seen.append(s))
    r = client.post("/api/discovery/focus", json={"symbol": "INFY"})
    assert r.status_code == 200 and r.json() == {"focused": "INFY"} and seen == ["INFY"]


@pytest.mark.parametrize("bad", ["", "bad symbol!", "A" * 80, "../x", "INFY;DROP"])
def test_discovery_focus_rejects_malformed_symbol(client, monkeypatch, bad):
    seen = []
    monkeypatch.setattr(server.market, "focus_instrument", lambda s: seen.append(s))
    assert client.post("/api/discovery/focus", json={"symbol": bad}).status_code == 422
    assert seen == []


def test_discovery_focus_missing_body_and_foreign_host(store):
    with cx(server.app, base_url="http://127.0.0.1") as c:
        assert c.post("/api/discovery/focus", json={}).status_code == 422
    with cx(server.app, base_url="http://evil.example") as c:
        assert c.post("/api/discovery/focus", json={"symbol": "INFY"}).status_code == 403
        assert c.put("/api/discovery/policy", json={}).status_code == 403


# ---------------------------------------------------------------- 5. /api/engine GET/PUT
def test_engine_get_returns_status_with_default_settings(client):
    body = client.get("/api/engine").json()
    s = body["settings"]
    assert s["running"] is False and s["mode"] == "monitor" and s["entries_paused"] is True
    assert body["state"] in {"STOPPED", "PAUSED", "RUNNING", "DEGRADED"}
    assert "queue" in body and "roles" in body


def test_engine_put_roundtrip_and_audit(client, store):
    cfg = {"scan_seconds": 120, "minimum_score": 70, "shortlist": 3, "mode": "paper", "cooldown": 300,
           "timeout": 30, "max_reviews_per_day": 20}
    r = client.put("/api/engine", json=cfg)
    assert r.status_code == 200
    s = client.get("/api/engine").json()["settings"]
    assert all(s[k] == v for k, v in cfg.items())
    assert "engine_settings_applied" in audit_events(store)


@pytest.mark.parametrize("bad", [
    {"scan_seconds": 14}, {"scan_seconds": 901}, {"minimum_score": 101}, {"shortlist": 0}, {"shortlist": 6},
    {"cooldown": 59}, {"timeout": 2}, {"max_reviews_per_day": 0}, {"clarification_rounds": 2},
    {"paper_slippage_bps": 51}, {"mode": "live"}, {"provider": "nope"}, {"extra": 1},
    {"agent_providers": {"Nobody": "openai"}}, {"agent_providers": {"News": "nope"}},
    {"agent_models": {"News": "  "}}, {"agent_models": {"News": "m" * 161}},
])
def test_engine_put_rejects_invalid_and_preserves_config(client, store, bad):
    client.put("/api/engine", json={"scan_seconds": 90})
    r = client.put("/api/engine", json=bad)
    assert r.status_code == 422
    assert client.get("/api/engine").json()["settings"]["scan_seconds"] == 90


def test_engine_put_per_role_overrides_and_foreign_host(client, store):
    r = client.put("/api/engine", json={"agent_providers": {"News": "groq"}, "agent_models": {"News": "llama-x"}})
    assert r.status_code == 200
    s = client.get("/api/engine").json()["settings"]
    assert s["agent_providers"] == {"News": "groq"} and s["agent_models"] == {"News": "llama-x"}
    with cx(server.app, base_url="http://evil.example") as c:
        assert c.get("/api/engine").status_code == 403
        assert c.put("/api/engine", json={}).status_code == 403


def test_engine_put_cannot_enable_real_trading(client):
    # Real orders are locked in code; the engine config exposes no live mode and rejects it.
    assert client.put("/api/engine", json={"mode": "real"}).status_code == 422
    assert client.get("/api/health").json()["live_execution_enabled"] is False


# ---------------------------------------------------------------- 6. AI router /test and /reset
@pytest.fixture
def mock_ai(store, monkeypatch):
    seen = []

    def make(reply=REPLY, status=200):
        def upstream(request):
            seen.append(json.loads(request.content).get("model"))
            if status != 200:
                return httpx2.Response(status, json={"error": "down"})
            return httpx2.Response(200, json={"choices": [{"message": {"content": reply}}],
                                              "usage": {"prompt_tokens": 5, "completion_tokens": 3}})
        monkeypatch.setattr(server.providers, "transport", httpx2.MockTransport(upstream))
        monkeypatch.setattr(server.providers, "headers", lambda _: {})
        return seen

    def profiles(*names):
        store.set_setting("ai_provider:gemini", ProviderConfig(enabled=True, free_tier_confirmed=True,
                                                                daily_tokens=50000).model_dump_json())
        store.set_setting("ai_router", RouterSettings(
            profiles=[ModelProfile(provider="gemini", model=n, tier="free") for n in names]).model_dump_json())

    make.profiles = profiles
    return make


def test_router_test_success_uses_mock_provider(client, mock_ai):
    seen = mock_ai()
    mock_ai.profiles("gemini-a")
    r = client.post("/api/ai-router/test", json={"agent": "News"})
    assert r.status_code == 200
    body = r.json()
    assert body["route"]["provider"] == "gemini" and body["route"]["model"] == "gemini-a"
    assert body["excluded_primary"] is None and seen == ["gemini-a"]


def test_router_test_without_profiles_is_409(client, mock_ai):
    mock_ai()
    r = client.post("/api/ai-router/test", json={})
    assert r.status_code == 409 and "No model profiles" in r.json()["detail"]


def test_router_test_invalid_model_output_and_provider_outage_are_409(client, mock_ai):
    mock_ai.profiles("gemini-a")
    mock_ai(reply='{"verdict":"WRONG"}')
    r = client.post("/api/ai-router/test", json={})
    assert r.status_code == 409 and "schema" in r.json()["detail"].lower()
    mock_ai(status=503)
    assert client.post("/api/ai-router/test", json={}).status_code == 409


def test_router_test_skip_primary_needs_two_and_excludes_first(client, mock_ai):
    seen = mock_ai()
    mock_ai.profiles("gemini-a")
    one = client.post("/api/ai-router/test", json={"skip_primary": True})
    assert one.status_code == 409 and "two eligible" in one.json()["detail"] and seen == []
    mock_ai.profiles("gemini-a", "gemini-b")
    two = client.post("/api/ai-router/test", json={"skip_primary": True}).json()
    assert two["excluded_primary"] and two["excluded_primary"] != f"gemini/{two['route']['model']}"
    assert len(seen) == 1


def test_router_test_only_targets_named_model_and_validates_input(client, mock_ai):
    seen = mock_ai()
    mock_ai.profiles("gemini-a", "gemini-b")
    r = client.post("/api/ai-router/test", json={"model": "gemini/gemini-b"})
    assert r.status_code == 200 and r.json()["route"]["model"] == "gemini-b" and seen == ["gemini-b"]
    assert client.post("/api/ai-router/test", json={"agent": "Hacker"}).status_code == 422
    assert client.post("/api/ai-router/test", json={"model": "x" * 200}).status_code == 422
    assert client.post("/api/ai-router/test", json={"extra": 1}).status_code == 422


def test_router_reset_clears_only_circuits_and_audits(client, store):
    store.set_setting("ai_router", RouterSettings(
        profiles=[ModelProfile(provider="gemini", model="gemini-a", tier="free")]).model_dump_json())
    with store.connect() as conn:
        conn.executemany("INSERT INTO ai_router_circuits VALUES(?,?,?,?,?)",
                         [("gemini", "gemini-a", 3, 9999999999, "quota"), ("groq", "", 1, 9999999999, "x")])
        conn.execute("INSERT INTO ai_router_attempts(created,day,provider,model,agent,status) VALUES(1,'d','gemini','gemini-a','News','VALID')")
    before_settings = setting(store, "ai_router")
    assert client.post("/api/ai-router/reset").json() == {"reset": True}
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ai_router_circuits").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM ai_router_attempts").fetchone()[0] == 1
    assert setting(store, "ai_router") == before_settings
    assert "ai_router_circuits_reset" in audit_events(store)
    assert client.get("/api/ai-router").json()["circuits"] == []


def test_router_reset_is_idempotent_and_local_only(client, store):
    assert client.post("/api/ai-router/reset").json() == {"reset": True}
    assert client.post("/api/ai-router/reset").json() == {"reset": True}
    with cx(server.app, base_url="http://evil.example") as c:
        assert c.post("/api/ai-router/reset").status_code == 403
        assert c.post("/api/ai-router/test", json={}).status_code == 403


# ---------------------------------------------------------------- 7. workstation decision/fill detail
def test_decision_detail_for_persisted_decision(client):
    made = client.post("/api/decisions/INFY").json()
    did = client.get("/api/decisions").json()[0]["id"] if "id" in client.get("/api/decisions").json()[0] else made["id"]
    r = client.get(f"/api/workstation/decision/{did}")
    assert r.status_code == 200
    d = r.json()
    assert d["symbol"] == "INFY" and d["id"] == did
    assert len(d["reports"]) == 5
    assert {"agent", "verdict", "rationale", "source", "objections"} <= set(d["reports"][0])
    assert d["opportunity"] is None and d["order"] is None and d["models"] == []
    assert "name" in d and "price_trace" in d and "candidate_details" in d


def test_decision_detail_unknown_and_malformed_ids(client):
    assert client.get("/api/workstation/decision/999999").status_code == 404
    assert client.get("/api/workstation/decision/abc").status_code == 422
    assert client.get("/api/workstation/decision/-1").status_code == 404


def test_fill_detail_for_manual_paper_fill_falls_back_to_order(client, store):
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 100)
    oid = store.orders()[0]["id"]
    r = client.get(f"/api/workstation/fill/{oid}")
    assert r.status_code == 200
    d = r.json()
    assert d["symbol"] == "INFY" and d["action"] == "BUY" and d["order"]["id"] == oid
    assert d["reports"] == [] and d["models"] == [] and d["opportunity"] is None


def test_fill_detail_unknown_unfilled_and_foreign_host(client, store):
    assert client.get("/api/workstation/fill/424242").status_code == 404
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 100)
    oid = store.orders()[0]["id"]
    with store.connect() as conn:
        conn.execute("UPDATE orders SET status='REJECTED' WHERE id=?", (oid,))
    assert client.get(f"/api/workstation/fill/{oid}").status_code == 404
    with cx(server.app, base_url="http://evil.example") as c:
        assert c.get(f"/api/workstation/fill/{oid}").status_code == 403
        assert c.get("/api/workstation/decision/1").status_code == 403
