import json
import random
import sqlite3
from datetime import date, timedelta
from math import sqrt
from statistics import median

import pytest

from backend import shortlist_features as sf
from backend.candle_cache import SCHEMA as CANDLE
from backend.core import Store
from backend.exchange_archive import SCHEMA as ARCHIVE
from backend.research import daily_metrics, epoch_day

NSE_BENCH, BSE_BENCH = sf.BENCHMARKS["NSE"], sf.BENCHMARKS["BSE"]


def mem():
    c = sqlite3.connect(":memory:")
    c.executescript(ARCHIVE + CANDLE)
    sf.init(c)
    return c


def series(n, seed, start=100.0):
    rng, px, out = random.Random(seed), start, []
    day = date(2025, 1, 1)
    while len(out) < n:
        day += timedelta(days=1)
        if day.weekday() >= 5:
            continue
        o = px
        px *= 1 + rng.gauss(0.0005, 0.02)
        out.append({"d": day.isoformat(), "o": o, "h": max(o, px) * 1.01, "l": min(o, px) * 0.99, "c": px,
                    "v": rng.randint(1000, 90000)})
    return out


def put_cache(c, key, bars):
    for b in bars:
        c.execute("INSERT INTO candle_cache_bars VALUES (?,?,?,?,?,?,?,?,?)",
                  (key, "1d", int(b["d"].replace("-", "")), b["d"], b["o"], b["h"], b["l"], b["c"], b["v"]))


