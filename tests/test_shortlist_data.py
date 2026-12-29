import asyncio
import dataclasses
import json
import socket
import sqlite3
from datetime import date, datetime

import pytest

from backend import shortlist_data as sd
from backend import shortlist_features as sf
from backend import shortlist_fixtures as fx
from backend.candle_cache import SCHEMA as CANDLE
from backend.core import Store
from backend.discovery_policy import SCHEMA as DISCOVERY
from backend.exchange_archive import SCHEMA as ARCHIVE
from backend.exchange_archive import import_report
from backend.lifecycle import IST
from backend.shortlist_scheduler import ReadBudget, ShortlistScheduler, default_lanes
from backend.shortlist_types import Priority
from backend.upstox import MarketError, MarketSettings, UpstoxMarket

END = date(2026, 12, 4)  # a past Friday: candle requests must end on or before the real today
NOW = int(datetime(2026, 12, 11, 12, 0, tzinfo=IST).timestamp())
SETTINGS = MarketSettings(enabled=True)


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    real = socket.socket.connect

    def refuse(self, address, *a, **k):
        if address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError("network used")
        return real(self, address, *a, **k)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def run(factory, timeout=30):
    async def go():
        sched = ShortlistScheduler(lanes=default_lanes(), budget=ReadBudget())
        stop = asyncio.Event()
        task = asyncio.create_task(sched.run(stop))
        try:
            return await asyncio.wait_for(factory(sched), timeout)
        finally:
            stop.set()
            await task
    return asyncio.run(go())


def market(fetch):
    return UpstoxMarket(fetch=fetch, token_store=fx.FixtureTokenStore())


def new_store(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    with store.connect() as c:
        c.executescript(ARCHIVE + CANDLE + DISCOVERY)
        sd.init(c)
        sf.init(c)
    return store


def quote_calls(f):
    return [p["instrument_key"].split(",") for u, p in f.calls if u.endswith("/v3/market-quote/quotes")]


def test_5000_keys_10_quote_calls(tmp_path):
    u = fx.make_universe(5000, 3, end=END)
    f = fx.fixture_fetch(u)
    store, keys = new_store(tmp_path), list(u.instruments)
    out = run(lambda s: sd.bulk_quotes(market(f), SETTINGS, s, keys, priority=Priority.P3_PROMOTION, now=NOW,
                                       max_age_s=60, store=store))
    assert len(quote_calls(f)) == 10 and len(out) == 5000


def test_reused_quotes_not_refetched(tmp_path):
    u = fx.make_universe(1000, 3, end=END)
    f, store, keys = fx.fixture_fetch(u), new_store(tmp_path), list(u.instruments)
    reused = keys[:300]
    day = datetime.fromtimestamp(NOW, IST).date().isoformat()
    with store.connect() as c:
        c.executemany("INSERT INTO discovery_visits VALUES (?,?,?,?,?,?,?)",
                      [(day, k, "S", i, 1, json.dumps({"instrument_key": k, "fetched_at": NOW - 10, "price": 1.0}), None)
                       for i, k in enumerate(reused)])
    out = run(lambda s: sd.bulk_quotes(market(f), SETTINGS, s, keys, priority=Priority.P3_PROMOTION, now=NOW,
                                       max_age_s=60, store=store))
    calls = quote_calls(f)
    assert len(calls) == 2 and set(sum(calls, [])) == set(keys[300:]) and len(out) == 1000
    assert all(out[k]["fetched_at"] == NOW - 10 for k in reused)


def test_second_run_fetches_nothing_when_unchanged(tmp_path):
    u = fx.make_universe(200, 3, end=END)
    f, store = fx.fixture_fetch(u), new_store(tmp_path)
    keys, day = list(u.instruments), END.isoformat()

    def go(subset):
        return run(lambda s: sd.acquire_eod(market(f), SETTINGS, s, store, subset, session_date=day, now=NOW))
    assert go(keys) > 150
    with store.connect() as c:
        saved = [r[0] for r in c.execute("SELECT instrument_key FROM shortlist_eod_bars")]
    before = len(f.calls)
    assert go(saved) == 0 and len(f.calls) == before


def test_backfill_requests_only_missing_range(tmp_path):
    u = fx.make_universe(40, 120, end=END)
    picked = [k for k, i in u.instruments.items() if i["exchange"] == "NSE" and not u.traits[k]][:2]
    cut = set(u.sessions[-3:])
    trunc = dataclasses.replace(u, bars={k: {d: v for d, v in s.items() if not (k in picked and d in cut)}
                                         for k, s in u.bars.items()})
    store = Store(str(tmp_path / "t.db"))
    fx.write_bars(store, trunc, archive_sessions=60)
    with store.connect() as c:
        sd.init(c)
        missing = sd.missing_sessions(c, picked, sessions=u.sessions)
    assert all(m == u.sessions[-3:] for m in missing.values())
    f = fx.fixture_fetch(u)
    symbols = {k: u.instruments[k]["symbol"] for k in picked}
    rep = run(lambda s: sd.backfill(market(f), SETTINGS, s, store, missing, first={picked[0]}, symbols=symbols))
    hist = [url.rsplit("/", 2)[1:] for url, _ in f.calls if "/historical-candle/" in url]
    assert sorted(hist) == [[u.sessions[-1], u.sessions[-3]]] * 2  # .../{to}/{from}, exactly the gap
    assert rep["ranges"] == 2 and not rep["failed"] and rep["bars"] == 6
    with store.connect() as c:
        assert not any(sd.missing_sessions(c, picked, sessions=u.sessions).values())


def csv_report(day, close, isin="INE000000001", symbol="AAA"):
    return ("TradDt,Sgmt,Src,FinInstrmTp,ISIN,TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,PrvsClsgPric,TtlTradgVol\n"
            f"{day},CM,NSE,STK,{isin},{symbol},EQ,100,115,95,{close},99,5000\n").encode()


def test_bhavcopy_supersedes_provisional_and_recomputes(tmp_path):
    store, key, day = new_store(tmp_path), "NSE_EQ|INE000000001", "2026-12-03"
    ms = str(int(datetime(2026, 12, 3, 15, 29, tzinfo=IST).timestamp() * 1000))
    rows = sd.eod_bars_from_quotes({key: {"ohlc": {"open": 100, "high": 115, "low": 95}, "last_price": 105,
                                          "volume": 10, "last_trade_time": ms}}, session_date=day)
    with store.connect() as c:
        assert sd.save_eod_bars(c, rows, now=NOW) == 1
    first = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))[0]
    assert first.source == sd.PROVISIONAL and first.metrics["close"] == 105
    imported = import_report(store, csv_report(day, 110), "NSE")
    assert imported["instruments"] == 1
    assert imported["freshness"]["provisional_superseded"] == 1
    with store.connect() as c:
        assert sd.confirm_eod(c) == 0  # already superseded atomically during import
        assert c.execute("SELECT count(*) FROM shortlist_eod_bars").fetchone()[0] == 0
    second = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))[0]
    assert second.source == "USER_IMPORTED_UDIFF" and second.metrics["close"] == 110
    assert second.inputs_hash != first.inputs_hash


