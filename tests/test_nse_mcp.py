"""Offline unit tests for Official NSE India Streamable HTTP MCP client."""

from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter

from fastapi.testclient import TestClient

from backend import app as server
from backend.core import Store
from backend.fast_path import FastPathEngine
from backend.nse_mcp import NSE_BHAVCOPY_URL, NSE_CMMKT_URL, NseMcpClient, NseMcpError, parse_mcp_payload
from backend.trading_mode import REAL_ORDERS_PERMITTED


def _mcp_json(obj: dict) -> tuple[int, str, str]:
    env = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(obj)}]}}
    return 200, "application/json", json.dumps(env)


def _mcp_sse(obj: dict) -> tuple[int, str, str]:
    env = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(obj)}]}}
    return 200, "text/event-stream", f"event: message\ndata: {json.dumps(env)}\n\n"


def test_parse_mcp_json_and_sse_and_upstream_error():
    s1, ct1, t1 = _mcp_json({"symbol": "INFY", "lastTradedPrice": 1083.5})
    assert parse_mcp_payload(s1, ct1, t1)["symbol"] == "INFY"

    s2, ct2, t2 = _mcp_sse({"count": 1, "quotes": [{"symbol": "TCS"}]})
    assert parse_mcp_payload(s2, ct2, t2)["count"] == 1

    s3, ct3, t3 = _mcp_json({"index": "gainers", "error": "ClassCastException"})
    try:
        parse_mcp_payload(s3, ct3, t3)
        raise AssertionError("Expected NseMcpError")
    except NseMcpError as exc:
        assert "ClassCastException" in str(exc)


def test_ttl_cache_sub_ms_hit_and_honest_source_labels():
    calls = 0

    def _transport(url, body):
        nonlocal calls
        calls += 1
        if url == NSE_CMMKT_URL:
            return _mcp_json({"stock": {"symbol": "INFY", "lastTradedPrice": 1083.5, "perChange": -2.03}})
        return _mcp_json({"count": 1, "quotes": [{"symbol": "INFY", "close": 1083.5}]})

    client = NseMcpClient(transport_fn=_transport)
    q1 = client.stock_quote("INFY")
    assert q1["source"] == "NSE_MCP_DELAYED"
    assert q1["source"] != "LIVE"
    assert calls == 1

    t0 = perf_counter()
    q2 = client.stock_quote("INFY")
    hit_ms = (perf_counter() - t0) * 1000.0
    assert q2 == q1
    assert calls == 1
    assert hit_ms < 5.0
    assert client.cache_hits == 1

    b = client.bulk_quote(["INFY"])
    assert b["source"] == "NSE_BHAVCOPY_EOD"
    assert calls == 2


def test_fast_research_bundle_parallel_and_partial_degradation():
    def _transport(_url, body):
        tool = body["params"]["name"]
        if tool == "cm_get_stock_quote":
            return _mcp_json({"stock": {"symbol": "INFY", "lastTradedPrice": 1083.5}})
        if tool == "get_stock_history":
            return _mcp_json({"summary": {"return_pct": 4.2}})
        if tool == "get_volume_analysis":
            return _mcp_json({"volume_ratio": 1.6})
        if tool == "get_corporate_actions":
            return _mcp_json({"actions": []})
        return _mcp_json({"error": "temporary timeout"})

    client = NseMcpClient(transport_fn=_transport)
    dossier = client.fast_research_bundle("INFY")
    assert dossier["symbol"] == "INFY"
    assert dossier["execution_authorized"] is False
    assert dossier["real_orders_permitted"] is False
    assert dossier["sections"]["quote"] is not None
    assert dossier["sections"]["week_52"] is None
    assert "week_52" in dossier["errors"]
    assert dossier["preliminary_review"]["action"] in {"INCOMPLETE", "HOLD"}


def test_ingest_into_fast_path_and_screen_nse():
    def _transport(_url, body):
        assert body["params"]["name"] == "cm_get_equity_stocks"
        return _mcp_json({
            "stocks": [
                {"symbol": "INFY", "series": "EQ", "lastTradedPrice": 1500.0, "preClosePrice": 1450.0, "perChange": 3.45, "volume": 500000},
                {"symbol": "TCS", "series": "EQ", "lastTradedPrice": 3500.0, "preClosePrice": 3480.0, "perChange": 0.57, "volume": 200000},
                {"symbol": "BAD", "series": "EQ", "lastTradedPrice": 0.0},
            ]
        })

    fp = FastPathEngine()
    client = NseMcpClient(transport_fn=_transport)
    res = client.ingest_into_fast_path(fp, limit=10)
    assert res["source"] == "NSE_MCP_DELAYED"
    assert res["execution_authorized"] is False
    assert res["ingested"] == 2
    assert res["skipped"] == 1
    assert res["screen"]["candidates"][0]["symbol"] == "INFY"


