import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from time import perf_counter, sleep, time

import pytest

from backend.ai_providers import ProviderConfig, ProviderError, Providers
from backend.candle_cache import stats
from tests.gate_helpers import seed_pass
from backend.core import Store, execute
from backend.cash_equity_costs import EquityInstrument
from backend.discovery_policy import coverage, primary_listings
from backend.lifecycle import (IST, SessionSettings, active_session, authorize, claim, enqueue, entry_cutoff, expire_claim,
                               guard_order_window, held_ai_calls, liquidation_cutoff)
from backend.market_intelligence import MarketDiscovery
from backend.upstox import MarketSettings, UpstoxMarket
from backend.upstox_wire import FeedResponse


class QuoteFixture:
    def __init__(self, count):
        self.listings = {f"EQ{i}": {"instrument_key": f"NSE_EQ|INE{i:09d}"} for i in range(count)}
        self.calls = []
        self.lock = threading.Lock()
        self.active = self.peak = 0

    def instrument_catalog(self, settings, *, all_exchanges):
        return self.listings

    def get(self, settings, path, params):
        assert path == "/v3/market-quote/quotes"
        keys = params["instrument_key"].split(",")
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.calls.append(keys)
        sleep(.015)
        try:
            return {key: self.record(key) for key in keys}
        finally:
            with self.lock:
                self.active -= 1

    @staticmethod
    def record(key, trade_offset=0, volume=10_000):
        return {"instrument_token": key, "last_price": 100, "last_trade_time": int((time() + trade_offset) * 1000),
                "prev_close_price": 98, "volume": volume, "lower_circuit_limit": 90, "upper_circuit_limit": 120,
                "depth": {"buy": [{"price": 99.95, "quantity": 300}], "sell": [{"price": 100, "quantity": 300}]}}


def test_parallel_catalogue_fixture_fetches_8872_once_and_notifies_before_completion(tmp_path):
    store = Store(tmp_path / "scan.db")
    market = QuoteFixture(8872)
    discovery = MarketDiscovery(market)

    async def scan():
        settings = MarketSettings(scan_batch_size=500)
        started = perf_counter()
        wave = asyncio.create_task(discovery.perform(store, None, settings, parallel=3))
        await asyncio.wait_for(discovery.batch_ready.wait(), timeout=3)
        assert discovery.revision == 1 and not wave.done()
        print(f"first_committed_batch_ms={(perf_counter()-started)*1000:.2f}")
        await wave
        for _ in range(5):
            await discovery.perform(store, None, settings, parallel=3)
        print(f"full_fixture_ms={(perf_counter()-started)*1000:.2f}")

    asyncio.run(scan())
    assert len(market.calls) == 18 and market.peak == 3
    assert len({key for batch in market.calls for key in batch}) == sum(map(len, market.calls)) == 8872
    assert max(map(len, market.calls)) == 500


def test_snapshot_reconciles_and_cannot_overwrite_newer_trade(tmp_path):
    store = Store(tmp_path / "freshness.db")
    market = UpstoxMarket()
    fixture = QuoteFixture(5)
    market.segments = {"NSE_EQ": "NORMAL_OPEN", "BSE_EQ": "NORMAL_OPEN"}
    market.instrument_catalog = fixture.instrument_catalog
    stale = fixture.listings['EQ0']['instrument_key']
    illiquid = fixture.listings['EQ1']['instrument_key']
    missing = fixture.listings['EQ2']['instrument_key']
    zero_volume = fixture.listings['EQ3']['instrument_key']
    market.get = lambda *_args: {key: fixture.record(key, -120 if key == illiquid else 0, 0 if key == zero_volume else 10_000)
                                 for key in (item['instrument_key'] for item in fixture.listings.values()) if key != missing}
    discovery = MarketDiscovery(market)
    settings = MarketSettings()
    asyncio.run(discovery.perform(store, None, settings))
    with store.connect() as conn:
        prior = conn.execute("SELECT quote FROM discovery_visits WHERE instrument_key=?", (stale,)).fetchone()[0]
    original = market.get
    market.get = lambda *_args: {**original(), stale: fixture.record(stale, -10)}
    asyncio.run(discovery.perform(store, None, settings))
    with store.connect() as conn:
        assert conn.execute("SELECT quote FROM discovery_visits WHERE instrument_key=?", (stale,)).fetchone()[0] == prior
        conn.execute("UPDATE discovery_visits SET quote=json_set(quote,'$.fetched_at',unixepoch()-120) WHERE instrument_key=?", (stale,))
        data = coverage(conn, market)
    assert data["unique_listings_attempted"] == 5 and data["quotes_fetched_ok"] == 3
    assert (data["quotes_fresh_active"], data["quotes_illiquid_no_recent_trade"], data["quotes_feed_stale"], data["quotes_unavailable"]) == (1, 2, 1, 1)
    assert data["unavailable_reasons"] == {"API_QUOTE_MISSING": 1}
    assert data["session_phase"] == "SESSION_IDLE"
    bse_key = fixture.listings['EQ0']['instrument_key'].replace('NSE_', 'BSE_')
    listings = {**fixture.listings, "BSE:EQ0": {"instrument_key": bse_key}}
    assert bse_key not in primary_listings(listings)
    assert primary_listings(listings, "BSE") == {bse_key}


