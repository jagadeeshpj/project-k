"""Persistence for the shortlist pipeline: gaps, cycles, published rows, snapshots, heartbeat."""
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from backend import pit_snapshots
from backend.shortlist_types import HORIZONS

SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_gaps(
  id INTEGER PRIMARY KEY, from_at INT, to_at INT, kind TEXT, recovered_at INT, recovery TEXT, UNIQUE(from_at,kind));
CREATE TABLE IF NOT EXISTS shortlist_cycles(
  id TEXT PRIMARY KEY, window TEXT, trigger TEXT, started INT, ended INT, state TEXT, cursor TEXT, stats TEXT);
CREATE TABLE IF NOT EXISTS shortlist_published(
  horizon TEXT, symbol TEXT, instrument_key TEXT, rank INT, score REAL, status TEXT, freshness TEXT, reasons TEXT,
  research TEXT, cycle_id TEXT, revision INT, published_at INT, PRIMARY KEY(horizon,symbol));
CREATE TABLE IF NOT EXISTS shortlist_snapshots(
  id INTEGER PRIMARY KEY, label TEXT, horizon TEXT, taken_at INT, body TEXT);
CREATE TABLE IF NOT EXISTS shortlist_meta(key TEXT PRIMARY KEY, value TEXT);
"""


@contextmanager
def tx(conn):
    """Write transaction that commits (or rolls back) but never closes the caller's connection.

    `with conn:` on Store.connect()'s ClosingConnection closes it. BEGIN IMMEDIATE takes the write lock
    up front so read-modify-write (revision) is atomic across connections. A transaction the caller already
    opened is joined and committed, as `with conn:` used to do.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def init(conn) -> None:
    conn.executescript(SCHEMA)
    pit_snapshots.ensure_schema(conn)


def heartbeat_path(store) -> Path:
    return Path(store.path).parent / "nexus.monitor"


def write_heartbeat(path, *, pid: int, started_at: float, now: float, stopped_at: float | None = None,
                    reason: str | None = None) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"pid": pid, "started_at": started_at, "now": now, "stopped_at": stopped_at,
                               "reason": reason}), encoding="utf-8")
    os.replace(tmp, path)


