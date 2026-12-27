"""Stage-1 features: one set-based SQLite pass (window functions + conditional aggregates), no numpy.

Bar precedence per (instrument, date): exchange archive > candle cache (1d) > provisional EOD quote bars.
"""
import json
import time
from dataclasses import dataclass
from hashlib import sha256
from itertools import groupby
from math import sqrt
from operator import itemgetter
from typing import Iterator
from zlib import crc32

from backend.upstox import INDEX_KEYS

CALC_VERSION = "shortlist-v1"
BENCHMARKS = {"NSE": INDEX_KEYS["NIFTY 50"], "BSE": INDEX_KEYS["SENSEX"]}
NO_REFERENCE_BAR = "No verified bar for the reference session"
METRICS = ("close", "prior_close", "return_21", "return_63", "return_126", "return_252", "rsi_14", "sma20_dist_pct",
           "sma50_slope_pct", "high_20_breakout", "dist_52w_high_pct", "rel_volume", "atr14_pct", "vol_21",
           "vol_10_50_ratio", "max_drawdown_252", "median_turnover_21", "rs_63")

SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_features (
    instrument_key TEXT PRIMARY KEY, symbol TEXT, session_date TEXT, calc_version TEXT, inputs_hash TEXT,
    computed_at INTEGER, bars INTEGER, source TEXT, metrics TEXT, reason TEXT
);
"""
EOD_SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_eod_bars (
    instrument_key TEXT NOT NULL, session_date TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL, volume INTEGER,
    source TEXT DEFAULT 'PROVISIONAL_QUOTE_EOD', observed_at INTEGER, PRIMARY KEY(instrument_key,session_date)
);
CREATE INDEX IF NOT EXISTS shortlist_eod_latest ON shortlist_eod_bars(instrument_key,session_date DESC,close,source);
"""

_BEST = """
src AS (
  SELECT instrument_key k, session_date d, high h, low l, close c, volume v, 1 r, 'USER_IMPORTED_UDIFF' s, prior p, symbol sym
    FROM exchange_archive_bars WHERE instrument_key IN (SELECT value FROM json_each(:keys))
  UNION ALL
  SELECT instrument_key, trade_date, high, low, close, volume, 2, 'CANDLE_CACHE', NULL, NULL
    FROM candle_cache_bars WHERE interval='1d' AND instrument_key IN (SELECT value FROM json_each(:keys))
  UNION ALL
  SELECT instrument_key, session_date, high, low, close, volume, 3, source, NULL, NULL
    FROM shortlist_eod_bars WHERE instrument_key IN (SELECT value FROM json_each(:keys))
), best AS (
  SELECT k,d,h,l,c,v,s,p,sym FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY k,d ORDER BY r) rn FROM src) WHERE rn=1
)"""

_FEATURES_SQL = "WITH " + _BEST + """,
lagged AS (SELECT *, LAG(c) OVER (PARTITION BY k ORDER BY d) pc FROM best),
brk AS (SELECT k, MAX(d) bd FROM lagged WHERE p IS NOT NULL AND pc IS NOT NULL AND ABS(p-pc)>0.011 GROUP BY k),
cut AS (SELECT lagged.*, brk.bd FROM lagged LEFT JOIN brk ON brk.k=lagged.k WHERE brk.bd IS NULL OR lagged.d>=brk.bd),
ranked AS (SELECT *, ROW_NUMBER() OVER (PARTITION BY k ORDER BY d DESC) i FROM cut),
w AS (
  SELECT k,d,i,h,l,c,v,s,sym,bd,
    (c/LAG(c) OVER x-1)*100 chg,
    MAX(h-l, ABS(h-LAG(c) OVER x), ABS(l-LAG(c) OVER x)) tr,
    CASE WHEN i<=252 THEN c/MAX(CASE WHEN i<=252 THEN c END) OVER (PARTITION BY k ORDER BY d ROWS UNBOUNDED PRECEDING)-1 END dd,
    c*v turn
  FROM ranked WHERE i<=253 WINDOW x AS (PARTITION BY k ORDER BY d)
), med AS (
  SELECT k, AVG(turn) m FROM (SELECT k, turn, ROW_NUMBER() OVER (PARTITION BY k ORDER BY turn) rn,
      COUNT(*) OVER (PARTITION BY k) cnt FROM w WHERE i<=21)
  WHERE rn IN ((cnt+1)/2,(cnt+2)/2) GROUP BY k
)
SELECT w.k k, MAX(sym) sym, COUNT(*) n, MAX(CASE WHEN i=1 THEN d END) d1, MAX(CASE WHEN i=1 THEN s END) s1, MAX(bd) bd,
  MAX(CASE WHEN i=1 THEN c END) c1, MAX(CASE WHEN i=2 THEN c END) c2, MAX(CASE WHEN i=22 THEN c END) c22,
  MAX(CASE WHEN i=64 THEN c END) c64, MAX(CASE WHEN i=127 THEN c END) c127, MAX(CASE WHEN i=253 THEN c END) c253,
  SUM(CASE WHEN i<=14 AND chg>0 THEN chg ELSE 0 END) gains, SUM(CASE WHEN i<=14 AND chg<0 THEN -chg ELSE 0 END) losses,
  AVG(CASE WHEN i<=20 THEN c END) sma20, AVG(CASE WHEN i<=50 THEN c END) sma50a, AVG(CASE WHEN i BETWEEN 11 AND 60 THEN c END) sma50b,
  MAX(CASE WHEN i BETWEEN 2 AND 21 THEN h END) hi20, MAX(CASE WHEN i<=252 THEN h END) hi252,
  MAX(CASE WHEN i=1 THEN v END) v1, AVG(CASE WHEN i BETWEEN 2 AND 21 THEN v END) vavg,
  AVG(CASE WHEN i<=14 THEN tr END) atr,
  SUM(CASE WHEN i<=10 THEN chg END) a10, SUM(CASE WHEN i<=10 THEN chg*chg END) b10,
  SUM(CASE WHEN i<=20 THEN chg END) a20, SUM(CASE WHEN i<=20 THEN chg*chg END) b20,
  SUM(CASE WHEN i<=50 THEN chg END) a50, SUM(CASE WHEN i<=50 THEN chg*chg END) b50,
  MIN(dd) mdd, MAX(med.m) med
FROM w LEFT JOIN med ON med.k=w.k GROUP BY w.k"""


