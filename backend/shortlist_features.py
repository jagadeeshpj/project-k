"""Stage-1 features: one set-based SQLite pass (window functions + conditional aggregates), no numpy.

Bar precedence per (instrument, date): exchange archive > candle cache (1d) > provisional EOD quote bars.
"""
import json
import time
from dataclasses import dataclass
from hashlib import sha256
from math import sqrt
from typing import Iterator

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
     "WHERE instrument_key IN (SELECT value FROM json_each(?))"),
    ("SELECT instrument_key,trade_date,high,low,close,volume,'CANDLE_CACHE',NULL,NULL FROM candle_cache_bars "
     "WHERE interval='1d' AND instrument_key IN (SELECT value FROM json_each(?))"),
    ("SELECT instrument_key,session_date,high,low,close,volume,source,NULL,NULL FROM shortlist_eod_bars "
     "WHERE instrument_key IN (SELECT value FROM json_each(?))"),
)


def _series(conn, keys):
    """Best bar per (instrument, date) by source precedence, oldest first: {key: [(d,h,l,c,v,source,prior,symbol)]}."""
    arg, best = json.dumps(keys), {}
    for sql in _SOURCES:  # higher-precedence sources run first, so setdefault keeps the winner
        for k, d, h, l, c, v, s, p, sym in conn.execute(sql, (arg,)):
            best.setdefault(k, {}).setdefault(d, (d, h, l, c, v, s, p, sym))
    return {k: [by[d] for d in sorted(by)] for k, by in best.items()}


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _sum(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) if xs else None


