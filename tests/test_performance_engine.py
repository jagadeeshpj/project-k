import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, timedelta
from io import BytesIO
import json
from time import time
from threading import Event
from zipfile import ZipFile

import pytest

from backend import research
from backend.core import Store
from backend.exchange_archive import archived_screen, import_report
from backend.lifecycle import IST
from backend.research_state import ResearchSettings, begin, control, recover_research
from backend.upstox import MarketSettings, UpstoxMarket
from backend.upstox_wire import FeedResponse


KEY = "NSE_EQ|INE009A01021"
HEADER = "TradDt,Sgmt,Src,FinInstrmTp,ISIN,TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,PrvsClsgPric,TtlTradgVol"


def report(day, close=101, previous=100, exchange="NSE"):
    series = "EQ" if exchange == "NSE" else "A"
    return f"{HEADER}\n{day},CM,{exchange},STK,INE009A01021,INFY,{series},{close},{close+1},{close-1},{close},{previous},10000\n".encode()


def test_exchange_file_idempotency_and_future_rejection(tmp_path):
    store = Store(tmp_path / "market.sqlite")
    stamp = date.today() - timedelta(days=1)
    content = report(stamp)
    compressed = BytesIO()
    with ZipFile(compressed, "w") as zipped:
        zipped.writestr("bhavcopy.csv", content)
    assert not import_report(store, compressed.getvalue(), "NSE")["duplicate"]
    assert import_report(store, content, "NSE")["duplicate"]
    with pytest.raises(ValueError, match="different report"):
        import_report(store, report(stamp, close=103), "NSE")
    with pytest.raises(ValueError, match="completed cash-market"):
        import_report(store, report(date.today()), "NSE")
    with store.connect() as conn:
        assert conn.execute("SELECT close FROM exchange_archive_bars").fetchone()[0] == 101


def test_archive_requires_continuity_for_research(tmp_path):
    store = Store(tmp_path / "market.sqlite")
    weekdays = [(date.today() - timedelta(days=i)) for i in range(34, 0, -1) if (date.today() - timedelta(days=i)).weekday() < 5][-21:]
    for index, day in enumerate(weekdays):
        import_report(store, report(day, 101 + index, 100 + index), "NSE")
    instrument = {"instrument_key": KEY, "symbol": "INFY"}
    dates = {"NSE": {"reference_date": weekdays[-1].isoformat()}}
    cached = archived_screen(store, [instrument], dates, False, research.daily_metrics)
    assert cached[0][1]["close"] == 121 and cached[0][1]["source"] == "USER_IMPORTED_UDIFF"
    with store.connect() as conn:
        conn.execute("UPDATE exchange_archive_bars SET prior=20 WHERE session_date=?", (weekdays[-1].isoformat(),))
    assert not archived_screen(store, [instrument], dates, False, research.daily_metrics)


def warm_job(store, count, allowance=0):
    identifier = begin(store, ResearchSettings(mode="historical_screen", ai_calls=allowance))
    stamp = datetime.now(IST)
    ref = (stamp.date() - timedelta(days=1)).isoformat()
    payload = {"close": 100, "candle_time": int(stamp.timestamp()) - 86400, "session_date": ref,
               "return_pct": 3., "trend_distance_pct": 1., "median_daily_turnover": 1000000.,
               "bar_volatility_pct": 2., "relative_volume": 1.2}
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET calendar=? WHERE id=?",
                     (json.dumps({"NSE": {"phase": "AFTER_MARKET", "reference_date": ref}}), identifier))
        for index in range(count):
            key, symbol = f"NSE_EQ|TEST{index:06}", f"TEST{index:06}"
            conn.execute("INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)",
                         (identifier, symbol, key, symbol))
            conn.execute("INSERT INTO historical_features VALUES(?,?,?,?,?,?,?)",
                         (key, ref, "daily-v1-standard", "test", int(time()), json.dumps(payload), None))
        return conn.execute("SELECT * FROM research_runs WHERE id=?", (identifier,)).fetchone()