_SOURCES = (  # in precedence order: key, date, high, low, close, volume, source, prior close, symbol
    ("SELECT instrument_key,session_date,high,low,close,volume,'USER_IMPORTED_UDIFF',prior,symbol FROM exchange_archive_bars "
     "WHERE instrument_key IN (SELECT value FROM json_each(?)) ORDER BY instrument_key,session_date"),
    ("SELECT instrument_key,trade_date,high,low,close,volume,'CANDLE_CACHE',NULL,NULL FROM candle_cache_bars "
     "WHERE interval='1d' AND instrument_key IN (SELECT value FROM json_each(?)) ORDER BY instrument_key,trade_date"),
    ("SELECT instrument_key,session_date,high,low,close,volume,source,NULL,NULL FROM shortlist_eod_bars "
     "WHERE instrument_key IN (SELECT value FROM json_each(?)) ORDER BY instrument_key,session_date"),
)


_SOURCE_TABLES = (
    "SELECT 1 FROM exchange_archive_bars LIMIT 1",
    "SELECT 1 FROM candle_cache_bars WHERE interval='1d' LIMIT 1",
    "SELECT 1 FROM shortlist_eod_bars LIMIT 1",
)
_KEY_GETTER = itemgetter(0)


def _merge_sorted_bars(hi: list, lo: list) -> list:
    """Merge two sorted 9-tuple bar lists (k, d, h, l, c, v, s, p, sym); hi wins on equal date."""
    if lo[0][1] > hi[-1][1]:
        hi.extend(lo)
        return hi
    if hi[0][1] > lo[-1][1]:
        lo.extend(hi)
        return lo
    out = []
    i = j = 0
    nh, nl = len(hi), len(lo)
    while i < nh and j < nl:
        hd, ld = hi[i][1], lo[j][1]
        if hd < ld:
            out.append(hi[i]); i += 1
        elif ld < hd:
            out.append(lo[j]); j += 1
        else:
            out.append(hi[i]); i += 1; j += 1
    if i < nh:
        out.extend(hi[i:])
    elif j < nl:
        out.extend(lo[j:])
    return out


def _series(conn, keys):
    """Best bar per (instrument, date) by source precedence, oldest first: {key: [(k,d,h,l,c,v,source,prior,symbol)]}."""
    arg = json.dumps(keys)
    cur = conn.cursor()
    cur.row_factory = None
    out = {}
    for exists_sql, sql in zip(_SOURCE_TABLES, _SOURCES):
        if cur.execute(exists_sql).fetchone() is None:
            continue
        for k, group in groupby(cur.execute(sql, (arg,)), key=_KEY_GETTER):
            rows = list(group)
            existing = out.get(k)
            if existing is None:
                out[k] = rows
            else:
                out[k] = _merge_sorted_bars(existing, rows)
    return out


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _sum(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) if xs else None