def test_nse_mcp_api_routes_and_fixture_mode_guard(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "nse_mcp.sqlite"))
    store.init()
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")

    client = TestClient(server.app, base_url="http://localhost")
    st = client.get("/api/nse-mcp/status")
    assert st.status_code == 200
    assert st.json()["ok"] is False  # fixture mode blocks outbound network
    assert st.json()["real_orders_permitted"] is False

    # Inject mock transport for endpoint smoke checks
    def _mock(_url, body):
        tool = body["params"]["name"]
        if tool == "cm_get_equity_stocks":
            return _mcp_json({"stocks": [{"symbol": "INFY", "lastTradedPrice": 1083.5, "perChange": 1.5, "volume": 100000}]})
        if tool == "cm_get_stock_quote":
            return _mcp_json({"stock": {"symbol": "INFY", "lastTradedPrice": 1083.5}})
        return _mcp_json({"summary": {"return_pct": 1.2}})

    monkeypatch.setattr(server, "nse_mcp", NseMcpClient(transport_fn=_mock))
    assert client.get("/api/nse-mcp/quote/INFY").status_code == 200
    assert client.get("/api/nse-mcp/history/INFY?months=3").status_code == 200
    assert client.get("/api/nse-mcp/research/INFY").status_code == 200
    assert client.post("/api/nse-mcp/sync-fast-path?limit=5").json()["ingested"] == 1
    assert client.get("/api/hybrid/status").json()["nse_mcp"]["calls"] >= 1
    assert REAL_ORDERS_PERMITTED is False


def test_ingest_uses_canonical_catalog_keys():
    def _transport(_url, _body):
        return _mcp_json({
            "stocks": [
                {"symbol": "INFY", "lastTradedPrice": 1083.5, "preClosePrice": 1106.0, "perChange": -2.03, "volume": 1000},
            ]
        })

    fp = FastPathEngine()
    client = NseMcpClient(transport_fn=_transport)
    res = client.ingest_into_fast_path(fp, limit=5, catalog={"INFY": "NSE_EQ|INE009A01021"})
    assert res["ingested"] == 1
    assert "NSE_EQ|INE009A01021" in fp.states
    assert "NSE_EQ|INFY" not in fp.states


def test_sync_eod_bars_upserts_valid_ohlcv_and_skips_invalid(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "bars.sqlite"))
    store.init()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO discovery_catalog (instrument_key, symbol, exchange, eligible, active, first_seen, last_seen) VALUES (?,?,?,?,?,?,?)",
            ("NSE_EQ|INE009A01021", "INFY", "NSE", 1, 1, "2026-12-01", "2026-12-24"),
        )
        conn.execute(
            "INSERT INTO discovery_catalog (instrument_key, symbol, exchange, eligible, active, first_seen, last_seen) VALUES (?,?,?,?,?,?,?)",
            ("NSE_EQ|INE000000001", "BAD", "NSE", 1, 1, "2026-12-01", "2026-12-24"),
        )
        conn.commit()

    def _transport(url, body):
        assert url == NSE_BHAVCOPY_URL
        assert body["params"]["name"] == "get_bulk_quote"
        return _mcp_json({
            "count": 2,
            "quotes": [
                {"symbol": "INFY", "open": 1105.8, "high": 1109.5, "low": 1079.0, "close": 1083.5, "volume": 6044106, "date": "2026-12-24"},
                {"symbol": "BAD", "open": 0, "high": 0, "low": 0, "close": 0, "volume": 0, "date": "2026-12-24"},
            ],
        })

    client_obj = NseMcpClient(transport_fn=_transport)
    out = client_obj.sync_eod_bars(store, limit=10)
    assert out["source"] == "NSE_BHAVCOPY_EOD"
    assert out["execution_authorized"] is False
    assert out["symbols_checked"] == 2
    assert out["updated_bars"] == 1
    assert out["latest_date"] == "2026-12-24"
    with store.connect() as conn:
        rows = conn.execute("SELECT instrument_key, interval, trade_date, close, volume FROM candle_cache_bars").fetchall()
    assert [tuple(r) for r in rows] == [("NSE_EQ|INE009A01021", "1d", "2026-12-24", 1083.5, 6044106)]

    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "nse_mcp", client_obj)
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    api = TestClient(server.app, base_url="http://localhost")
    resp = api.post("/api/nse-mcp/sync-bars?limit=10")
    assert resp.status_code == 200
    assert resp.json()["updated_bars"] == 1
    assert REAL_ORDERS_PERMITTED is False
