"""E2E server: fixture market data, temp DB, deterministic in-process AI mock (no network).

Usage: python scripts/e2e_server.py --port N [--db PATH]
"""
import argparse
import json
import os
import signal
import socket
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ports = {8001, 8765, 8766, 8767}


LOCAL = {"127.0.0.1", "localhost", "::1"}


def refuse(*_args, **_kw):
    raise RuntimeError("E2E network guard: external access refused")


def guard_network():
    """Process-wide: only loopback hosts may be resolved or connected."""
    def host_of(value):
        return value.decode() if isinstance(value, bytes) else value

    real_gai = socket.getaddrinfo
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def gai(host, *a, **k):
        if host is not None and host_of(host) not in LOCAL | {""}:
            raise OSError(f"E2E network guard: refused to resolve {host!r}")
        return real_gai(host, *a, **k)

    def checked(real):
        def wrapper(self, address):
            if isinstance(address, tuple) and host_of(address[0]) not in LOCAL:
                raise OSError(f"E2E network guard: refused to connect to {address[0]!r}")
            return real(self, address)
        return wrapper
    socket.getaddrinfo = gai
    socket.socket.connect = checked(real_connect)
    socket.socket.connect_ex = checked(real_connect_ex)


def mock_handler(request):
    import httpx2
    path = request.url.path
    if path.endswith(("/models", "/tags")):
        return httpx2.Response(200, json={"data": [{"id": "mock-model"}], "models": [{"name": "mock-model", "size": 1}]})
    reply = {"choices": [{"message": {"role": "assistant", "content": "MOCK_AI_REPLY"}}],
             "message": {"content": "MOCK_AI_REPLY"}, "content": [{"type": "text", "text": "MOCK_AI_REPLY"}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 1, "input_tokens": 1, "output_tokens": 1}}
    return httpx2.Response(200, json=reply)


def seed_news(backend_app, folder):
    import re
    from email.utils import formatdate
    from time import time
    from backend import news_routes, news_sources, news_worker
    by_url = {spec.candidate_url: folder / f"{key}.xml" for key, spec in news_sources.SOURCES.items()}
    fresh_pubdate = formatdate(time() - 3600, usegmt=True)

    def download(url):  # same shape as intelligence_sources.download: url -> bytes
        path = by_url.get(url)
        if path is None or not path.exists():
            raise OSError("no news fixture for this url")
        raw = path.read_text(encoding="utf-8")
        return re.sub(r"<pubDate>[^<]+</pubDate>", f"<pubDate>{fresh_pubdate}</pubDate>", raw).encode("utf-8")
    backend_app.intelligence.fetch = download
    news_routes.download = download  # POST /api/news/sources/{key}/verify
    store = backend_app.store
    names = {"INFY": ("Infosys", "INE009A01021"), "TCS": ("Tata Consultancy Services", "INE467B01029")}
    with backend_app.market.lock:
        for symbol, (name, isin) in names.items():
            backend_app.market.catalog.setdefault(symbol, {"name": name, "isin": isin, "exchange": "NSE", "segment": "NSE_EQ"})
    for key in news_sources.SOURCES:
        if (folder / f"{key}.xml").exists():
            news_sources.set_feed(store, key, enabled=True)
            # the worker only reads VERIFIED feeds: verify against the fixture file (robots.txt: none published)
            news_sources.verify_source(store, key, news_worker.bytes_fetch(download), lambda url, headers: (404, {}, b""))
    def no_research(_store, _symbol):
        raise ValueError("AI research is disabled in the fixture harness")
    result = news_worker.run_cycle(store, backend_app.market, news_worker.bytes_fetch(download), now=int(time()), queue_research=no_research)
    print(json.dumps({"news_seed": result}), flush=True)