def put_archive(c, key, bars, prior=None, exchange="NSE"):
    for i, b in enumerate(bars):
        c.execute("INSERT OR IGNORE INTO exchange_archive_files VALUES (?,?,?,?,?)", (exchange, b["d"], "x", 0, 1))
        p = prior(i) if prior else (bars[i - 1]["c"] if i else b["o"])
        c.execute("INSERT INTO exchange_archive_bars VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (exchange, b["d"], key, "SYM", b["o"], b["h"], b["l"], b["c"], p, b["v"]))


def pstd(x):
    m = sum(x) / len(x)
    return sqrt(sum((v - m) ** 2 for v in x) / len(x))


def reference_metrics(bars, bench=None):
    bars = bars[-253:]
    n, c = len(bars), [b["c"] for b in bars]
    chg = [(c[i] / c[i - 1] - 1) * 100 for i in range(1, n)]
    m = dict.fromkeys(sf.METRICS)
    m["close"], m["prior_close"] = c[-1], c[-2]
    for name, k in (("return_21", 21), ("return_63", 63), ("return_126", 126), ("return_252", 252)):
        if n > k:
            m[name] = (c[-1] / c[-1 - k] - 1) * 100
    if n >= 15:
        g = sum(max(0, x) for x in chg[-14:])
        lo = sum(max(0, -x) for x in chg[-14:])
        m["rsi_14"] = 100 * g / (g + lo) if g + lo else 50.0
        tr = [max(bars[i]["h"] - bars[i]["l"], abs(bars[i]["h"] - c[i - 1]), abs(bars[i]["l"] - c[i - 1])) for i in range(n - 14, n)]
        m["atr14_pct"] = sum(tr) / 14 / c[-1] * 100
    if n >= 20:
        m["sma20_dist_pct"] = (c[-1] / (sum(c[-20:]) / 20) - 1) * 100
    if n >= 60:
        m["sma50_slope_pct"] = ((sum(c[-50:]) / 50) / (sum(c[-60:-10]) / 50) - 1) * 100
    if n >= 21:
        m["high_20_breakout"] = c[-1] > max(b["h"] for b in bars[-21:-1])
        m["rel_volume"] = bars[-1]["v"] / (sum(b["v"] for b in bars[-21:-1]) / 20)
        m["vol_21"] = pstd(chg[-20:])
        m["median_turnover_21"] = median(b["c"] * b["v"] for b in bars[-21:])
    if n >= 51:
        m["vol_10_50_ratio"] = pstd(chg[-10:]) / pstd(chg[-50:])
    if n >= 252:
        w = bars[-252:]
        m["dist_52w_high_pct"] = (c[-1] / max(b["h"] for b in w) - 1) * 100
        peak, dd = 0, 0
        for b in w:
            peak = max(peak, b["c"])
            dd = min(dd, b["c"] / peak - 1)
        m["max_drawdown_252"] = dd * 100
    if bench and m["return_63"] is not None:
        m["rs_63"] = m["return_63"] - (bench[-1]["c"] / bench[-64]["c"] - 1) * 100
    return m


def close(a, b):
    if a is None or b is None:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    return abs(a - b) < 1e-6


def test_sql_matches_python_reference():
    c, data = mem(), {}
    bench = series(300, 999, 1000)
    put_cache(c, NSE_BENCH, bench)
    for i in range(40):
        n = random.Random(i).choice([30, 70, 130, 255, 300])
        key = f"NSE_EQ|K{i}"
        data[key] = series(n, i)
        put_cache(c, key, data[key])
    rows = {r.instrument_key: r for r in sf.compute_features(c, list(data), reference={})}
    for key, bars in data.items():
        got = rows[key].metrics
        exp = reference_metrics(bars)
        for name in sf.METRICS:
            if name != "rs_63":
                assert close(got[name], exp[name]), (key, name, got[name], exp[name])
    # rs_63 only when the stock and benchmark share the latest session
    same = [k for k, b in data.items() if b[-1]["d"] == bench[-1]["d"] and len(b) > 63]
    assert same
    for key in same:
        exp = reference_metrics(data[key], bench)["rs_63"]
        assert close(rows[key].metrics["rs_63"], exp)


def test_rsi_matches_daily_metrics():
    c, bars = mem(), series(21, 5)
    put_cache(c, "NSE_EQ|A", bars)
    [row] = sf.compute_features(c, ["NSE_EQ|A"], reference={})
    cand = [{"time": 1_700_000_000 + i * 86400, "close": b["c"], "volume": b["v"]} for i, b in enumerate(bars)]
    base = daily_metrics(cand, epoch_day(cand[-1]["time"]).isoformat())[0]
    assert abs(row.metrics["rsi_14"] - base["rsi_14"]) < 0.01


def test_precedence_archive_over_cache_over_eod():
    c, bars = mem(), series(30, 1)
    last = bars[-1]
    put_cache(c, "NSE_EQ|A", bars)
    c.execute("INSERT INTO shortlist_eod_bars VALUES (?,?,?,?,?,?,?,?,?)", ("NSE_EQ|A", last["d"], 1, 1, 1, 777.0, 1, "PROVISIONAL_QUOTE_EOD", 0))
    [row] = sf.compute_features(c, ["NSE_EQ|A"], reference={})
    assert row.source == "CANDLE_CACHE" and row.metrics["close"] == last["c"]
    put_archive(c, "NSE_EQ|A", [{**last, "c": 555.0}], prior=lambda i: bars[-2]["c"])
    [row] = sf.compute_features(c, ["NSE_EQ|A"], reference={})
    assert row.source == "USER_IMPORTED_UDIFF" and row.metrics["close"] == 555.0
    # EOD alone is used when it is the only source
    c.execute("DELETE FROM candle_cache_bars WHERE trade_date=?", (last["d"],))
    c.execute("DELETE FROM exchange_archive_bars")
    [row] = sf.compute_features(c, ["NSE_EQ|A"], reference={})
    assert row.source == "PROVISIONAL_QUOTE_EOD" and row.metrics["close"] == 777.0


def test_corporate_action_break_truncates():
    c, bars = mem(), series(80, 2)
    put_archive(c, "NSE_EQ|A", bars, prior=lambda i: bars[i - 1]["c"] * (2 if i == 50 else 1) if i else bars[0]["o"])
    [row] = sf.compute_features(c, ["NSE_EQ|A"], reference={})
    assert row.bars == 30 and "break" in row.reason
    assert row.metrics["return_63"] is None


def test_missing_benchmark_gives_rs_none_not_zero():
    c, bars = mem(), series(100, 3)
    put_cache(c, "NSE_EQ|A", bars)
    [row] = sf.compute_features(c, ["NSE_EQ|A"], reference={})
    assert row.metrics["return_63"] is not None and row.metrics["rs_63"] is None


def test_insufficient_bars_none():
    c = mem()
    put_cache(c, "NSE_EQ|A", series(30, 4))
    [row] = sf.compute_features(c, ["NSE_EQ|A"], reference={})
    assert row.metrics["return_63"] is None and row.metrics["return_252"] is None and row.metrics["return_21"] is not None


def test_reference_session_and_no_bars():
    c, bars = mem(), series(30, 4)
    put_cache(c, "NSE_EQ|A", bars)
    good, bad, none = sf.compute_features(c, ["NSE_EQ|A"], reference={"NSE": bars[-1]["d"]}), \
        sf.compute_features(c, ["NSE_EQ|A"], reference={"NSE": "2099-01-01"}), sf.compute_features(c, ["NSE_EQ|Z"], reference={})
    assert good[0].reason is None and bad[0].reason == sf.NO_REFERENCE_BAR and none[0].bars == 0


def test_changed_only_recomputed(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "t.db"))
    keys = [f"NSE_EQ|K{i}" for i in range(6)]
    with store.connect() as c:
        for i, k in enumerate(keys):
            put_cache(c, k, series(40, i))
    seen = []
    real = sf.compute_features
    monkeypatch.setattr(sf, "compute_features", lambda conn, ks, **kw: seen.append(len(ks)) or real(conn, ks, **kw))
    list(sf.stream_features(store, keys, chunk=3, reference={}))
    assert seen == [3, 3]
    list(sf.stream_features(store, keys, chunk=3, reference={}))
    assert seen == [3, 3]
    with store.connect() as c:
        extra = series(41, 1)[-1]
        put_cache(c, keys[0], [extra])
    out = [r for ch in sf.stream_features(store, keys, chunk=3, reference={}) for r in ch]
    assert seen == [3, 3, 1] and [r.instrument_key for r in out] == keys
    assert out[0].session_date == extra["d"] and out[0].bars == 41


def test_stream_yields_chunks_in_order(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    keys = [f"NSE_EQ|K{i:04d}" for i in range(1000)]
    with store.connect() as c:
        for k in keys[::50]:
            put_cache(c, k, series(25, 1))
    chunks = list(sf.stream_features(store, keys, chunk=250, reference={}))
    assert [len(ch) for ch in chunks] == [250] * 4
    assert [r.instrument_key for ch in chunks for r in ch] == keys
    again = list(sf.stream_features(store, keys, chunk=250, reference={}))
    assert [r.instrument_key for ch in again for r in ch] == keys
    assert json.dumps(chunks[0][0].metrics) == json.dumps(again[0][0].metrics)
