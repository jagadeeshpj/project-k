import json
from time import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.buddy import Buddy
from backend.core import Store
from backend.intelligence import set_hold
from backend.investor_gate import record_verdict
from backend.investor_routes import investor_router
from backend.upstox import MarketError

ISIN = "INE009A01021"
KEY = f"NSE_EQ|{ISIN}"


class FakeMarket:
    def __init__(self):
        self.calls = []

    key, error = KEY, None

    def symbol_key(self, _config, symbol):
        self.calls.append(("symbol_key", symbol))
        if self.error:
            raise self.error
        return self.key

    def get(self, _config, path, params=None):
        self.calls.append(path)
        return {"units_in": "crore", "income_statement": []} if "income-statement" in path else []

    def quote_snapshot(self):
        self.calls.append("quote_snapshot")
        return {}, "STALE"


def make(tmp_path, fixture=False):
    store, market = Store(str(tmp_path / "i.db")), FakeMarket()
    app = FastAPI()
    app.include_router(investor_router(market, lambda: store, lambda: fixture))
    return store, market, TestClient(app, base_url="http://127.0.0.1")


def test_route_origin_forbidden(tmp_path):
    _, market, client = make(tmp_path)
    assert client.get("/api/investor-analysis/INFY", headers={"origin": "http://evil.example"}).status_code == 403
    assert client.put("/api/investor-gate/settings", json={"stale_after_days": 100},
                      headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert market.calls == []


def test_route_held_issuer_blocked(tmp_path):
    store, market, client = make(tmp_path)
    set_hold(store, "INFY", "test", issuer=ISIN)
    result = {"verdict": "HOLD", "data_state": "STALE", "reasons": ["secret"], "flags": [], "warnings": ["w"],
              "reporting_period_end": None, "publication_at": None, "source_retrieved_at": None}
    with store.connect() as conn:
        record_verdict(conn, symbol="INFY", issuer=ISIN, result=result, original_reviews={}, forced={}, threshold_days=135, now=100)
    body = client.get("/api/investor-analysis/infy").json()
    assert body["blocked"] is True and body["investor_analysis"] is None and body["issuer"] == ISIN
    assert body["gate"] is None
    assert market.calls == [("symbol_key", "INFY")]


def test_route_fixture_mode_unavailable_without_network(tmp_path):
    _, market, client = make(tmp_path, fixture=True)
    body = client.get("/api/investor-analysis/INFY").json()
    assert body["investor_analysis"] is None and body["blocked"] is False
    assert body["sources"]["status"] == "unavailable"
    assert market.calls == []


def test_route_fixture_mode_held_symbol_blocked(tmp_path):
    store, market, client = make(tmp_path, fixture=True)
    set_hold(store, "INFY", "test")
    assert client.get("/api/investor-analysis/INFY").json()["blocked"] is True
    assert market.calls == []


def test_route_index_symbol_makes_no_market_calls(tmp_path):
    store, market, client = make(tmp_path)
    market.key = "BSE_INDEX|SENSEX"
    res = client.get("/api/investor-analysis/SENSEX")
    body = res.json()
    assert res.status_code == 200 and body["investor_analysis"] is None and body["sources"]["status"] == "unavailable"
    assert market.calls == [("symbol_key", "SENSEX")]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM research_cache").fetchone()[0] == 0


def test_route_unknown_symbol_404_and_upstox_failure_503(tmp_path):
    _, market, client = make(tmp_path)
    market.error = MarketError("Instrument is unavailable in the eligible exchange catalog", 404)
    assert client.get("/api/investor-analysis/NOPE").status_code == 404
    market.error = MarketError("Upstox unavailable", 503)
    assert client.get("/api/investor-analysis/INFY").status_code == 503


def test_route_decodes_encoded_exchange_prefix(tmp_path):
    _, market, client = make(tmp_path)
    assert client.get("/api/investor-analysis/BSE%3Ainfy").json()["symbol"] == "BSE:INFY"
    assert market.calls[0] == ("symbol_key", "BSE:INFY")


def test_route_builds_unknowns_as_missing_not_zero(tmp_path):
    _, market, client = make(tmp_path)
    body = client.get("/api/investor-analysis/INFY").json()
    analysis = body["investor_analysis"]
    assert set(analysis) == {"earnings", "ownership", "news", "red_flags", "summary"}
    assert analysis["earnings"]["data_state"] == "MISSING" and analysis["ownership"]["available"] is False
    assert any("income-statement" in c for c in market.calls if isinstance(c, str))
    assert any("share-holdings" in c for c in market.calls if isinstance(c, str))
    assert body["gate"] is None


def test_gate_settings_put_validates(tmp_path):
    store, _, client = make(tmp_path)
    assert client.get("/api/investor-gate/settings").json() == {"stale_after_days": 135}
    assert client.put("/api/investor-gate/settings", json={"stale_after_days": 29}).status_code == 422
    assert client.put("/api/investor-gate/settings", json={"stale_after_days": "x"}).status_code == 422
    assert client.put("/api/investor-gate/settings", json={"stale_after_days": 100, "extra": 1}).status_code == 422
    assert client.put("/api/investor-gate/settings", json={"stale_after_days": 200}).json() == {"stale_after_days": 200}
    assert client.get("/api/investor-gate/settings").json() == {"stale_after_days": 200}
    with store.connect() as conn:
        assert conn.execute("SELECT 1 FROM audit_log WHERE event='investor_gate_settings_applied'").fetchone()


def test_route_returns_latest_gate(tmp_path):
    store, _, client = make(tmp_path)
    result = {"verdict": "HOLD", "data_state": "STALE", "reasons": ["old"], "flags": [], "warnings": ["w"],
              "reporting_period_end": "2026-03-31", "publication_at": None, "source_retrieved_at": None}
    with store.connect() as conn:
        record_verdict(conn, symbol="INFY", issuer=ISIN, result=result, original_reviews={"secret": 1},
                       forced={"by": "x"}, threshold_days=135, now=100)
    gate = client.get("/api/investor-analysis/INFY").json()["gate"]
    assert gate["verdict"] == "HOLD" and gate["warnings"] == ["w"] and gate["reasons"] == ["old"]
    assert "original_reviews" not in gate and "forced" not in gate


def card(store, market):
    return Buddy(market, None).company_card(store, "INFY", {"instrument_key": KEY, "name": "Infosys"})


def test_buddy_card_uses_cache_only(tmp_path):
    store, market, _ = make(tmp_path)
    assert "investor" not in card(store, market)
    assert [c for c in market.calls if c != "quote_snapshot"] == []
    holdings = [{"category": "promoters", "history": [{"period": "Sep 2026", "value": 50.0}, {"period": "Jun 2026", "value": 52.0}]}]
    with store.connect() as conn:
        conn.execute("INSERT INTO research_cache(key,expires,body) VALUES(?,?,?)",
                     (f"shareholding:{ISIN}", int(time()) + 600, json.dumps(holdings)))
    result = card(store, market)
    assert result["investor"]["ownership_trend"]["promoters"] == "down"
    assert any(f["code"] == "PROMOTER_STAKE_DOWN" for f in result["investor"]["red_flags"])
    assert [c for c in market.calls if c != "quote_snapshot"] == []
