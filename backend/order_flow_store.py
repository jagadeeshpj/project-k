"""Additive SQLite persistence for Order Flow + Order Block Intelligence.

Does NOT modify SCHEMA_VERSION (stays 17) and never alters existing paper ledger,
real ledger, settings, or append-only audit_log tables.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from math import isfinite
from time import time
from uuid import uuid4

logger = logging.getLogger("nexus.order_flow")

SCHEMA = """
CREATE TABLE IF NOT EXISTS order_flow_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    ts INTEGER NOT NULL,
    source TEXT NOT NULL,
    direction TEXT NOT NULL,
    agree INTEGER NOT NULL,
    available_checks INTEGER NOT NULL,
    flow_strength REAL NOT NULL,
    setup_score REAL,
    buy_pct REAL,
    buy_pct_source TEXT,
    cvd REAL,
    rupee_flow_cr REAL,
    imbalance_pct REAL,
    ltp REAL,
    vwap REAL,
    poc REAL,
    vah REAL,
    val REAL,
    liquidity_score REAL,
    active_ob_status TEXT,
    active_ob_quality REAL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS of_snap_sym_ts ON order_flow_snapshots(symbol, ts DESC);

CREATE TABLE IF NOT EXISTS order_flow_alerts (
    id TEXT PRIMARY KEY,
    dedup_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    side TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 2,
    ts INTEGER NOT NULL,
    price REAL,
    reason TEXT NOT NULL,
    data_source TEXT NOT NULL,
    data_age_seconds REAL,
    indicators_json TEXT NOT NULL,
    stop_reference REAL,
    invalidation_conditions TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    ack_at INTEGER
);
CREATE INDEX IF NOT EXISTS of_alerts_dedup ON order_flow_alerts(dedup_key, ts DESC);
CREATE INDEX IF NOT EXISTS of_alerts_ts ON order_flow_alerts(ts DESC);