def test_tier_delta_and_full_proto_preserve_depth_and_ignore_bad_frames():
    market = UpstoxMarket()
    reverse = {"NSE_EQ|A": "A", "BSE_EQ|B": "B"}
    settings = MarketSettings(full_depth_limit=1)
    market.priority = ("A",)
    modes = market.subscription_modes(reverse, settings)
    assert modes == {"NSE_EQ|A": "full", "BSE_EQ|B": "ltpc"}
    market.priority = ("B",)
    market.keys = lambda _settings: {symbol: key for key, symbol in reverse.items()}
    commands = []

    class Stream:
        async def send(self, data):
            commands.append(json.loads(data))

    frame = FeedResponse(current_ts=int(time() * 1000))
    feed = frame.feeds["BSE_EQ|B"].full_feed.market
    feed.ltpc.ltp, feed.ltpc.ltt, feed.ltpc.cp = 100, frame.current_ts, 99
    feed.volume = 10_000
    feed.market_level.levels.add(bid_p=99.9, bid_q=125, ask_p=100, ask_q=150)

    async def frames():
        yield b"\xff"
        yield frame.SerializeToString()
        yield frame.SerializeToString()

    async def run():
        market.subscription_updates.set()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(market.rotate_socket(Stream(), reverse, settings, modes), timeout=.1)
        await market.read_socket(frames(), reverse)

    asyncio.run(run())
    assert [(command["method"], command["data"]["mode"]) for command in commands] == [("change_mode", "full"), ("change_mode", "ltpc")]
    assert market.quotes["B"]["depth"] == ((99.9, 125, 100.0, 150),)
    assert (market.tick_count, market.duplicates, market.invalid_frames) == (1, 1, 1)


def test_completed_window_is_reused_even_when_intraday_tail_is_fetched(tmp_path, monkeypatch):
    store = Store(tmp_path / "candle.db")
    market = UpstoxMarket()
    market.symbol_key = lambda *_: "NSE_EQ|INE000000001"
    today = date(2026, 12, 7)
    previous = today - timedelta(days=3)
    monkeypatch.setattr("backend.upstox.market_day", lambda: today)
    calls = []

    def candles(_settings, path):
        calls.append(path)
        day = today if "/intraday/" in path else previous
        return {"candles": [[day.isoformat() + "T09:15:00+05:30", 100, 105, 98, 102, 10000, 0]]}

    market.get = candles
    settings = MarketSettings(enabled=True)
    assert len(market.candles(settings, "ABC", "5m", previous, today, store=store)) == 2
    market.candle_cache.clear()
    assert len(market.candles(settings, "ABC", "minutes/5", previous, today, store=store)) == 2
    assert len(calls) == 3 and "/intraday/" in calls[-1]
    assert stats(store)["cache_hit_rate_pct"] == 50.0


