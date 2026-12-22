"""Incremental data acquisition for shortlisting (DS §10, U3 hybrid recovery).

Order of work: bhavcopy (injected fetch, validated, imported via exchange_archive) -> Upstox daily candles for small
gaps / priority instruments -> manual import prompt. Nothing here fabricates a bar, calls a real URL, or marks
non-confirmed data FRESH. All network access goes through injected callables (`market`, `fetch`).
"""
import asyncio
import json
import math
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha1
from typing import Callable

from fastapi.concurrency import run_in_threadpool

from backend import exchange_archive
from backend.lifecycle import IST
from backend.shortlist_features import EOD_SCHEMA
from backend.shortlist_types import Priority
from backend.upstox import FULL_QUOTES_PATH, QUOTE_BATCH_LIMIT, MarketError
from backend.upstox_algo_data import active_route

PROVISIONAL = "PROVISIONAL_QUOTE_EOD"
MAX_ATTEMPTS = 3
JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_recovery_jobs (
    exchange TEXT NOT NULL, session_date TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    reason TEXT, updated_at INTEGER, PRIMARY KEY(exchange,session_date)
);
"""

_ANY_BAR = """
SELECT instrument_key k, session_date d, 1 r, 'USER_IMPORTED_UDIFF' s FROM exchange_archive_bars
  WHERE instrument_key IN (SELECT value FROM json_each(:keys))
UNION ALL SELECT instrument_key, trade_date, 2, 'CANDLE_CACHE' FROM candle_cache_bars
  WHERE interval='1d' AND instrument_key IN (SELECT value FROM json_each(:keys))