def test_429_retries_without_duplicate_batches(tmp_path):
    u = fx.make_universe(2000, 3, end=END)
    inner = fx.fixture_fetch(u, fail_after=2)
    ok = []

    def flaky(url, params=None, token=None, **kw):
        try:
            out = inner(url, params, token, **kw)
        except MarketError as e:
            inner.fail_after = None  # the storm ends after the pause
            raise MarketError(str(e), 429, 1) from None
        ok.append(params["instrument_key"])
        return out
    keys, store = list(u.instruments), new_store(tmp_path)
    out = run(lambda s: sd.bulk_quotes(UpstoxMarket(fetch=flaky, token_store=fx.FixtureTokenStore(), scanner_rate_limit_cooldown_s=1),
                                       SETTINGS, s, keys, priority=Priority.P3_PROMOTION, now=NOW, max_age_s=0, store=store))
    assert len(out) == 2000 and len(ok) == 4 and len(set(ok)) == 4
    assert len(inner.calls) == 5  # 4 batches + the single 429


def test_one_failed_batch_keeps_everything_else(tmp_path):
    u = fx.make_universe(1200, 3, end=END)
    inner = fx.fixture_fetch(u)
    keys, store = list(u.instruments), new_store(tmp_path)
    reused, bad = keys[:100], keys[100:600]  # batch 1 of the 1100 uncached keys = keys[100:600]
    day = datetime.fromtimestamp(NOW, IST).date().isoformat()
    with store.connect() as c:
        c.executemany("INSERT INTO discovery_visits VALUES (?,?,?,?,?,?,?)",
                      [(day, k, "S", i, 1, json.dumps({"instrument_key": k, "fetched_at": NOW - 10, "price": 1.0}), None)
                       for i, k in enumerate(reused)])

    def fetch(url, params=None, token=None, **kw):
        if params["instrument_key"].split(",")[0] == bad[0]:
            raise MarketError("boom", 500)
        return inner(url, params, token, **kw)
    with pytest.raises(sd.PartialQuoteError) as ei:
        run(lambda s: sd.bulk_quotes(market(fetch), SETTINGS, s, keys, priority=Priority.P3_PROMOTION, now=NOW,
                                     max_age_s=60, store=store))
    e = ei.value
    assert set(e.records) == set(keys) - set(bad)  # cached reuse + the other batch
    assert set(e.failed) == set(bad) and all("boom" in r for r in e.failed.values())