def _feature_row(key, bars):
    """The aggregates _FEATURES_SQL yields for one instrument (same names), in one Python pass over its bars."""
    brk, last_c = None, None
    for d, _h, _l, c, _v, _s, p, _sym in bars:
        if p is not None and last_c is not None and abs(p - last_c) > 0.011:
            brk = d
        last_c = c
    if brk:
        bars = [b for b in bars if b[0] >= brk]
    bars = bars[-253:]
    n = len(bars)
    recent = bars[::-1]  # recent[i-1] is session i of the SQL (i=1 newest)
    c = [b[3] for b in recent]
    chg = [(c[j] / c[j + 1] - 1) * 100 if j + 1 < n else None for j in range(n)]
    tr = [max(b[1] - b[2], abs(b[1] - c[j + 1]), abs(b[2] - c[j + 1])) if j + 1 < n else None for j, b in enumerate(recent)]
    run, dd = None, []
    for x in c[:252][::-1]:  # oldest first among the latest 252
        run = x if run is None else max(run, x)
        dd.append(x / run - 1)
    turn = sorted(b[3] * b[4] for b in recent[:21])
    mid = len(turn)

    def at(i):
        return c[i - 1] if n >= i else None

    def squares(xs):
        return _sum([x * x if x is not None else None for x in xs])
    return {"k": key, "sym": max((b[7] for b in bars if b[7]), default=None), "n": n, "d1": recent[0][0], "s1": recent[0][5],
            "bd": brk, "c1": c[0], "c2": at(2), "c22": at(22), "c64": at(64), "c127": at(127), "c253": at(253),
            "gains": sum(x for x in chg[:14] if x is not None and x > 0), "losses": sum(-x for x in chg[:14] if x is not None and x < 0),
            "sma20": _avg(c[:20]), "sma50a": _avg(c[:50]), "sma50b": _avg(c[10:60]),
            "hi20": max((b[1] for b in recent[1:21]), default=None), "hi252": max(b[1] for b in recent[:252]),
            "v1": recent[0][4], "vavg": _avg([b[4] for b in recent[1:21]]), "atr": _avg(tr[:14]),
            "a10": _sum(chg[:10]), "b10": squares(chg[:10]), "a20": _sum(chg[:20]), "b20": squares(chg[:20]),
            "a50": _sum(chg[:50]), "b50": squares(chg[:50]),
            "mdd": min(dd, default=None), "med": (turn[(mid - 1) // 2] + turn[mid // 2]) / 2 if mid else None}


def feature_rows(conn, keys):
    """Per-instrument aggregates. Python replaces the window-function query, which stays as _FEATURES_SQL: the
    reference the parity test compares against (it measured about 5x slower on 5,000 x 260 bars)."""
    return {k: _feature_row(k, bars) for k, bars in _series(conn, keys).items() if bars}


def _latest(conn, keys):
    """{key: (date, source, close)} of each instrument's newest bar; ties go to the higher-precedence source."""
    arg, out = json.dumps(keys), {}
    for sql in ("SELECT instrument_key,MAX(session_date),'USER_IMPORTED_UDIFF',close FROM exchange_archive_bars "
                "WHERE instrument_key IN (SELECT value FROM json_each(?)) GROUP BY instrument_key",
                "SELECT instrument_key,MAX(trade_date),'CANDLE_CACHE',close FROM candle_cache_bars WHERE interval='1d' "
                "AND instrument_key IN (SELECT value FROM json_each(?)) GROUP BY instrument_key",
                "SELECT instrument_key,MAX(session_date),source,close FROM shortlist_eod_bars "
                "WHERE instrument_key IN (SELECT value FROM json_each(?)) GROUP BY instrument_key"):
        for k, d, src, c in conn.execute(sql, (arg,)):
            if k not in out or d > out[k][0]:
                out[k] = (d, src, c)
    return out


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


def _hash(key, date, source, close, reference):
    return sha256(f"{CALC_VERSION}|{date}|{source}|{close}|{reference.get(_venue(key))}".encode()).hexdigest()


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
    # ponytail: change = newest bar date/source/close (+ reference date, calc version); a backfill of older bars is not seen.
    reference = reference or {}
    latest = _latest(conn, keys)
    stored = dict(conn.execute("SELECT instrument_key,inputs_hash FROM shortlist_features WHERE instrument_key IN "
                               "(SELECT value FROM json_each(?))", (json.dumps(keys),)))
    return [k for k in keys if stored.get(k) != _hash(k, *(latest.get(k) or ("", "", "")), reference)]


def compute_features(conn, keys: list[str], *, reference: dict[str, str], symbols: dict[str, str] | None = None) -> list[FeatureRow]:
    symbols = symbols or {}
    venues = {_venue(k) for k in keys}
    bench = [BENCHMARKS[v] for v in sorted(venues)]
    rows = feature_rows(conn, list(keys) + bench)
    bench_ret = {}
    for venue in venues:
        r = rows.get(BENCHMARKS[venue])
        bench_ret[venue] = (r["d1"], _ratio(r["c1"], r["c64"])) if r and r["n"] >= 64 else (None, None)
    out = []
    for key in keys:
        r, reasons = rows.get(key), []
        if r is None:
            out.append(FeatureRow(key, symbols.get(key) or key.split("|")[-1], "", 0, "", dict.fromkeys(METRICS),
                                  "No bars available", _hash(key, "", "", "", reference)))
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
        out.append(FeatureRow(key, r["sym"] or symbols.get(key) or key.split("|")[-1], r["d1"], r["n"], r["s1"], m,
                              "; ".join(reasons) or None, _hash(key, r["d1"], r["s1"], r["c1"], reference)))
    return out


def save_features(conn, rows: list[FeatureRow]) -> int:
    now = int(time.time())
    conn.executemany("INSERT OR REPLACE INTO shortlist_features VALUES (?,?,?,?,?,?,?,?,?,?)",
                     [(r.instrument_key, r.symbol, r.session_date, CALC_VERSION, r.inputs_hash, now, r.bars, r.source,
                       json.dumps(r.metrics), r.reason) for r in rows])
    return len(rows)


def load_features(conn, keys: list[str] | None = None) -> dict[str, FeatureRow]:
    sql = "SELECT * FROM shortlist_features"
    args = ()
    if keys is not None:
        sql += " WHERE instrument_key IN (SELECT value FROM json_each(?))"
        args = (json.dumps(keys),)
    return {r[0]: FeatureRow(r[0], r[1], r[2], r[6], r[7], json.loads(r[8]), r[9], r[4]) for r in conn.execute(sql, args)}


def stream_features(store, keys: list[str], *, chunk: int, reference: dict[str, str]) -> Iterator[list[FeatureRow]]:
    """Yield chunks in key order; only changed instruments are recomputed, one commit per chunk."""
    for start in range(0, len(keys), chunk):
        part = keys[start:start + chunk]
        with store.connect() as conn:
            init(conn)
            changed = changed_instruments(conn, part, reference=reference)
            if changed:
                save_features(conn, compute_features(conn, changed, reference=reference))
            cached = load_features(conn, part)
        yield [cached[k] for k in part]
