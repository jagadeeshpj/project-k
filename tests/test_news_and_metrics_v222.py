import json
from fastapi.testclient import TestClient

from backend import app as server
from backend.ai_providers import ProviderConfig
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import Store
from backend.news_match import build_index, match
from backend.news_sources import SOURCES, _parse_pubdate, parse_rss


def test_parse_pubdate_indian_official_feeds():
    bse = _parse_pubdate("22-Dec-2026 11:39:09")
    sebi = _parse_pubdate("21 Dec, 2026 +0530")
    rbi = _parse_pubdate("Tue, 22 Dec 2026 10:20:00")
    rfc = _parse_pubdate("Tue, 22 Dec 2026 05:00:00 +0000")
    assert all(isinstance(v, int) and v > 1_700_000_000 for v in (bse, sebi, rbi, rfc))
    assert bse > rbi > sebi
    assert _parse_pubdate("not-a-date") is None
    assert _parse_pubdate("") is None


def test_parse_rss_bse_scripcode_and_pubdate():
    xml = b"""<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0"><channel><title>BSE</title>
      <item>
        <title>Central Bank of India (532885)</title>
        <link>https://www.bseindia.com/xml-data/corpfiling/AttachLive/abc.pdf</link>
        <scripcode>532885</scripcode>
        <description>Closure of Trading Window</description>
        <pubDate>22-Dec-2026 11:39:09</pubDate>
      </item>
    </channel></rss>"""
    items = parse_rss(xml, SOURCES["bse_announcements"])
    assert len(items) == 1
    assert items[0].published_at is not None
    assert items[0].extra["scrip_code"] == "532885"


def test_news_match_descriptive_suffixes_and_bse_title_code():
    idx = build_index({
        "ZAGGLE": {"name": "Zaggle Prepaid Ocean Services Limited", "isin": "INE07K301024", "exchange": "NSE"},
        "SUDARSCHEM": {"name": "Sudarshan Chemical Industries Limited", "isin": "INE659A01023", "exchange": "NSE"},
        "BSE:CENTRALBK": {"name": "Central Bank of India", "isin": "INE483A01010", "exchange": "BSE", "bse_code": "532885"},
        "BANKINDIA": {"name": "Bank of India", "isin": "INE084A01016", "exchange": "NSE"},
    })
    assert [s for s, _ in match(idx, "Zaggle Prepaid jumps 8% on fresh order win", {})] == ["ZAGGLE"]
    assert [s for s, _ in match(idx, "Sudarshan Chemical shares in focus as board considers bonus", {})] == ["SUDARSCHEM"]
    assert [s for s, _ in match(idx, "Central Bank of India (532885) trading window closure", {})] == ["BSE:CENTRALBK"]
    # Conservative: generic words alone must not false-match
    assert match(idx, "Global India bank power index rises", {}) == []


def test_readiness_endpoint_caches_and_invalidates(tmp_path, monkeypatch):
    store = Store(tmp_path / "r.db")
    monkeypatch.setattr(server, "store", store)
    store.set_setting("ai_provider:ollama", ProviderConfig(enabled=True).model_dump_json())
    store.set_setting("ai_router", RouterSettings(
        profiles=[ModelProfile(provider="ollama", model="m1", tier="free", complex=True)]
    ).model_dump_json())

    calls = {"n": 0}

    async def fake_inventory(*args, **kwargs):
        calls["n"] += 1
        return [{"name": "m1", "size": 1000}]

    monkeypatch.setattr(server.providers, "installed_models", fake_inventory)
    client = TestClient(server.app, base_url="http://127.0.0.1")

    r1 = client.get("/api/ai-router/readiness")
    r2 = client.get("/api/ai-router/readiness")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["cache-control"] == "no-store"
    assert calls["n"] == 1  # second call served from 15s TTL cache

    # Explicit reset invalidates cache immediately
    client.post("/api/ai-router/reset")
    r3 = client.get("/api/ai-router/readiness")
    assert r3.status_code == 200
    assert calls["n"] == 2


def test_research_metrics_endpoint(tmp_path, monkeypatch):
    store = Store(tmp_path / "m.db")
    monkeypatch.setattr(server, "store", store)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO decisions(symbol, score, action, reports, created_at) VALUES(?,?,?,?,?)",
            ("INFY", 88.0, "BUY", json.dumps([
                {"agent": "Momentum", "verdict": "BUY", "duration_ms": 1000},
                {"agent": "News", "verdict": "BUY", "duration_ms": 500},
                {"agent": "Fundamental Research", "verdict": "BUY", "duration_ms": 1500},
                {"agent": "Quantitative", "verdict": "BUY", "duration_ms": 2000},
                {"agent": "Critical Review", "verdict": "BUY", "duration_ms": 1200},
            ]), "2026-12-22T06:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO decisions(symbol, score, action, reports, created_at) VALUES(?,?,?,?,?)",
            ("TCS", 85.0, "INCOMPLETE", json.dumps([
                {"agent": "Momentum", "verdict": "HOLD", "duration_ms": 800},
                {"agent": "News", "verdict": "INCOMPLETE", "duration_ms": 0},
            ]), "2026-12-22T06:01:00+00:00"),
        )
    data = TestClient(server.app, base_url="http://127.0.0.1").get("/api/metrics/research").json()
    assert data["total_decisions"] == 2
    assert data["all_five_complete"] == 1
    assert data["all_five_completion_rate_pct"] == 50.0
    assert data["specialists"]["News"]["complete"] == 1
    assert data["specialists"]["News"]["incomplete"] == 1
    assert data["decision_latency_ms"]["parallel_wall_p95_ms"] == 2000
