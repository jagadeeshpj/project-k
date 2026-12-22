"""Local import of NSE/BSE UDiFF cash-equity reports for research."""

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO, StringIO
import json
import re
import sqlite3
from typing import Literal
from zipfile import BadZipFile, ZipFile

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool

from backend.lifecycle import IST, UNIVERSE_SYMBOL
from backend.upstox_routes import localhost_settings


SCHEMA = """
CREATE TABLE IF NOT EXISTS exchange_archive_files (
    exchange TEXT NOT NULL, session_date TEXT NOT NULL, checksum TEXT NOT NULL, imported_at INTEGER NOT NULL,
    rows INTEGER NOT NULL, PRIMARY KEY(exchange,session_date)
);
CREATE TABLE IF NOT EXISTS exchange_archive_bars (
    exchange TEXT NOT NULL, session_date TEXT NOT NULL, instrument_key TEXT NOT NULL, symbol TEXT NOT NULL,
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, prior REAL NOT NULL, volume INTEGER NOT NULL,
    PRIMARY KEY(instrument_key,session_date),
    FOREIGN KEY(exchange,session_date) REFERENCES exchange_archive_files(exchange,session_date)
);
CREATE INDEX IF NOT EXISTS exchange_archive_day ON exchange_archive_bars(exchange,session_date);
"""
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
REQUIRED = {"TradDt", "Sgmt", "Src", "FinInstrmTp", "ISIN", "TckrSymb", "SctySrs", "OpnPric", "HghPric", "LwPric",
            "ClsPric", "PrvsClsgPric", "TtlTradgVol"}
SERIES = {"NSE": {"EQ"}, "BSE": {"A", "B", "EQ", "X"}}
SOURCE = "USER_IMPORTED_UDIFF"


def read_report(content):
    if content.startswith(b"PK"):
        with ZipFile(BytesIO(content)) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            if len(files) != 1 or not files[0].filename.casefold().endswith(".csv") or files[0].file_size > MAX_ARCHIVE_BYTES:
                raise ValueError("Choose a UDiFF ZIP containing one CSV within the size limit")
            content = archive.read(files[0])
    reader = csv.DictReader(StringIO(content.decode("utf-8-sig")))
    if not REQUIRED.issubset(reader.fieldnames or ()):
        raise ValueError("The report does not contain the required cash-equity UDiFF fields")
    return content, reader


def parse_report(content, exchange, today=None):
    today = today or datetime.now(IST).date()
    try:
        raw, reader = read_report(content)
        rows = {}
        session = None
        for row in reader:
            stamp = date.fromisoformat(row["TradDt"])
            if stamp >= today or row["Src"].strip().upper() != exchange or row["Sgmt"].strip().upper() != "CM":
                raise ValueError("Select a completed cash-market report from the chosen exchange")
            if session and session != stamp:
                raise ValueError("Each report must contain exactly one trading date")
            session = stamp
            if row["FinInstrmTp"].strip() != "STK" or row["SctySrs"].strip() not in SERIES[exchange]:
                continue
            isin, raw_symbol = row["ISIN"].strip().upper(), row["TckrSymb"].strip().upper()
            symbol = raw_symbol if exchange == "NSE" else "BSE:" + raw_symbol
            if not re.fullmatch(r"IN[A-Z0-9]{10}", isin) or not UNIVERSE_SYMBOL.fullmatch(symbol):
                continue
            if not row["TtlTradgVol"] or int(row["TtlTradgVol"]) <= 0 or any(not row[name] for name in
                    ("OpnPric", "HghPric", "LwPric", "ClsPric", "PrvsClsgPric")):
                continue
            opening, high, low, close, prior = (Decimal(row[field]) for field in ("OpnPric", "HghPric", "LwPric", "ClsPric", "PrvsClsgPric"))
            volume = int(row["TtlTradgVol"])
            if not all(value.is_finite() and 0 < value < 10_000_000 for value in (opening, high, low, close, prior)):
                continue
            if not low <= min(opening, close) <= max(opening, close) <= high or not 0 < volume <= 100_000_000_000:
                continue
            key = exchange + "_EQ|" + isin
            values = (exchange, stamp.isoformat(), key, symbol, *(float(value) for value in (opening, high, low, close, prior)), volume)
            if key in rows and rows[key] != values:
                raise ValueError("The report contains conflicting rows for an exchange instrument")
            rows[key] = values
        if not rows:
            raise ValueError("The report contains no eligible cash-equity observations")
        return session.isoformat(), sha256(raw).hexdigest(), rows
    except (BadZipFile, TypeError, AttributeError, UnicodeError, InvalidOperation, csv.Error) as error:
        raise ValueError("Unable to decode the expected UDiFF cash-equity report") from error


