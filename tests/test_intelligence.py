from dataclasses import replace
from datetime import timedelta
from time import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import app as server
from tests.gate_helpers import seed_pass
from backend.core import Store, execute
from backend.engine import EngineConfig, save_engine
from backend.lifecycle import SessionSettings, authorize
from backend.intelligence import (Evidence, IntelligenceSettings, claim_research, detail, dismiss_hold, events,
                                  held, ingest, research_evidence, set_hold)
from backend.intelligence_sources import action_items, fundamental_items, market_items, rss_items, sec_items, trade_items


@pytest.fixture
def database(tmp_path):
    return Store(str(tmp_path / "intelligence-test.db"))


def contract(now, **changes):
    item = Evidence("INFY", "contracts", "Infosys receives government digital services contract",
                    "pib", "government", "https://pib.gov.in/RssMain.aspx", "release-1",
                    original_url="https://pib.gov.in/PressReleasePage.aspx?PRID=1234",
                    published_at=now - 120, materiality=75, stance="positive")
    return replace(item, **changes)


def test_event_correlation_duplicate_sources_and_conflicting_implications(database):
    now = int(time())
    event_id = ingest(database, contract(now))
    assert ingest(database, contract(now)) is None
    assert ingest(database, contract(now, record_id="duplicate-story")) == event_id
    config = IntelligenceSettings(materiality=70, min_origins=2)
    assert not research_evidence(database, "INFY", config)
    secondary = contract(now, source="upstox_news", origin="upstox-newsroom", record_id="reported-0",
                         metrics={"independence": "secondary"})
    assert ingest(database, secondary) == event_id
    assert not research_evidence(database, "INFY", config)
    third = contract(now, source="fed", origin="regulator", record_id="reported-1", stance="negative",
                     original_url="https://upstox.com/news/public?utm_source=test&token=drop", title="Infosys receives government digital services contract")
    assert ingest(database, third) == event_id
    event = detail(database, event_id)
    assert event["evidence_count"] == 4 and event["origin_count"] == 2 and event["conflict"]
    assert any(item["original_url"] == "https://upstox.com/news/public" for item in event["evidence"])
    assert research_evidence(database, "BSE:INFY", config)[0]["conflict"] is True
    assert not research_evidence(database, "INFY", config.model_copy(update={"providers": ["pib"]}))
    assert not research_evidence(database, "INFY", config, now=now + int(timedelta(days=4).total_seconds()))


def test_manual_evidence_and_unknown_timestamps_do_not_promote(database):
    now = int(time())
    config = IntelligenceSettings(materiality=60, min_origins=1)
    ingest(database, contract(now, record_id="manually-attested", verified=False))
    ingest(database, contract(now, record_id="unknown-time", published_at=None))
    ingest(database, contract(now, record_id="date-only", metrics={"publication_precision": "date"}))
    assert not research_evidence(database, "INFY", config)
    assert not claim_research(database, 1, 0)
    assert claim_research(database, 1, 1)
    assert not claim_research(database, 2, 1)


def test_quarantine_excludes_content_and_blocks_automated_entry(database):
    now = int(time())
    suspicious = contract(now, title="Leaked note containing ACME_SECRET_TEST", issuer="INE009A01021")
    assert ingest(database, suspicious) is None
    save_engine(database, EngineConfig(running=True, entries_paused=False, mode="paper"))
    assert events(database) == []
    session = authorize(database, SessionSettings(mode="paper"), now + 7200)
    with pytest.raises(ValueError, match="compliance hold"):
        execute(database, "BSE:DIFFERENT-SYMBOL", "BUY", 1, 100, str(uuid4()), managed=(90, 120), issuer="INE009A01021")
    with database.connect() as conn:
        assert "ACME_SECRET_TEST" not in "\n".join(conn.iterdump())
    assert dismiss_hold(database, "INE009A01021")
    ingest(database, suspicious)
    with database.connect() as conn:
        assert not held(conn, "INFY", "INE009A01021")
    seed_pass(database, "INFY", "i-infy")  # seed: test bypasses engine evaluation
    execute(database, "INFY", "BUY", 1, 100, "i-infy", managed=(90, 120), issuer="INE009A01021", session_id=session)
    set_hold(database, "INFY", "Suspected confidential disclosure")
    assert execute(database, "INFY", "SELL", 1, 85, protective=True)["status"] == "FILLED"


def test_market_detectors_require_completed_bars_and_do_not_infer_identity():
    now = int(time())
    close = 100
    prices = []
    for index in range(22):
        close *= 1 + (index % 3 - 1) * .001
        prices.append({"time": now - (22 - index) * 300 + 10, "close": close, "volume": 100})
    prices[-2]["close"] *= 1.09
    prices[-2]["volume"] = 600
    result = list(market_items(prices, "INFY", "NSE_EQ|INE009A01021", IntelligenceSettings(), now=now))
    assert {"price", "volume"} <= {item.category for item in result}
    assert all(item.published_at <= now and "identity" in item.limitation for item in result)
    prices[-3]["time"] -= 60
    assert not list(market_items(prices, "INFY", "NSE_EQ|INE009A01021", IntelligenceSettings(), now=now))


