"""Tests for Task B1a news_approvability diagnostics."""
from time import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import Store
from backend.engine import EngineConfig, save_engine
from backend.engine_routes import _news_approvability, engine_router


def _init_news_items(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS news_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            story_id INTEGER,
            source TEXT,
            guid TEXT,
            title TEXT,
            summary TEXT,
            link TEXT,
            published_at INTEGER,
            item_class TEXT,
            retrieved_at INTEGER
        )
    """)


def test_b1a_cloud_projected_news_not_approvable(tmp_path, monkeypatch):
    monkeypatch.delenv("NEXUS_LLM_ENABLED", raising=False)
    store = Store(str(tmp_path / "b1a_cloud.db"))
    save_engine(store, EngineConfig(provider="groq", llm_enabled=True))
    with store.connect() as conn:
        _init_news_items(conn)
        conn.execute(
            "INSERT INTO news_items(source, title, published_at, item_class) VALUES ('nse', 'Filing', ?, 'exchange_filing')",
            (int(time()) - 600,),
        )
    diag = _news_approvability(store, EngineConfig(provider="groq", llm_enabled=True))
    assert diag["route_mode"] == "CLOUD_PROJECTED"
    assert diag["approvals_possible"] is False
    assert diag["approvable"] is False
    assert diag["verified_articles_recent"] == 1
    assert any("cloud projection" in r.lower() for r in diag["reasons"])


def test_b1a_local_route_with_and_without_verified_filings(tmp_path, monkeypatch):
    monkeypatch.delenv("NEXUS_LLM_ENABLED", raising=False)
    store = Store(str(tmp_path / "b1a_local.db"))
    policy = EngineConfig(provider="ollama", llm_enabled=True)
    save_engine(store, policy)
    with store.connect() as conn:
        _init_news_items(conn)
        # Only a rumour/headline does not count as verified filing
        conn.execute(
            "INSERT INTO news_items(source, title, published_at, item_class) VALUES ('rss', 'Rumour', ?, 'credible_media')",
            (int(time()) - 600,),
        )
    diag_empty = _news_approvability(store, policy)
    assert diag_empty["route_mode"] == "LOCAL"
    assert diag_empty["approvals_possible"] is False
    assert diag_empty["verified_articles_recent"] == 0
    assert diag_empty["reasons"]

    with store.connect() as conn:
        conn.execute(
            "INSERT INTO news_items(source, title, published_at, item_class) VALUES ('nse', 'Q3 Results', ?, 'exchange_filing')",
            (int(time()) - 300,),
        )
    diag_ok = _news_approvability(store, policy)
    assert diag_ok["route_mode"] == "LOCAL"
    assert diag_ok["approvals_possible"] is True
    assert diag_ok["approvable"] is True
    assert diag_ok["verified_articles_recent"] == 1
    assert diag_ok["reasons"] == []


def test_b1a_deterministic_mode_reports_route_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_LLM_ENABLED", "false")
    store = Store(str(tmp_path / "b1a_det.db"))
    with store.connect() as conn:
        _init_news_items(conn)
        conn.execute(
            "INSERT INTO news_items(source, title, published_at, item_class) VALUES ('sebi', 'Order', ?, 'regulatory')",
            (int(time()) - 120,),
        )
    diag = _news_approvability(store, EngineConfig(provider="groq", llm_enabled=True))
    assert diag["route_mode"] == "DETERMINISTIC"
    assert diag["approvals_possible"] is True
    assert diag["verified_articles_recent"] == 1


def test_b1a_and_a7_metrics_research_endpoint_fields(tmp_path, monkeypatch):
    monkeypatch.delenv("NEXUS_LLM_ENABLED", raising=False)
    store = Store(str(tmp_path / "b1a_ep.db"))
    save_engine(store, EngineConfig(provider="groq", llm_enabled=True))
    with store.connect() as conn:
        _init_news_items(conn)
        conn.execute(
            "INSERT INTO decisions(symbol, score, action, reports, created_at) "
            "VALUES ('INFY', 73, 'BUY', '[{\"agent\":\"News\",\"verdict\":\"HOLD\",\"rationale\":\"Neutral synthetic news baseline\"}]', '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO decisions(symbol, score, action, reports, created_at) "
            "VALUES ('TCS', 55, 'HOLD', '[{\"agent\":\"News\",\"verdict\":\"HOLD\",\"rationale\":\"Real\"}]', '2026-12-25T00:00:00Z')"
        )
        conn.execute("INSERT INTO ai_usage(provider, day, tokens, cost) VALUES ('groq', '2026-12-25', 1000, 0.25)")
        conn.execute("INSERT INTO ai_usage(provider, day, tokens, cost) VALUES ('gemini_paid', '2026-12-25', 1000, 42.50)")

    class _StubProviders:
        rate_limits = {}
        def secret(self, _name):
            return type("S", (), {"path": tmp_path / "missing"})()

    class _StubRouter:
        def ranked(self, *_a, **_k):
            return []

    app = FastAPI()
    app.include_router(engine_router(None, _StubProviders(), lambda: store, _StubRouter()))
    client = TestClient(app, base_url="http://127.0.0.1:8001")

    res = client.get("/api/metrics/research?since=2026-12-20T00:00:00Z")
    assert res.status_code == 200
    body = res.json()
    assert body["legacy_excluded_count"] == 1
    assert body["total_decisions"] == 1
    assert body["ai_spend_usd"] == 0.25  # excluded gemini_paid INR 42.50!
    assert body["metrics_epoch"] == "2026-12-20T00:00:00Z"
    assert body["split_key_routing"]["active_in_engine_review"] is False
    assert body["split_key_routing"]["status_only"] is True
    assert body["news_approvability"]["route_mode"] == "CLOUD_PROJECTED"
    assert body["news_approvability"]["approvals_possible"] is False