def _archive_freshness(conn, exchange: str) -> dict:
    sessions_imported, latest_session = conn.execute(
        "SELECT COUNT(*), MAX(session_date) FROM exchange_archive_files WHERE exchange=?",
        (exchange,),
    ).fetchone()
    eligible_total = eligible_covered = None
    try:
        eligible_total = conn.execute(
            "SELECT COUNT(*) FROM discovery_catalog WHERE active=1 AND eligible=1 AND exchange=?",
            (exchange,),
        ).fetchone()[0]
        if latest_session:
            eligible_covered = conn.execute(
                """SELECT COUNT(*) FROM discovery_catalog d
                   JOIN exchange_archive_bars b ON b.instrument_key=d.instrument_key AND b.session_date=?
                   WHERE d.active=1 AND d.eligible=1 AND d.exchange=?""",
                (latest_session, exchange),
            ).fetchone()[0]
        else:
            eligible_covered = 0
    except sqlite3.OperationalError:
        pass
    return {
        "sessions_imported": sessions_imported or 0,
        "latest_session": latest_session,
        "eligible_covered": eligible_covered,
        "eligible_total": eligible_total,
    }


def _load_holiday_overrides(conn, years: set[int]) -> tuple[dict[date, dict[str, bool]], bool]:
    """Load Upstox exchange holiday overrides cached in research_cache."""
    overrides: dict[date, dict[str, bool]] = {}
    covered = 0
    for year in sorted(years):
        try:
            row = conn.execute("SELECT body FROM research_cache WHERE key=?", (f"upstox-cash-calendar:{year}",)).fetchone()
        except sqlite3.OperationalError:
            row = None
        if not row:
            continue
        try:
            items = json.loads(row[0])
        except (ValueError, TypeError):
            continue
        if not isinstance(items, list) or not items:
            continue
        covered += 1
        for item in items:
            try:
                day = date.fromisoformat(item["date"])
                closed = {venue: False for venue in item.get("closed_exchanges", ()) if venue in {"NSE", "BSE"}}
                opened = {rec["exchange"]: True for rec in item.get("open_exchanges", ()) if rec.get("exchange") in {"NSE", "BSE"}}
            except (KeyError, ValueError, TypeError):
                continue
            overrides[day] = {**closed, **opened}
    return overrides, bool(years) and covered == len(years)


def _missing_trading_sessions(conn, exchange: str, prev_date: str | None, stamp: str,
                              *, holidays: set[str] | None = None) -> tuple[list[str], str | None]:
    if not prev_date:
        return [], None
    start = date.fromisoformat(prev_date) + timedelta(days=1)
    end = date.fromisoformat(stamp)
    if start >= end:
        return [], "EXCHANGE_HOLIDAY_CALENDAR" if holidays is not None else "WEEKDAY_FALLBACK"
    if holidays is not None:
        overrides, source = {}, "EXCHANGE_HOLIDAY_CALENDAR"
    else:
        years = {start.year, (end - timedelta(days=1)).year}
        overrides, all_covered = _load_holiday_overrides(conn, years)
        source = "UPSTOX_HOLIDAY_CALENDAR" if all_covered else "WEEKDAY_FALLBACK"
    missing = []
    cur = start
    while cur < end:
        iso = cur.isoformat()
        is_open = (cur.weekday() < 5 and iso not in holidays) if holidays is not None else overrides.get(cur, {}).get(exchange, cur.weekday() < 5)
        if is_open:
            missing.append(iso)
        cur += timedelta(days=1)
    return missing, source


def import_report(store, content, exchange, *, holidays: set[str] | None = None):
    stamp, checksum, rows = parse_report(content, exchange)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT checksum,rows FROM exchange_archive_files WHERE exchange=? AND session_date=?",
                                (exchange, stamp)).fetchone()
        if existing:
            if existing["checksum"] != checksum:
                raise ValueError("This exchange date already has a different report. The stored report was preserved.")
            fresh = _archive_freshness(conn, exchange)
            return {"exchange": exchange, "date": stamp, "instruments": existing["rows"], "duplicate": True,
                    "freshness": fresh}
        prev_row = conn.execute(
            "SELECT MAX(session_date) FROM exchange_archive_files WHERE exchange=? AND session_date<?",
            (exchange, stamp),
        ).fetchone()
        prev_date = prev_row[0] if prev_row else None
        conn.execute("INSERT INTO exchange_archive_files VALUES(?,?,?,unixepoch(),?)", (exchange, stamp, checksum, len(rows)))
        conn.executemany("INSERT INTO exchange_archive_bars VALUES(?,?,?,?,?,?,?,?,?,?)", rows.values())
        superseded = 0
        try:
            superseded = conn.execute(
                """DELETE FROM shortlist_eod_bars WHERE source='PROVISIONAL_QUOTE_EOD' AND EXISTS(
                       SELECT 1 FROM exchange_archive_bars a
                       WHERE a.instrument_key=shortlist_eod_bars.instrument_key
                         AND a.session_date=shortlist_eod_bars.session_date)"""
            ).rowcount
        except sqlite3.OperationalError:
            pass
        session_gap_days = (date.fromisoformat(stamp) - date.fromisoformat(prev_date)).days if prev_date else None
        missing_sessions, calendar_source = _missing_trading_sessions(conn, exchange, prev_date, stamp, holidays=holidays)
        price_breaks = 0
        if prev_date:
            price_breaks = conn.execute(
                """SELECT COUNT(*) FROM exchange_archive_bars cur
                   JOIN exchange_archive_bars prev
                     ON prev.instrument_key=cur.instrument_key AND prev.session_date=?
                   WHERE cur.exchange=? AND cur.session_date=? AND ABS(cur.prior - prev.close) > 0.011""",
                (prev_date, exchange, stamp),
            ).fetchone()[0]
        validation = {
            "previous_session": prev_date,
            "session_gap_days": session_gap_days,
            "missing_sessions": missing_sessions,
            "missing_sessions_count": len(missing_sessions),
            "missing_sessions_warning": bool(missing_sessions),
            "calendar_source": calendar_source,
            "price_breaks": price_breaks,
        }
        freshness = {**_archive_freshness(conn, exchange), "provisional_superseded": superseded}
        store.audit("exchange_archive_imported",
                    {"exchange": exchange, "date": stamp, "rows": len(rows),
                     "validation": validation, "freshness": freshness}, conn)
    return {"exchange": exchange, "date": stamp, "instruments": len(rows), "duplicate": False,
            "validation": validation, "freshness": freshness}