def read_heartbeat(path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def record_gap(conn, *, from_at: int, to_at: int,
               kind: Literal["APP_CLOSED", "UNEXPECTED_STOP", "DISABLED", "EMERGENCY_STOP"]) -> int | None:
    with tx(conn):
        cur = conn.execute("INSERT OR IGNORE INTO shortlist_gaps(from_at,to_at,kind) VALUES (?,?,?)",
                           (from_at, to_at, kind))
    return cur.lastrowid if cur.rowcount else None


def open_cycle(conn, *, window: str, trigger: str, now: int) -> str:
    cid = uuid.uuid4().hex
    with tx(conn):
        conn.execute("INSERT INTO shortlist_cycles(id,window,trigger,started,state,cursor,stats) VALUES (?,?,?,?,?,?,?)",
                     (cid, window, trigger, now, "RUNNING", "{}", "{}"))
    return cid


def checkpoint_cycle(conn, cycle_id: str, cursor: dict, stats: dict) -> None:
    with tx(conn):
        conn.execute("UPDATE shortlist_cycles SET cursor=?, stats=? WHERE id=?",
                     (json.dumps(cursor), json.dumps(stats), cycle_id))


def close_cycle(conn, cycle_id: str, state: str, stats: dict) -> None:
    import time
    with tx(conn):
        conn.execute("UPDATE shortlist_cycles SET ended=?, state=?, stats=? WHERE id=?",
                     (int(time.time()), state, json.dumps(stats), cycle_id))


def last_cycle_stats(conn, window: str | None = None) -> dict:
    sql, args = "SELECT stats FROM shortlist_cycles", ()
    if window:
        sql, args = sql + " WHERE window=?", (window,)
    row = conn.execute(sql + " ORDER BY started DESC, rowid DESC LIMIT 1", args).fetchone()
    return json.loads(row[0] or "{}") if row else {}


def latest_horizon_coverage(conn) -> dict:
    """Return the most recent shortlist_cycles.stats['horizon_coverage'], or {} safely if none."""
    try:
        row = conn.execute("SELECT stats FROM shortlist_cycles ORDER BY started DESC, rowid DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return {}
    if not row:
        return {}
    try:
        stats = json.loads(row[0] or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(stats, dict):
        return {}
    cov = stats.get("horizon_coverage")
    return cov if isinstance(cov, dict) else {}


def _revision(conn) -> int:
    row = conn.execute("SELECT value FROM shortlist_meta WHERE key='revision'").fetchone()
    return int(row[0]) if row else 0


def _bump(conn) -> int:
    rev = _revision(conn) + 1
    conn.execute("INSERT OR REPLACE INTO shortlist_meta(key,value) VALUES ('revision',?)", (str(rev),))
    return rev


def _enc(v):
    return v if v is None or isinstance(v, str) else json.dumps(v)


def _dec(v):
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return v


def publish(conn, rows: list[dict], *, now: int) -> int:
    pit_snapshots.ensure_schema(conn)
    with tx(conn):
        rev = _bump(conn)
        for r in rows:
            conn.execute(
                "INSERT OR REPLACE INTO shortlist_published(horizon,symbol,instrument_key,rank,score,status,freshness,"
                "reasons,research,cycle_id,revision,published_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["horizon"], r["symbol"], r.get("instrument_key"), r.get("rank"), r.get("score"), r.get("status"),
                 r.get("freshness"), _enc(r.get("reasons")), _enc(r.get("research")), r.get("cycle_id"), rev, now))
            norm_sym = pit_snapshots.normalize_symbol(r["symbol"])
            pit_snapshots.record_snapshot(
                conn,
                "shortlist_published",
                norm_sym,
                {
                    "horizon": r["horizon"],
                    "symbol": norm_sym,
                    "instrument_key": r.get("instrument_key"),
                    "rank": r.get("rank"),
                    "score": r.get("score"),
                    "status": r.get("status"),
                    "freshness": r.get("freshness"),
                    "reasons": _dec(r.get("reasons")),
                    "research": _dec(r.get("research")),
                    "cycle_id": r.get("cycle_id"),
                },
                horizon=r["horizon"],
                observed_at=now,
                dedupe_key=f"published:{r['horizon']}:{norm_sym}",
            )
    return rev


def unpublish(conn, horizon: str, symbols: list[str]) -> int:
    with tx(conn):
        n = 0
        for s in symbols:
            norm = pit_snapshots.normalize_symbol(s)
            n += conn.execute(
                "DELETE FROM shortlist_published WHERE horizon=? AND "
                "(symbol=? OR UPPER(REPLACE(REPLACE(symbol, 'NSE:', ''), 'BSE:', ''))=?)",
                (horizon, s, norm),
            ).rowcount
        if n:
            _bump(conn)
    return n


def published(conn, horizon: str | None = None, *, since_revision: int = 0) -> dict:
    sql, args = "SELECT * FROM shortlist_published WHERE revision>?", [since_revision]
    if horizon:
        sql, args = sql + " AND horizon=?", args + [horizon]
    cur = conn.execute(sql + " ORDER BY horizon, rank IS NULL, rank, score IS NULL, -score, symbol", args)
    names = [d[0] for d in cur.description]
    rows = []
    for raw in cur.fetchall():
        r = dict(zip(names, tuple(raw)))
        r["reasons"], r["research"] = _dec(r["reasons"]), _dec(r["research"])
        rows.append(r)
    return {"revision": _revision(conn), "rows": rows}


def snapshot(conn, *, label: str, now: int) -> int:
    """One snapshot row per horizon that has published rows; returns how many were taken."""
    taken = 0
    with tx(conn):
        for h in HORIZONS:
            rows = published(conn, h)["rows"]
            if not rows:
                continue
            conn.execute("INSERT INTO shortlist_snapshots(label,horizon,taken_at,body) VALUES (?,?,?,?)",
                         (label, h, now, json.dumps(rows)))
            conn.execute("DELETE FROM shortlist_snapshots WHERE horizon=? AND id NOT IN "
                         "(SELECT id FROM shortlist_snapshots WHERE horizon=? ORDER BY id DESC LIMIT 30)", (h, h))
            taken += 1
    return taken


def latest_snapshot(conn, horizon: str) -> dict | None:
    row = conn.execute("SELECT id,label,horizon,taken_at,body FROM shortlist_snapshots WHERE horizon=? "
                       "ORDER BY id DESC LIMIT 1", (horizon,)).fetchone()
    if not row:
        return None
    return {"id": row[0], "label": row[1], "horizon": row[2], "taken_at": row[3], "rows": json.loads(row[4])}