def _feature_row(key, bars):
    """The aggregates _FEATURES_SQL yields for one instrument (same names), in one Python pass over its raw 9-tuples."""
    brk = None
    last_c = None
    for b in bars:
        p = b[7]
        c_val = b[4]
        if p is not None and last_c is not None and abs(p - last_c) > 0.011:
            brk = b[1]
        last_c = c_val
    if brk:
        bars = [b for b in bars if b[1] >= brk]
    if len(bars) > 253:
        bars = bars[-253:]
    n = len(bars)
    recent = bars[::-1]  # recent[i-1] is session i of the SQL (i=1 newest)
    c = [b[4] for b in recent]

    # Compute chg only for the latest 50 transitions (all that gains/losses/a10/a20/a50 use)
    n_chg = n - 1 if n <= 51 else 50
    gains = losses = 0.0
    a10 = b10 = a20 = b20 = a50 = b50 = 0.0
    for j in range(n_chg):
        ch = (c[j] / c[j + 1] - 1.0) * 100.0
        ch2 = ch * ch
        if j < 14:
            if ch > 0.0:
                gains += ch
            elif ch < 0.0:
                losses -= ch
        if j < 10:
            a10 += ch
            b10 += ch2
        if j < 20:
            a20 += ch
            b20 += ch2
        a50 += ch
        b50 += ch2

    # Compute true range only for the latest 14 transitions (all that atr uses)
    n_tr = n - 1 if n <= 15 else 14
    if n_tr > 0:
        tr_sum = 0.0
        for j in range(n_tr):
            b = recent[j]
            pc = c[j + 1]
            h = b[2]
            l = b[3]
            t1 = h - l
            t2 = h - pc
            if t2 < 0.0:
                t2 = -t2
            t3 = l - pc
            if t3 < 0.0:
                t3 = -t3
            tr_sum += t1 if t1 >= t2 and t1 >= t3 else (t2 if t2 >= t3 else t3)
        atr = tr_sum / n_tr
    else:
        atr = None

    # Max drawdown over the latest 252 closes (oldest first), no list allocation
    span_dd = n if n < 252 else 252
    if span_dd > 0:
        run = c[span_dd - 1]
        mdd = 0.0
        for j in range(span_dd - 2, -1, -1):
            x = c[j]
            if x > run:
                run = x
            else:
                dval = x / run - 1.0
                if dval < mdd:
                    mdd = dval
    else:
        mdd = None

    span_21 = n if n < 21 else 21
    turn = sorted(recent[j][4] * recent[j][5] for j in range(span_21))
    mid = span_21
    hi20 = None
    if n > 1:
        end_20 = n if n < 21 else 21
        hi20 = recent[1][2]
        for j in range(2, end_20):
            hj = recent[j][2]
            if hj > hi20:
                hi20 = hj
    hi252 = recent[0][2]
    for j in range(1, span_dd):
        hj = recent[j][2]
        if hj > hi252:
            hi252 = hj
    sym = None
    for b in bars:
        s8 = b[8]
        if s8 and (sym is None or s8 > sym):
            sym = s8
    has_chg = n_chg > 0
    return {
        "k": key, "sym": sym, "n": n, "d1": recent[0][1], "s1": recent[0][6],
        "bd": brk, "c1": c[0],
        "c2": c[1] if n >= 2 else None,
        "c22": c[21] if n >= 22 else None,
        "c64": c[63] if n >= 64 else None,
        "c127": c[126] if n >= 127 else None,
        "c253": c[252] if n >= 253 else None,
        "gains": gains, "losses": losses,
        "sma20": sum(c[:20]) / min(n, 20) if n else None,
        "sma50a": sum(c[:50]) / min(n, 50) if n else None,
        "sma50b": sum(c[10:60]) / (min(n, 60) - 10) if n > 10 else None,
        "hi20": hi20, "hi252": hi252,
        "v1": recent[0][5],
        "vavg": sum(recent[j][5] for j in range(1, min(n, 21))) / (min(n, 21) - 1) if n > 1 else None,
        "atr": atr,
        "a10": a10 if has_chg else None, "b10": b10 if has_chg else None,
        "a20": a20 if has_chg else None, "b20": b20 if has_chg else None,
        "a50": a50 if has_chg else None, "b50": b50 if has_chg else None,
        "mdd": mdd, "med": (turn[(mid - 1) // 2] + turn[mid // 2]) / 2 if mid else None,
    }


def feature_rows(conn, keys):
    """Per-instrument aggregates. Python replaces the window-function query, which stays as _FEATURES_SQL: the
    reference the parity test compares against (it measured about 5x slower on 5,000 x 260 bars)."""
    return {k: _feature_row(k, bars) for k, bars in _series(conn, keys).items() if bars}


_FINGERPRINT_SOURCES = (  # in precedence order: key, date, close, source
    ("SELECT instrument_key,session_date,close,'USER_IMPORTED_UDIFF' FROM exchange_archive_bars "
     "WHERE instrument_key IN (SELECT value FROM json_each(?)) ORDER BY instrument_key,session_date"),
    ("SELECT instrument_key,trade_date,close,'CANDLE_CACHE' FROM candle_cache_bars "
     "WHERE interval='1d' AND instrument_key IN (SELECT value FROM json_each(?)) ORDER BY instrument_key,trade_date"),
    ("SELECT instrument_key,session_date,close,source FROM shortlist_eod_bars "
     "WHERE instrument_key IN (SELECT value FROM json_each(?)) ORDER BY instrument_key,session_date"),
)
_NO_BARS_FP = ("", "", "", 0, "", "")


def _series_fingerprint(rows):
    """(last_date, last_source, last_close, bar_count, first_date, checksum) over date-sorted bar rows."""
    if not rows:
        return _NO_BARS_FP
    crc = 0
    if len(rows[0]) == 9:
        for b in rows:
            crc = crc32(f"{b[1]}|{b[4]}|".encode(), crc)
        last = rows[-1]
        return (last[1], last[6], last[4], len(rows), rows[0][1], f"{crc & 0xFFFFFFFF:08x}")
    for b in rows:
        crc = crc32(f"{b[1]}|{b[2]}|".encode(), crc)
    last = rows[-1]
    return (last[1], last[3], last[2], len(rows), rows[0][1], f"{crc & 0xFFFFFFFF:08x}")


def _fingerprints(conn, keys):
    """{key: (last_date, last_source, last_close, bar_count, first_date, checksum)} across merged bar sources."""
    arg = json.dumps(keys)
    cur = conn.cursor()
    cur.row_factory = None
    merged = {}
    for exists_sql, sql in zip(_SOURCE_TABLES, _FINGERPRINT_SOURCES):
        if cur.execute(exists_sql).fetchone() is None:
            continue
        for k, group in groupby(cur.execute(sql, (arg,)), key=_KEY_GETTER):
            rows = list(group)
            existing = merged.get(k)
            if existing is None:
                merged[k] = rows
            else:
                merged[k] = _merge_sorted_bars(existing, rows)
    return {k: _series_fingerprint(rows) for k, rows in merged.items() if rows}


@dataclass
class FeatureRow:
    instrument_key: str
    symbol: str
    session_date: str
    bars: int
    source: str
    metrics: dict
    reason: str | None
    inputs_hash: str


def init(conn) -> None:
    conn.executescript(SCHEMA + EOD_SCHEMA)


def _venue(key):
    return "NSE" if key.startswith("NSE_") else "BSE"


def _hash(key, date, source, close, bar_count, first_date, checksum, reference):
    return sha256(
        f"{CALC_VERSION}|{date}|{source}|{close}|{bar_count}|{first_date}|{checksum}|{reference.get(_venue(key))}".encode()
    ).hexdigest()


def _ratio(a, b, pct=True):
    if a is None or b in (None, 0):
        return None
    return (a / b - 1) * 100 if pct else a / b


def _std(total, squares, n):
    return sqrt(max(0.0, squares / n - (total / n) ** 2))


def _metrics(r):
    n = r["n"]
    m = dict.fromkeys(METRICS)
    m["close"], m["prior_close"] = r["c1"], r["c2"]
    for name, bars, col in (("return_21", 22, "c22"), ("return_63", 64, "c64"), ("return_126", 127, "c127"),
                            ("return_252", 253, "c253")):
        m[name] = _ratio(r["c1"], r[col]) if n >= bars else None
    if n >= 15:
        total = r["gains"] + r["losses"]
        m["rsi_14"] = 100 * r["gains"] / total if total else 50.0
        m["atr14_pct"] = r["atr"] / r["c1"] * 100
    if n >= 20:
        m["sma20_dist_pct"] = _ratio(r["c1"], r["sma20"])
    if n >= 60:
        m["sma50_slope_pct"] = _ratio(r["sma50a"], r["sma50b"])
    if n >= 21:
        m["high_20_breakout"] = r["c1"] > r["hi20"]
        m["rel_volume"] = _ratio(r["v1"], r["vavg"], pct=False)
        m["vol_21"] = _std(r["a20"], r["b20"], 20)
        m["median_turnover_21"] = r["med"]
    if n >= 51:
        d50 = _std(r["a50"], r["b50"], 50)
        m["vol_10_50_ratio"] = _std(r["a10"], r["b10"], 10) / d50 if d50 else None
    if n >= 252:
        m["dist_52w_high_pct"] = _ratio(r["c1"], r["hi252"])
        m["max_drawdown_252"] = r["mdd"] * 100
    return m


def changed_instruments(conn, keys: list[str], *, reference: dict[str, str] | None = None) -> list[str]:
    # Fingerprint covers calc version, reference date, newest bar (date, source, close), bar count, first date, and crc32(date, close).
    reference = reference or {}
    fps = _fingerprints(conn, keys)
    stored = dict(conn.execute("SELECT instrument_key,inputs_hash FROM shortlist_features WHERE instrument_key IN "
                               "(SELECT value FROM json_each(?))", (json.dumps(keys),)))
    return [k for k in keys if stored.get(k) != _hash(k, *(fps.get(k) or _NO_BARS_FP), reference)]


def compute_features(conn, keys: list[str], *, reference: dict[str, str], symbols: dict[str, str] | None = None) -> list[FeatureRow]:
    symbols = symbols or {}
    venues = {_venue(k) for k in keys}
    bench = [BENCHMARKS[v] for v in sorted(venues)]
    series = _series(conn, list(keys) + bench)
    rows = {k: _feature_row(k, bars) for k, bars in series.items() if bars}
    bench_ret = {}
    for venue in venues:
        r = rows.get(BENCHMARKS[venue])
        bench_ret[venue] = (r["d1"], _ratio(r["c1"], r["c64"])) if r and r["n"] >= 64 else (None, None)
    out = []
    for key in keys:
        r, reasons = rows.get(key), []
        if r is None:
            out.append(FeatureRow(key, symbols.get(key) or key.split("|")[-1], "", 0, "", dict.fromkeys(METRICS),
                                  "No bars available", _hash(key, *_NO_BARS_FP, reference)))
            continue
        m = _metrics(r)
        bdate, bret = bench_ret[_venue(key)]
        if m["return_63"] is not None and bret is not None and bdate == r["d1"]:
            m["rs_63"] = m["return_63"] - bret
        if r["bd"]:
            reasons.append(f"Corporate-action price break at {r['bd']}; series truncated")
        ref = reference.get(_venue(key))
        if ref and r["d1"] != ref:
            reasons.append(NO_REFERENCE_BAR)
        fp = _series_fingerprint(series[key])
        out.append(FeatureRow(key, r["sym"] or symbols.get(key) or key.split("|")[-1], r["d1"], r["n"], r["s1"], m,
                              "; ".join(reasons) or None, _hash(key, *fp, reference)))
    return out


def save_features(conn, rows: list[FeatureRow]) -> int:
    now = int(time.time())
    conn.executemany("INSERT OR REPLACE INTO shortlist_features VALUES (?,?,?,?,?,?,?,?,?,?)",
                     [(r.instrument_key, r.symbol, r.session_date, CALC_VERSION, r.inputs_hash, now, r.bars, r.source,
                       json.dumps(r.metrics), r.reason) for r in rows])
    return len(rows)


def load_features(conn, keys: list[str] | None = None) -> dict[str, FeatureRow]:
    sql = "SELECT instrument_key,symbol,session_date,inputs_hash,bars,source,metrics,reason FROM shortlist_features"
    args = ()
    if keys is not None:
        sql += " WHERE instrument_key IN (SELECT value FROM json_each(?))"
        args = (json.dumps(keys),)
    cur = conn.cursor()
    cur.row_factory = None
    loads = json.loads
    return {r[0]: FeatureRow(r[0], r[1], r[2], r[4], r[5], loads(r[6]), r[7], r[3]) for r in cur.execute(sql, args)}


def stream_features(store, keys: list[str], *, chunk: int, reference: dict[str, str]) -> Iterator[list[FeatureRow]]:
    """Yield chunks in key order; only changed instruments are recomputed, one commit per chunk."""
    if not keys:
        return
    with store.connect() as conn:
        init(conn)
    for start in range(0, len(keys), chunk):
        part = keys[start:start + chunk]
        with store.connect() as conn:
            changed = changed_instruments(conn, part, reference=reference)
            result_map = {}
            if changed:
                computed = compute_features(conn, changed, reference=reference)
                save_features(conn, computed)
                for row in computed:
                    result_map[row.instrument_key] = row
                if len(changed) < len(part):
                    changed_set = set(changed)
                    unchanged = [k for k in part if k not in changed_set]
                    result_map.update(load_features(conn, unchanged))
            else:
                result_map = load_features(conn, part)
        yield [result_map[k] for k in part]
