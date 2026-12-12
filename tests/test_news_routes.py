from datetime import UTC, datetime
from email.utils import format_datetime
from time import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import news_sources
from backend.core import Store
from backend.news_routes import news_router
from backend.news_worker import run_cycle
from tests.test_news_worker import market, recorder, rss, serve


def make(tmp_path, fetch=None):
    store = Store(str(tmp_path / "r.db"))
    store.init()
    app = FastAPI()
    app.include_router(news_router(lambda: store, fetch=fetch))
    return store, TestClient(app, base_url="http://localhost")


def seeded(tmp_path, fetch=None):
    store, c = make(tmp_path, fetch)
    news_sources.set_feed(store, "livemint", enabled=True)
    with store.connect() as conn:
        conn.execute("UPDATE news_feed_state SET status='VERIFIED' WHERE source='livemint'")
    run_cycle(store, market(), serve(rss("Dune Industries faces alleged fraud probe", "Aster Industries bags order worth 500 crore")),
              now=int(time()), queue_research=recorder())
    return store, c


def test_routes_shapes(tmp_path):
    store, c = seeded(tmp_path)
    stories = c.get("/api/news").json()["stories"]
    assert {s["title"] for s in stories} == {"Dune Industries faces alleged fraud probe", "Aster Industries bags order worth 500 crore"}
    assert [s["id"] for s in c.get("/api/news?symbol=DUNE").json()["stories"]] == [next(s["id"] for s in stories if "Dune" in s["title"])]
    assert c.get("/api/news?class=rumour").json()["stories"] == []
    story = c.get(f"/api/news/stories/{stories[0]['id']}").json()
    assert {"items", "issuers", "risk", "influence"} <= set(story) and story["items"][0]["source"] == "livemint"
    risks = c.get("/api/news/risks?state=open").json()["risks"]
    assert risks[0]["tier"] == "SERIOUS_UNVERIFIED" and risks[0]["review_condition"] and risks[0]["reviews"] == []
    chain = c.get("/api/news/activity?symbol=dune").json()
    assert chain["events"] and all(e["waiting_for"] and e["symbol"] == "DUNE" for e in chain["events"])
    assert "ai_cost" in chain
    srcs = {s["key"]: s for s in c.get("/api/news/sources").json()["sources"]}
    assert srcs["livemint"]["enabled"] and srcs["sebi"]["status"] == "UNVERIFIED" and srcs["sebi"]["url_is_candidate"]
    assert c.get("/api/news/stories/9999").status_code == 404


def test_put_source_rejects_foreign_host(tmp_path):
    store, c = make(tmp_path)
    assert c.put("/api/news/sources/livemint", json={"enabled": True, "url": "https://evil.example/rss"}).status_code == 422
    assert c.put("/api/news/sources/nope", json={"enabled": True}).status_code == 404
    ok = c.put("/api/news/sources/livemint", json={"enabled": True, "url": "https://www.livemint.com/rss/markets"})
    assert ok.status_code == 200 and ok.json()["enabled"] is True
    assert TestClient(c.app, base_url="http://evil.example").put("/api/news/sources/livemint", json={"enabled": False}).status_code == 403


def test_verify_uses_injected_fetch_in_tests(tmp_path):
    when = format_datetime(datetime.now(UTC))
    feed = (f'<rss version="2.0"><channel><item><title>T</title><link>https://www.livemint.com/a</link>'
            f"<pubDate>{when}</pubDate></item></channel></rss>").encode()
    calls = []

    def fetch(url, headers):
        calls.append(url)
        return (404, {}, b"") if url.endswith("robots.txt") else (200, {}, feed)
    store, c = make(tmp_path, fetch)
    report = c.post("/api/news/sources/livemint/verify").json()
    assert report["status"] == "VERIFIED" and len(calls) == 2
    assert {x["key"]: x for x in c.get("/api/news/sources").json()["sources"]}["livemint"]["status"] == "VERIFIED"