def seed_shortlist(backend_app, db):
    """NEXUS_SHORTLIST_FIXTURES=1: synthetic universe in the temp DB, fixture Upstox transport, mock AI at the Engine.review seam.
    Still fixture mode (no scanner/engine); only the shortlist pipeline and the research worker run. Network guard stays on."""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta
    from urllib.parse import unquote
    from backend import shortlist_fixtures as fx
    from backend.lifecycle import IST
    from backend.shortlist_config import ShortlistSettings, Window, save_settings
    from backend.upstox import MarketSettings
    n, sessions = int(os.environ.get("NEXUS_FIXTURE_SYMBOLS", 5000)), int(os.environ.get("NEXUS_FIXTURE_SESSIONS", 260))
    end = datetime.now(IST).date() - timedelta(days=1)  # last completed weekday: research needs verified completed candles
    while end.weekday() > 4:
        end -= timedelta(days=1)
    universe = fx.make_universe(n, sessions, end=end)
    store = backend_app.store
    with store.connect() as conn:
        seeded = conn.execute("SELECT COUNT(*) FROM discovery_catalog").fetchone()[0]
    if not seeded:  # a restart on the same DB keeps what the first run wrote
        fx.write_bars(store, universe)
        with store.connect() as conn:
            conn.executemany("INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)",
                             [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", end.isoformat()) for k, i in universe.instruments.items()])
            conn.commit()
        # Windows spanning the whole day (and weekday quotas on weekends) so Stage 3/4 publish all horizons whenever the spec runs (the real windows/quotas are covered by unit tests).
        save_settings(store, ShortlistSettings(
            chunk_size=int(os.environ.get("NEXUS_FIXTURE_CHUNK", 250)),
            windows={"pre_market": Window(start="00:00", end="00:00"), "market": Window(start="00:01", end="23:58"),
                     "after_market": Window(start="16:00", end="20:00"), "overnight": Window(start="23:59", end="08:00"),
                     "weekend_holiday": Window(start="00:00", end="23:59")},
            weekend_quota=ShortlistSettings().horizon_quota))
    market = backend_app.market
    inner_fetch = fx.fixture_fetch(universe, latency_ms=float(os.environ.get("NEXUS_FIXTURE_UPSTOX_LATENCY_MS", 0)))
    names = {"nifty 50": "NIFTY 50", "sensex": "SENSEX"}

    def fetch(url, params=None, token=None, **kw):  # the stock fixture has no index candles; research reads them
        path = unquote(url.split("://", 1)[-1].partition("/")[2])
        parts = path.split("/")
        if "_INDEX|" in path and len(parts) >= 7 and parts[1] == "historical-candle":
            name = names.get(parts[2].partition("|")[2].lower())
            rows = [[f"{b['date']}T00:00:00+05:30", b["open"], b["high"], b["low"], b["close"], b["volume"]]
                    for b in universe.benchmarks.get(name, []) if parts[6] <= b["date"] <= parts[5]]
            return inner_fetch.ok({"candles": rows[::-1]})
        return inner_fetch(url, params, token, **kw)
    fetch.calls = inner_fetch.calls
    market.fetch = fetch
    market.secrets = fx.FixtureTokenStore()

    async def idle_socket(*_a, **_k):  # a websocket that never delivers a frame
        await asyncio.Event().wait()
    market.socket = idle_socket
    backend_app.shortlist.market_settings = lambda _store: MarketSettings(enabled=True)
    backend_app.shortlist.poll_s = float(os.environ.get("NEXUS_FIXTURE_POLL_S", 4))
    reviewer = fx.MockReviewer(float(os.environ.get("NEXUS_FIXTURE_AI_LATENCY_MS", 300)) / 1000, local=False)
    backend_app.engine.review = reviewer.review
    inner = backend_app.app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):  # fixture mode skips the research worker; the shortlist needs it for Stage 4
        async with inner(app):
            stop = asyncio.Event()
            backend_app.research.wake = asyncio.Event()
            tasks = [asyncio.create_task(backend_app.research.worker(store, stop)),
                     asyncio.create_task(backend_app.research.reopen_worker(store, stop))]
            try:
                yield
            finally:
                stop.set()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    backend_app.app.router.lifespan_context = lifespan
    print(json.dumps({"shortlist_fixtures": {"symbols": n, "sessions": sessions}}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db")
    args = parser.parse_args()
    if args.port in ports:
        sys.exit(f"port {args.port} is reserved")
    db = args.db or str(Path(tempfile.mkdtemp(prefix="nexus-e2e-")) / "paper.db")
    tmp = Path(tempfile.gettempdir()).resolve()
    if tmp not in Path(db).resolve().parents:  # temp-root rule, checked before the app is imported
        sys.exit(f"refusing a database outside the temp dir ({tmp}): {db}")
    # Credential isolation: the backend resolves %LOCALAPPDATA%\NexusPro\*.dpapi, so redirect it into the temp dir.
    home = Path(db).resolve().parent / "e2e-appdata"
    secrets = home / "NexusPro"
    if secrets.exists() and any(secrets.glob("*.dpapi")):
        sys.exit(f"credential file already present in {secrets}; refusing to start")
    home.mkdir(parents=True, exist_ok=True)
    os.environ["LOCALAPPDATA"] = os.environ["APPDATA"] = str(home)
    guard_network()
    os.environ["NEXUS_DATABASE_PATH"] = db
    os.environ["NEXUS_MARKET_MODE"] = "fixture"
    import httpx2
    import uvicorn
    from backend import app as backend_app
    # AI mock: every provider call goes through this in-process transport; credentials are never read.
    backend_app.providers.transport = httpx2.MockTransport(mock_handler)
    backend_app.providers.headers = lambda name: {}
    # Any other outbound path (public news feeds, Upstox REST/websocket) must fail, not reach the network.
    backend_app.intelligence.fetch = refuse
    backend_app.market.fetch = refuse
    backend_app.market.socket = refuse
    if os.environ.get("NEXUS_DEMO_SEED") == "1":  # opt-in, temp DB only (demo_seed refuses anything else); rows are tagged DEMO_SIMULATED
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import demo_seed
        print(json.dumps({"demo_seed": demo_seed.seed(db)}), flush=True)
        with backend_app.market.lock:  # sector labels for the Guardian/Radar in fixture mode
            for symbol, (name, sector, *_rest) in demo_seed.UNIVERSE.items():
                backend_app.market.catalog.setdefault(symbol, {"instrument_key": demo_seed.KEY + symbol, "name": name, "sector": sector, "segment": "DEMO_EQ"})  # own segment: an NSE catalog refresh keeps these rows
    if os.environ.get("NEXUS_NEWS_FIXTURES") == "1":  # opt-in: feeds served from tests/fixtures/news/e2e, one worker cycle seeded, still no network
        seed_news(backend_app, Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "news" / "e2e")
    server = uvicorn.Server(uvicorn.Config(backend_app.app, host="127.0.0.1", port=args.port, log_level="warning", access_log=False))
    if os.environ.get("NEXUS_SHORTLIST_FIXTURES") == "1":  # opt-in: synthetic 5000-symbol universe, still no network
        seed_shortlist(backend_app, db)
        # Graceful stop for the restart spec (taskkill would look like a crash, not APP_CLOSED). Loopback only, fixture server only.
        from fastapi import HTTPException, Request

        async def shutdown(request: Request):
            if request.client.host not in LOCAL:
                raise HTTPException(403)
            server.should_exit = True
            return {"stopping": True}
        backend_app.app.add_api_route("/__e2e/shutdown", shutdown, methods=["POST"], include_in_schema=False)
        backend_app.app.router.routes.insert(0, backend_app.app.router.routes.pop())
    server.install_signal_handlers = lambda: None
    stop = lambda *_: setattr(server, "should_exit", True)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    print(json.dumps({"db": db, "port": args.port, "localappdata": os.environ["LOCALAPPDATA"]}), flush=True)
    server.run()


if __name__ == "__main__":
    main()
