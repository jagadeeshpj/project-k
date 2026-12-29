"""Official NSE India Streamable HTTP MCP client (key-free, read-only).

Connects directly to NSE India's public MCP endpoints using pooled `httpx2`:
- `https://mcp.nseindia.in/cmmkt/mcp` (1-3 min delayed CM quotes, indices, equities)
- `https://mcp.nseindia.in/bhavcopy/cm/mcp` (5-year EOD OHLCV history, bulk quotes, corporate actions)

Safety & honesty contract:
- Strictly READ-ONLY informational/research feeds (`REAL_ORDERS_PERMITTED` stays False).
- Quotes are explicitly labeled `NSE_MCP_DELAYED` or `NSE_BHAVCOPY_EOD` — never `LIVE`
  authoritative execution quotes.
- Refuses outbound network calls when `NEXUS_MARKET_MODE == "fixture"` unless a test
  `transport_fn` is injected.
- Skips `nse_get_gainers` (known upstream Java ClassCastException on NSE's endpoint).
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import json
import os
from threading import RLock
from time import monotonic, perf_counter, time
from typing import Any, Callable

import httpx2

NSE_CMMKT_URL = "https://mcp.nseindia.in/cmmkt/mcp"
NSE_BHAVCOPY_URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


class NseMcpError(Exception):
    """Sanitized error from NSE India MCP endpoints."""

    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


def parse_mcp_payload(status_code: int, content_type: str, text: str) -> dict[str, Any]:
    """Parse Streamable HTTP MCP response (JSON or SSE `data:` frames)."""
    if status_code >= 400:
        raise NseMcpError(f"NSE MCP returned HTTP {status_code}", status=status_code)
    ct = (content_type or "").lower()
    envelope: dict[str, Any] | None = None
    if "text/event-stream" in ct:
        for line in (text or "").splitlines():
            if line.startswith("data:"):
                raw = line[5:].strip()
                if raw:
                    try:
                        cand = json.loads(raw)
                        if isinstance(cand, dict):
                            envelope = cand
                    except ValueError:
                        continue
    else:
        try:
            cand = json.loads(text or "{}")
            if isinstance(cand, dict):
                envelope = cand
        except ValueError as exc:
            raise NseMcpError("Invalid JSON from NSE MCP", status=502) from exc
    if not isinstance(envelope, dict):
        raise NseMcpError("Empty or malformed NSE MCP envelope", status=502)
    if "error" in envelope and isinstance(envelope["error"], dict):
        msg = str(envelope["error"].get("message") or "NSE MCP RPC error")
        raise NseMcpError(msg[:200], status=502)
    result = envelope.get("result")
    if not isinstance(result, dict):
        raise NseMcpError("NSE MCP envelope missing result", status=502)
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        inner_txt = content[0].get("text")
        if isinstance(inner_txt, str):
            try:
                data = json.loads(inner_txt)
            except ValueError as exc:
                raise NseMcpError("NSE MCP tool payload is not valid JSON", status=502) from exc
            if isinstance(data, dict):
                if data.get("error"):
                    raise NseMcpError(str(data["error"])[:200], status=502)
                return data
            return {"data": data}
    return result


class NseMcpClient:
    """Thread-safe pooled client with in-memory TTL cache and latency telemetry."""

    def __init__(
        self,
        *,
        transport_fn: Callable[[str, dict[str, Any]], tuple[int, str, str]] | None = None,
        timeout_s: float = 8.0,
    ) -> None:
        self._transport_fn = transport_fn
        self._http = (
            httpx2.Client(
                timeout=timeout_s,
                follow_redirects=True,
                limits=httpx2.Limits(max_connections=16, max_keepalive_connections=8),
            )
            if transport_fn is None
            else None
        )
        self._lock = RLock()
        self._cache: dict[tuple, tuple[float, dict[str, Any]]] = {}
        self._latencies_ms: deque[float] = deque(maxlen=128)
        self.calls = 0
        self.cache_hits = 0
        self.errors = 0

    def _post(self, url: str, body: dict[str, Any]) -> tuple[int, str, str]:
        if self._transport_fn is not None:
            return self._transport_fn(url, body)
        if os.environ.get("NEXUS_MARKET_MODE") == "fixture":
            raise NseMcpError("NSE MCP outbound calls disabled in fixture mode", status=503)
        try:
            resp = self._http.post(url, headers=_MCP_HEADERS, json=body)
            return resp.status_code, resp.headers.get("content-type", ""), resp.text
        except Exception as exc:
            raise NseMcpError(f"Could not reach NSE MCP: {type(exc).__name__}", status=502) from exc

    def call_tool(
        self,
        url: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        ttl_s: float = 15.0,
    ) -> dict[str, Any]:
        args = arguments or {}
        cache_key = (url, tool_name, json.dumps(args, sort_keys=True, separators=(",", ":")))
        now_m = monotonic()
        if ttl_s > 0:
            with self._lock:
                entry = self._cache.get(cache_key)
                if entry is not None and now_m < entry[0]:
                    self.cache_hits += 1
                    return entry[1]
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": args},
        }
        t0 = perf_counter()
        try:
            status_code, ct, text = self._post(url, body)
            data = parse_mcp_payload(status_code, ct, text)
        except Exception:
            with self._lock:
                self.errors += 1
            raise
        elapsed_ms = (perf_counter() - t0) * 1000.0
        with self._lock:
            self.calls += 1
            self._latencies_ms.append(elapsed_ms)
            if ttl_s > 0:
                if len(self._cache) >= 512:
                    oldest_k = min(self._cache, key=lambda k: self._cache[k][0])
                    self._cache.pop(oldest_k, None)
                self._cache[cache_key] = (monotonic() + ttl_s, data)
        return data

    def metrics_snapshot(self) -> dict[str, Any]:
        with self._lock:
            samples = sorted(self._latencies_ms)
            p50 = round(samples[(len(samples) * 50 - 1) // 100], 2) if samples else None
            p95 = round(samples[(len(samples) * 95 - 1) // 100], 2) if samples else None
            return {
                "calls": self.calls,
                "cache_hits": self.cache_hits,
                "errors": self.errors,
                "cache_entries": len(self._cache),
                "p50_ms": p50,
                "p95_ms": p95,
                "endpoints": {"cmmkt": NSE_CMMKT_URL, "bhavcopy": NSE_BHAVCOPY_URL},
                "source_policy": "RESEARCH_AND_DELAYED_SNAPSHOT",
                "real_orders_permitted": False,
            }

    def status(self) -> dict[str, Any]:
        snap = self.metrics_snapshot()
        try:
            remote = self.call_tool(NSE_CMMKT_URL, "cm_get_data_status", {}, ttl_s=15.0)
            return {"ok": True, "remote": remote, **snap}
        except NseMcpError as exc:
            return {"ok": False, "error": str(exc), **snap}

    def live_indices(self, *, name_filter: str = "", group: str = "") -> dict[str, Any]:
        data = self.call_tool(
            NSE_CMMKT_URL,
            "cm_get_live_indices",
            {"group": group, "nameFilter": name_filter},
            ttl_s=15.0,
        )
        return {"source": "NSE_MCP_DELAYED", "data": data}

    def equity_snapshot(self, *, limit: int = 500, symbol_filter: str = "") -> dict[str, Any]:
        data = self.call_tool(
            NSE_CMMKT_URL,
            "cm_get_equity_stocks",
            {"limit": max(1, min(2500, int(limit))), "symbolFilter": symbol_filter},
            ttl_s=20.0,
        )
        return {"source": "NSE_MCP_DELAYED", "data": data}

    def stock_quote(self, symbol: str) -> dict[str, Any]:
        sym = symbol.strip().upper().removeprefix("NSE:").removeprefix("BSE:")
        data = self.call_tool(NSE_CMMKT_URL, "cm_get_stock_quote", {"symbol": sym}, ttl_s=10.0)
        return {"symbol": sym, "source": "NSE_MCP_DELAYED", "data": data}

    def bulk_quote(self, symbols: list[str]) -> dict[str, Any]:
        cleaned = [s.strip().upper().removeprefix("NSE:").removeprefix("BSE:") for s in symbols if s.strip()]
        data = self.call_tool(NSE_BHAVCOPY_URL, "get_bulk_quote", {"symbols": cleaned}, ttl_s=30.0)
        return {"source": "NSE_BHAVCOPY_EOD", "data": data}

    def stock_history(self, symbol: str, *, months: int = 6, end_date: str | None = None) -> dict[str, Any]:
        sym = symbol.strip().upper().removeprefix("NSE:").removeprefix("BSE:")
        ed = end_date or date.today().isoformat()
        data = self.call_tool(
            NSE_BHAVCOPY_URL,
            "get_stock_history",
            {"symbol": sym, "months": max(1, min(60, int(months))), "endDate": ed},
            ttl_s=300.0,
        )
        return {"symbol": sym, "source": "NSE_BHAVCOPY_EOD", "data": data}

    def corporate_actions(self, symbol: str, *, from_date: str | None = None, to_date: str | None = None) -> dict[str, Any]:
        sym = symbol.strip().upper().removeprefix("NSE:").removeprefix("BSE:")
        td = to_date or date.today().isoformat()
        fd = from_date or (date.today() - timedelta(days=365)).isoformat()
        data = self.call_tool(
            NSE_BHAVCOPY_URL,
            "get_corporate_actions",
            {"symbol": sym, "fromDate": fd, "toDate": td},
            ttl_s=1800.0,
        )
        return {"symbol": sym, "source": "NSE_BHAVCOPY_EOD", "data": data}

    def top_by_volume(self, trade_date: str, *, n: int = 25, sort_by: str = "value") -> dict[str, Any]:
        data = self.call_tool(
            NSE_BHAVCOPY_URL,
            "get_top_by_volume",
            {"date": trade_date, "n": max(1, min(200, int(n))), "sortBy": sort_by},
            ttl_s=60.0,
        )
        return {"source": "NSE_BHAVCOPY_EOD", "data": data}

    def top_movers(self, trade_date: str, *, n: int = 25, direction: str = "gainers") -> dict[str, Any]:
        data = self.call_tool(
            NSE_BHAVCOPY_URL,
            "get_top_movers",
            {"date": trade_date, "n": max(1, min(200, int(n))), "direction": direction},
            ttl_s=60.0,
        )
        return {"source": "NSE_BHAVCOPY_EOD", "data": data}

    def fast_research_bundle(self, symbol: str, *, months: int = 6) -> dict[str, Any]:
        """Run 5 official NSE MCP tools in parallel and return a preliminary research dossier."""
        from backend.fast_path import deterministic_five_review

        sym = symbol.strip().upper().removeprefix("NSE:").removeprefix("BSE:")
        t0 = perf_counter()
        td = date.today().isoformat()
        fd = (date.today() - timedelta(days=365)).isoformat()

        jobs: dict[str, tuple[str, str, dict[str, Any], float]] = {
            "quote": (NSE_CMMKT_URL, "cm_get_stock_quote", {"symbol": sym}, 10.0),
            "history": (NSE_BHAVCOPY_URL, "get_stock_history", {"symbol": sym, "months": max(1, min(60, int(months))), "endDate": td}, 300.0),
            "corporate_actions": (NSE_BHAVCOPY_URL, "get_corporate_actions", {"symbol": sym, "fromDate": fd, "toDate": td}, 1800.0),
            "week_52": (NSE_BHAVCOPY_URL, "get_52_week_high_low", {"symbol": sym}, 300.0),
            "volume": (NSE_BHAVCOPY_URL, "get_volume_analysis", {"symbol": sym, "days": 20}, 300.0),
        }
        sections: dict[str, Any] = {}
        errors: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = {
                name: pool.submit(self.call_tool, url, tool, args, ttl_s=ttl)
                for name, (url, tool, args, ttl) in jobs.items()
            }
            for name, fut in futs.items():
                try:
                    sections[name] = fut.result()
                except Exception as exc:
                    sections[name] = None
                    errors[name] = str(exc)

        elapsed_ms = round((perf_counter() - t0) * 1000.0, 2)
        hist_summary = ((sections.get("history") or {}).get("summary")) or {}
        vol_data = sections.get("volume") or {}
        ret_pct = float(hist_summary.get("return_pct") or 0.0)
        rvol = float(vol_data.get("volume_ratio") or vol_data.get("relative_volume") or 0.0)
        det_ev = {
            "market": {
                "data_state": "DELAYED" if sections.get("quote") or hist_summary else "MISSING",
                "return_pct": ret_pct,
                "relative_volume": rvol,
                "volatility_pct": 2.0 if hist_summary else 0.0,
            },
            "news": {"data_state": "MISSING"},
            "fundamental": {"data_state": "MISSING"},
        }
        preview = deterministic_five_review(sym, det_ev)
        return {
            "symbol": sym,
            "source": "NSE_MCP_DELAYED+BHAVCOPY_EOD",
            "execution_authorized": False,
            "real_orders_permitted": False,
            "research_ms": elapsed_ms,
            "sections": sections,
            "errors": errors,
            "preliminary_review": preview,
        }

    def ingest_into_fast_path(
        self,
        fast_path,
        *,
        limit: int = 500,
        catalog: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fetch NSE equities in ONE MCP call, load into FastPathEngine, and return instant screen."""
        from backend.fast_path import InstrumentState

        t0 = perf_counter()
        snap = self.equity_snapshot(limit=limit)
        stocks = ((snap.get("data") or {}).get("stocks")) or []
        now = time()
        ingested = 0
        skipped = 0
        for row in stocks:
            if not isinstance(row, dict):
                skipped += 1
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            ltp = float(row.get("lastTradedPrice") or 0.0)
            if not sym or ltp <= 0.0:
                skipped += 1
                continue
            key = (catalog.get(sym) if catalog else None) or f"NSE_EQ|{sym}"
            st = fast_path.states.get(key)
            if st is None:
                st = InstrumentState(instrument_key=key, symbol=sym, segment="NSE_EQ")
                fast_path.states[key] = st
            chg = row.get("perChange")
            prev_c = float(row.get("preClosePrice") or 0.0)
            st.price = ltp
            st.ltp_paise = int(round(ltp * 100.0))
            st.prev_close = prev_c
            st.change_pct = float(chg) if isinstance(chg, (int, float)) else (
                ((ltp / prev_c - 1.0) * 100.0) if prev_c > 0 else 0.0
            )
            vol = row.get("volume")
            st.volume = int(vol) if isinstance(vol, (int, float)) else None
            st.trade_time = now
            st.received_at = now
            st.ticks += 1
            ingested += 1
        ingest_ms = round((perf_counter() - t0) * 1000.0, 2)
        screen = fast_path.screen_universe(limit=25, exchange="NSE", now=now)
        return {
            "source": "NSE_MCP_DELAYED",
            "execution_authorized": False,
            "ingested": ingested,
            "skipped": skipped,
            "ingest_ms": ingest_ms,
            "screen_ms": screen["elapsed_ms"],
            "screen": screen,
        }

    def sync_eod_bars(self, store, *, limit: int = 250, batch_size: int = 50) -> dict[str, Any]:
        """Refresh stale/missing NSE 1d bars in candle_cache_bars from free NSE MCP Bhavcopy EOD."""
        from datetime import datetime, timedelta, timezone

        ist = timezone(timedelta(hours=5, minutes=30))
        cap = max(1, min(500, int(limit)))
        step = max(1, min(50, int(batch_size)))
        t0 = perf_counter()

        with store.connect() as conn:
            rows = conn.execute(
                """
                SELECT d.instrument_key, d.symbol, MAX(b.trade_date) AS last_date
                FROM discovery_catalog d
                LEFT JOIN candle_cache_bars b
                  ON b.instrument_key = d.instrument_key AND b.interval = '1d'
                WHERE d.exchange = 'NSE' AND d.eligible = 1 AND d.active = 1
                GROUP BY d.instrument_key, d.symbol
                ORDER BY (MAX(b.trade_date) IS NOT NULL) ASC, MAX(b.trade_date) ASC, d.symbol ASC
                LIMIT ?
                """,
                (cap,),
            ).fetchall()

        targets = [(str(k), str(s).strip().upper()) for k, s, _ in rows if s]
        key_by_sym = {sym: key for key, sym in targets}
        updated_rows: list[tuple] = []
        errors: list[str] = []
        latest_date: str | None = None

        for i in range(0, len(targets), step):
            chunk_syms = [sym for _, sym in targets[i:i + step]]
            try:
                res = self.bulk_quote(chunk_syms)
            except NseMcpError as exc:
                errors.append(str(exc))
                continue
            quotes = ((res.get("data") or {}).get("quotes")) or []
            for q in quotes:
                if not isinstance(q, dict):
                    continue
                sym = str(q.get("symbol") or "").strip().upper()
                key = key_by_sym.get(sym)
                trade_date = str(q.get("date") or "").strip()
                if not key or len(trade_date) != 10:
                    continue
                try:
                    dt = datetime.fromisoformat(trade_date).replace(hour=15, minute=30, tzinfo=ist)
                    o = float(q.get("open") or 0.0)
                    h = float(q.get("high") or 0.0)
                    low = float(q.get("low") or 0.0)
                    c = float(q.get("close") or 0.0)
                    v = int(float(q.get("volume") or 0))
                except (ValueError, TypeError):
                    continue
                if o <= 0 or h <= 0 or low <= 0 or c <= 0 or h < low or v < 0:
                    continue
                updated_rows.append((key, "1d", int(dt.timestamp()), trade_date, o, h, low, c, v))
                if latest_date is None or trade_date > latest_date:
                    latest_date = trade_date

        if updated_rows:
            with store.connect() as conn:
                conn.executemany(
                    """
                    INSERT INTO candle_cache_bars
                        (instrument_key, interval, time, trade_date, open, high, low, close, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(instrument_key, interval, time) DO UPDATE SET
                        trade_date=excluded.trade_date,
                        open=excluded.open,
                        high=excluded.high,
                        low=excluded.low,
                        close=excluded.close,
                        volume=excluded.volume
                    """,
                    updated_rows,
                )
                conn.commit()

        return {
            "source": "NSE_BHAVCOPY_EOD",
            "execution_authorized": False,
            "symbols_checked": len(targets),
            "updated_bars": len(updated_rows),
            "latest_date": latest_date,
            "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
            "errors": errors,
        }
