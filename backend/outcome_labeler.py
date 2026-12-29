"""Outcome labeling for closed paper trades, opportunities, and order-flow alerts."""

from __future__ import annotations

import logging
import sqlite3
from time import time

from backend.cash_equity_costs import compute_r_multiple
from backend.lifecycle import day_key

logger = logging.getLogger(__name__)

CANDIDATE_OUTCOMES_ADDITIVE_COLS: tuple[tuple[str, str], ...] = (
    ("order_id", "INTEGER"),
    ("decision_id", "INTEGER"),
    ("opportunity_id", "TEXT"),
    ("exit_price", "REAL"),
    ("total_charges_paise", "INTEGER"),
    ("net_pnl_paise", "INTEGER"),
    ("net_risk_paise", "INTEGER"),
    ("r_multiple", "REAL"),
)

_CANDIDATE_OUTCOMES_DDL = """
CREATE TABLE IF NOT EXISTS candidate_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    state_at_decision TEXT,
    strategy TEXT,
    horizon TEXT,
    reference_price REAL,
    evaluated_at INTEGER,
    ret_15m_pct REAL,
    ret_30m_pct REAL,
    ret_60m_pct REAL,
    ret_close_pct REAL,
    ret_1d_pct REAL,
    mfe_pct REAL,
    mae_pct REAL,
    data_source TEXT,
    net_ret_1d_pct REAL,
    cost_pct REAL,
    labeled_at INTEGER NOT NULL,
    UNIQUE(candidate_id, symbol)
);
"""

