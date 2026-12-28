import asyncio
import json
from time import time

from fastapi.testclient import TestClient

from backend import app as server
from backend.ai_providers import ProviderConfig
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import Store
from backend.news_match import build_index, match
from backend.news_sources import SOURCES, _parse_pubdate, parse_rss, verify_source
from backend.trading_mode import REAL_ORDERS_PERMITTED


def _rss(pub_date, title="Test Co filing", link="https://www.bseindia.com/doc/1.pdf", extra_xml=""):
    return f"""<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0"><channel><title>Feed</title>
      <item>
        <title>{title}</title>
        <link>{link}</link>
        <pubDate>{pub_date}</pubDate>
        {extra_xml}
      </item>
    </channel></rss>""".encode("utf-8")


def test_date_formats_missing_tz_and_invalid():
    assert _parse_pubdate("22-Dec-2026 11:39:09") is not None
    assert _parse_pubdate("21 Dec, 2026 +0530") is not None
    assert _parse_pubdate("Tue, 22 Dec 2026 10:20:00") is not None  # naive RFC-2822 assumes IST
    assert _parse_pubdate("Tue, 22 Dec 2026 05:00:00 +0000") is not None
    assert _parse_pubdate("invalid-date") is None
    assert _parse_pubdate("") is None


def test_future_dated_article_cannot_verify_source(tmp_path):
    store = Store(tmp_path / "fut.db")
    future_xml = _rss("22-Dec-2035 12:00:00", title="Future headline")
    items = parse_rss(future_xml, SOURCES["bse_announcements"])
    assert len(items) == 1
    assert items[0].published_at is None  # future timestamp rejected

    report = verify_source(
        store,
        "bse_announcements",
        lambda url, hdr: (200, {}, future_xml),
        lambda url, hdr: (404, {}, b""),
    )
    assert report["status"] == "FAILED:no_dated_items"
    assert report["newest_item_at"] is None


def test_stale_article_reports_failed_stale(tmp_path):
    store = Store(tmp_path / "stale.db")
    stale_xml = _rss("01-Jan-2024 10:00:00", title="Old filing")
    report = verify_source(
        store,
        "bse_announcements",
        lambda url, hdr: (200, {}, stale_xml),
        lambda url, hdr: (404, {}, b""),
    )
    assert report["status"] == "FAILED:stale"
    assert report["age_days"] > 7


def test_bse_scripcode_and_false_positive_prevention():
    idx = build_index({
        "BSE:KEYCORP": {"name": "Key Corp Limited", "isin": "INE130F01016", "exchange": "BSE", "bse_code": "507944"},
        "TAKE": {"name": "Take Solutions Limited", "isin": "INE142I01023", "exchange": "NSE"},
        "ZAGGLE": {"name": "Zaggle Prepaid Ocean Services Limited", "isin": "INE07K301024", "exchange": "NSE"},
        "SUDARSCHEM": {"name": "Sudarshan Chemical Industries Limited", "isin": "INE659A01023", "exchange": "NSE"},
        "HDFCBANK": {"name": "HDFC Bank Limited", "isin": "INE040A01034", "exchange": "NSE"},
        "INFY": {"name": "Infosys Limited", "isin": "INE009A01021", "exchange": "NSE"},
        "WIPRO": {"name": "Wipro Limited", "isin": "INE075A01022", "exchange": "NSE"},
        "BSE:CENTRALBK": {"name": "Central Bank of India", "isin": "INE483A01010", "exchange": "BSE", "bse_code": "532885"},
        "BANKINDIA": {"name": "Bank of India", "isin": "INE084A01016", "exchange": "NSE"},
    })
    # Audited dataset: (title, extra, expected_symbols_set)
    cases = [
        ("Navi IPO: ED cases against Sachin Bansal among key risks", {}, set()),
        ("Why is SanDisk stock falling? 5 key factors explained", {}, set()),
        ("Crucial Tata Sons board meeting to take up listing compliance", {}, set()),
        ("Global India bank power index rises", {}, set()),
        ("Zaggle Prepaid jumps 8% on fresh order win", {}, {"ZAGGLE"}),
        ("Sudarshan Chemical shares in focus as board considers bonus", {}, {"SUDARSCHEM"}),
        ("HDFC Bank Q3 results date 2026: Check earnings schedule", {}, {"HDFCBANK"}),
        ("IT stocks crash! Wipro and Infosys fall", {}, {"INFY", "WIPRO"}),
        ("Central Bank of India (532885) trading window closure", {}, {"BSE:CENTRALBK"}),
        ("Corporate filing update", {"scrip_code": "532885"}, {"BSE:CENTRALBK"}),
        ("Bank of India among 3 Nifty 500 stocks below VWAP", {}, {"BANKINDIA"}),
    ]
    tp = fp = fn = 0
    for title, extra, expected in cases:
        got = {sym for sym, _ in match(idx, title, extra)}
        tp += len(got & expected)
        fp += len(got - expected)
        fn += len(expected - got)
    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    assert precision >= 0.95, f"Precision too low: {precision:.3f} (tp={tp}, fp={fp}, fn={fn})"
    assert recall == 1.0, f"Recall too low: {recall:.3f} (tp={tp}, fp={fp}, fn={fn})"


def test_readiness_cache_invalidation_and_metrics(tmp_path, monkeypatch):
    store = Store(tmp_path / "rc.db")
    monkeypatch.setattr(server, "store", store)
    store.set_setting("ai_provider:ollama", ProviderConfig(enabled=True).model_dump_json())
    store.set_setting("ai_router", RouterSettings(
        profiles=[ModelProfile(provider="ollama", model="m1", tier="free", complex=True)]
    ).model_dump_json())

    calls = {"n": 0}

    async def fake_inv(*args, **kwargs):
        calls["n"] += 1
        return [{"name": "m1", "size": 1000}]

    monkeypatch.setattr(server.providers, "installed_models", fake_inv)
    client = TestClient(server.app, base_url="http://127.0.0.1")

    r1 = client.get("/api/ai-router/readiness")
    r2 = client.get("/api/ai-router/readiness")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers["cache-control"] == "no-store"
    assert calls["n"] == 1

    # Config update invalidates cache immediately
    cfg = RouterSettings(profiles=[]).model_dump()
    assert client.put("/api/ai-router", json=cfg).status_code == 200
    r3 = client.get("/api/ai-router/readiness")
    assert r3.json()["eligible_models"] == 0
    assert calls["n"] == 2

    # Metrics endpoint exposes era split, news_sources, news_matching, readiness_cache
    m = client.get("/api/metrics/research").json()
    assert "decisions_by_era" in m and "pre_v222" in m["decisions_by_era"] and "post_v222" in m["decisions_by_era"]
    assert "news_sources" in m and "news_matching" in m and "readiness_cache" in m
    assert m["readiness_cache"]["hits"] >= 1 and m["readiness_cache"]["misses"] >= 2


def test_real_broker_orders_permanently_disabled():
    assert REAL_ORDERS_PERMITTED is False