def test_quarterly_financial_signal_uses_comparable_period_and_has_no_publication_time():
    config = IntelligenceSettings()
    points = [{"period": period, "value": value} for period, value in
              zip(["Sep 2026", "Jun 2026", "Mar 2026", "Dec 2025", "Sep 2025"], [60, 65, 40, 80, 100])]
    response = {"income_statement": [{"category": "net_profit", "history": points}]}
    result = list(fundamental_items(response, "INFY", "INE009A01021", config, "income-statement"))
    assert [item.category for item in result] == ["results", "distress"]
    assert result[1].metrics["decline_pct"] == 40
    assert all(item.published_at is None for item in result)
    points[4]["period"] = "Aug 2025"
    assert len(list(fundamental_items(response, "INFY", "INE009A01021", config, "income-statement"))) == 1


def test_actual_connector_formats_and_time_precision():
    feed = b"""<rss><channel><item><title>Board statement</title>
      <link>https://www.federalreserve.gov/example.htm</link><pubDate>Fri, 04 Dec 2026 14:00:00 GMT</pubDate>
      </item></channel></rss>"""
    row = list(rss_items(feed, "fed", {}))[0]
    assert row.category == "macro" and not row.symbol and row.first_public_at is None
    with pytest.raises(ValueError, match="RSS declarations"):
        list(rss_items(b"<!DOCTYPE rss><rss/>", "fed", {}))
    with pytest.raises(ValueError, match="RSS channel"):
        list(rss_items(b"<html/>", "fed", {}))
    actions = [{"name": "Dividend", "expiry_date": "20 Dec 2026",
                "event_details": [{"name": "Announcement date", "value": "04 Dec 2026"}]}]
    action = next(action_items(actions, "INFY", "INE009A01021", now=int(time())))
    assert action.metrics["publication_precision"] == "date" and action.effective_at > action.published_at
    response = {"cik": "1067491", "filings": {"recent": {"form": ["4"], "accessionNumber": ["0001067491-26-000042"],
                "acceptanceDateTime": ["2026-12-04T14:00:00Z"], "filingDate": ["2026-12-04"]}}}
    filing = next(sec_items(response, "INFY"))
    assert filing.category == "insider" and filing.original_url.startswith("https://www.sec.gov/Archives/")
    indicator = next(trade_items([{}, [{"countryiso3code": "IND", "date": "2025", "value": 100}]],
                                 "NE.EXP.GNFS.CD", "https://api.worldbank.org/example"))
    assert indicator.metrics["current_usd"] == 100 and indicator.published_at is None


def test_intelligence_routes_persist_settings_review_and_apply_local_origin(database, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setattr(server, "store", database)
    with TestClient(server.app, base_url="http://localhost") as client:
        config = client.get("/api/intelligence/settings").json()["values"]
        assert config["ai_reviews_per_day"] == 0
        assert client.put("/api/intelligence/settings", json={**config, "providers": ["sec"]}).status_code == 422
        changed = {**config, "interval_minutes": 45}
        assert client.put("/api/intelligence/settings", json=changed).status_code == 200
        assert client.get("/api/intelligence/settings").json()["values"]["interval_minutes"] == 45
        assert client.post("/api/intelligence/holds", json={"identifier": "INFY", "reason": "Unverified leak"},
                           headers={"origin": "https://example.org"}).status_code == 403
        record = {"symbol": "INFY", "title": "Example public record", "url": "https://example.org/notice",
                  "category": "deals", "public_authorized": True}
        assert client.post("/api/intelligence/references", json=record).json()["status"] == "RECORDED"
        event = client.get("/api/intelligence/events?category=deals").json()[0]
        assert event["origin_count"] == 0 and event["evidence_count"] == 1
        assert client.post("/api/intelligence/references", json={**record, "title": "Unverified rumor ABOUT_TEST_PRIVATE"}).json() == {
            "status": "QUARANTINED",
        }
        assert "ABOUT_TEST_PRIVATE" not in client.get("/api/intelligence/status").text
        assert client.post("/api/intelligence/holds/INFY/dismiss").json()["status"] == "DISCARDED"


def test_events_sort_score_ranks_equity_symbols_above_blank_macro(database):
    from backend.intelligence import Evidence, events, ingest

    ingest(database, Evidence("", "governance", "Foreign bank enforcement notice", "sec", "sec",
                              "https://example.org/fed", "https://example.org/fed",
                              published_at=1_765_000_000, materiality=90, verified=True))
    ingest(database, Evidence("INFY", "results", "Infosys Q3 results", "nse", "nse",
                              "https://example.org/infy", "https://example.org/infy",
                              published_at=1_765_000_100, materiality=70, verified=True))
    scored = events(database, sort="score")
    assert [e["symbol"] for e in scored[:2]] == ["INFY", ""]
