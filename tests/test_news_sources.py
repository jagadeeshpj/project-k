from email.utils import format_datetime
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import time

import pytest

from backend.core import Store
from backend.news_sources import (SOURCES, FeedUnavailable, feed_state, fetch_new, parse_rss, set_feed,
                                  verify_source)

FIX = Path(__file__).parent / "fixtures" / "news"
MINT = SOURCES["livemint"]


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "news.db"))


def fixture(name):
    return (FIX / f"{name}.xml").read_bytes()


def serve(status=200, body=b"", headers=None, calls=None):
    def fetch(url, sent):
        if calls is not None:
            calls.append((url, dict(sent)))
        return status, headers or {}, body
    return fetch


def feed(days_old):
    when = format_datetime(datetime.now(UTC) - timedelta(days=days_old))
    return (f'<rss version="2.0"><channel><item><title>T</title><link>https://www.livemint.com/a</link>'
            f"<pubDate>{when}</pubDate></item></channel></rss>").encode()


def test_defaults_disabled_unverified(store):
    assert set(SOURCES) == {"bse_announcements", "sebi", "rbi", "indianexpress", "et_markets",
                            "business_standard", "livemint", "moneycontrol"}
    for key in SOURCES:
        state = feed_state(store, key)
        assert state["enabled"] == 0 and state["status"] == "UNVERIFIED"


def test_parse_rejects_entity():
    with pytest.raises(ValueError):
        parse_rss(fixture("entity"), MINT)


def test_parse_domain_allowlist_drops_foreign_links():
    items = parse_rss(fixture("livemint"), MINT)
    assert [i.link for i in items] == ["https://www.livemint.com/a/1", "https://www.livemint.com/s/acme-auditor"]
    assert all(i.published_at for i in items)  # linkless and foreign items are skipped


def test_incremental_skips_seen_guids(store):
    fetch = serve(body=fixture("livemint"))
    assert len(fetch_new(store, "livemint", fetch)) == 2
    assert fetch_new(store, "livemint", fetch) == []


def test_304_returns_empty_and_keeps_etag(store):
    calls = []
    assert fetch_new(store, "livemint", serve(body=fixture("livemint"), headers={"ETag": "v1", "Last-Modified": "x"}))
    assert fetch_new(store, "livemint", serve(304, calls=calls)) == []
    assert calls[0][1] == {"If-None-Match": "v1", "If-Modified-Since": "x"}
    assert feed_state(store, "livemint")["etag"] == "v1"


def test_429_sets_backoff_and_raises(store):
    with pytest.raises(FeedUnavailable):
        fetch_new(store, "livemint", serve(429, headers={"Retry-After": "120"}))
    state = feed_state(store, "livemint")
    assert time() + 100 < state["backoff_until"] < time() + 140 and "429" in state["last_error"]

    def boom(url, headers):
        raise OSError("down")
    with pytest.raises(FeedUnavailable):
        fetch_new(store, "sebi", boom)
    assert feed_state(store, "sebi")["backoff_until"] > time()


def test_set_feed_rejects_foreign_host_and_http(store):
    for bad in ("https://evil.example.net/rss", "http://www.livemint.com/rss", "ftp://www.livemint.com/x"):
        with pytest.raises(ValueError):
            set_feed(store, "livemint", enabled=True, url=bad)
    assert feed_state(store, "livemint")["enabled"] == 0
    set_feed(store, "livemint", enabled=True, url="https://www.livemint.com/rss/x")
    state = feed_state(store, "livemint")
    assert state["enabled"] == 1 and state["url"].endswith("/rss/x")


def test_verify_source_records_failure_reasons(store):
    robots_ok = serve(404)

    def run(fetch, robots=robots_ok):
        report = verify_source(store, "livemint", fetch, robots)
        assert feed_state(store, "livemint")["status"] == report["status"]
        return report["status"]

    assert run(serve(503)) == "FAILED:unreachable"
    assert run(serve(body=feed(0)), serve(200, body=b"User-agent: *\nDisallow: /")) == "FAILED:robots_disallow"
    assert run(serve(body=b"<rss><nope")) == "FAILED:unparseable"
    assert run(serve(body=feed(8))) == "FAILED:stale"
    assert run(serve(body=feed(1))) == "VERIFIED"
    state = feed_state(store, "livemint")
    assert state["verified_at"] and '"age_days"' in state["verify_report"]


def test_utf16_doctype_rejected():
    import pytest
    from backend.news_sources import SOURCES, parse_rss
    body = ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE r [<!ENTITY x "y">]>'
            '<rss><channel><item><title>&x;</title></item></channel></rss>').encode("utf-16")
    with pytest.raises(ValueError):
        parse_rss(body, next(iter(SOURCES.values())))


def test_url_change_resets_verification_and_fetch_state(store):  # I4
    set_feed(store, "livemint", enabled=True)
    with store.connect() as conn:
        conn.execute("UPDATE news_feed_state SET status='VERIFIED', etag='e', last_modified='m' WHERE source='livemint'")
        conn.execute("INSERT INTO news_seen VALUES ('livemint','g1',1)")
    set_feed(store, "livemint", enabled=True, url="https://www.livemint.com/rss/x")
    state = feed_state(store, "livemint")
    assert state["status"] == "UNVERIFIED" and state["etag"] is None and state["last_modified"] is None
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_seen WHERE source='livemint'").fetchone()[0] == 0


def test_verify_source_records_http_status(store):
    import json
    robots_ok = serve(200, body=b"User-agent: *\nAllow: /rss/")

    report = verify_source(store, "moneycontrol", serve(403, body=b"Access Denied"), robots_ok)
    assert report["status"] == "FAILED:unreachable"
    assert report["reachable"] is False
    assert report["http_status"] == 403
    saved = json.loads(feed_state(store, "moneycontrol")["verify_report"])
    assert saved["http_status"] == 403

    report_ok = verify_source(store, "livemint", serve(200, body=feed(1)), robots_ok)
    assert report_ok["status"] == "VERIFIED"
    assert report_ok["http_status"] == 200

    def boom(url, headers):
        raise OSError("network down")

    report_err = verify_source(store, "livemint", boom, robots_ok)
    assert report_err["status"] == "FAILED:unreachable"
    assert report_err["http_status"] is None
