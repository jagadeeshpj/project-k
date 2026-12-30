"""Automated, idempotent, horizon-aware outcome evaluation worker.

Evaluates:
1. Matured unlabeled opportunities/decisions into ``candidate_outcomes`` using real
   ``candle_cache_bars`` and realistic round-trip NSE transaction costs/slippage.
   NEVER fabricates missing outcomes.
2. Matured unscored specialist predictions in ``learning_agent_predictions`` using
   matched ``candidate_outcomes`` or real ``candle_cache_bars``.
3. Retrieval impact attribution in ``learning_lesson_retrievals`` once linked
   decisions have realized outcomes.
"""

from __future__ import annotations

import sqlite3
import time

from backend.learning.accountability import _horizon_seconds, score_prediction
from backend.learning.lessons import ensure_lesson_retrieval_schema
from backend.learning.provenance import is_excluded_source
from backend.learning.schema import ensure_learning_schema
from backend.strategy_book import canonical_horizon

_ROUND_TRIP_COST_PCT = 0.27  # Conservative NSE cash-equity intraday/delivery cost + slippage proxy
_DEFAULT_HORIZON_S: dict[str, int] = {
    "intraday": 3600,
    "swing": 5 * 86400,
    "short_term": 30 * 86400,
    "long_term": 90 * 86400,
}


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _table_cols(conn: sqlite3.Connection, name: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def _resolve_instrument_key(conn: sqlite3.Connection, symbol: str) -> str | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    if _table_exists(conn, "discovery_catalog"):
        row = conn.execute(
            "SELECT instrument_key FROM discovery_catalog WHERE UPPER(symbol)=? AND exchange='NSE' LIMIT 1",
            (sym,),
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        row = conn.execute(
            "SELECT instrument_key FROM discovery_catalog WHERE UPPER(symbol)=? LIMIT 1",
            (sym,),
        ).fetchone()
        if row and row[0]:
            return str(row[0])
    if _table_exists(conn, "market_instruments"):
        row = conn.execute(
            "SELECT instrument_key FROM market_instruments WHERE UPPER(symbol)=? LIMIT 1",
            (sym,),
        ).fetchone()
        if row and row[0]:
            return str(row[0])
    return None


def _bar_close_at_or_after(
    conn: sqlite3.Connection,
    instrument_key: str,
    target_ts: int,
    *,
    interval: str = "5m",
) -> tuple[float, int] | None:
    if not _table_exists(conn, "candle_cache_bars"):
        return None
    row = conn.execute(
        """SELECT close, time FROM candle_cache_bars
           WHERE instrument_key=? AND interval=? AND time>=?
           ORDER BY time ASC LIMIT 1""",
        (instrument_key, interval, int(target_ts)),
    ).fetchone()
    if row and row[0] is not None and float(row[0]) > 0:
        return float(row[0]), int(row[1])
    if interval != "1d":
        row = conn.execute(
            """SELECT close, time FROM candle_cache_bars
               WHERE instrument_key=? AND interval='1d' AND time>=?
               ORDER BY time ASC LIMIT 1""",
            (instrument_key, int(target_ts) - 86400),
        ).fetchone()
        if row and row[0] is not None and float(row[0]) > 0:
            return float(row[0]), int(row[1])
    return None


def _bar_window_extremes(
    conn: sqlite3.Connection,
    instrument_key: str,
    start_ts: int,
    end_ts: int,
    ref_price: float,
) -> tuple[float | None, float | None]:
    if not _table_exists(conn, "candle_cache_bars") or ref_price <= 0:
        return None, None
    row = conn.execute(
        """SELECT MAX(high), MIN(low) FROM candle_cache_bars
           WHERE instrument_key=? AND time>=? AND time<=?""",
        (instrument_key, int(start_ts), int(end_ts)),
    ).fetchone()
    if not row or row[0] is None or row[1] is None:
        return None, None
    mfe = round((float(row[0]) - ref_price) / ref_price * 100.0, 4)
    mae = round((ref_price - float(row[1])) / ref_price * 100.0, 4)
    return mfe, mae


def _effective_horizon_seconds(horizon: str | None) -> int:
    norm = canonical_horizon(horizon) if horizon else "intraday"
    if norm in _DEFAULT_HORIZON_S:
        return _DEFAULT_HORIZON_S[norm]
    return max(3600, int(_horizon_seconds(horizon)))


def evaluate_matured_outcomes(
    store,
    *,
    now_ts: float | None = None,
    max_rows: int = 200,
) -> dict[str, int]:
    """Evaluate matured candidate outcomes, specialist predictions, and retrieval impacts.

    Idempotent: rerunning does zero duplicate inserts or overwrites of already-scored rows.
    Never fabricates missing bars or unmatured horizon outcomes.
    """
    ts = int(time.time() if now_ts is None else now_ts)
    limit = max(1, int(max_rows))
    stats = {
        "candidates_labeled": 0,
        "predictions_scored": 0,
        "retrievals_attributed": 0,
        "skipped_unmatured": 0,
        "skipped_missing_bars": 0,
        "skipped_excluded": 0,
    }

    with store.connect() as conn:
        ensure_learning_schema(conn)
        ensure_lesson_retrieval_schema(conn)

        # 1. Label matured unlabeled opportunity_records into candidate_outcomes.
        if _table_exists(conn, "opportunity_records") and _table_exists(conn, "candidate_outcomes"):
            co_cols = _table_cols(conn, "candidate_outcomes")
            existing_cids = {
                str(r[0])
                for r in conn.execute(
                    "SELECT candidate_id FROM candidate_outcomes WHERE candidate_id IS NOT NULL"
                ).fetchall()
            }
            opp_rows = conn.execute(
                """SELECT id, symbol, discovered, reference_paise, strategy, state
                   FROM opportunity_records
                   WHERE reference_paise IS NOT NULL AND reference_paise > 0
                   ORDER BY discovered DESC
                   LIMIT ?""",
                (limit * 3,),
            ).fetchall()
            for opp in opp_rows:
                if stats["candidates_labeled"] >= limit:
                    break
                cid = str(opp[0])
                if cid in existing_cids:
                    continue
                symbol = str(opp[1] or "").strip().upper()
                discovered = int(opp[2] or 0)
                ref_price = float(opp[3]) / 100.0
                hz_raw = str(opp[4] or "intraday")
                state_at = str(opp[5] or "DISCOVERED")
                if not symbol or ref_price <= 0 or discovered <= 0:
                    stats["skipped_missing_bars"] += 1
                    continue
                if is_excluded_source("SHADOW", symbol):
                    stats["skipped_excluded"] += 1
                    continue
                hz_secs = _effective_horizon_seconds(hz_raw)
                maturity_ts = discovered + hz_secs
                if maturity_ts > ts:
                    stats["skipped_unmatured"] += 1
                    continue
                ikey = _resolve_instrument_key(conn, symbol)
                if not ikey:
                    stats["skipped_missing_bars"] += 1
                    continue
                interval = "5m" if canonical_horizon(hz_raw) == "intraday" else "1d"
                exit_hit = _bar_close_at_or_after(conn, ikey, maturity_ts, interval=interval)
                if exit_hit is None:
                    stats["skipped_missing_bars"] += 1
                    continue
                exit_price, exit_ts = exit_hit
                gross_ret_pct = (exit_price - ref_price) / ref_price * 100.0
                net_ret_pct = round(gross_ret_pct - _ROUND_TRIP_COST_PCT, 4)
                mfe_pct, mae_pct = _bar_window_extremes(conn, ikey, discovered, exit_ts, ref_price)
                if "decision_id" in co_cols and "net_ret_1d_pct" in co_cols and "labeled_at" in co_cols:
                    dec_id = None
                    if _table_exists(conn, "research_decisions"):
                        drow = conn.execute(
                            "SELECT decision_id FROM research_decisions WHERE candidate=? LIMIT 1",
                            (cid,),
                        ).fetchone()
                        if drow:
                            dec_id = int(drow[0])
                    conn.execute(
                        """INSERT INTO candidate_outcomes(
                            symbol, candidate_id, state_at_decision, strategy, horizon,
                            reference_price, evaluated_at, ret_close_pct, ret_1d_pct,
                            mfe_pct, mae_pct, data_source, net_ret_1d_pct, cost_pct,
                            labeled_at, decision_id, exit_price
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            symbol,
                            cid,
                            state_at,
                            hz_raw,
                            canonical_horizon(hz_raw),
                            ref_price,
                            exit_ts,
                            round(gross_ret_pct, 4) if canonical_horizon(hz_raw) == "intraday" else None,
                            round(gross_ret_pct, 4),
                            mfe_pct,
                            mae_pct,
                            "SHADOW_candle_cache:automated",
                            net_ret_pct,
                            _ROUND_TRIP_COST_PCT,
                            ts,
                            dec_id,
                            exit_price,
                        ),
                    )
                    existing_cids.add(cid)
                    stats["candidates_labeled"] += 1

        # 2. Score matured unscored specialist predictions.
        if _table_exists(conn, "learning_agent_predictions"):
            pred_rows = conn.execute(
                """SELECT id, symbol, horizon, created_at, data_source, decision_id, opportunity_id
                   FROM learning_agent_predictions
                   WHERE scored_at IS NULL
                   ORDER BY created_at ASC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
            for prow in pred_rows:
                pred_id = int(prow[0])
                symbol = str(prow[1] or "").strip().upper()
                hz_raw = str(prow[2] or "intraday")
                created_at = int(prow[3] or 0)
                source = str(prow[4] or "SHADOW")
                dec_id = prow[5]
                opp_id = prow[6]
                if is_excluded_source(source, symbol):
                    stats["skipped_excluded"] += 1
                    continue
                hz_secs = _effective_horizon_seconds(hz_raw)
                maturity_ts = created_at + hz_secs
                if maturity_ts > ts:
                    stats["skipped_unmatured"] += 1
                    continue

                realized: float | None = None
                if _table_exists(conn, "candidate_outcomes"):
                    match = None
                    if dec_id is not None:
                        match = conn.execute(
                            """SELECT COALESCE(r_multiple, net_ret_1d_pct, ret_close_pct)
                               FROM candidate_outcomes WHERE decision_id=? ORDER BY id DESC LIMIT 1""",
                            (int(dec_id),),
                        ).fetchone()
                    if match is None and opp_id:
                        match = conn.execute(
                            """SELECT COALESCE(r_multiple, net_ret_1d_pct, ret_close_pct)
                               FROM candidate_outcomes WHERE candidate_id=? ORDER BY id DESC LIMIT 1""",
                            (str(opp_id),),
                        ).fetchone()
                    if match and match[0] is not None:
                        realized = float(match[0])

                if realized is None:
                    ikey = _resolve_instrument_key(conn, symbol)
                    if ikey:
                        interval = "5m" if canonical_horizon(hz_raw) == "intraday" else "1d"
                        entry_hit = _bar_close_at_or_after(conn, ikey, created_at, interval=interval)
                        exit_hit = _bar_close_at_or_after(conn, ikey, maturity_ts, interval=interval)
                        if entry_hit and exit_hit and entry_hit[0] > 0:
                            gross_pct = (exit_hit[0] - entry_hit[0]) / entry_hit[0] * 100.0
                            realized = round(gross_pct - _ROUND_TRIP_COST_PCT, 4)

                if realized is None:
                    stats["skipped_missing_bars"] += 1
                    continue
                score_prediction(
                    store,
                    pred_id,
                    realized_outcome=realized,
                    conn=conn,
                )
                stats["predictions_scored"] += 1

        # 3. Attribute outcomes to learning_lesson_retrievals.
        if _table_exists(conn, "learning_lesson_retrievals") and _table_exists(conn, "candidate_outcomes"):
            ret_rows = conn.execute(
                """SELECT id, decision_id, symbol, horizon
                   FROM learning_lesson_retrievals
                   WHERE outcome_r IS NULL AND decision_id IS NOT NULL
                   ORDER BY id ASC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
            for rr in ret_rows:
                rid, dec_id = int(rr[0]), int(rr[1])
                co = conn.execute(
                    """SELECT r_multiple, net_ret_1d_pct
                       FROM candidate_outcomes
                       WHERE decision_id=?
                       ORDER BY id DESC LIMIT 1""",
                    (dec_id,),
                ).fetchone()
                if not co:
                    continue
                val = co[0] if co[0] is not None else co[1]
                if val is None:
                    continue
                outcome_val = round(float(val), 6)
                improved = 1 if outcome_val > 0 else 0
                conn.execute(
                    "UPDATE learning_lesson_retrievals SET outcome_r=?, improved=? WHERE id=?",
                    (outcome_val, improved, rid),
                )
                stats["retrievals_attributed"] += 1

    return stats
