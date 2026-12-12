"""Synthetic full-market fixtures for proactive shortlisting. No network, no real data."""
import asyncio
import gzip
import json
import math
import random
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from backend.lifecycle import IST
from backend.upstox import ASSET_ROOT, QUOTE_BATCH_LIMIT, MarketError

API = "https://api.upstox.com"


@dataclass
class SyntheticUniverse:
    instruments: dict[str, dict]
    sessions: list[str]
    benchmarks: dict[str, list[dict]]
    # ponytail: bars are (open, high, low, close, volume) tuples keyed by instrument_key -> {session: tuple}
    bars: dict[str, dict[str, tuple]] = field(default_factory=dict, repr=False)
    traits: dict[str, set] = field(default_factory=dict)  # illiquid | suspended | corporate_action


def _sessions(end: date, n: int) -> list[str]:
    days, day = [], end
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    return days[::-1]


def _walk(rng, n, start, sigma, regime):
    """Geometric random walk with a slowly switching drift regime; returns closes."""
    closes, price, drift = [], start, rng.gauss(0, 0.0005)
    for i in range(n):
        if i % regime == 0:
            drift = rng.gauss(0.0003, 0.0012)
        price *= math.exp(drift + sigma * rng.gauss(0, 1))
        closes.append(max(price, 0.5))
    return closes


