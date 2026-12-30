"""Read-only offline before/after measurement script for post-market trade funnel optimization.

Usage:
    python scripts/measure_funnel_optimization.py --db path/to/nexus_copy.db
Never modifies the input database. Opens strictly with SQLite mode=ro.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import statistics
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.engine import EngineConfig
from backend.funnel_optimization import (
    classify_news_evidence,
    detect_session_config_drift,
    opening_admission_cap,
    resolve_evidence_disagreements,
    route_candidate_strategies,
)
from backend.lifecycle import IST
from backend.strategy_book import load as load_book


def measure(db_path: str, day: str = "2026-12-30") -> dict:
    uri = f"file:{Path(db_path).resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row

    # 1. Baseline actual metrics from Dec 30 audit
    opps = conn.execute(
        """SELECT id, symbol, discovered, started, completed, expires, state, reason, strategy, rating
           FROM opportunity_records
           WHERE date(discovered,'unixepoch','+5 hours','+30 minutes')=?""",
        (day,),
    ).fetchall()
    total = len(opps)
    expired = sum(1 for r in opps if r["state"] == "EXPIRED")
    deadline_expired = sum(1 for r in opps if r["reason"] == "Candidate research deadline elapsed")
    window_expired = sum(1 for r in opps if r["reason"] == "Research window closed")
    price_moved = sum(1 for r in opps if r["reason"] and "0.5%" in r["reason"])
    tt_start = [r["started"] - r["discovered"] for r in opps if r["started"] and r["discovered"]]
    tt_done = [r["completed"] - r["discovered"] for r in opps if r["completed"] and r["discovered"] and r["state"] == "REJECTED"]

    decs = conn.execute(
        "SELECT id, symbol, score, action, created_at, reports FROM decisions WHERE created_at LIKE ? ORDER BY id",
        (f"{day}%",),
    ).fetchall()
    first_spec_ms, full_ms, calls_per_review = [], [], []
    full_reviews = 0
    for d in decs:
        reps = json.loads(d["reports"] or "[]")
        if all(r.get("status") == "SKIPPED" for r in reps):
            continue
        full_reviews += 1
        durs = [float(r.get("duration_ms") or r.get("latency_ms")) for r in reps if (r.get("duration_ms") or r.get("latency_ms")) is not None and r.get("status") == "SUCCESS"]
        atts = sum(int(r.get("attempts") or (1 if r.get("status") == "SUCCESS" else 0)) for r in reps)
        if durs:
            first_spec_ms.append(min(durs))
            full_ms.append(max(durs))
        calls_per_review.append(atts)

    # 2. Replay opening burst (09:54-10:00 IST) with bounded concurrency=2 (5 specialists/review inside 25s timeout)
    med_full_s = (statistics.median(full_ms) / 1000.0) if full_ms else 9.0
    opening_rows = [r for r in opps if datetime.fromtimestamp(r["discovered"], IST).hour == 9]
    dedup_opening = len({r["symbol"] for r in opening_rows})
    sim_concurrency = 2
    sim_cap_per_wave = opening_admission_cap(20, queued_open=0, concurrency=sim_concurrency, is_opening=True)
    sim_queue_wait_s = round((sim_cap_per_wave / sim_concurrency) * med_full_s, 1)
    sim_deadline_expiries = 0 if (sim_queue_wait_s + med_full_s) < 120.0 else deadline_expired
    sim_total_after = dedup_opening + (total - len(opening_rows))
    sim_expired_after = sim_deadline_expiries + price_moved

    # 3. Multi-strategy replay on post-14:00 cutoff rejects (NO R:R-only fallback into long_term!)
    strategies = load_book(conn).strategies
    cfg = EngineConfig()
    cutoff_rows = [r for r in opps if r["reason"] == "Anti-chase guard: past 14:00 IST intraday new-entry cutoff"]
    routed_to_non_intraday = []
    rejected_no_qualification = []
    for r in cutoff_rows:
        res = route_candidate_strategies(
            {"symbol": r["symbol"], "price": 500.0, "spread": 0.001, "momentum_score": float(r["rating"] or 85.0), "strategy": "intraday"},
            strategies,
            now_ist=datetime(2026, 12, 30, 14, 25, tzinfo=IST),
            config=cfg,
            live_session=True,
            available_cash_paise=5_000_000,
        )
        if res["executable"]:
            routed_to_non_intraday.append({"symbol": r["symbol"], "horizon": res["selected_horizon"]})
        else:
            rejected_no_qualification.append({"symbol": r["symbol"], "reason": res["rejection_reason"]})

    # 4. Critical Review & False-Positive Safety Check (#523 CGCL promoter drop MUST stay blocked)
    cgcl_check = resolve_evidence_disagreements(
        {
            "symbol": "CGCL",
            "investor_analysis": {
                "red_flags": [{
                    "id": "PROMOTER_STAKE_DOWN:1",
                    "code": "PROMOTER_STAKE_DOWN",
                    "severity": "CRITICAL",
                    "confirmed": True,
                    "as_of": "Dec 2026",
                    "provenance": {"primary_source": "exchange_shareholding_filing", "delta_pp": -8.5, "comparable": True},
                }]
            },
            "evidence": {"news": {"articles": [{"kind": "filing", "title": "Normal reporting activity", "verified": True}], "headlines": {"items": []}}},
        },
        votes={"Momentum": "APPROVE", "Fundamental Research": "APPROVE", "Quantitative": "APPROVE", "News": "HOLD", "Critical Review": "HOLD"},
    )
    astra_news_check = classify_news_evidence(
        {"news": {"articles": [], "headlines": {"items": [{"title": "HAL BEL BDL defence sector update", "verified": False, "stance": "neutral", "category": "sector", "story_id": 1}]}}},
        symbol="ASTRAMICRO",
    )

    # 5. Session config drift audit on live session
    sess_row = conn.execute("SELECT * FROM trading_sessions WHERE trading_day=? ORDER BY started DESC LIMIT 1", (day,)).fetchone()
    drift = detect_session_config_drift(conn, dict(sess_row) if sess_row else None)

    # 6. Historical out-of-sample outcomes by strategy/horizon
    oos = [
        {
            "strategy": r[0] or "unknown",
            "horizon": r[1] or "unknown",
            "total": int(r[2]),
            "labeled_1d": int(r[3]),
            "avg_net_ret_1d_pct": r[4],
            "avg_r_multiple": r[5],
        }
        for r in conn.execute(
            """SELECT strategy, horizon, COUNT(1),
                      SUM(CASE WHEN ret_1d_pct IS NOT NULL THEN 1 ELSE 0 END),
                      ROUND(AVG(net_ret_1d_pct), 4),
                      ROUND(AVG(r_multiple), 4)
               FROM candidate_outcomes
               GROUP BY strategy, horizon
               ORDER BY COUNT(1) DESC"""
        ).fetchall()
    ]
    conn.close()

    return {
        "day": day,
        "before": {
            "total_opportunities": total,
            "expired": expired,
            "expiry_rate_pct": round(expired / max(1, total) * 100.0, 1),
            "deadline_expired": deadline_expired,
            "window_expired": window_expired,
            "price_moved_0_5_pct": price_moved,
            "median_queue_wait_s": round(statistics.median(tt_start), 1) if tt_start else None,
            "p95_queue_wait_s": sorted(tt_start)[int(0.95 * len(tt_start)) - 1] if tt_start else None,
            "median_total_completion_s": round(statistics.median(tt_done), 1) if tt_done else None,
            "median_first_specialist_ms": round(statistics.median(first_spec_ms), 1) if first_spec_ms else None,
            "median_full_consensus_ms": round(statistics.median(full_ms), 1) if full_ms else None,
            "avg_provider_calls_per_review": round(sum(calls_per_review) / max(1, len(calls_per_review)), 2) if calls_per_review else None,
            "full_ai_reviews": full_reviews,
            "post_1400_intraday_cutoff_drops": len(cutoff_rows),
        },
        "after_replay": {
            "dedup_opening_symbols": dedup_opening,
            "sim_provider_concurrency": sim_concurrency,
            "sim_opening_max_queue_depth": sim_cap_per_wave,
            "sim_queue_wait_s": sim_queue_wait_s,
            "sim_deadline_expired": sim_deadline_expiries,
            "sim_total_expired_incl_price_move": sim_expired_after,
            "sim_expiry_rate_pct": round(sim_expired_after / max(1, sim_total_after) * 100.0, 1),
            "post_1400_routed_to_non_intraday": routed_to_non_intraday,
            "post_1400_rejected_unqualified": rejected_no_qualification,
            "cgcl_promoter_drop_still_blocked": bool(cgcl_check["unresolved_material"]),
            "astramicro_sector_news_classified_non_adverse": bool(astra_news_check["routine_or_sector_only"]),
        },
        "session_config_drift": drift,
        "out_of_sample_outcomes_by_strategy": oos,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, help="Path to a read-only copy of nexus.db")
    parser.add_argument("--day", default="2026-12-30")
    args = parser.parse_args()
    print(json.dumps(measure(args.db, args.day), indent=2))


if __name__ == "__main__":
    main()
