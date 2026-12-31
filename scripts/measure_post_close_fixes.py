"""Read-only before/after metrics for the 2026-12-31 post-close fix branch.

Usage:
    python scripts/measure_post_close_fixes.py --db path/to/nexus_copy.db
Never modifies the input database (SQLite mode=ro).
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.cash_equity_costs import horizon_cost_feasibility
from backend.funnel_optimization import load_admission_risk_state
from backend.lifecycle import paise


def measure(db_path: str, day: str = "2026-12-31") -> dict:
    uri = f"file:{Path(db_path).resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row

    # 1. Fixed shared allocator correctness on real DB copy
    rs = load_admission_risk_state(conn)
    avail_cash_paise = max(1, rs["available_cash_paise"])

    # 2. Net R:R curve across spread tiers (2.0% stop / 4.5% target)
    spread_curve = []
    for bps in (0, 5, 10, 15, 20):
        cf_17 = horizon_cost_feasibility(
            "intraday", paise(500.0), avail_cash_paise, bps,
            stop_pct=2.0, target_pct=4.5, min_reward_risk=1.7,
            slippage_bps=5, impact_bps=5, day=day,
        )
        cf_15 = horizon_cost_feasibility(
            "intraday", paise(500.0), avail_cash_paise, bps,
            stop_pct=2.0, target_pct=4.5, min_reward_risk=1.5,
            slippage_bps=5, impact_bps=5, day=day,
        )
        spread_curve.append({
            "spread_bps": bps,
            "net_rr": round(float(cf_15["net_reward_risk"]), 4),
            "feasible_at_1_7": bool(cf_17["feasible"]),
            "feasible_at_1_5": bool(cf_15["feasible"]),
        })

    # 3. Replay latest market_observations snapshot for today's active session
    sess = conn.execute(
        "SELECT id FROM trading_sessions WHERE trading_day=? ORDER BY started DESC LIMIT 1",
        (day,),
    ).fetchone()
    obs_rows = []
    if sess:
        obs_rows = conn.execute(
            """SELECT symbol, MAX(retrieved) AS ts, quote AS quote_json
               FROM market_observations
               WHERE session_id=?
               GROUP BY symbol""",
            (sess["id"],),
        ).fetchall()

    before_reasons = Counter()
    after_reasons = Counter()
    before_elig = 0
    after_elig = 0
    evaluated = 0
    for r in obs_rows:
        try:
            q = json.loads(r["quote_json"] or "{}")
        except (TypeError, ValueError):
            continue
        price = q.get("price")
        if not price or float(price) <= 0:
            continue
        raw_spread = q.get("spread")
        try:
            spread_bps = max(0, min(200, int(round(float(raw_spread) * 10_000)))) if raw_spread is not None else 0
        except (TypeError, ValueError):
            spread_bps = 0
        evaluated += 1
        cf_before = horizon_cost_feasibility(
            "intraday", paise(float(price)), avail_cash_paise, spread_bps,
            stop_pct=2.0, target_pct=4.5, min_reward_risk=1.7,
            slippage_bps=5, impact_bps=5, day=day,
        )
        cf_after = horizon_cost_feasibility(
            "intraday", paise(float(price)), avail_cash_paise, spread_bps,
            stop_pct=2.0, target_pct=4.5, min_reward_risk=1.5,
            slippage_bps=5, impact_bps=5, day=day,
        )
        if cf_before["feasible"]:
            before_elig += 1
            before_reasons["COST_ELIGIBLE"] += 1
        else:
            before_reasons["COST_INFEASIBLE"] += 1
        if cf_after["feasible"]:
            after_elig += 1
            after_reasons["COST_ELIGIBLE"] += 1
        else:
            after_reasons["COST_INFEASIBLE"] += 1

    conn.close()
    return {
        "day": day,
        "session_id": sess["id"] if sess else None,
        "evaluated_symbols_from_observations": evaluated,
        "eligible_stocks": {
            "before_min_rr_1_7": before_elig,
            "after_min_rr_1_5": after_elig,
            "delta": after_elig - before_elig,
        },
        "admission_cost_reasons": {
            "before_min_rr_1_7": dict(before_reasons),
            "after_min_rr_1_5": dict(after_reasons),
        },
        "spread_net_rr_curve_2_0_stop_4_5_target": spread_curve,
        "shared_allocator": {
            "before_bug": {
                "allocator_ok": False,
                "shared_budget_rupees": None,
                "remaining_risk_rupees": None,
                "reason": "ImportError silently swallowed (wrong function names)",
            },
            "after_fix": {
                "allocator_ok": rs["allocator_ok"],
                "allocator_error": rs["allocator_error"],
                "shared_budget_rupees": round((rs["shared_budget_paise"] or 0) / 100.0, 2),
                "allocator_remaining_risk_rupees": round((rs["allocator_remaining_risk_paise"] or 0) / 100.0, 2),
                "queued_risk_reserved_rupees": round(rs["queued_risk_reserved_paise"] / 100.0, 2),
                "remaining_risk_rupees": round((rs["remaining_risk_paise"] or 0) / 100.0, 2),
                "cash_rupees": round(rs["cash_paise"] / 100.0, 2),
                "pending_reserved_rupees": round(rs["pending_reserved_paise"] / 100.0, 2),
                "queued_cash_reserved_rupees": round(rs["queued_cash_reserved_paise"] / 100.0, 2),
                "available_cash_rupees": round(rs["available_cash_paise"] / 100.0, 2),
            },
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--day", default="2026-12-31")
    args = parser.parse_args()
    print(json.dumps(measure(args.db, args.day), indent=2))


if __name__ == "__main__":
    main()