class _Sched:
    def __init__(self, plan):
        self.plan = plan

    def submit(self, sig, pr, lane, fn, uses_read=False):
        async def go():
            return await fn()
        return asyncio.ensure_future(go())


def test_run_all_keeps_non_429_error_when_429_retried():
    calls = {"a": 0}

    async def a():
        calls["a"] += 1
        if calls["a"] == 1:
            raise MarketError("slow down", 429, 0)
        return "ok"

    async def b():
        raise MarketError("broken", 500)
    results, errors = asyncio.run(sd._run_all(_Sched(None), {"a": (Priority.P3_PROMOTION, a), "b": (Priority.P3_PROMOTION, b)}))
    assert results == {"a": "ok"} and list(errors) == ["b"] and calls["a"] == 2


def test_run_all_reports_both_non_429_and_exhausted_429():
    async def a():
        raise MarketError("slow down", 429, 0)

    async def b():
        raise MarketError("broken", 500)
    results, errors = asyncio.run(sd._run_all(_Sched(None), {"a": (Priority.P3_PROMOTION, a), "b": (Priority.P3_PROMOTION, b)}))
    assert not results and set(errors) == {"a", "b"}


def test_invalid_ohlc_skipped():
    day = "2026-12-03"
    ms = str(int(datetime(2026, 12, 3, 15, 29, tzinfo=IST).timestamp() * 1000))
    old = str(int(datetime(2026, 12, 2, 15, 29, tzinfo=IST).timestamp() * 1000))

    def q(o=100, h=110, l=95, c=105, v=10, t=ms):
        return {"ohlc": {"open": o, "high": h, "low": l}, "last_price": c, "volume": v, "last_trade_time": t}
    raw = {"good": q(), "low_gt_open": q(l=101), "high_lt_close": q(c=120), "no_volume": q(v=0),
           "stale_day": q(t=old), "no_time": q(t=None), "nan": q(o=float("nan")), "no_ohlc": {"last_price": 5},
           "negative": q(c=-1)}
    rows = sd.eod_bars_from_quotes(raw, session_date=day)
    assert [r[0] for r in rows] == ["good"] and rows[0][2:] == (100.0, 110.0, 95.0, 105.0, 10)


def test_bhavcopy_prompt_threshold():
    conn = sqlite3.connect(":memory:")
    conn.executescript(ARCHIVE)

    def miss(n):
        return {f"NSE_EQ|K{i}": (["2026-12-03"] if i < n else []) for i in range(100)}
    assert sd.bhavcopy_prompt(conn, miss(20)) == []
    assert sd.bhavcopy_prompt(conn, miss(21)) == [{"exchange": "NSE", "session_date": "2026-12-03", "missing_instruments": 21}]
    conn.execute("INSERT INTO exchange_archive_files VALUES ('NSE','2026-12-03','x',0,1)")
    assert sd.bhavcopy_prompt(conn, miss(50)) == []  # already imported


def test_missing_sessions_and_freshness():
    c = sqlite3.connect(":memory:")
    c.executescript(ARCHIVE + CANDLE)
    sf.init(c)
    d1, d2, d3 = "2026-12-01", "2026-12-02", "2026-12-03"
    c.execute("INSERT INTO exchange_archive_files VALUES ('NSE',?, 'x',0,1)", (d2,))
    c.execute("INSERT INTO exchange_archive_bars VALUES ('NSE',?,'A','A',1,2,1,2,1,5)", (d2,))
    c.execute("INSERT INTO exchange_archive_files VALUES ('NSE',?, 'x',0,1)", (d3,))
    c.execute("INSERT INTO exchange_archive_bars VALUES ('NSE',?,'C','C',1,2,1,2,1,5)", (d3,))
    c.execute("INSERT INTO shortlist_eod_bars VALUES ('B',?,1,2,1,2,5,?,0)", (d3, sd.PROVISIONAL))
    keys = ["A", "B", "C", "D"]
    assert sd.missing_sessions(c, keys, sessions=[d3, d1, d2]) == {"A": [d3], "B": [], "C": [], "D": [d1, d2, d3]}
    assert sd.data_freshness(c, keys, session=d3) == {"A": "STALE", "B": "AGING", "C": "FRESH", "D": "UNAVAILABLE"}


