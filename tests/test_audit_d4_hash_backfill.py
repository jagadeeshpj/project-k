from datetime import date, timedelta
import random

from backend import shortlist_features as sf
from backend.core import Store


def _bars(n, seed, start_day=date(2025, 1, 2), start_px=100.0):
    rng, px, out = random.Random(seed), start_px, []
    day = start_day
    while len(out) < n:
        if day.weekday() < 5:
            o = px
            px *= 1 + rng.gauss(0.0005, 0.02)
            out.append({
                "d": day.isoformat(),
                "o": o,
                "h": max(o, px) * 1.01,
                "l": min(o, px) * 0.99,
                "c": round(px, 2),
                "v": rng.randint(1000, 90000),
            })
        day += timedelta(days=1)
    return out


def _put_cache(conn, key, bars):
    for b in bars:
        conn.execute(
            "INSERT OR REPLACE INTO candle_cache_bars VALUES (?,?,?,?,?,?,?,?,?)",
            (key, "1d", int(b["d"].replace("-", "")), b["d"], b["o"], b["h"], b["l"], b["c"], b["v"]),
        )


def _put_archive(conn, key, bars, prior=None, exchange="NSE"):
    for i, b in enumerate(bars):
        conn.execute(
            "INSERT OR IGNORE INTO exchange_archive_files VALUES (?,?,?,?,?)",
            (exchange, b["d"], "x", 0, 1),
        )
        p = prior(i) if prior else (bars[i - 1]["c"] if i else b["o"])
        conn.execute(
            "INSERT OR REPLACE INTO exchange_archive_bars VALUES (?,?,?,?,?,?,?,?,?,?)",
            (exchange, b["d"], key, "SYM", b["o"], b["h"], b["l"], b["c"], p, b["v"]),
        )


def test_unchanged_history_is_skipped(tmp_path):
    store = Store(str(tmp_path / "d4.db"))
    k_short, k_long, k_break = "NSE_EQ|SHORT", "NSE_EQ|LONG", "NSE_EQ|BREAK"
    with store.connect() as conn:
        sf.init(conn)
        _put_cache(conn, k_short, _bars(40, 1))
        # > 253 bars verifies compute_features hashes the full merged series, not the 253-bar slice.
        _put_cache(conn, k_long, _bars(280, 2, start_day=date(2024, 1, 2)))
        # Corporate-action break truncates r["n"], but fingerprint parity must still hold.
        brk_bars = _bars(80, 3)
        _put_archive(
            conn,
            k_break,
            brk_bars,
            prior=lambda i: brk_bars[i - 1]["c"] * (2 if i == 50 else 1) if i else brk_bars[0]["o"],
        )

    keys = [k_short, k_long, k_break]
    list(sf.stream_features(store, keys, chunk=10, reference={}))
    with store.connect() as conn:
        assert sf.changed_instruments(conn, keys, reference={}) == []
        # Changing the reference date still triggers recomputation.
        assert sf.changed_instruments(conn, keys, reference={"NSE": "2026-12-01"}) == keys


def test_backfill_older_bars_triggers_recomputation(tmp_path):
    store = Store(str(tmp_path / "d4.db"))
    key = "NSE_EQ|BACKFILL"
    all_bars = _bars(70, 10, start_day=date(2025, 1, 2))
    older_bars, recent_bars = all_bars[:20], all_bars[20:]

    with store.connect() as conn:
        sf.init(conn)
        _put_cache(conn, key, recent_bars)

    [before] = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))
    assert before.bars == 50
    with store.connect() as conn:
        assert sf.changed_instruments(conn, [key], reference={}) == []
        _put_cache(conn, key, older_bars)
        assert sf.changed_instruments(conn, [key], reference={}) == [key]

    [after] = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))
    assert after.session_date == before.session_date
    assert after.metrics["close"] == before.metrics["close"]
    assert after.bars == 70
    assert after.metrics["return_63"] is not None
    assert after.inputs_hash != before.inputs_hash
    with store.connect() as conn:
        assert sf.changed_instruments(conn, [key], reference={}) == []