def test_cached_screen_is_batched_and_pause_gates_writes(tmp_path):
    store = Store(tmp_path / "batch.sqlite")
    row = warm_job(store, 300)

    def no_network(*args, **kwargs):
        raise AssertionError("Warm screening used external network")

    service = research.ResearchService(UpstoxMarket(fetch=no_network), None)

    async def run():
        assert await service.screen_batch(store, row, MarketSettings(enabled=True)) == 256
        control(store, row["id"], "pause")
        assert await service.screen_batch(store, row, MarketSettings(enabled=True)) == 0
        control(store, row["id"], "resume")
        assert await service.screen_batch(store, row, MarketSettings(enabled=True)) == 44

    asyncio.run(run())
    assert service.performance(row)["historical_fetches"] == 0


def test_review_scope_and_cache_ignore_transport_timestamps():
    config = ResearchSettings(mode="historical_screen")
    signals = {"public_intelligence": [{"category": "results", "id": "filing-1"}],
               "market": {"received": "then", "indicators": {"close": 100}}}
    scope = research.review_scope(config, signals)
    assert set(scope) == {"Momentum", "Quantitative", "Fundamental Research", "News"}
    identity = lambda evidence: research.research_fingerprint("INFY", config.mode, scope, {}, {}, evidence)
    assert identity(signals) == identity({**signals, "market": {"received": "now", "indicators": {"close": 100, "feature_cache_hit": True}}})
    assert identity(signals) != identity({**signals, "public_intelligence": [{"category": "results", "id": "filing-2"}]})


def test_stream_records_unique_ordered_ticks():
    market = UpstoxMarket(fetch=lambda *_: None)
    reverse = {KEY: "INFY"}
    first = FeedResponse()
    tick = first.feeds[KEY].ltpc
    tick.ltt, tick.ltp, tick.cp = int(time() * 1000), 102, 100
    frame = first.SerializeToString()
    market.accept_frame(frame, reverse)
    market.accept_frame(frame, reverse)
    tick.ltt -= 1
    tick.ltp = 90
    market.accept_frame(first.SerializeToString(), reverse)
    assert market.tick_count == market.duplicates == market.out_of_order == 1
    assert market.quotes["INFY"]["price"] == 102


def test_identical_candle_requests_share_one_fetch(monkeypatch):
    from backend import upstox

    market = UpstoxMarket(fetch=lambda *_: None)
    leader_started, follower_waiting = Event(), Event()
    loads = []

    class ObservedFuture(Future):
        def result(self, *args, **kwargs):
            follower_waiting.set()
            return super().result(*args, **kwargs)

    def load(*args, **kwargs):
        loads.append(args[1])
        leader_started.set()
        assert follower_waiting.wait(5)
        return [{"time": 1, "price": 10}]

    monkeypatch.setattr(upstox, "Future", ObservedFuture)
    monkeypatch.setattr(market, "load_candles", load)
    with ThreadPoolExecutor(max_workers=2) as executor:
        one = executor.submit(market.candles, MarketSettings(), "INFY", "5m")
        assert leader_started.wait(5)
        two = executor.submit(market.candles, MarketSettings(), "INFY", "5m")
        assert one.result() == two.result()
    assert loads == ["INFY"]


def test_matching_start_resumes_checkpoint_without_extending_deadline(tmp_path):
    store = Store(tmp_path / "resume.sqlite")
    settings = ResearchSettings(mode="historical_screen", ai_calls=0)
    row = warm_job(store, 1)
    recover_research(store)
    assert begin(store, settings) == row["id"]
    with store.connect() as conn:
        restored = conn.execute("SELECT * FROM research_runs WHERE id=?", (row["id"],)).fetchone()
        assert restored["expires"] == row["expires"] and restored["state"] == "RUNNING"
        assert conn.execute("SELECT COUNT(*) FROM historical_screen").fetchone()[0] == 1
