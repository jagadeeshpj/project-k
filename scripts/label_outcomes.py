"""Offline, look-ahead-safe outcome labeler for stored candidates and order-flow alerts.

Dry-run by default: opens the database read-only and prints a JSON summary without
writing anything. Pass ``--apply`` to persist new rows in ``candidate_outcomes`` and
backfill NULL fields in ``order_flow_alert_outcomes``.

Never wired into the scheduler or any live/paper trading path. Uses ONLY stored data
from ``opportunity_records``, ``opportunity_price_trace``, ``market_observations``,
and ``candle_cache_bars``.
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime
import json
from math import isfinite
from pathlib import Path
import sqlite3
import sys
from time import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.cash_equity_costs import NSE_2024, equity_charges  # noqa: E402
from backend.core import PAPER_BUY_CAP  # noqa: E402
from backend.lifecycle import IST  # noqa: E402

CANDIDATE_OUTCOMES_DDL = """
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

# Maximum lag (seconds) past a target offset (e.g. +15m) still accepted as that horizon's mark.
MAX_HORIZON_LAG_SECONDS = 3600


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    if not _table_exists(conn, name):
        return set()
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{name}")')}


def _ist_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, IST).date().isoformat()


def _valid_price(val: object) -> float | None:
    try:
        num = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(num) or num <= 0:
        return None
    return num


def _round_pct(val: float | None) -> float | None:
    return round(val, 4) if val is not None and isfinite(val) else None


def _dir_return_pct(price: float, entry: float, side: str = "BULL") -> float:
    if side == "BEAR":
        return (entry - price) / entry * 100.0
    return (price - entry) / entry * 100.0