def test_unverified_source_never_fetches_and_goes_manual(tmp_path):
    store, calls = new_store(tmp_path), []
    rep = asyncio.run(sd.recover_bhavcopy(store, [("NSE", "2026-12-03")], fetch=lambda url: calls.append(url), now=NOW))
    assert rep == {"NSE:2026-12-03": "MANUAL_REQUIRED"} and calls == []
    assert sd.DEFAULT_SOURCES["NSE"].url_template == "" and sd.DEFAULT_SOURCES["NSE"].status == "UNVERIFIED"


def test_mock_bhavcopy_validated_imported_and_resumable(tmp_path):
    store, calls = new_store(tmp_path), []
    src = {"NSE": sd.BhavcopySource("NSE", "mock://{exchange}/{date}", "VERIFIED", True)}
    files = {"2026-12-02": csv_report("2026-12-02", 101), "2026-12-03": csv_report("2026-12-01", 102),
             "2026-12-01": b"not a report"}

    def fetch(url):
        calls.append(url)
        return files[url.rsplit("/", 1)[1]]
    wanted = [("NSE", "2026-12-02"), ("NSE", "2026-12-03"), ("NSE", "2026-12-01")]
    rep = asyncio.run(sd.recover_bhavcopy(store, wanted, fetch=fetch, sources=src, now=NOW))
    assert rep == {"NSE:2026-12-02": "DONE", "NSE:2026-12-03": "FAILED", "NSE:2026-12-01": "FAILED"}
    with store.connect() as c:
        assert c.execute("SELECT close FROM exchange_archive_bars").fetchall()[0][0] == 101
        assert c.execute("SELECT count(*) FROM exchange_archive_bars").fetchone()[0] == 1  # mismatched date not imported
    calls.clear()
    rep = asyncio.run(sd.recover_bhavcopy(store, wanted, fetch=fetch, sources=src, now=NOW))  # restart
    assert rep["NSE:2026-12-02"] == "DONE" and len(calls) == 2 and "mock://NSE/2026-12-02" not in calls
    for _ in range(sd.MAX_ATTEMPTS):
        asyncio.run(sd.recover_bhavcopy(store, wanted, fetch=fetch, sources=src, now=NOW))
    calls.clear()
    assert asyncio.run(sd.recover_bhavcopy(store, wanted, fetch=fetch, sources=src, now=NOW))["NSE:2026-12-03"] == "MANUAL_REQUIRED"
    assert calls == []


def test_wanted_dates_put_priority_instruments_first():
    missing = {"NSE_EQ|A": ["2026-12-03"], "NSE_EQ|B": ["2026-12-01"], "BSE_EQ|C": ["2026-12-02"]}
    assert sd._wanted_dates(missing, ["NSE_EQ|B"])[0] == ("NSE", "2026-12-01")
    assert sd._wanted_dates(missing, [])[0] == ("NSE", "2026-12-03")  # none prioritised: newest first


def test_hybrid_recovery_priority_candles_small_gaps_and_manual_rest(tmp_path):
    u = fx.make_universe(60, 120, end=END)
    nse = [k for k, i in u.instruments.items() if i["exchange"] == "NSE" and not u.traits[k]][:3]
    cut = set(u.sessions[-3:])
    trunc = dataclasses.replace(u, bars={k: {d: v for d, v in s.items() if not (k in nse[:2] and d in cut)}
                                         for k, s in u.bars.items()})
    store = Store(str(tmp_path / "t.db"))
    fx.write_bars(store, trunc, archive_sessions=60)
    f = fx.fixture_fetch(u)

    def no_fetch(url):
        raise AssertionError("unverified source must not be fetched")
    rep = run(lambda s: sd.recover_missing(
        store, market(f), SETTINGS, s, keys=nse, symbols={k: u.instruments[k]["symbol"] for k in nse},
        sessions=u.sessions, priority_keys=[nse[0]], fetch=no_fetch, now=NOW, small_gap=1))
    assert set(rep["still_missing"]) == {nse[1]}  # priority key filled by candles; non-priority 3-day gap left, not invented
    assert rep["candles"]["ranges"] == 1
    assert rep["manual_import"] == []  # those dates' files are already imported (the instrument is just absent): no prompt
    assert set(rep["bhavcopy"].values()) == {"MANUAL_REQUIRED"}