_ORDER_FLOW_OUTCOMES_DDL = """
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
"""


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Verify candidate_outcomes and order_flow_alert_outcomes schemas with additive-only columns."""
    if not _table_exists(conn, "candidate_outcomes"):
        conn.execute(_CANDIDATE_OUTCOMES_DDL)
    present = _column_names(conn, "candidate_outcomes")
    for col_name, col_type in CANDIDATE_OUTCOMES_ADDITIVE_COLS:
        if col_name not in present:
            conn.execute(f"ALTER TABLE candidate_outcomes ADD COLUMN {col_name} {col_type}")
    if not _table_exists(conn, "order_flow_alert_outcomes"):
        conn.execute(_ORDER_FLOW_OUTCOMES_DDL)


def record_trade_close_outcome(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    order_id: int,
    decision_id: int | None = None,
    opportunity_id: str | None = None,
    exit_price: float,
    total_charges_paise: int,
    net_pnl_paise: int,
    net_risk_paise: int | None = None,
    horizon: str = "intraday",
    evaluated_at: int | None = None,
    data_source: str = "PAPER_CLOSE",
    reference_price: float | None = None,
    strategy: str | None = None,
    state_at_decision: str = "CLOSED",
    ensure: bool = True,
) -> dict:
    """Persist a closed paper trade outcome with standardized net R-multiple."""
    if ensure:
        ensure_schema(conn)
    now_ts = int(time())
    eval_ts = int(evaluated_at) if evaluated_at is not None else now_ts
    charges_i = int(total_charges_paise)
    pnl_i = int(net_pnl_paise)
    risk_i = int(net_risk_paise) if net_risk_paise is not None else None
    r_mult = compute_r_multiple(pnl_i, risk_i) if risk_i is not None else None
    candidate_id = f"order:{int(order_id)}"
    exit_f = float(exit_price)
    ref_f = float(reference_price) if reference_price is not None and reference_price > 0 else None

    conn.execute(
        """INSERT INTO candidate_outcomes(
               symbol, candidate_id, state_at_decision, strategy, horizon,
               reference_price, evaluated_at, data_source, labeled_at,
               order_id, decision_id, opportunity_id, exit_price,
               total_charges_paise, net_pnl_paise, net_risk_paise, r_multiple
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(candidate_id, symbol) DO UPDATE SET
               order_id=excluded.order_id,
               decision_id=COALESCE(excluded.decision_id, candidate_outcomes.decision_id),
               opportunity_id=COALESCE(excluded.opportunity_id, candidate_outcomes.opportunity_id),
               exit_price=excluded.exit_price,
               total_charges_paise=excluded.total_charges_paise,
               net_pnl_paise=excluded.net_pnl_paise,
               net_risk_paise=COALESCE(excluded.net_risk_paise, candidate_outcomes.net_risk_paise),
               r_multiple=COALESCE(excluded.r_multiple, candidate_outcomes.r_multiple),
               evaluated_at=excluded.evaluated_at,
               data_source=excluded.data_source,
               labeled_at=excluded.labeled_at""",
        (
            symbol,
            candidate_id,
            state_at_decision,
            strategy,
            horizon,
            ref_f,
            eval_ts,
            data_source,
            now_ts,
            int(order_id),
            decision_id,
            opportunity_id,
            exit_f,
            charges_i,
            pnl_i,
            risk_i,
            r_mult,
        ),
    )
    return {
        "symbol": symbol,
        "candidate_id": candidate_id,
        "order_id": int(order_id),
        "decision_id": decision_id,
        "opportunity_id": opportunity_id,
        "exit_price": exit_f,
        "total_charges_paise": charges_i,
        "net_pnl_paise": pnl_i,
        "net_risk_paise": risk_i,
        "r_multiple": r_mult,
        "horizon": horizon,
        "evaluated_at": eval_ts,
        "data_source": data_source,
        "labeled_at": now_ts,
    }


def _resolve_instrument_keys(conn: sqlite3.Connection, symbol: str) -> list[str]:
    """Return candidate candle_cache_bars instrument_key values for a local trading symbol."""
    keys: list[str] = [symbol]
    if _table_exists(conn, "discovery_catalog"):
        cols = _column_names(conn, "discovery_catalog")
        if "symbol" in cols and "instrument_key" in cols:
            for row in conn.execute(
                "SELECT instrument_key FROM discovery_catalog WHERE symbol=? AND instrument_key IS NOT NULL",
                (symbol,),
            ).fetchall():
                if row[0]:
                    keys.append(str(row[0]))
    if _table_exists(conn, "instrument_master"):
        cols = _column_names(conn, "instrument_master")
        if "symbol" in cols and "instrument_key" in cols:
            for row in conn.execute(
                "SELECT instrument_key FROM instrument_master WHERE symbol=? AND instrument_key IS NOT NULL",
                (symbol,),
            ).fetchall():
                if row[0]:
                    keys.append(str(row[0]))
    if "|" not in symbol:
        if symbol.startswith("BSE:"):
            keys.append("BSE_EQ|" + symbol[4:])
        else:
            keys.append("NSE_EQ|" + symbol)
    return list(dict.fromkeys(keys))


def _load_forward_bars(
    conn: sqlite3.Connection,
    keys: list[str],
    interval: str,
    after_ts: int,
) -> list[dict]:
    """Load bars from candle_cache_bars strictly AFTER after_ts (zero lookahead)."""
    if not keys or not _table_exists(conn, "candle_cache_bars"):
        return []
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"""SELECT time, trade_date, open, high, low, close, volume
            FROM candle_cache_bars
            WHERE instrument_key IN ({placeholders})
              AND interval = ?
              AND time > ?
            ORDER BY time ASC""",
        (*keys, interval, int(after_ts)),
    ).fetchall()
    return [
        {
            "time": int(r[0]),
            "trade_date": str(r[1]),
            "open": float(r[2]),
            "high": float(r[3]),
            "low": float(r[4]),
            "close": float(r[5]),
            "volume": int(r[6]),
        }
        for r in rows
    ]


def _load_forward_daily_bars(
    conn: sqlite3.Connection,
    keys: list[str],
    after_day: str,
) -> list[dict]:
    """Load 1d bars strictly after after_day (zero lookahead)."""
    if not keys or not _table_exists(conn, "candle_cache_bars"):
        return []
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"""SELECT time, trade_date, open, high, low, close, volume
            FROM candle_cache_bars
            WHERE instrument_key IN ({placeholders})
              AND interval = '1d'
              AND trade_date > ?
            ORDER BY trade_date ASC, time ASC""",
        (*keys, after_day),
    ).fetchall()
    return [
        {
            "time": int(r[0]),
            "trade_date": str(r[1]),
            "open": float(r[2]),
            "high": float(r[3]),
            "low": float(r[4]),
            "close": float(r[5]),
            "volume": int(r[6]),
        }
        for r in rows
    ]


def _signed_return_pct(price: float, ref_price: float, side: str) -> float:
    direction = -1.0 if str(side).upper() in {"SELL", "SHORT", "BEARISH"} else 1.0
    return round(direction * (price - ref_price) / ref_price * 100.0, 4)


def _compute_forward_metrics(
    intraday_bars: list[dict],
    ref_ts: int,
    ref_price: float,
    *,
    side: str = "BUY",
    stop_price: float | None = None,
    target_price: float | None = None,
    daily_bars: list[dict] | None = None,
) -> dict:
    """Compute zero-lookahead forward returns, MFE/MAE, and first_hit from bars strictly after ref_ts."""
    ref_day = day_key(ref_ts)
    same_day = [b for b in intraday_bars if b["time"] > ref_ts and b["trade_date"] == ref_day]
    is_short = str(side).upper() in {"SELL", "SHORT", "BEARISH"}

    def ret_at(minutes: int) -> float | None:
        cutoff = ref_ts + minutes * 60
        for bar in same_day:
            if bar["time"] >= cutoff:
                return _signed_return_pct(bar["close"], ref_price, side)
        return None

    ret_close = _signed_return_pct(same_day[-1]["close"], ref_price, side) if same_day else None
    ret_1d = _signed_return_pct(daily_bars[0]["close"], ref_price, side) if daily_bars else None

    if same_day:
        if is_short:
            mfe = max((ref_price - b["low"]) / ref_price * 100.0 for b in same_day)
            mae = min((ref_price - b["high"]) / ref_price * 100.0 for b in same_day)
        else:
            mfe = max((b["high"] - ref_price) / ref_price * 100.0 for b in same_day)
            mae = min((b["low"] - ref_price) / ref_price * 100.0 for b in same_day)
        mfe_pct = round(mfe, 4)
        mae_pct = round(mae, 4)
    else:
        mfe_pct = None
        mae_pct = None

    first_hit: str | None = None
    if stop_price is not None or target_price is not None:
        for bar in same_day:
            if is_short:
                hit_stop = stop_price is not None and bar["high"] >= stop_price
                hit_target = target_price is not None and bar["low"] <= target_price
            else:
                hit_stop = stop_price is not None and bar["low"] <= stop_price
                hit_target = target_price is not None and bar["high"] >= target_price
            if hit_stop:
                first_hit = "STOP"
                break
            if hit_target:
                first_hit = "TARGET"
                break

    return {
        "ret_5m": ret_at(5),
        "ret_15m": ret_at(15),
        "ret_30m": ret_at(30),
        "ret_60m": ret_at(60),
        "ret_close": ret_close,
        "ret_1d": ret_1d,
        "mfe_pct": mfe_pct,
        "mae_pct": mae_pct,
        "first_hit": first_hit,
    }


def label_eod_outcomes(conn: sqlite3.Connection, trading_day: str | None = None) -> dict:
    """EOD batch labeler populating NULL forward returns, MFE, and MAE strictly after decision timestamps."""
    ensure_schema(conn)
    if not _table_exists(conn, "candle_cache_bars"):
        return {"checked": 0, "labeled": 0, "opportunities_added": 0}

    now_ts = int(time())
    checked = 0
    labeled = 0
    opportunities_added = 0

    rows = conn.execute(
        """SELECT id, symbol, candidate_id, reference_price, evaluated_at,
                  ret_15m_pct, ret_30m_pct, ret_60m_pct, ret_close_pct, ret_1d_pct,
                  mfe_pct, mae_pct
           FROM candidate_outcomes
           WHERE reference_price IS NOT NULL
             AND reference_price > 0
             AND evaluated_at IS NOT NULL
             AND (ret_15m_pct IS NULL OR ret_30m_pct IS NULL OR ret_60m_pct IS NULL
                  OR ret_close_pct IS NULL OR ret_1d_pct IS NULL
                  OR mfe_pct IS NULL OR mae_pct IS NULL)"""
    ).fetchall()

    for row in rows:
        row_id, symbol, _cid, ref_price, eval_ts = row[0], row[1], row[2], float(row[3]), int(row[4])
        ref_day = day_key(eval_ts)
        if trading_day is not None and ref_day != trading_day:
            continue
        checked += 1
        keys = _resolve_instrument_keys(conn, symbol)
        bars_5m = _load_forward_bars(conn, keys, "5m", eval_ts)
        if not bars_5m:
            bars_5m = _load_forward_bars(conn, keys, "1m", eval_ts)
        daily_bars = _load_forward_daily_bars(conn, keys, ref_day)
        if not bars_5m and not daily_bars:
            continue

        metrics = _compute_forward_metrics(bars_5m, eval_ts, ref_price, side="BUY", daily_bars=daily_bars)
        updates = {
            "ret_15m_pct": metrics["ret_15m"] if row[5] is None else row[5],
            "ret_30m_pct": metrics["ret_30m"] if row[6] is None else row[6],
            "ret_60m_pct": metrics["ret_60m"] if row[7] is None else row[7],
            "ret_close_pct": metrics["ret_close"] if row[8] is None else row[8],
            "ret_1d_pct": metrics["ret_1d"] if row[9] is None else row[9],
            "mfe_pct": metrics["mfe_pct"] if row[10] is None else row[10],
            "mae_pct": metrics["mae_pct"] if row[11] is None else row[11],
        }
        changed = any(
            updates[k] != old
            for k, old in zip(
                ("ret_15m_pct", "ret_30m_pct", "ret_60m_pct", "ret_close_pct", "ret_1d_pct", "mfe_pct", "mae_pct"),
                row[5:12],
            )
        )
        if changed:
            conn.execute(
                """UPDATE candidate_outcomes
                   SET ret_15m_pct=?, ret_30m_pct=?, ret_60m_pct=?, ret_close_pct=?,
                       ret_1d_pct=?, mfe_pct=?, mae_pct=?, labeled_at=?
                   WHERE id=?""",
                (
                    updates["ret_15m_pct"],
                    updates["ret_30m_pct"],
                    updates["ret_60m_pct"],
                    updates["ret_close_pct"],
                    updates["ret_1d_pct"],
                    updates["mfe_pct"],
                    updates["mae_pct"],
                    now_ts,
                    row_id,
                ),
            )
            labeled += 1

    if _table_exists(conn, "opportunity_records"):
        opps = conn.execute(
            """SELECT o.id, o.symbol, o.discovered, o.reference_paise, o.strategy, o.state
               FROM opportunity_records o
               LEFT JOIN candidate_outcomes c
                 ON c.candidate_id = o.id AND c.symbol = o.symbol
               WHERE c.id IS NULL
                 AND o.reference_paise IS NOT NULL
                 AND o.reference_paise > 0
                 AND o.discovered IS NOT NULL"""
        ).fetchall()
        for opp_id, symbol, discovered_ts, ref_paise, strategy, state in opps:
            eval_ts = int(discovered_ts)
            ref_day = day_key(eval_ts)
            if trading_day is not None and ref_day != trading_day:
                continue
            ref_price = float(ref_paise) / 100.0
            keys = _resolve_instrument_keys(conn, symbol)
            bars_5m = _load_forward_bars(conn, keys, "5m", eval_ts)
            if not bars_5m:
                bars_5m = _load_forward_bars(conn, keys, "1m", eval_ts)
            daily_bars = _load_forward_daily_bars(conn, keys, ref_day)
            if not bars_5m and not daily_bars:
                continue
            metrics = _compute_forward_metrics(bars_5m, eval_ts, ref_price, side="BUY", daily_bars=daily_bars)
            if all(
                metrics[k] is None
                for k in ("ret_15m", "ret_30m", "ret_60m", "ret_close", "ret_1d", "mfe_pct", "mae_pct")
            ):
                continue
            conn.execute(
                """INSERT OR IGNORE INTO candidate_outcomes(
                       symbol, candidate_id, state_at_decision, strategy, horizon,
                       reference_price, evaluated_at, ret_15m_pct, ret_30m_pct,
                       ret_60m_pct, ret_close_pct, ret_1d_pct, mfe_pct, mae_pct,
                       data_source, labeled_at, opportunity_id
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    symbol,
                    str(opp_id),
                    state,
                    strategy,
                    "intraday",
                    ref_price,
                    eval_ts,
                    metrics["ret_15m"],
                    metrics["ret_30m"],
                    metrics["ret_60m"],
                    metrics["ret_close"],
                    metrics["ret_1d"],
                    metrics["mfe_pct"],
                    metrics["mae_pct"],
                    "CANDLE_CACHE",
                    now_ts,
                    str(opp_id),
                ),
            )
            opportunities_added += 1

    return {"checked": checked, "labeled": labeled, "opportunities_added": opportunities_added}