CREATE TABLE IF NOT EXISTS order_flow_alert_outcomes (
    alert_id TEXT PRIMARY KEY REFERENCES order_flow_alerts(id),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    entry_price REAL NOT NULL,
    stop_price REAL,
    target_price REAL,
    alert_ts INTEGER NOT NULL,
    ret_5m REAL,
    ret_15m REAL,
    ret_30m REAL,
    ret_60m REAL,
    ret_close REAL,
    mfe_pct REAL,
    mae_pct REAL,
    first_hit TEXT,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS order_flow_backtests (
    id TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    mode TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    params_json TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    sample_count INTEGER NOT NULL,
    edge_verdict TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS of_bt_created ON order_flow_backtests(created_at DESC);
"""


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def save_snapshot(conn: sqlite3.Connection, row: dict, ts: int | None = None) -> None:
    init(conn)
    now_i = int(time() if ts is None else ts)
    ob = row.get("best_ob") or {}
    conn.execute(
        """INSERT INTO order_flow_snapshots(
               symbol,exchange,ts,source,direction,agree,available_checks,flow_strength,setup_score,
               buy_pct,buy_pct_source,cvd,rupee_flow_cr,imbalance_pct,ltp,vwap,poc,vah,val,
               liquidity_score,active_ob_status,active_ob_quality,payload_json
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            row["symbol"],
            row.get("exchange", "NSE"),
            now_i,
            row.get("data_source", "UNAVAILABLE"),
            row.get("direction", "NEUTRAL"),
            int(row.get("agree") or 0),
            int(row.get("available_checks") or 0),
            float(row.get("flow_strength") or 0.0),
            row.get("setup_score"),
            row.get("buy_pct"),
            row.get("buy_pct_source"),
            row.get("cvd"),
            row.get("rupee_flow_cr"),
            row.get("imbalance_pct"),
            row.get("ltp"),
            row.get("vwap"),
            row.get("poc"),
            row.get("vah"),
            row.get("val"),
            row.get("liquidity_score"),
            ob.get("status"),
            ob.get("quality_score"),
            json.dumps(row, default=str),
        ),
    )


def _validated_stop_and_target(
    side: str,
    entry_price: float | None,
    stop_reference,
    *,
    symbol: str = "",
) -> tuple[float | None, float | None]:
    """Validate stop direction against side and entry_price.

    BULL requires 0 < stop_price < entry_price (target > entry_price).
    BEAR requires stop_price > entry_price (target < entry_price).
    Returns (None, None) when stop_reference is missing, non-finite, or inverted.
    """
    if stop_reference is None:
        return None, None
    try:
        stop_f = float(stop_reference)
    except (TypeError, ValueError):
        logger.warning("Order flow invalid non-numeric stop_reference=%r for %s %s", stop_reference, symbol, side)
        return None, None
    if not isfinite(stop_f) or stop_f <= 0:
        logger.warning("Order flow invalid stop_reference=%r for %s %s", stop_reference, symbol, side)
        return None, None
    if entry_price is None or not isfinite(entry_price) or entry_price <= 0:
        return stop_f, None
    if side == "BULL":
        if stop_f >= entry_price:
            logger.warning(
                "Order flow ignoring inverted BULL stop_reference=%.4f >= entry=%.4f for %s",
                stop_f, entry_price, symbol,
            )
            return None, None
        risk = entry_price - stop_f
        return stop_f, round(entry_price + 1.5 * risk, 2)
    if side == "BEAR":
        if stop_f <= entry_price:
            logger.warning(
                "Order flow ignoring inverted BEAR stop_reference=%.4f <= entry=%.4f for %s",
                stop_f, entry_price, symbol,
            )
            return None, None
        risk = stop_f - entry_price
        return stop_f, round(entry_price - 1.5 * risk, 2)
    return stop_f, None


def save_alert(conn: sqlite3.Connection, alert: dict, *, cooldown_seconds: int = 300, now: int | None = None) -> dict | None:
    """Persist alert unless an identical dedup_key fired within cooldown_seconds."""
    init(conn)
    now_i = int(time() if now is None else now)
    dedup = str(alert["dedup_key"])
    recent = conn.execute(
        "SELECT ts FROM order_flow_alerts WHERE dedup_key=? ORDER BY ts DESC LIMIT 1",
        (dedup,),
    ).fetchone()
    if recent and now_i - int(recent[0]) < cooldown_seconds:
        return None
    aid = alert.get("id") or str(uuid4())
    side = alert.get("side", "NEUTRAL")
    raw_px = alert.get("price")
    px = float(raw_px) if raw_px is not None and isfinite(float(raw_px)) and float(raw_px) > 0 else None
    stop_p, target_p = _validated_stop_and_target(side, px, alert.get("stop_reference"), symbol=alert["symbol"])
    conn.execute(
        """INSERT INTO order_flow_alerts(
               id,dedup_key,symbol,exchange,alert_type,side,priority,ts,price,reason,
               data_source,data_age_seconds,indicators_json,stop_reference,invalidation_conditions,acknowledged
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
        (
            aid, dedup, alert["symbol"], alert.get("exchange", "NSE"), alert["alert_type"],
            side, int(alert.get("priority", 2)), now_i,
            raw_px, str(alert["reason"])[:400],
            alert.get("data_source", "UNAVAILABLE"), alert.get("data_age_seconds"),
            json.dumps(alert.get("indicators") or {}, default=str),
            stop_p,
            str(alert.get("invalidation_conditions") or "Flow reversal or candle close beyond invalidation level.")[:400],
        ),
    )
    if px is not None and alert.get("data_source") in ("LIVE", "LIVE_TAPE", "SIMULATED"):
        conn.execute(
            """INSERT OR IGNORE INTO order_flow_alert_outcomes(
                   alert_id,symbol,side,entry_price,stop_price,target_price,alert_ts,updated_at
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (aid, alert["symbol"], side, px, stop_p, target_p, now_i, now_i),
        )
    row = conn.execute("SELECT * FROM order_flow_alerts WHERE id=?", (aid,)).fetchone()
    return _alert_to_dict(row)


def _alert_to_dict(row) -> dict:
    d = dict(row)
    try:
        d["indicators"] = json.loads(d.pop("indicators_json", "{}"))
    except (TypeError, ValueError):
        d["indicators"] = {}
    d["acknowledged"] = bool(d.get("acknowledged"))
    return d


def list_alerts(conn: sqlite3.Connection, *, unacked_only: bool = False, limit: int = 80) -> list[dict]:
    init(conn)
    if unacked_only:
        rows = conn.execute(
            "SELECT * FROM order_flow_alerts WHERE acknowledged=0 ORDER BY ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM order_flow_alerts ORDER BY ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_alert_to_dict(r) for r in rows]


def acknowledge_alert(conn: sqlite3.Connection, alert_id: str, *, now: int | None = None) -> dict | None:
    init(conn)
    now_i = int(time() if now is None else now)
    cur = conn.execute(
        "UPDATE order_flow_alerts SET acknowledged=1, ack_at=? WHERE id=?",
        (now_i, alert_id),
    )
    if not cur.rowcount:
        return None
    return _alert_to_dict(conn.execute("SELECT * FROM order_flow_alerts WHERE id=?", (alert_id,)).fetchone())


def edge_summary(conn: sqlite3.Connection, *, days: int = 30) -> dict:
    init(conn)
    cutoff = int(time()) - max(1, int(days)) * 86400
    rows = conn.execute(
        """SELECT a.alert_type, a.side, o.*
           FROM order_flow_alert_outcomes o
           JOIN order_flow_alerts a ON a.id = o.alert_id
           WHERE o.alert_ts >= ?
           ORDER BY o.alert_ts DESC""",
        (cutoff,),
    ).fetchall()
    total = len(rows)
    def avg(field):
        vals = [float(r[field]) for r in rows if r[field] is not None]
        return round(sum(vals) / len(vals), 4) if vals else None
    t_hits = sum(1 for r in rows if r["first_hit"] == "TARGET")
    s_hits = sum(1 for r in rows if r["first_hit"] == "STOP")
    by_type: dict[str, list] = {}
    for r in rows:
        by_type.setdefault(r["alert_type"], []).append(r)
    groups = []
    for k, grp in sorted(by_type.items()):
        cs = [float(x["ret_close"]) for x in grp if x["ret_close"] is not None]
        groups.append({
            "alert_type": k,
            "count": len(grp),
            "low_sample": len(grp) < 20,
            "avg_ret_close_pct": round(sum(cs) / len(cs), 4) if cs else None,
            "target_first": sum(1 for x in grp if x["first_hit"] == "TARGET"),
            "stop_first": sum(1 for x in grp if x["first_hit"] == "STOP"),
        })
    return {
        "days": days,
        "total_outcomes": total,
        "avg_ret_5m_pct": avg("ret_5m"),
        "avg_ret_15m_pct": avg("ret_15m"),
        "avg_ret_30m_pct": avg("ret_30m"),
        "avg_ret_60m_pct": avg("ret_60m"),
        "avg_ret_close_pct": avg("ret_close"),
        "avg_mfe_pct": avg("mfe_pct"),
        "avg_mae_pct": avg("mae_pct"),
        "target_first": t_hits,
        "stop_first": s_hits,
        "by_type": groups,
    }


def save_backtest(conn: sqlite3.Connection, record: dict) -> dict:
    init(conn)
    bid = record.get("id") or str(uuid4())
    now_i = int(record.get("created_at") or time())
    conn.execute(
        """INSERT INTO order_flow_backtests(id,created_at,mode,timeframe,params_json,summary_json,sample_count,edge_verdict)
           VALUES(?,?,?,?,?,?,?,?)""",
        (
            bid, now_i, record["mode"], record["timeframe"],
            json.dumps(record.get("params") or {}, default=str),
            json.dumps(record.get("summary") or {}, default=str),
            int(record.get("sample_count") or 0),
            str(record.get("edge_verdict") or "INSUFFICIENT_EVIDENCE"),
        ),
    )
    return {**record, "id": bid, "created_at": now_i}


def list_backtests(conn: sqlite3.Connection, *, limit: int = 20) -> list[dict]:
    init(conn)
    rows = conn.execute(
        "SELECT * FROM order_flow_backtests ORDER BY created_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["params"] = json.loads(d.pop("params_json", "{}"))
        except (TypeError, ValueError):
            d["params"] = {}
        try:
            d["summary"] = json.loads(d.pop("summary_json", "{}"))
        except (TypeError, ValueError):
            d["summary"] = {}
        out.append(d)
    return out
