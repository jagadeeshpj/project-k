"""Audit D7 regression tests: hybrid_v3 correlation check, market_board SWR bounds, news_worker conditional HTTP."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import intelligence_sources, market_board, news_risk, news_sources, news_worker
from backend.core import Store
from backend.hybrid_v3 import synthesize_hybrid
from backend.upstox import MarketError


def _base_reports():
    return {
        "Momentum": {"decision": "APPROVE", "evidence": ["market"]},
        "News": {"decision": "APPROVE", "evidence": ["news"]},
        "Fundamental Research": {"decision": "APPROVE", "evidence": ["fundamental"]},
        "Quantitative": {"decision": "APPROVE", "evidence": ["quant"]},
        "Critical Review": {
            "decision": "APPROVE",
            "evidence": ["market", "news"],
            "objections_checked": ["stale"],
            "unresolved_risks": [],
        },
    }


def test_synthesize_hybrid_flags_repeated_single_key_even_when_first_role_cites_two():
    reports = _base_reports()
    reports["Momentum"]["evidence"] = ["market", "news"]
    reports["News"]["evidence"] = ["market"]
    reports["Fundamental Research"]["evidence"] = ["market"]
    reports["Quantitative"]["evidence"] = ["market"]

    out = synthesize_hybrid("INFY", reports)
    assert out["correlated_evidence_warning"] is True
    assert out["action"] == "WATCH"


def test_synthesize_hybrid_does_not_flag_repeated_two_key_pair():
    reports = _base_reports()
    reports["Momentum"]["evidence"] = ["market", "news"]
    reports["News"]["evidence"] = ["market", "news"]
    reports["Fundamental Research"]["evidence"] = ["market", "news"]
    reports["Quantitative"]["evidence"] = ["quant"]
    reports["Critical Review"]["evidence"] = ["fundamental"]

    out = synthesize_hybrid("INFY", reports)
    assert out["correlated_evidence_warning"] is False
    assert out["action"] == "BUY_CANDIDATE"


def test_synthesize_hybrid_treats_duplicate_single_key_as_single_source():
    reports = _base_reports()
    reports["Momentum"]["evidence"] = ["market", "news"]
    reports["News"]["evidence"] = ["market", "market"]
    reports["Fundamental Research"]["evidence"] = ["market"]
    reports["Quantitative"]["evidence"] = ["market"]

    out = synthesize_hybrid("INFY", reports)
    assert out["correlated_evidence_warning"] is True
    assert out["action"] == "WATCH"


def _extract_swr_cache(router):
    results_route = next(r for r in router.routes if r.path == "/api/opportunities")
    closure = dict(zip(results_route.endpoint.__code__.co_freevars,
                       (c.cell_contents for c in results_route.endpoint.__closure__)))
    return closure["swr_cache"]


def test_swr_cache_sweeps_expired_and_caps_at_256(monkeypatch, tmp_path):
    assert market_board.SWR_MAX_ENTRIES == 256
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(market_board, "board", lambda *args, **kwargs: {"rows": [], "total": 0, "coverage": {}})

    store = Store(str(tmp_path / "swr.db"))
    router = market_board.board_router(SimpleNamespace(), lambda: store)
    swr_cache = _extract_swr_cache(router)

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, base_url="http://127.0.0.1")

    # Populate 3 entries that will expire at t=160.0
    for i in range(3):
        assert client.get(f"/api/opportunities?q=OLD{i}").status_code == 200
    assert len(swr_cache) == 3

    # Advance past hard_ttl (60.0s); next write must sweep all expired entries
    clock[0] = 160.0
    assert client.get("/api/opportunities?q=FRESH").status_code == 200
    assert len(swr_cache) == 1
    assert any(k[2] == "FRESH" for k in swr_cache)

    # Flood with > SWR_MAX_ENTRIES distinct keys at t=161.0
    clock[0] = 161.0
    for i in range(market_board.SWR_MAX_ENTRIES + 40):
        assert client.get(f"/api/opportunities?q=SYM{i}").status_code == 200
        assert len(swr_cache) <= market_board.SWR_MAX_ENTRIES

    assert len(swr_cache) == market_board.SWR_MAX_ENTRIES
    remaining_queries = {k[2] for k in swr_cache}
    assert "FRESH" not in remaining_queries
    assert "SYM0" not in remaining_queries
    assert f"SYM{market_board.SWR_MAX_ENTRIES + 39}" in remaining_queries


def test_bytes_fetch_default_download_conditional_headers_and_304():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append({
                "inm": self.headers.get("If-None-Match"),
                "ims": self.headers.get("If-Modified-Since"),
            })
            if self.headers.get("If-None-Match") == '"v1"' and self.headers.get("If-Modified-Since") == "Wed, 21 Oct 2015 07:28:00 GMT":
                self.send_response(304)
                self.send_header("ETag", '"v1"')
                self.end_headers()
                return
            body = b"<rss><channel></channel></rss>"
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.send_header("ETag", '"v1"')
            self.send_header("Last-Modified", "Wed, 21 Oct 2015 07:28:00 GMT")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        fetch = news_worker.bytes_fetch(intelligence_sources.download)
        url = f"http://127.0.0.1:{port}/feed.xml"

        status1, headers1, body1 = fetch(url, {})
        assert status1 == 200
        assert body1 == b"<rss><channel></channel></rss>"
        assert headers1["etag"] == '"v1"'
        assert headers1["last-modified"] == "Wed, 21 Oct 2015 07:28:00 GMT"

        status2, headers2, body2 = fetch(url, {
            "If-None-Match": headers1["etag"],
            "If-Modified-Since": headers1["last-modified"],
        })
        assert status2 == 304
        assert body2 == b""
        assert headers2["etag"] == '"v1"'
        assert seen[1] == {
            "inm": '"v1"',
            "ims": "Wed, 21 Oct 2015 07:28:00 GMT",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_bytes_fetch_forwards_headers_to_stubs_and_maps_304_market_error():
    seen = []

    def stub_with_headers(url, headers):
        seen.append((url, dict(headers)))
        if headers.get("If-None-Match") == '"e1"':
            return 304, {"ETag": '"e1"'}, b""
        return b"<rss/>"

    fetch = news_worker.bytes_fetch(stub_with_headers)
    assert fetch("https://example.com/a", {}) == (200, {}, b"<rss/>")
    assert fetch("https://example.com/a", {"If-None-Match": '"e1"'}) == (304, {"ETag": '"e1"'}, b"")
    assert seen[1][1] == {"If-None-Match": '"e1"'}

    def stub_kw_only(url, *, headers=None):
        seen.append((url, dict(headers or {})))
        return 304, {}, b""

    fetch_kw = news_worker.bytes_fetch(stub_kw_only)
    assert fetch_kw("https://example.com/b", {"If-Modified-Since": "Mon, 01 Jan 2024 00:00:00 GMT"}) == (304, {}, b"")
    assert seen[2][1] == {"If-Modified-Since": "Mon, 01 Jan 2024 00:00:00 GMT"}

    def stub_raises_304(_url):
        raise MarketError("Public source returned HTTP 304")

    assert news_worker.bytes_fetch(stub_raises_304)("https://example.com/c", {"If-None-Match": '"x"'}) == (304, {}, b"")


def test_review_cycle_sends_conditional_headers_and_handles_304_as_reachable(tmp_path):
    store = Store(str(tmp_path / "nw.db"))
    store.init()
    now = int(time.time())
    news_sources.set_feed(store, "livemint", enabled=True)
    with store.connect() as conn:
        conn.execute(
            "UPDATE news_feed_state SET status='VERIFIED', etag='\"e42\"', last_modified='Tue, 02 Jan 2024 00:00:00 GMT' "
            "WHERE source='livemint'"
        )
    news_risk.open_risk(store, isin="INE003A01010", symbol="DUNE", topic="fraud", story_id=1,
                        source_class="credible_media", now=now)

    sent = []

    def fetch(url, headers):
        sent.append((url, dict(headers)))
        return 304, {"ETag": '"e42"'}, b""

    results = news_worker.review_cycle(store, fetch, now + 2 * 86400)
    assert len(sent) == 1
    assert sent[0][1] == {
        "If-None-Match": '"e42"',
        "If-Modified-Since": "Tue, 02 Jan 2024 00:00:00 GMT",
    }
    assert results and results[0]["outcome"] != "sources_unreachable"
