import asyncio
import gzip
import json
import socket
import time
from datetime import date

import pytest

from backend import shortlist_fixtures as fx
from backend.core import Store
from backend.upstox import ASSET_ROOT, MarketError, MarketSettings, UpstoxMarket

END = date(2026, 12, 11)


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    real = socket.socket.connect

    def refuse(self, address, *a, **k):
        if address[0] not in ("127.0.0.1", "::1"):  # asyncio's self-pipe is loopback; anything else is network
            raise AssertionError("network used")
        return real(self, address, *a, **k)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def test_universe_deterministic_and_shaped():
    a, b = fx.make_universe(400, 60, end=END), fx.make_universe(400, 60, end=END)
    assert list(a.instruments) == list(b.instruments) and a.bars == b.bars
    nse = sum(i["exchange"] == "NSE" for i in a.instruments.values()) / 400
    assert 0.40 <= nse <= 0.50
    isins = [i["isin"] for i in a.instruments.values()]
    assert len(isins) - len(set(isins)) > 0
    assert set(a.benchmarks) == {"NIFTY 50", "SENSEX"} and len(a.benchmarks["NIFTY 50"]) == 60
    assert any("illiquid" in t for t in a.traits.values())


def test_write_bars_counts(tmp_path):
    u = fx.make_universe(300, 200, end=END)
    store = Store(str(tmp_path / "t.db"))
    counts = fx.write_bars(store, u)
    with store.connect() as c:
        for ex in ("NSE", "BSE"):
            assert c.execute("SELECT count(*) FROM exchange_archive_files WHERE exchange=?", (ex,)).fetchone()[0] == 160
        assert c.execute("SELECT count(*) FROM candle_cache_bars").fetchone()[0] == counts["cache_bars"] > 0
        assert c.execute("SELECT count(*) FROM exchange_archive_bars").fetchone()[0] == counts["archive_bars"]
        assert c.execute("SELECT count(*) FROM candle_cache_ranges").fetchone()[0] == counts["cache_ranges"] > 0


def test_fetch_quotes_batch_limit():
    u = fx.make_universe(600, 20, end=END)
    f = fx.fixture_fetch(u)
    keys = list(u.instruments)
    url = "https://api.upstox.com/v3/market-quote/quotes"
    with pytest.raises(MarketError):
        f(url, {"instrument_key": ",".join(keys[:501])})
    data = json.loads(f(url, {"instrument_key": ",".join(keys[:500])}))["data"]
    assert len(data) == 500 and all("ohlc" in r for r in data.values())


def test_fetch_through_real_upstoxmarket_limiter():
    u = fx.make_universe(50, 20, end=END)
    m = UpstoxMarket(fetch=fx.fixture_fetch(u), token_store=fx.FixtureTokenStore())
    s = MarketSettings(enabled=True)
    key = next(iter(u.instruments))
    assert len(m.master("NSE")) > 0
    with pytest.raises(MarketError) as e:
        for _ in range(41):
            m.get(s, "/v3/market-quote/quotes", {"instrument_key": key})
    assert e.value.status == 429
    assert m.fetch.calls[-1][0].endswith("/quotes")


def test_candles_and_timings():
    u = fx.make_universe(30, 30, end=END)
    f = fx.fixture_fetch(u)
    key = next(iter(u.instruments))
    d0, d1 = u.sessions[5], u.sessions[9]
    body = json.loads(f(f"https://api.upstox.com/v3/historical-candle/{key.replace('|', '%7C')}/days/1/{d1}/{d0}"))["data"]
    assert 1 <= len(body["candles"]) <= 5
    assert json.loads(f("https://api.upstox.com/v2/market/timings/2026-12-12"))["data"] == []
    assert gzip.decompress(f(ASSET_ROOT + "NSE.json.gz"))


def test_fail_after_raises_429():
    f = fx.fixture_fetch(fx.make_universe(10, 5, end=END), fail_after=2)
    url = "https://api.upstox.com/v2/market/holidays"
    f(url), f(url)
    with pytest.raises(MarketError) as e:
        f(url)
    assert e.value.status == 429


def test_mock_reviewer_local_serializes():
    async def run(local):
        r = fx.MockReviewer(0.05, local=local)
        t = time.monotonic()
        out = await asyncio.gather(*[r.review(None, "News", "p", {"symbol": "X", "evidence": {"news": {}}}, 5) for _ in range(5)])
        assert out[0][0].decision == "APPROVE" and out[0][2] is None
        return time.monotonic() - t
    assert asyncio.run(run(True)) >= 0.25
    assert asyncio.run(run(False)) < 0.15