def make_universe(n: int = 5000, sessions: int = 260, *, seed: int = 7, end: date) -> SyntheticUniverse:
    rng = random.Random(seed)
    days = _sessions(end, sessions)
    nse_n = round(n * 0.45)
    pairs = min(int(n * 0.075), nse_n, n - nse_n)  # 2*pairs ~= 15% of listings share an ISIN
    listings = [("NSE", i) for i in range(nse_n)] + [("BSE", i) for i in range(n - nse_n)]
    instruments, bars, traits = {}, {}, {}
    uni = SyntheticUniverse(instruments, days, {}, bars, traits)
    for idx in range(n):
        exchange, i = listings[idx]
        paired_bse = exchange == "BSE" and i < pairs
        # a paired BSE listing reuses the NSE sibling's issuer; prices are derived below
        name_id = i if paired_bse else idx
        isin = f"INE{name_id:09d}"
        symbol = f"SYN{name_id:04d}"
        key = f"{exchange}_EQ|{isin}"
        instruments[key] = {"instrument_key": key, "isin": isin, "exchange": exchange,
                            "symbol": symbol if exchange == "NSE" else "BSE:" + symbol,
                            "name": f"Synthetic Company {name_id:04d}", "segment": exchange + "_EQ"}
        flags = traits.setdefault(key, set())
        if paired_bse:
            nse_bars = bars[f"NSE_EQ|{isin}"]
            bars[key] = {d: (o, h, l, c, max(1, int(v * 0.2))) for d, (o, h, l, c, v) in nse_bars.items()}
            traits[key] = set(traits[f"NSE_EQ|{isin}"])
            continue
        illiquid = rng.random() < 0.03
        turnover = rng.uniform(5e4, 5e5) if illiquid else math.exp(rng.gauss(math.log(2e7), 1.8))
        if illiquid:
            flags.add("illiquid")
        closes = _walk(rng, len(days), math.exp(rng.gauss(math.log(400), 1.1)), rng.uniform(0.008, 0.03), rng.randint(15, 60))
        if rng.random() < 0.01:
            flags.add("corporate_action")
            cut, factor = rng.randint(len(days) // 4, 3 * len(days) // 4), rng.choice((0.5, 2.0))
            closes = [c * (factor if j >= cut else 1) for j, c in enumerate(closes)]
        skipped = set()
        if rng.random() < 0.02:
            flags.add("suspended")
            span = max(1, min(rng.randint(10, 30), len(days) // 4))
            first = rng.randint(len(days) // 5, max(len(days) // 5, len(days) - span - 1))
            skipped = set(range(first, first + span))
        series, prior = {}, closes[0]
        for j, (d, c) in enumerate(zip(days, closes)):
            if j in skipped:
                continue
            o = prior * (1 + rng.gauss(0, 0.004))
            hi = max(o, c) * (1 + abs(rng.gauss(0, 0.006)))
            lo = min(o, c) * (1 - abs(rng.gauss(0, 0.006)))
            series[d] = (round(o, 2), round(hi, 2), round(lo, 2), round(c, 2),
                         max(1, int(turnover * math.exp(rng.gauss(0, 0.4)) / c)))
            prior = c
        bars[key] = series
    for name, start in (("NIFTY 50", 22000.0), ("SENSEX", 72000.0)):
        closes = _walk(rng, len(days), start, 0.007, 40)
        uni.benchmarks[name] = [{"date": d, "open": round(c, 2), "high": round(c * 1.004, 2),
                                 "low": round(c * 0.996, 2), "close": round(c, 2), "volume": 0}
                                for d, c in zip(days, closes)]
    return uni


def write_bars(store, universe: SyntheticUniverse, *, archive_sessions: int = 160) -> dict:
    from backend.candle_cache import SCHEMA as CACHE_SCHEMA
    from backend.exchange_archive import SCHEMA as ARCHIVE_SCHEMA
    archive_days = set(universe.sessions[-archive_sessions:])
    arch, cache, meta, ranges = {}, [], [], []
    for key, series in universe.bars.items():
        ins = universe.instruments[key]
        old = []
        for d, (o, h, l, c, v) in series.items():
            if d in archive_days:
                ex = ins["exchange"]
                arch.setdefault((ex, d), []).append((key, ins["symbol"], o, h, l, c, v))
            else:
                ts = int(datetime.fromisoformat(d).replace(tzinfo=IST).timestamp())
                old.append(d)
                cache.append((key, "1d", ts, d, o, h, l, c, v))
        if old:
            ranges.append((key, "1d", min(old), max(old)))
            meta.append((key, "1d", max(old), len(old), datetime.now(IST).isoformat(), "fixture"))
    # prior close = previous bar's close of the same instrument (breaks at suspensions are fine)
    prev = {}
    for key, series in universe.bars.items():
        last = None
        for d in sorted(series):
            prev[key, d] = series[d][3] if last is None else last
            last = series[d][3]
    now = int(time.time())
    with store.connect() as conn:
        conn.executescript(CACHE_SCHEMA + ARCHIVE_SCHEMA)
        conn.execute("BEGIN")
        for (ex, d), rows in arch.items():
            conn.execute("INSERT OR REPLACE INTO exchange_archive_files VALUES (?,?,?,?,?)", (ex, d, "fixture", now, len(rows)))
            conn.executemany("INSERT OR REPLACE INTO exchange_archive_bars VALUES (?,?,?,?,?,?,?,?,?,?)",
                             [(ex, d, k, s, o, h, l, c, prev[k, d], v) for k, s, o, h, l, c, v in rows])
        conn.executemany("INSERT OR REPLACE INTO candle_cache_bars VALUES (?,?,?,?,?,?,?,?,?)", cache)
        conn.executemany("INSERT OR REPLACE INTO candle_cache_ranges VALUES (?,?,?,?)", ranges)
        conn.executemany("INSERT OR REPLACE INTO candle_cache_meta VALUES (?,?,?,?,?,?)", meta)
        conn.commit()
    return {"archive_files": len(arch), "archive_bars": sum(map(len, arch.values())),
            "cache_bars": len(cache), "cache_ranges": len(ranges)}


class _FakePath:
    def is_file(self):
        return True

    def stat(self):
        return SimpleNamespace(st_mtime_ns=0)


class FixtureTokenStore:
    """What UpstoxMarket reads from a token store: .path.is_file()/.stat() and .load()."""
    path = _FakePath()

    def load(self):
        return "fixture-token"

    def save(self, token):
        pass


def _ms(day: str, hh: int, mm: int) -> int:
    return int(datetime.fromisoformat(day).replace(hour=hh, minute=mm, tzinfo=IST).timestamp() * 1000)


class FixtureFetch:
    def __init__(self, universe, latency_ms, fail_after, fail_status):
        self.universe, self.latency_ms = universe, latency_ms
        self.fail_after, self.fail_status = fail_after, fail_status
        self.calls: list[tuple[str, dict]] = []
        self.by_exchange = {ex: [i for i in universe.instruments.values() if i["exchange"] == ex] for ex in ("NSE", "BSE")}

    def __call__(self, url, params=None, token=None, limit=16_000_000, **_):
        params = dict(params or {})
        self.calls.append((url, params))
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise MarketError("Fixture rate limit", self.fail_status)
        if self.latency_ms:
            time.sleep(self.latency_ms / 1000)
        if url.startswith(ASSET_ROOT):
            return self.master(url[len(ASSET_ROOT):])
        path = urlsplit(url).path
        if path == "/v3/market-quote/quotes":
            return self.ok(self.quotes(params))
        if path.startswith("/v3/historical-candle/"):
            return self.ok(self.candles(path))
        if path.startswith("/v2/market/timings/"):
            day = path.rsplit("/", 1)[1]
            open_ = date.fromisoformat(day).weekday() < 5
            return self.ok([{"exchange": ex, "start_time": _ms(day, 9, 15), "end_time": _ms(day, 15, 30)}
                            for ex in ("NSE", "BSE")] if open_ else [])
        if path == "/v2/market/holidays":
            return self.ok([])
        raise MarketError("Fixture has no such endpoint", 404)

    @staticmethod
    def ok(data):
        return json.dumps({"status": "success", "data": data}).encode()

    def master(self, name):
        exchange = name.removesuffix(".json.gz")
        if exchange == "suspended-instrument":
            rows = []
        else:
            rows = [{"instrument_key": i["instrument_key"], "trading_symbol": i["symbol"].removeprefix("BSE:"),
                     "name": i["name"], "segment": i["segment"], "instrument_type": "EQ" if exchange == "NSE" else "A",
                     "isin": i["isin"], "lot_size": 1, "exchange_token": str(n), "exchange": exchange}
                    for n, i in enumerate(self.by_exchange.get(exchange, []))]
        return gzip.compress(json.dumps(rows).encode())

    def quotes(self, params):
        keys = [k for k in str(params.get("instrument_key", "")).split(",") if k]
        if len(keys) > QUOTE_BATCH_LIMIT:
            raise MarketError("Too many instrument keys", 400)
        last_day = self.universe.sessions[-1]
        stamp = _ms(last_day, 15, 29)
        out = {}
        for key in keys:
            series = self.universe.bars.get(key)
            if not series:
                continue
            days = sorted(series)
            o, h, l, c, v = series[days[-1]]
            prev = series[days[-2]][3] if len(days) > 1 else o
            ins = self.universe.instruments[key]
            out[f"{ins['exchange']}_EQ:{ins['symbol'].removeprefix('BSE:')}"] = {
                "instrument_token": key, "last_price": c, "prev_close_price": prev, "volume": v,
                "ohlc": {"open": o, "high": h, "low": l, "close": c},
                "depth": {"buy": [{"price": round(c * 0.9995, 2), "quantity": 100, "orders": 1}],
                          "sell": [{"price": round(c * 1.0005, 2), "quantity": 100, "orders": 1}]},
                "lower_circuit_limit": round(prev * 0.8, 2), "upper_circuit_limit": round(prev * 1.2, 2),
                "last_trade_time": str(stamp), "timestamp": str(stamp)}
        return out

    def candles(self, path):
        parts = unquote(path).split("/")  # '', v3, historical-candle, key, unit, step, to, from
        if parts[3] == "intraday" or len(parts) < 8:
            return {"candles": []}
        key, to, since = parts[3], parts[6], parts[7]
        rows = [[f"{d}T00:00:00+05:30", o, h, l, c, v] for d, (o, h, l, c, v) in self.universe.bars.get(key, {}).items()
                if since <= d <= to]
        return {"candles": rows[::-1]}


def fixture_fetch(universe, *, latency_ms: float = 0, fail_after: int | None = None, fail_status: int = 429) -> FixtureFetch:
    return FixtureFetch(universe, latency_ms, fail_after, fail_status)


class MockReviewer:
    """Engine.review-compatible stand-in; local=True serializes calls like ai_router local_gate."""

    def __init__(self, latency_s: float, *, local: bool, decisions: dict[str, str] | None = None):
        self.latency_s, self.local, self.decisions = latency_s, local, decisions or {}
        self.gate = asyncio.Lock()
        self.calls = 0

    async def review(self, store, role, provider, evidence, timeout, model=None, session_id=None, work=None, research_id=None):
        from backend.engine import Review
        started = time.monotonic()
        if self.local:
            async with self.gate:
                await asyncio.sleep(self.latency_s)
        else:
            await asyncio.sleep(self.latency_s)
        self.calls += 1
        symbol = evidence.get("symbol", "")
        cite = next(iter(evidence.get("evidence") or {}), "mock")
        review = Review(decision=self.decisions.get(symbol, "APPROVE"), evidence=[cite],
                        rationale="Mock review.", limitations="Synthetic fixture.", objections=[])
        return review, round((time.monotonic() - started) * 1000), None