def update_order_flow_alert_outcomes(conn: sqlite3.Connection) -> dict:
    """Update NULL forward columns in order_flow_alert_outcomes strictly from bars after alert_ts."""
    ensure_schema(conn)
    if not _table_exists(conn, "candle_cache_bars"):
        return {"checked": 0, "updated": 0}

    rows = conn.execute(
        """SELECT alert_id, symbol, side, entry_price, stop_price, target_price, alert_ts,
                  ret_5m, ret_15m, ret_30m, ret_60m, ret_close, mfe_pct, mae_pct, first_hit
           FROM order_flow_alert_outcomes
           WHERE entry_price > 0
             AND (ret_5m IS NULL OR ret_15m IS NULL OR ret_30m IS NULL OR ret_60m IS NULL
                  OR ret_close IS NULL OR mfe_pct IS NULL OR mae_pct IS NULL
                  OR (first_hit IS NULL AND (stop_price IS NOT NULL OR target_price IS NOT NULL)))"""
    ).fetchall()

    now_ts = int(time())
    checked = 0
    updated = 0

    for row in rows:
        alert_id, symbol, side, entry_price, stop_price, target_price, alert_ts = (
            row[0],
            row[1],
            row[2],
            float(row[3]),
            float(row[4]) if row[4] is not None else None,
            float(row[5]) if row[5] is not None else None,
            int(row[6]),
        )
        checked += 1
        keys = _resolve_instrument_keys(conn, symbol)
        bars = _load_forward_bars(conn, keys, "5m", alert_ts)
        if not bars:
            bars = _load_forward_bars(conn, keys, "1m", alert_ts)
        if not bars:
            continue

        metrics = _compute_forward_metrics(
            bars,
            alert_ts,
            entry_price,
            side=side,
            stop_price=stop_price,
            target_price=target_price,
        )
        cols = ("ret_5m", "ret_15m", "ret_30m", "ret_60m", "ret_close", "mfe_pct", "mae_pct", "first_hit")
        old_vals = row[7:15]
        new_vals = tuple(
            old if old is not None else metrics[k]
            for k, old in zip(cols, old_vals)
        )
        if new_vals != old_vals:
            conn.execute(
                """UPDATE order_flow_alert_outcomes
                   SET ret_5m=?, ret_15m=?, ret_30m=?, ret_60m=?,
                       ret_close=?, mfe_pct=?, mae_pct=?, first_hit=?, updated_at=?
                   WHERE alert_id=?""",
                (*new_vals, now_ts, alert_id),
            )
            updated += 1

    return {"checked": checked, "updated": updated}
