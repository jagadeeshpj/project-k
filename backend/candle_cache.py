"""Durable range coverage for timestamped, completed Upstox candles."""

from datetime import UTC, date, datetime, timedelta

from backend.lifecycle import IST, day_key


SCHEMA = """
CREATE TABLE IF NOT EXISTS candle_cache_bars (
    instrument_key TEXT NOT NULL, interval TEXT NOT NULL, time INTEGER NOT NULL, trade_date TEXT NOT NULL,
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume INTEGER NOT NULL,
    PRIMARY KEY(instrument_key,interval,time)
);
CREATE INDEX IF NOT EXISTS candle_cache_dates ON candle_cache_bars(instrument_key,interval,trade_date);
CREATE INDEX IF NOT EXISTS candle_cache_latest ON candle_cache_bars(instrument_key,interval,trade_date DESC,close);
CREATE TABLE IF NOT EXISTS candle_cache_ranges (
    instrument_key TEXT NOT NULL, interval TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
    PRIMARY KEY(instrument_key,interval,start,end)
);
CREATE TABLE IF NOT EXISTS candle_cache_meta (
    instrument_key TEXT NOT NULL, interval TEXT NOT NULL, last_bar_date TEXT NOT NULL, bar_count INTEGER NOT NULL,
    last_fetched_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'upstox', PRIMARY KEY(instrument_key,interval)
);
CREATE TABLE IF NOT EXISTS candle_cache_usage (
    observed_date TEXT PRIMARY KEY, requests INTEGER NOT NULL, full_hits INTEGER NOT NULL, api_calls_saved INTEGER NOT NULL
);
"""

DAY = timedelta(days=1)


def lookup(store, key, interval, start, end):
    bounds = (key, interval, start.isoformat(), end.isoformat())
    with store.connect() as conn:
        conn.execute("BEGIN")
        spans = conn.execute("""SELECT start,end FROM candle_cache_ranges
            WHERE instrument_key=? AND interval=? AND end>=? AND start<=? ORDER BY start,end""", bounds).fetchall()
        bars = [dict(row) for row in conn.execute("""SELECT time,open,high,low,close,volume FROM candle_cache_bars
            WHERE instrument_key=? AND interval=? AND trade_date BETWEEN ? AND ? ORDER BY time""", bounds)]
    cursor = start
    gaps = []
    for span in spans:
        left, right = map(date.fromisoformat, span)
        if left > cursor:
            gaps.append((cursor, left - DAY))
        cursor = max(cursor, right + DAY)
    if cursor <= end:
        gaps.append((cursor, end))
    return bars, gaps


def lookup_many(store, keys, interval, start, end):
    """Batched cache lookup over one SQLite connection and two queries. Returns {key: (bars, gaps)}."""
    import json

    unique = list(dict.fromkeys(keys))
    if not unique:
        return {}
    arg = json.dumps(unique)
    start_s, end_s = start.isoformat(), end.isoformat()
    spans_by_key = {key: [] for key in unique}
    bars_by_key = {key: [] for key in unique}
    with store.connect() as conn:
        cur = conn.cursor()
        cur.row_factory = None
        cur.execute("BEGIN")
        for key, left_s, right_s in cur.execute(
            """SELECT instrument_key,start,end FROM candle_cache_ranges
               WHERE interval=? AND end>=? AND start<=?
                 AND instrument_key IN (SELECT value FROM json_each(?))
               ORDER BY instrument_key,start,end""",
            (interval, start_s, end_s, arg),
        ):
            spans_by_key[key].append((left_s, right_s))
        for key, ts, o, h, l, c, v in cur.execute(
            """SELECT instrument_key,time,open,high,low,close,volume FROM candle_cache_bars
               WHERE interval=? AND trade_date BETWEEN ? AND ?
                 AND instrument_key IN (SELECT value FROM json_each(?))
               ORDER BY instrument_key,time""",
            (interval, start_s, end_s, arg),
        ):
            bars_by_key[key].append({"time": ts, "open": o, "high": h, "low": l, "close": c, "volume": v})
    out = {}
    for key in unique:
        cursor = start
        gaps = []
        for left_s, right_s in spans_by_key[key]:
            left, right = date.fromisoformat(left_s), date.fromisoformat(right_s)
            if left > cursor:
                gaps.append((cursor, left - DAY))
            cursor = max(cursor, right + DAY)
        if cursor <= end:
            gaps.append((cursor, end))
        out[key] = (bars_by_key[key], gaps)
    return out


def save(store, key, interval, first, last, rows):
    bars = [row for row in rows if first <= datetime.fromtimestamp(row["time"], IST).date() <= last]
    if not bars:
        return []
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("""INSERT INTO candle_cache_bars VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(instrument_key,interval,time) DO UPDATE SET open=excluded.open,high=excluded.high,
            low=excluded.low,close=excluded.close,volume=excluded.volume""",
            [(key, interval, bar["time"], day_key(bar["time"]), bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"])
             for bar in bars])
        neighbors = conn.execute("""SELECT min(start),max(end) FROM candle_cache_ranges
            WHERE instrument_key=? AND interval=? AND end>=? AND start<=?""",
            (key, interval, (first - DAY).isoformat(), (last + DAY).isoformat())).fetchone()
        if neighbors[0]:
            conn.execute("DELETE FROM candle_cache_ranges WHERE instrument_key=? AND interval=? AND end>=? AND start<=?",
                         (key, interval, (first - DAY).isoformat(), (last + DAY).isoformat()))
            first = min(first, date.fromisoformat(neighbors[0]))
            last = max(last, date.fromisoformat(neighbors[1]))
        conn.execute("INSERT INTO candle_cache_ranges VALUES (?,?,?,?)", (key, interval, first.isoformat(), last.isoformat()))
        conn.execute("""INSERT INTO candle_cache_meta(instrument_key,interval,last_bar_date,bar_count,last_fetched_at)
            SELECT ?,?,MAX(trade_date),COUNT(*),? FROM candle_cache_bars WHERE instrument_key=? AND interval=?
            ON CONFLICT(instrument_key,interval) DO UPDATE SET last_bar_date=excluded.last_bar_date,
            bar_count=excluded.bar_count,last_fetched_at=excluded.last_fetched_at""",
            (key, interval, datetime.now(UTC).isoformat(), key, interval))
    return bars


def usage(store, today, hits, requests):
    if not requests:
        return
    with store.connect() as conn:
        conn.execute("""INSERT INTO candle_cache_usage VALUES (?,?,?,?)
            ON CONFLICT(observed_date) DO UPDATE SET requests=requests+excluded.requests,
            full_hits=full_hits+excluded.full_hits,api_calls_saved=api_calls_saved+excluded.api_calls_saved""",
            (today.isoformat(), requests, hits, hits))


def stats(store):
    with store.connect() as conn:
        total = conn.execute("SELECT COUNT(DISTINCT instrument_key),COALESCE(SUM(bar_count),0) FROM candle_cache_meta").fetchone()
        latest = conn.execute("SELECT * FROM candle_cache_usage ORDER BY observed_date DESC LIMIT 1").fetchone()
    return {"total_instruments_cached": total[0], "total_bars": total[1],
            "cache_hit_rate_pct": round(latest["full_hits"] * 100 / latest["requests"], 2) if latest else None,
            "api_calls_saved": latest["api_calls_saved"] if latest else 0, "observed_date": latest["observed_date"] if latest else None}