UNION ALL SELECT instrument_key, session_date, 3, source FROM shortlist_eod_bars
  WHERE instrument_key IN (SELECT value FROM json_each(:keys))"""


def _venue(key: str) -> str:
    return "NSE" if key.startswith("NSE_") else "BSE"


def init(conn) -> None:
    conn.executescript(EOD_SCHEMA + JOBS_SCHEMA)


def missing_sessions(conn, keys: list[str], *, sessions: list[str]) -> dict[str, list[str]]:
    """Completed `sessions` after each instrument's newest bar of any source. Every key is present (empty = complete).
    ponytail: only the tail gap is detected; interior holes (suspensions) are never refetched or invented."""
    sessions = sorted(sessions)
    last = dict(tuple(r) for r in conn.execute(f"SELECT k, MAX(d) FROM ({_ANY_BAR}) GROUP BY k", {"keys": json.dumps(keys)}))
    return {k: [d for d in sessions if d > last.get(k, "")] for k in keys}


def reusable_quotes(conn, keys: list[str], *, now: int, max_age_s: int) -> dict[str, dict]:
    """Normalized quotes already observed today (discovery_visits) or recently (market_observations)."""
    if max_age_s <= 0:
        return {}
    day, out, arg = datetime.fromtimestamp(now, IST).date().isoformat(), {}, json.dumps(keys)
    for sql, args in (("SELECT quote FROM discovery_visits WHERE day=? AND quote->>'instrument_key' IN "
                       "(SELECT value FROM json_each(?))", (day, arg)),
                      ("SELECT quote FROM market_observations WHERE retrieved>=? AND quote->>'instrument_key' IN "
                       "(SELECT value FROM json_each(?))", (now - max_age_s, arg))):
        try:
            rows = conn.execute(sql, args).fetchall()
        except sqlite3.OperationalError:  # table absent: nothing to reuse
            continue
        for (body,) in rows:
            try:
                q = json.loads(body)
                key, at = q["instrument_key"], float(q["fetched_at"])
            except (TypeError, ValueError, KeyError):
                continue
            if -5 <= now - at <= max_age_s and (key not in out or at > out[key]["fetched_at"]):
                out[key] = q
    return out


def _is_auth_error(err) -> bool:
    return isinstance(err, MarketError) and err.status in (401, 403)


async def _run_all(scheduler, jobs: dict, *, rounds: int = 4, on_progress=None):
    """jobs: signature -> (priority, async fn). Retries 429s (budget pause) and transient 502/503/504 up to 2 attempts
    with bounded exponential backoff; aborts remaining queued batches immediately on terminal 401/403 auth errors;
    a batch that already succeeded is never resubmitted. Returns (results, errors)."""
    results, errors, pending = {}, {}, dict(jobs)
    transient_tries: dict[str, int] = {}
    for round_idx in range(rounds):
        futs = {sig: scheduler.submit(sig, pr, "upstox_read", fn, uses_read=True) for sig, (pr, fn) in pending.items()}
        auth_err: list[MarketError | None] = [None]
        sigs = list(futs)

        def _on_done(fut):
            if fut.cancelled():
                return
            exc = fut.exception()
            if _is_auth_error(exc):
                if auth_err[0] is None:
                    auth_err[0] = exc
                for other_sig in sigs:
                    scheduler.cancel(other_sig, "AUTH_FAILED")
            elif exc is None and on_progress is not None:
                on_progress()

        for fut in futs.values():
            fut.add_done_callback(_on_done)
        done = await asyncio.gather(*futs.values(), return_exceptions=True)
        pending = {}
        backoff_s = 0.0
        for sig, r in zip(futs, done):  # errors persist across rounds; a later success clears its own entry
            if isinstance(r, asyncio.CancelledError) and auth_err[0] is not None:
                errors[sig] = auth_err[0]
            elif _is_auth_error(r):
                if auth_err[0] is None:
                    auth_err[0] = r
                errors[sig] = r
            elif isinstance(r, MarketError) and r.status == 429:
                pending[sig] = jobs[sig]
                errors[sig] = r
            elif isinstance(r, MarketError) and r.status in (502, 503, 504) and transient_tries.get(sig, 0) < 1:
                transient_tries[sig] = transient_tries.get(sig, 0) + 1
                pending[sig] = jobs[sig]
                errors[sig] = r
                backoff_s = max(backoff_s, min(1.5, 0.2 * (2 ** round_idx)))
            elif isinstance(r, BaseException):
                errors[sig] = r
            else:
                results[sig] = r
                errors.pop(sig, None)
        if auth_err[0] is not None:
            for sig in pending:
                errors[sig] = auth_err[0]
            break
        if not pending:
            break
        if backoff_s > 0:
            await asyncio.sleep(backoff_s)
    return results, errors


def _reuse(store, keys, now, max_age_s):
    with store.connect() as conn:
        return reusable_quotes(conn, keys, now=now, max_age_s=max_age_s)


class PartialQuoteError(Exception):
    """Some quote batches failed. `records` = every successful + cache-reused quote (as bulk_quotes returns);
    `failed` = instrument_key -> reason for keys in a failed batch."""

    def __init__(self, records: dict, failed: dict[str, str], *, auth_failed: bool = False):
        self.records, self.failed, self.auth_failed = records, failed, auth_failed
        super().__init__(f"{len(failed)} quote keys failed ({len(records)} kept): {next(iter(failed.values()), '')}")


async def bulk_quotes(market, settings, scheduler, keys: list[str], *, priority: Priority, now: int, max_age_s: int,
                      store, on_progress=None) -> dict[str, dict]:
    """Reusable normalized quotes + raw full-quote records for the rest (batches of <=500, caller order kept so
    priority keys go first). Unrecovered batches raise PartialQuoteError carrying everything that did succeed."""
    out = await run_in_threadpool(_reuse, store, keys, now, max_age_s)
    todo = [k for k in dict.fromkeys(keys) if k not in out]
    jobs, batches = {}, {}
    algo = await run_in_threadpool(active_route, market, store)  # None unless the flag is on and both tokens exist
    routes = [lambda p: market.get(settings, FULL_QUOTES_PATH, p)] + ([lambda p: algo.get(FULL_QUOTES_PATH, p)] if algo else [])
    for n, i in enumerate(range(0, len(todo), QUOTE_BATCH_LIMIT)):
        batch = todo[i:i + QUOTE_BATCH_LIMIT]

        async def fetch(batch=batch, start=n % len(routes)):
            """Round-robin start route; if it fails (incl. its own 429 cooldown) the other route serves the batch."""
            errors = []
            for route in routes[start:] + routes[:start]:
                try:
                    data = await run_in_threadpool(route, {"instrument_key": ",".join(batch)})
                    if not isinstance(data, dict):
                        raise MarketError("Unexpected Upstox market quotes response", 502)
                    return data
                except MarketError as e:
                    errors.append(e)
            raise next((e for e in errors if e.status == 429), errors[0])  # a 429 anywhere keeps _run_all's retry
        sig = "quotes:" + sha1(",".join(sorted(batch)).encode()).hexdigest()
        jobs[sig], batches[sig] = (priority, fetch), batch
    results, errors = await _run_all(scheduler, jobs, on_progress=on_progress)
    wanted = set(todo)
    for data in results.values():
        for record in data.values():
            token = record.get("instrument_token") if isinstance(record, dict) else None
            if token in wanted:
                out[token] = record
    if errors:
        raise PartialQuoteError(out, {k: str(e) for sig, e in errors.items() for k in batches[sig]},
                                auth_failed=any(_is_auth_error(e) for e in errors.values()))
    return out


def _positive(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def eod_bars_from_quotes(raw: dict[str, dict], *, session_date: str) -> list[tuple]:
    """(key, date, open, high, low, close, volume) from raw full quotes. A quote is skipped unless its last trade is
    on `session_date` (never relabel a stale quote as that day's bar), OHLC is sane and volume > 0.
    UNVERIFIED mapping (DS risk 1): open/high/low from `ohlc`, close = `last_price`; bars stay PROVISIONAL."""
    rows = []
    for key, r in raw.items():
        ohlc = r.get("ohlc") if isinstance(r, dict) else None
        if not isinstance(ohlc, dict):
            continue
        o, h, l, c = (_positive(ohlc.get("open")), _positive(ohlc.get("high")), _positive(ohlc.get("low")),
                      _positive(r.get("last_price")))
        v = _positive(r.get("volume"))
        stamp = _positive(r.get("last_trade_time"))
        if None in (o, h, l, c, v, stamp) or not l <= min(o, c) <= max(o, c) <= h:
            continue
        if datetime.fromtimestamp(stamp / 1000, IST).date().isoformat() != session_date:
            continue
        rows.append((key, session_date, o, h, l, c, int(v)))
    return rows


def save_eod_bars(conn, rows, *, now: int) -> int:
    for i in range(0, len(rows), 250):
        conn.executemany("INSERT OR REPLACE INTO shortlist_eod_bars VALUES (?,?,?,?,?,?,?,?,?)",
                         [(*r, PROVISIONAL, now) for r in rows[i:i + 250]])
        conn.commit()
    return len(rows)


def confirm_eod(conn) -> int:
    """Drop provisional bars that an archive or 1d candle bar for the same date supersedes."""
    n = conn.execute("""DELETE FROM shortlist_eod_bars WHERE source=? AND (
        EXISTS(SELECT 1 FROM exchange_archive_bars a WHERE a.instrument_key=shortlist_eod_bars.instrument_key
               AND a.session_date=shortlist_eod_bars.session_date)
        OR EXISTS(SELECT 1 FROM candle_cache_bars c WHERE c.instrument_key=shortlist_eod_bars.instrument_key
               AND c.interval='1d' AND c.trade_date=shortlist_eod_bars.session_date))""", (PROVISIONAL,)).rowcount
    conn.commit()
    return n


def _eod_needed(store, keys, session_date):
    with store.connect() as conn:
        init(conn)
        have = {r[0] for r in conn.execute(f"SELECT k FROM ({_ANY_BAR}) WHERE d=:d", {"keys": json.dumps(keys), "d": session_date})}
    return [k for k in keys if k not in have]


def _save_eod(store, rows, now):
    with store.connect() as conn:
        return save_eod_bars(conn, rows, now=now)


async def acquire_eod(market, settings, scheduler, store, keys: list[str], *, session_date: str, now: int,
                      priority: Priority = Priority.P3_PROMOTION) -> int:
    """After-close provisional bars for keys with no bar of any source on `session_date`; a rerun fetches nothing."""
    todo = await run_in_threadpool(_eod_needed, store, keys, session_date)
    if not todo:
        return 0
    raw = await bulk_quotes(market, settings, scheduler, todo, priority=priority, now=now, max_age_s=0, store=store)
    return await run_in_threadpool(_save_eod, store, eod_bars_from_quotes(raw, session_date=session_date), now)


def _ranges(dates: list[str]) -> list[tuple[str, str]]:
    """Contiguous runs: consecutive days, or Friday -> Monday."""
    out = []
    for d in sorted(dates):
        cur = date.fromisoformat(d)
        if out:
            prev = date.fromisoformat(out[-1][1])
            if cur - prev == timedelta(days=1) or (prev.weekday() == 4 and cur - prev == timedelta(days=3)):
                out[-1] = (out[-1][0], d)
                continue
        out.append((d, d))
    return out


async def backfill(market, settings, scheduler, store, plan: dict[str, list[str]], *, first: set[str],
                   symbols: dict[str, str]) -> dict:
    """Daily candles for each missing contiguous range only. `symbols` maps instrument_key -> symbol (an unknown
    symbol is skipped, never guessed). Failures stay missing and are reported; rerun to resume (the candle cache
    persists what succeeded)."""
    jobs, skipped = {}, []
    algo = await run_in_threadpool(active_route, market, store)
    clients = [(market, settings)] + ([(algo.market, algo.settings_for(settings))] if algo else [])
    for key, dates in plan.items():
        if not dates:
            continue
        if key not in symbols:
            skipped.append(key)
            continue
        for a, b in _ranges(dates):
            async def fn(sym=symbols[key], a=a, b=b, start=len(jobs) % len(clients)):
                errors = []  # cache-first lives inside market.candles; the other route only serves a failed one
                for client, config in clients[start:] + clients[:start]:
                    try:
                        return await run_in_threadpool(client.candles, config, sym, "1d", date.fromisoformat(a),
                                                       date.fromisoformat(b), store=store)
                    except MarketError as e:
                        errors.append(e)
                raise next((e for e in errors if e.status == 429), errors[0])
            jobs[f"candles:{key}:{a}:{b}"] = (Priority.P2_REEVAL if key in first else Priority.P5_BACKFILL, fn)
    results, errors = await _run_all(scheduler, jobs)
    return {"ranges": len(jobs), "bars": sum(len(v) for v in results.values()), "done": sorted(results),
            "failed": {s: str(e) for s, e in errors.items()}, "skipped": skipped}


def bhavcopy_prompt(conn, missing: dict[str, list[str]], *, threshold: float = 0.2) -> list[dict]:
    """Manual-import prompts: (exchange, date) where >20% of that exchange's examined instruments lack the date and
    no file is imported yet. `missing` must contain every examined key (empty list = complete)."""
    total = Counter(_venue(k) for k in missing)
    count = defaultdict(int)
    for key, dates in missing.items():
        for d in dates:
            count[_venue(key), d] += 1
    try:
        imported = {tuple(r) for r in conn.execute("SELECT exchange,session_date FROM exchange_archive_files")}
    except sqlite3.OperationalError:
        imported = set()
    return [{"exchange": ex, "session_date": d, "missing_instruments": n} for (ex, d), n in sorted(count.items())
            if n / total[ex] > threshold and (ex, d) not in imported]


@dataclass(frozen=True)
class BhavcopySource:
    """No official URL is configured. url_template stays empty and UNVERIFIED until the user's "Check source" passes
    (reachable, robots/terms allow it, parses). Placeholders: {exchange} {date} {compact}."""
    exchange: str
    url_template: str = ""
    status: str = "UNVERIFIED"
    enabled: bool = False

    @property
    def usable(self) -> bool:
        return self.enabled and self.status == "VERIFIED" and bool(self.url_template)


DEFAULT_SOURCES = {ex: BhavcopySource(ex) for ex in ("NSE", "BSE")}


def _set_job(store, ex, d, state, reason, now):
    with store.connect() as conn:
        init(conn)
        conn.execute("""INSERT INTO shortlist_recovery_jobs VALUES (?,?,?,?,?,?) ON CONFLICT(exchange,session_date) DO UPDATE
            SET state=excluded.state, reason=excluded.reason, updated_at=excluded.updated_at,
            attempts=attempts+(excluded.state IN ('DONE','FAILED'))""", (ex, d, state, int(state in ("DONE", "FAILED")), reason, now))
        conn.commit()


def _get_job(store, ex, d):
    with store.connect() as conn:
        init(conn)
        row = conn.execute("SELECT state,attempts FROM shortlist_recovery_jobs WHERE exchange=? AND session_date=?", (ex, d)).fetchone()
    return tuple(row) if row else (None, 0)


def _validate_import(store, content, ex, d):
    stamp = exchange_archive.parse_report(content, ex)[0]  # raises ValueError on anything malformed
    if stamp != d:
        raise ValueError(f"File is for {stamp}, expected {d}")
    return exchange_archive.import_report(store, content, ex)


async def recover_bhavcopy(store, wanted: list[tuple[str, str]], *, fetch: Callable[[str], bytes | None],
                           sources: dict[str, BhavcopySource] = DEFAULT_SOURCES, now: int) -> dict[str, str]:
    """Try (exchange, date) pairs in the given priority order. `fetch(url) -> bytes` is injected (tests: a mock).
    Resumable: DONE pairs are skipped, FAILED ones retry up to MAX_ATTEMPTS. Returns "EX:date" -> state."""
    today, report = datetime.fromtimestamp(now, IST).date().isoformat(), {}
    for ex, d in wanted:
        if d >= today:
            continue
        state, attempts = await run_in_threadpool(_get_job, store, ex, d)
        src = sources.get(ex)
        if state == "DONE" or (state == "FAILED" and attempts >= MAX_ATTEMPTS):
            report[f"{ex}:{d}"] = state if state == "DONE" else "MANUAL_REQUIRED"
            continue
        if not src or not src.usable:
            new, reason, content = "MANUAL_REQUIRED", "Bhavcopy source is UNVERIFIED or disabled; import the file manually", None
        else:
            try:
                url = src.url_template.format(exchange=ex, date=d, compact=d.replace("-", ""))
                content = await run_in_threadpool(fetch, url)
                if not content:
                    raise ValueError("No file returned")
                await run_in_threadpool(_validate_import, store, content, ex, d)
                new, reason = "DONE", None
            except Exception as e:  # noqa: BLE001 - one bad file must not stop the rest; recorded and retried/manual
                new, reason = "FAILED", str(e)[:200]
        await run_in_threadpool(_set_job, store, ex, d, new, reason, now)
        report[f"{ex}:{d}"] = new
    return report


def _detect(store, keys, sessions):
    with store.connect() as conn:
        init(conn)
        return missing_sessions(conn, keys, sessions=sessions)


def _wanted_dates(missing: dict[str, list[str]], priority_keys: list[str]) -> list[tuple[str, str]]:
    """(exchange, date) pairs: dates missed by open positions / shortlisted names first (their order), then newest."""
    rank = {k: i for i, k in enumerate(priority_keys)}
    best = {}
    for key, dates in missing.items():
        for d in dates:
            pair = (_venue(key), d)
            best[pair] = min(best.get(pair, len(rank)), rank.get(key, len(rank)))
    return sorted(best, key=lambda p: (best[p], -int(p[1].replace("-", "")), p[0]))


async def recover_missing(store, market, settings, scheduler, *, keys: list[str], symbols: dict[str, str],
                          sessions: list[str], priority_keys: list[str], fetch, now: int,
                          sources: dict[str, BhavcopySource] = DEFAULT_SOURCES, small_gap: int = 5) -> dict:
    """U3 hybrid startup recovery. `priority_keys` = open positions first, then shortlisted (subset of `keys`).
    1 detect  2 bhavcopy (validated + imported)  3 Upstox candles for priority keys and small isolated gaps
    (excluding exchange-wide unimported bhavcopy dates for non-priority symbols)  4 prompt the rest."""
    missing = await run_in_threadpool(_detect, store, keys, sessions)
    wanted = _wanted_dates(missing, priority_keys)
    bhav = await recover_bhavcopy(store, wanted, fetch=fetch, sources=sources, now=now) if wanted else {}
    missing = await run_in_threadpool(_detect, store, keys, sessions)

    def prompts():
        with store.connect() as conn:
            return bhavcopy_prompt(conn, missing)

    pre_prompts = await run_in_threadpool(prompts)
    bulk_unimported = {(p["exchange"], p["session_date"]) for p in pre_prompts}
    first = set(priority_keys)
    plan = {}
    for k, dates in missing.items():
        if not dates:
            continue
        if k in first:
            plan[k] = dates
        elif len(dates) <= small_gap:
            isolated = [d for d in dates if (_venue(k), d) not in bulk_unimported]
            if isolated:
                plan[k] = isolated
    candles = await backfill(market, settings, scheduler, store, plan, first=first, symbols=symbols)
    missing = await run_in_threadpool(_detect, store, keys, sessions)
    return {"bhavcopy": bhav, "candles": candles, "manual_import": await run_in_threadpool(prompts),
            "still_missing": {k: d for k, d in missing.items() if d}}


def data_freshness(conn, keys: list[str], *, session: str) -> dict[str, str]:
    """FRESH only when a confirmed (archive/candle) bar exists for `session`. Provisional -> AGING, older -> STALE,
    none -> UNAVAILABLE. Callers must treat anything but FRESH as not executable."""
    best = {r[0]: (r[1], r[2]) for r in conn.execute(
        f"SELECT k,d,s FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY k ORDER BY d DESC, r) n FROM ({_ANY_BAR})) WHERE n=1",
        {"keys": json.dumps(keys)})}
    out = {}
    for k in keys:
        d, s = best.get(k, (None, None))
        out[k] = ("UNAVAILABLE" if d is None else "STALE" if d < session else "AGING" if s == PROVISIONAL else "FRESH")
    return out