def _round_trip_cost_pct(
    ref_price: float,
    *,
    decision_date: str,
    horizon: str,
    ret_1d_pct: float | None,
) -> float:
    """Compute round-trip statutory/brokerage cost % using ``equity_charges`` and ``PAPER_BUY_CAP``."""
    ref_paise = max(1, round(ref_price * 100))
    cap_paise = PAPER_BUY_CAP * 100
    qty = max(1, cap_paise // ref_paise)
    buy_turnover = qty * ref_paise
    exit_price = ref_price * (1.0 + ret_1d_pct / 100.0) if ret_1d_pct is not None else ref_price
    exit_paise = max(1, round(exit_price * 100))
    sell_turnover = qty * exit_paise
    day = max(date.fromisoformat(decision_date), NSE_2024)
    product = "intraday" if horizon == "intraday" else "delivery"
    buy_fee = equity_charges(buy_turnover, day=day, product=product, side="BUY", exchange="NSE").total
    sell_fee = equity_charges(sell_turnover, day=day, product=product, side="SELL", exchange="NSE").total
    return round((buy_fee + sell_fee) / buy_turnover * 100.0, 4)


def _pick_at_horizon(
    points: list[dict],
    decision_ts: float,
    offset_seconds: int,
    session_date: str,
) -> float | None:
    """Return price of the first strictly-after same-day point at or after ``decision_ts + offset_seconds``."""
    target_ts = decision_ts + offset_seconds
    limit_ts = target_ts + MAX_HORIZON_LAG_SECONDS
    for pt in points:
        t = pt["time"]
        if t <= decision_ts:
            continue
        if pt["trade_date"] != session_date:
            continue
        if target_ts <= t <= limit_ts:
            return pt["close"]
    return None


def _resolve_instrument_keys(
    conn: sqlite3.Connection,
    symbol: str,
    task_payload: str | None,
    has_catalog: bool,
    exchange: str | None = None,
) -> list[str]:
    keys: list[str] = []
    if task_payload:
        try:
            payload = json.loads(task_payload)
            if isinstance(payload, dict) and payload.get("instrument_key"):
                keys.append(str(payload["instrument_key"]))
        except (TypeError, ValueError):
            pass
    if has_catalog:
        if exchange:
            rows = conn.execute(
                "SELECT instrument_key FROM discovery_catalog WHERE symbol=? AND exchange=? ORDER BY active DESC, eligible DESC",
                (symbol, exchange),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT instrument_key FROM discovery_catalog WHERE symbol=? ORDER BY active DESC, eligible DESC, exchange='NSE' DESC",
                (symbol,),
            ).fetchall()
        for row in rows:
            ik = row[0]
            if ik and ik not in keys:
                keys.append(ik)
    return keys


def _load_intraday_points(
    conn: sqlite3.Connection,
    instrument_keys: list[str],
    cutoff_ts: float,
    session_date: str,
    has_candle_cache: bool,
) -> tuple[list[dict], str | None]:
    """Load strictly-after same-day intraday candle bars (5m preferred, then 1h)."""
    if not has_candle_cache or not instrument_keys:
        return [], None
    for interval in ("5m", "1h"):
        for ik in instrument_keys:
            rows = conn.execute(
                """SELECT time, trade_date, open, high, low, close
                   FROM candle_cache_bars
                   WHERE instrument_key=? AND interval=? AND trade_date=? AND time > ?
                   ORDER BY time ASC""",
                (ik, interval, session_date, cutoff_ts),
            ).fetchall()
            if rows:
                points = [
                    {
                        "time": float(r["time"]),
                        "trade_date": str(r["trade_date"]),
                        "open": float(r["open"]),
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                    }
                    for r in rows
                    if _valid_price(r["close"]) and _valid_price(r["high"]) and _valid_price(r["low"])
                ]
                if points:
                    return points, f"candle_cache:{interval}"
    return [], None


def _load_next_daily_bar(
    conn: sqlite3.Connection,
    instrument_keys: list[str],
    decision_ts: float,
    decision_date: str,
    has_candle_cache: bool,
) -> dict | None:
    """Load the first daily bar strictly after ``decision_date`` (and ``time > decision_ts``)."""
    if not has_candle_cache or not instrument_keys:
        return None
    for ik in instrument_keys:
        row = conn.execute(
            """SELECT time, trade_date, open, high, low, close
               FROM candle_cache_bars
               WHERE instrument_key=? AND interval='1d' AND trade_date > ? AND time > ?
               ORDER BY trade_date ASC, time ASC
               LIMIT 1""",
            (ik, decision_date, decision_ts),
        ).fetchone()
        if row and _valid_price(row["close"]) and _valid_price(row["high"]) and _valid_price(row["low"]):
            return {
                "time": float(row["time"]),
                "trade_date": str(row["trade_date"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            }
    return None


def _load_future_market_obs(
    conn: sqlite3.Connection,
    symbol: str,
    cutoff_ts: float,
    has_market_obs: bool,
    instrument_keys: list[str] | None = None,
) -> list[dict]:
    """Load strictly-after ``market_observations`` quotes for ``symbol``."""
    if not has_market_obs:
        return []
    key_set = set(instrument_keys or ())
    rows = conn.execute(
        """SELECT retrieved, quote FROM market_observations
           WHERE symbol=? AND retrieved > ? AND quote IS NOT NULL
           ORDER BY retrieved ASC""",
        (symbol, cutoff_ts),
    ).fetchall()
    points: list[dict] = []
    for row in rows:
        try:
            quote = json.loads(row["quote"])
        except (TypeError, ValueError):
            continue
        if not isinstance(quote, dict):
            continue
        q_key = quote.get("instrument_key")
        if key_set and q_key and q_key not in key_set:
            continue
        price = _valid_price(quote.get("price"))
        if price is None:
            continue
        trade_time = quote.get("trade_time")
        try:
            obs_ts = float(trade_time) if trade_time is not None else float(row["retrieved"])
        except (TypeError, ValueError, OverflowError):
            obs_ts = float(row["retrieved"])
        # Strict look-ahead safety: both retrieval and underlying trade timestamp must be > cutoff_ts.
        if float(row["retrieved"]) <= cutoff_ts or obs_ts <= cutoff_ts:
            continue
        points.append(
            {
                "time": obs_ts,
                "trade_date": _ist_date(obs_ts),
                "open": price,
                "high": price,
                "low": price,
                "close": price,
            }
        )
    points.sort(key=lambda p: p["time"])
    return points


def _load_future_price_trace(
    conn: sqlite3.Connection,
    candidate_id: str,
    cutoff_ts: float,
    has_price_trace: bool,
) -> list[dict]:
    """Load strictly-after ``opportunity_price_trace`` rows for ``candidate_id``."""
    if not has_price_trace:
        return []
    rows = conn.execute(
        """SELECT recorded_at, market_at, price_paise
           FROM opportunity_price_trace
           WHERE opportunity_id=? AND price_paise IS NOT NULL AND price_paise > 0 AND recorded_at > ?
           ORDER BY recorded_at ASC""",
        (candidate_id, cutoff_ts),
    ).fetchall()
    points: list[dict] = []
    for row in rows:
        recorded_at = float(row["recorded_at"])
        market_at = row["market_at"]
        if market_at is not None and float(market_at) <= cutoff_ts:
            continue
        ts = float(market_at) if market_at is not None else recorded_at
        if ts <= cutoff_ts:
            continue
        price = float(row["price_paise"]) / 100.0
        points.append(
            {
                "time": ts,
                "trade_date": _ist_date(ts),
                "open": price,
                "high": price,
                "low": price,
                "close": price,
            }
        )
    points.sort(key=lambda p: p["time"])
    return points


def _compute_mfe_mae(points: list[dict], ref_price: float, side: str = "BULL") -> tuple[float | None, float | None]:
    if not points:
        return None, None
    mfe = 0.0
    mae = 0.0
    for pt in points:
        high = float(pt["high"])
        low = float(pt["low"])
        if side == "BEAR":
            mfe = max(mfe, (ref_price - low) / ref_price * 100.0)
            mae = max(mae, (high - ref_price) / ref_price * 100.0)
        else:
            mfe = max(mfe, (high - ref_price) / ref_price * 100.0)
            mae = max(mae, (ref_price - low) / ref_price * 100.0)
    return _round_pct(mfe), _round_pct(mae)


def _compute_first_hit(
    points: list[dict],
    side: str,
    stop_price: float | None,
    target_price: float | None,
) -> str | None:
    if not points:
        return None
    stop_p = _valid_price(stop_price)
    tgt_p = _valid_price(target_price)
    if stop_p is None and tgt_p is None:
        return "TIME_EXIT"
    for pt in points:
        high = float(pt["high"])
        low = float(pt["low"])
        if side == "BEAR":
            stop_hit = stop_p is not None and high >= stop_p
            tgt_hit = tgt_p is not None and low <= tgt_p
        else:
            stop_hit = stop_p is not None and low <= stop_p
            tgt_hit = tgt_p is not None and high >= tgt_p
        if stop_hit and tgt_hit:
            return "STOP"  # conservative dual-hit tie-breaker
        if stop_hit:
            return "STOP"
        if tgt_hit:
            return "TARGET"
    return "TIME_EXIT"


def _label_candidates(conn: sqlite3.Connection, *, apply: bool, now_ts: int) -> dict:
    has_opp = _table_exists(conn, "opportunity_records")
    if not has_opp:
        return {"labeled": 0, "skipped": 0, "already_labeled": 0, "skipped_reasons": {"missing_table": 1}}

    has_tasks = _table_exists(conn, "research_tasks")
    has_catalog = _table_exists(conn, "discovery_catalog")
    has_candle = _table_exists(conn, "candle_cache_bars")
    has_obs = _table_exists(conn, "market_observations")
    has_trace = _table_exists(conn, "opportunity_price_trace")
    has_outcomes = _table_exists(conn, "candidate_outcomes")

    existing: set[tuple[str, str]] = set()
    existing_opp_ids: set[str] = set()
    if has_outcomes:
        existing = {
            (str(r[0]), str(r[1]))
            for r in conn.execute("SELECT candidate_id, symbol FROM candidate_outcomes")
        }
        if "opportunity_id" in _table_columns(conn, "candidate_outcomes"):
            existing_opp_ids = {
                str(r[0])
                for r in conn.execute(
                    "SELECT opportunity_id FROM candidate_outcomes WHERE opportunity_id IS NOT NULL"
                )
            }

    if has_tasks:
        query = """
            SELECT o.id, o.symbol, o.discovered, o.market_at, o.reference_paise,
                   o.strategy, o.state, t.payload AS task_payload
            FROM opportunity_records o
            LEFT JOIN research_tasks t ON t.id = o.id
            ORDER BY o.discovered ASC, o.id ASC
        """
    else:
        query = """
            SELECT id, symbol, discovered, market_at, reference_paise,
                   strategy, state, NULL AS task_payload
            FROM opportunity_records
            ORDER BY discovered ASC, id ASC
        """

    labeled = 0
    skipped = 0
    already_labeled = 0
    skipped_reasons: dict[str, int] = {}
    to_insert: list[tuple] = []

    for row in conn.execute(query).fetchall():
        cid = str(row["id"])
        symbol = str(row["symbol"])
        if (cid, symbol) in existing or cid in existing_opp_ids:
            already_labeled += 1
            skipped += 1
            skipped_reasons["already_labeled"] = skipped_reasons.get("already_labeled", 0) + 1
            continue

        ref_paise = row["reference_paise"]
        ref_price = (float(ref_paise) / 100.0) if ref_paise and ref_paise > 0 else None
        if ref_price is None and has_trace:
            tr = conn.execute(
                """SELECT price_paise FROM opportunity_price_trace
                   WHERE opportunity_id=? AND price_paise IS NOT NULL AND price_paise > 0
                   ORDER BY recorded_at ASC LIMIT 1""",
                (cid,),
            ).fetchone()
            if tr:
                ref_price = float(tr[0]) / 100.0
        if ref_price is None:
            skipped += 1
            skipped_reasons["missing_reference_price"] = skipped_reasons.get("missing_reference_price", 0) + 1
            continue

        discovered = float(row["discovered"])
        market_at = float(row["market_at"]) if row["market_at"] is not None else 0.0
        # Strict decision cutoff: never use any bar/quote at or before either discovered or market_at.
        decision_ts = max(discovered, market_at) if market_at > 0 else discovered
        decision_date = _ist_date(decision_ts)

        horizon = "intraday"
        if row["task_payload"]:
            try:
                tp = json.loads(row["task_payload"])
                if isinstance(tp, dict) and tp.get("horizon") in {"intraday", "swing", "position", "delivery"}:
                    horizon = str(tp["horizon"])
            except (TypeError, ValueError):
                pass

        instrument_keys = _resolve_instrument_keys(conn, symbol, row["task_payload"], has_catalog)
        intraday_pts, intraday_src = _load_intraday_points(conn, instrument_keys, decision_ts, decision_date, has_candle)
        next_day_bar = _load_next_daily_bar(conn, instrument_keys, decision_ts, decision_date, has_candle)
        obs_pts = _load_future_market_obs(conn, symbol, decision_ts, has_obs, instrument_keys)
        trace_pts = _load_future_price_trace(conn, cid, decision_ts, has_trace)

        sources: list[str] = []
        if intraday_src:
            sources.append(intraday_src)
        same_day_obs = [p for p in obs_pts if p["trade_date"] == decision_date]
        next_day_obs = [p for p in obs_pts if p["trade_date"] > decision_date]
        same_day_trace = [p for p in trace_pts if p["trade_date"] == decision_date]

        if intraday_pts:
            eval_same_day = intraday_pts
        else:
            eval_same_day = sorted(same_day_obs + same_day_trace, key=lambda p: p["time"])
            if same_day_obs:
                sources.append("market_observations")
            if same_day_trace:
                sources.append("opportunity_price_trace")

        ret_15m = _round_pct(_dir_return_pct(p, ref_price)) if (p := _pick_at_horizon(eval_same_day, decision_ts, 900, decision_date)) is not None else None
        ret_30m = _round_pct(_dir_return_pct(p, ref_price)) if (p := _pick_at_horizon(eval_same_day, decision_ts, 1800, decision_date)) is not None else None
        ret_60m = _round_pct(_dir_return_pct(p, ref_price)) if (p := _pick_at_horizon(eval_same_day, decision_ts, 3600, decision_date)) is not None else None

        ret_close = None
        if intraday_pts:
            ret_close = _round_pct(_dir_return_pct(intraday_pts[-1]["close"], ref_price))
        elif eval_same_day:
            # For quote/trace fallback, record same-day close only once in the closing window (>= 15:00 IST)
            # or if the last observation is at least 60 minutes after decision.
            last_pt = eval_same_day[-1]
            last_dt = datetime.fromtimestamp(last_pt["time"], IST)
            if (last_dt.hour, last_dt.minute) >= (15, 0) or (last_pt["time"] - decision_ts) >= 3600:
                ret_close = _round_pct(_dir_return_pct(last_pt["close"], ref_price))

        ret_1d = None
        excursion_pts: list[dict] = list(eval_same_day)
        if next_day_bar is not None:
            ret_1d = _round_pct(_dir_return_pct(next_day_bar["close"], ref_price))
            sources.append("candle_cache:1d")
            if not eval_same_day:
                excursion_pts = [next_day_bar]
        elif next_day_obs:
            ret_1d = _round_pct(_dir_return_pct(next_day_obs[0]["close"], ref_price))
            if "market_observations" not in sources:
                sources.append("market_observations")
            if not eval_same_day:
                excursion_pts = [next_day_obs[0]]

        mfe_pct, mae_pct = _compute_mfe_mae(excursion_pts, ref_price, side="BULL")

        if all(v is None for v in (ret_15m, ret_30m, ret_60m, ret_close, ret_1d, mfe_pct, mae_pct)):
            skipped += 1
            skipped_reasons["no_future_data"] = skipped_reasons.get("no_future_data", 0) + 1
            continue

        cost_pct = _round_trip_cost_pct(
            ref_price,
            decision_date=decision_date,
            horizon=horizon,
            ret_1d_pct=ret_1d,
        )
        net_ret_1d = _round_pct(ret_1d - cost_pct) if ret_1d is not None else None
        data_source = "SHADOW_" + "+".join(dict.fromkeys(sources)) if sources else "NONE"

        to_insert.append(
            (
                symbol,
                cid,
                row["state"],
                row["strategy"],
                horizon,
                round(ref_price, 4),
                int(decision_ts),
                ret_15m,
                ret_30m,
                ret_60m,
                ret_close,
                ret_1d,
                mfe_pct,
                mae_pct,
                data_source,
                net_ret_1d,
                cost_pct,
                now_ts,
            )
        )
        labeled += 1

    if apply and to_insert:
        conn.executescript(CANDIDATE_OUTCOMES_DDL)
        conn.executemany(
            """INSERT OR IGNORE INTO candidate_outcomes(
                   symbol, candidate_id, state_at_decision, strategy, horizon,
                   reference_price, evaluated_at, ret_15m_pct, ret_30m_pct,
                   ret_60m_pct, ret_close_pct, ret_1d_pct, mfe_pct, mae_pct,
                   data_source, net_ret_1d_pct, cost_pct, labeled_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            to_insert,
        )

    return {
        "labeled": labeled,
        "skipped": skipped,
        "already_labeled": already_labeled,
        "skipped_reasons": skipped_reasons,
    }


def _update_order_flow_outcomes(conn: sqlite3.Connection, *, apply: bool, now_ts: int) -> dict:
    if not _table_exists(conn, "order_flow_alert_outcomes"):
        return {"pending": 0, "updated": 0, "skipped": 0, "skipped_reasons": {"missing_table": 1}}

    has_alerts = _table_exists(conn, "order_flow_alerts")
    has_catalog = _table_exists(conn, "discovery_catalog")
    has_candle = _table_exists(conn, "candle_cache_bars")
    has_obs = _table_exists(conn, "market_observations")

    if has_alerts:
        query = """
            SELECT o.alert_id, o.symbol, o.side, o.entry_price, o.stop_price, o.target_price,
                   o.alert_ts, o.ret_5m, o.ret_15m, o.ret_30m, o.ret_60m, o.ret_close,
                   o.mfe_pct, o.mae_pct, o.first_hit, a.exchange
            FROM order_flow_alert_outcomes o
            LEFT JOIN order_flow_alerts a ON a.id = o.alert_id
            WHERE o.ret_5m IS NULL OR o.ret_15m IS NULL OR o.ret_30m IS NULL
               OR o.ret_60m IS NULL OR o.ret_close IS NULL OR o.mfe_pct IS NULL
               OR o.mae_pct IS NULL OR o.first_hit IS NULL
            ORDER BY o.alert_ts ASC, o.alert_id ASC
        """
    else:
        query = """
            SELECT alert_id, symbol, side, entry_price, stop_price, target_price,
                   alert_ts, ret_5m, ret_15m, ret_30m, ret_60m, ret_close,
                   mfe_pct, mae_pct, first_hit, NULL AS exchange
            FROM order_flow_alert_outcomes
            WHERE ret_5m IS NULL OR ret_15m IS NULL OR ret_30m IS NULL
               OR ret_60m IS NULL OR ret_close IS NULL OR mfe_pct IS NULL
               OR mae_pct IS NULL OR first_hit IS NULL
            ORDER BY alert_ts ASC, alert_id ASC
        """

    rows = conn.execute(query).fetchall()
    pending = len(rows)
    updated = 0
    skipped = 0
    skipped_reasons: dict[str, int] = {}
    updates: list[tuple] = []

    for row in rows:
        entry = _valid_price(row["entry_price"])
        if entry is None:
            skipped += 1
            skipped_reasons["invalid_entry_price"] = skipped_reasons.get("invalid_entry_price", 0) + 1
            continue

        symbol = str(row["symbol"])
        side = str(row["side"] or "NEUTRAL").upper()
        alert_ts = float(row["alert_ts"])
        alert_date = _ist_date(alert_ts)
        exchange = row["exchange"] if row["exchange"] else None

        instrument_keys = _resolve_instrument_keys(conn, symbol, None, has_catalog, exchange=exchange)
        intraday_pts, _ = _load_intraday_points(conn, instrument_keys, alert_ts, alert_date, has_candle)
        obs_pts = _load_future_market_obs(conn, symbol, alert_ts, has_obs, instrument_keys)
        same_day_obs = [p for p in obs_pts if p["trade_date"] == alert_date]
        next_day_obs = [p for p in obs_pts if p["trade_date"] > alert_date]
        next_day_bar = _load_next_daily_bar(conn, instrument_keys, alert_ts, alert_date, has_candle)

        same_day_pts = intraday_pts if intraday_pts else same_day_obs
        eval_pts = same_day_pts if same_day_pts else ([next_day_bar] if next_day_bar else next_day_obs[:1])

        if not eval_pts:
            skipped += 1
            skipped_reasons["no_future_data"] = skipped_reasons.get("no_future_data", 0) + 1
            continue

        def _ret_at(offset: int) -> float | None:
            px = _pick_at_horizon(same_day_pts, alert_ts, offset, alert_date)
            return _round_pct(_dir_return_pct(px, entry, side)) if px is not None else None

        new_ret_5m = _ret_at(300) if row["ret_5m"] is None else None
        new_ret_15m = _ret_at(900) if row["ret_15m"] is None else None
        new_ret_30m = _ret_at(1800) if row["ret_30m"] is None else None
        new_ret_60m = _ret_at(3600) if row["ret_60m"] is None else None

        new_ret_close = None
        if row["ret_close"] is None and same_day_pts:
            new_ret_close = _round_pct(_dir_return_pct(same_day_pts[-1]["close"], entry, side))

        mfe_val, mae_val = _compute_mfe_mae(eval_pts, entry, side=side)
        new_mfe = mfe_val if row["mfe_pct"] is None else None
        new_mae = mae_val if row["mae_pct"] is None else None
        new_first_hit = (
            _compute_first_hit(eval_pts, side, row["stop_price"], row["target_price"])
            if row["first_hit"] is None
            else None
        )

        computed = (new_ret_5m, new_ret_15m, new_ret_30m, new_ret_60m, new_ret_close, new_mfe, new_mae, new_first_hit)
        if all(v is None for v in computed):
            skipped += 1
            skipped_reasons["no_new_fields"] = skipped_reasons.get("no_new_fields", 0) + 1
            continue

        updates.append((*computed, now_ts, str(row["alert_id"])))
        updated += 1

    if apply and updates:
        conn.executemany(
            """UPDATE order_flow_alert_outcomes
               SET ret_5m = COALESCE(ret_5m, ?),
                   ret_15m = COALESCE(ret_15m, ?),
                   ret_30m = COALESCE(ret_30m, ?),
                   ret_60m = COALESCE(ret_60m, ?),
                   ret_close = COALESCE(ret_close, ?),
                   mfe_pct = COALESCE(mfe_pct, ?),
                   mae_pct = COALESCE(mae_pct, ?),
                   first_hit = COALESCE(first_hit, ?),
                   updated_at = ?
               WHERE alert_id = ?""",
            updates,
        )

    return {
        "pending": pending,
        "updated": updated,
        "skipped": skipped,
        "skipped_reasons": skipped_reasons,
    }


def run_labeling(db_path: str | Path, *, apply: bool = False) -> dict:
    path = Path(db_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}")

    now_ts = int(time())
    if apply:
        conn = sqlite3.connect(str(path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
    else:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row

    with closing(conn):
        if apply:
            conn.executescript(CANDIDATE_OUTCOMES_DDL)
            conn.execute("BEGIN IMMEDIATE")
        candidate_summary = _label_candidates(conn, apply=apply, now_ts=now_ts)
        order_flow_summary = _update_order_flow_outcomes(conn, apply=apply, now_ts=now_ts)
        if apply:
            conn.commit()

    return {
        "mode": "apply" if apply else "dry-run",
        "db": str(path),
        "candidate_outcomes": candidate_summary,
        "order_flow_alert_outcomes": order_flow_summary,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline look-ahead-safe outcome labeler (dry-run by default).")
    parser.add_argument("--db", default="data/nexus.db", help="Path to SQLite database (default: data/nexus.db).")
    parser.add_argument("--apply", action="store_true", help="Write changes to the database (default: dry-run read-only).")
    args = parser.parse_args(argv)
    summary = run_labeling(args.db, apply=args.apply)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