def archived_screen(store, items, dates, long_term, calculate):
    required = 127 if long_term else 21
    grouped = {venue: [item for item in items if item["instrument_key"].startswith(venue + "_EQ|")] for venue in ("NSE", "BSE")}
    results = []
    for venue, wanted in grouped.items():
        reference = dates.get(venue, {}).get("reference_date")
        if not wanted or not reference:
            continue
        with store.connect() as conn:
            days = [row[0] for row in conn.execute("""SELECT session_date FROM exchange_archive_files
                WHERE exchange=? AND session_date<=? ORDER BY session_date DESC LIMIT ?""", (venue, reference, required))]
            if len(days) != required or days[0] != reference:
                continue
            sessions = sorted(days)
            stamps = {day: int(datetime.fromisoformat(day).replace(tzinfo=IST).timestamp()) for day in sessions}
            if any(date.fromisoformat(right) - date.fromisoformat(left) > timedelta(days=4) for left, right in zip(sessions, sessions[1:])):
                continue
            keys = json.dumps([item["instrument_key"] for item in wanted])
            entries = {}
            for bar in conn.execute("""SELECT * FROM exchange_archive_bars
                WHERE instrument_key IN (SELECT value FROM json_each(?)) AND session_date BETWEEN ? AND ?
                ORDER BY instrument_key,session_date""", (keys, sessions[0], reference)):
                entries.setdefault(bar["instrument_key"], []).append(bar)
        for item in wanted:
            bars = entries.get(item["instrument_key"], ())
            if [bar["session_date"] for bar in bars] != sessions:
                continue
            # Missing trading days, changed series and corporate-action gaps fall back to provider history.
            if any(abs(right["prior"] - left["close"]) > .011 for left, right in zip(bars, bars[1:])):
                continue
            series = [{"time": stamps[bar["session_date"]], **{key: bar[key] for key in ("open", "high", "low", "close", "volume")}}
                      for bar in bars]
            metrics, reason = calculate(series, reference)
            metrics["source"] = SOURCE
            metrics["timestamp_precision"] = "session_date"
            metrics["price_basis"] = "Raw exchange closes with prior-close continuity checked"
            checksum = sha256(json.dumps(series, separators=(",", ":")).encode()).hexdigest()
            results.append((item, metrics, reason, checksum, False))
    return results


def archive_router(current_store, *, on_imported=None):
    router = APIRouter(prefix="/api/research/exchange-archive")

    @router.get("")
    def summary(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return [dict(row) for row in conn.execute("""SELECT exchange,COUNT(*) AS sessions,MAX(session_date) AS latest,
                SUM(rows) AS rows FROM exchange_archive_files GROUP BY exchange""")]

    @router.get("/ranking")
    def ranking(request: Request, exchange: Literal["NSE", "BSE"], limit: int = Query(12, ge=1, le=50)):
        localhost_settings(request)
        with current_store().connect() as conn:
            day = conn.execute("SELECT MAX(session_date) FROM exchange_archive_files WHERE exchange=?", (exchange,)).fetchone()[0]
            rows = [dict(row) for row in conn.execute("""SELECT symbol,close,volume,ROUND((close/prior-1)*100,2) AS move
                FROM exchange_archive_bars WHERE exchange=? AND session_date=? AND close*volume>=500000
                ORDER BY move DESC,close*volume DESC,symbol LIMIT ?""", (exchange, day, limit))]
        return {"date": day, "source": SOURCE, "rows": rows}

    @router.post("")
    async def upload(request: Request, exchange: Literal["NSE", "BSE"]):
        localhost_settings(request)
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MAX_ARCHIVE_BYTES:
                raise HTTPException(413, "The exchange report exceeds 8 MiB")
            content.extend(chunk)
        try:
            result = await run_in_threadpool(import_report, current_store(), bytes(content), exchange)
            if not result.get("duplicate") and on_imported is not None:
                try:
                    on_imported(result)
                except Exception:  # noqa: BLE001 - post-import wake is advisory
                    pass
            return result
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    return router