def test_budget_group_one_wins_and_31st_request_remains_blocked(tmp_path):
    store = Store(tmp_path / "budget.db")
    session_id = authorize(store, SessionSettings(ai_calls=30), int(time()) + 7200)
    session = active_session(store)
    providers = Providers()
    config = ProviderConfig()
    for _ in range(23):
        providers.reserve_session(store, session_id, "Momentum", "ABC", "ollama", config, 10, 10)
    for symbol in ("ABC", "DEF"):
        enqueue(store, session, {"symbol": symbol, "price": 100})
    with ThreadPoolExecutor(max_workers=2) as executor:
        jobs = [executor.submit(claim, store, session_id, ai_slots=7) for _ in range(2)]
        claimed = [job.result() for job in jobs]
    winner = next(task for task in claimed if task)
    assert sum(task is not None for task in claimed) == 1
    with store.connect() as conn:
        assert held_ai_calls(conn, session_id, int(time())) == 7
        assert conn.execute("SELECT COUNT(*) FROM opportunity_records WHERE reason='BUDGET_EXHAUSTED'").fetchone()[0] == 1
    with pytest.raises(ProviderError, match="budget exceeded"):
        providers.reserve_session(store, session_id, "News", "OTHER", "ollama", config, 10, 10)
    for _ in range(7):
        providers.reserve_session(store, session_id, "News", winner["symbol"], "ollama", config, 10, 10, work=winner["id"])
    with pytest.raises(ProviderError):
        providers.reserve_session(store, session_id, "News", winner["symbol"], "ollama", config, 10, 10, work=winner["id"])
    expire_claim(store, winner, "fixture cancellation")
    with store.connect() as conn:
        assert held_ai_calls(conn, session_id, int(time())) == 0
        assert conn.execute("SELECT COUNT(*) FROM ai_requests").fetchone()[0] == 30
    assert not store.orders()


def test_intraday_entry_and_squareoff_are_distinct_ist_windows(tmp_path):
    store = Store(tmp_path / "session.db")
    day = (2026, 12, 7)
    stamp = lambda hour, minute: int(datetime(*day, hour, minute, tzinfo=IST).timestamp())
    config = SessionSettings(mode="paper", duration="market_close", end_policy="close_intraday", strict_cash_hours=True,
                             intraday_entry_end="14:55", intraday_square_off="15:19")
    identifier = authorize(store, config, stamp(15, 30), now=stamp(9, 16))
    row = active_session(store)
    assert entry_cutoff(row) == stamp(14, 55)
    assert liquidation_cutoff(row) == stamp(15, 19)
    assert guard_order_window(row, identifier, "ABC", stamp(9, 19)).mode == "paper"
    with pytest.raises(ValueError, match="expired"):
        guard_order_window(row, identifier, "ABC", stamp(15, 0))


def test_ask_depth_and_net_cost_gate_precede_atomic_protection(tmp_path):
    store = Store(tmp_path / "depth.db")
    now = time()
    session = authorize(store, SessionSettings(mode="paper", end_policy="close_intraday"), int(now) + 3600)
    instrument = EquityInstrument(exchange="NSE", isin="INE009A01021")
    book = {"ask_paise": 10_000, "ask_quantity": 3, "fetched_at": now, "spread_bps": 5}
    options = dict(session_id=session, sizing_volume=300_000, execution_book=book, instrument=instrument, quote_observed_at=now)
    with pytest.raises(ValueError, match="Net reward-to-risk"):
        execute(store, "ABC", "BUY", None, 100.10, issuer="INE000TEST01", managed=(98.10, 102.10), **options)
    assert not store.orders()
    seed_pass(store, "ABC", "abc-1")  # seed: test bypasses engine evaluation
    fill = execute(store, "ABC", "BUY", None, 100.10, "abc-1", issuer="INE000TEST01", managed=(98.10, 104.10), **options)
    assert fill["quantity"] == 3 and fill["price"] == 100.10
    assert fill["sizing"]["net_reward_risk"] >= 1.5
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM managed_positions WHERE symbol='ABC'").fetchone()[0] == 1


def test_verified_calendar_skips_weekend_keeps_special_session_and_old_year(tmp_path):
    store = Store(tmp_path / "calendar.db")
    market = UpstoxMarket()
    year = date.today().year
    saturday = date(year, 1, 1) + timedelta(days=(5 - date(year, 1, 1).weekday()) % 7)
    sunday = saturday + timedelta(days=1)
    monday = saturday + timedelta(days=2)
    market.get = lambda *_: [{"date": saturday.isoformat(), "closed_exchanges": ["BSE"], "open_exchanges": [{"exchange": "NSE"}]},
                             {"date": monday.isoformat(), "closed_exchanges": ["NSE", "BSE"], "open_exchanges": []}]
    market.refresh_calendar(store, MarketSettings())
    assert market.trading_dates("NSE_EQ|ABC", saturday, monday) == [saturday]
    assert market.trading_dates("BSE_EQ|ABC", saturday, monday) == []
    unknown = date(year - 1, 12, 31)
    assert market.trading_dates("NSE_EQ|ABC", unknown, unknown) == [unknown]
    assert sunday not in market.trading_dates("NSE_EQ|ABC", saturday, monday)