def test_backfill_interior_gap_changes_count_and_triggers_recompute(tmp_path):
    store = Store(str(tmp_path / "d4.db"))
    key = "NSE_EQ|GAP"
    all_bars = _bars(30, 11)
    missing = all_bars[10]
    present = all_bars[:10] + all_bars[11:]

    with store.connect() as conn:
        sf.init(conn)
        _put_cache(conn, key, present)

    [before] = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))
    with store.connect() as conn:
        assert sf.changed_instruments(conn, [key], reference={}) == []
        # Neither first_bar_date nor newest bar changes here; only bar_count and checksum change.
        _put_cache(conn, key, [missing])
        assert sf.changed_instruments(conn, [key], reference={}) == [key]

    [after] = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))
    assert after.bars == before.bars + 1
    assert after.session_date == before.session_date
    assert after.inputs_hash != before.inputs_hash


def test_interior_bar_close_edit_and_zero_sum_swap_detected(tmp_path):
    store = Store(str(tmp_path / "d4.db"))
    key = "NSE_EQ|INTERIOR"
    bars = _bars(40, 12)

    with store.connect() as conn:
        sf.init(conn)
        _put_cache(conn, key, bars)

    [before] = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))
    with store.connect() as conn:
        assert sf.changed_instruments(conn, [key], reference={}) == []
        # Single interior close mutation: bar_count, first_date, and newest bar stay identical.
        b = bars[15]
        conn.execute(
            "UPDATE candle_cache_bars SET close=? WHERE instrument_key=? AND interval='1d' AND trade_date=?",
            (b["c"] + 7.25, key, b["d"]),
        )
        assert sf.changed_instruments(conn, [key], reference={}) == [key]

    [mid] = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))
    assert mid.inputs_hash != before.inputs_hash
    with store.connect() as conn:
        assert sf.changed_instruments(conn, [key], reference={}) == []
        # Zero-sum swap across two interior bars: SUM(close), count, first_date, and newest bar stay identical.
        b1, b2 = bars[5], bars[6]
        conn.execute(
            "UPDATE candle_cache_bars SET close=? WHERE instrument_key=? AND interval='1d' AND trade_date=?",
            (b1["c"] + 5.0, key, b1["d"]),
        )
        conn.execute(
            "UPDATE candle_cache_bars SET close=? WHERE instrument_key=? AND interval='1d' AND trade_date=?",
            (b2["c"] - 5.0, key, b2["d"]),
        )
        assert sf.changed_instruments(conn, [key], reference={}) == [key]


def test_archive_override_and_lower_precedence_duplicate(tmp_path):
    store = Store(str(tmp_path / "d4.db"))
    key = "NSE_EQ|PRECEDENCE"
    bars = _bars(30, 13)

    with store.connect() as conn:
        sf.init(conn)
        _put_cache(conn, key, bars)
    [before] = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))

    # Archive override on an older date with a different close must be detected.
    override = {**bars[5], "c": bars[5]["c"] + 12.0}
    with store.connect() as conn:
        _put_archive(conn, key, [override], prior=lambda _: bars[4]["c"])
        assert sf.changed_instruments(conn, [key], reference={}) == [key]

    [after] = next(iter(sf.stream_features(store, [key], chunk=10, reference={})))
    assert after.session_date == before.session_date
    assert after.metrics["close"] == before.metrics["close"]
    assert after.inputs_hash != before.inputs_hash

    # Changing the shadowed lower-precedence cache bar on that same date does not change the merged series.
    with store.connect() as conn:
        conn.execute(
            "UPDATE candle_cache_bars SET close=? WHERE instrument_key=? AND interval='1d' AND trade_date=?",
            (bars[5]["c"] + 99.0, key, bars[5]["d"]),
        )
        assert sf.changed_instruments(conn, [key], reference={}) == []
