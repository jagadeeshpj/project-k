"""Delete every DEMO_SIMULATED row from a TEMP database. Refuses data/nexus.db and anything outside the temp dir.

Usage: python scripts/demo_purge.py --db <temp-db-path>
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from demo_seed import KEY, MANIFEST, MARK, check_target  # noqa: E402

from backend.tracking import SCHEMA as TRACKED  # noqa: E402

LIKE = "%" + MARK + "%"


def count_demo(conn):
    """Rows still identifiable as demo data, per table (positions/orders are tracked by the manifest)."""
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
    out = {
        "candle_cache_bars": q("SELECT COUNT(*) FROM candle_cache_bars WHERE instrument_key LIKE ?", KEY + "%"),
        "candle_cache_ranges": q("SELECT COUNT(*) FROM candle_cache_ranges WHERE instrument_key LIKE ?", KEY + "%"),
        "candle_cache_meta": q("SELECT COUNT(*) FROM candle_cache_meta WHERE source=?", MARK),
        "instrument_sectors": q("SELECT COUNT(*) FROM instrument_sectors WHERE instrument_key LIKE ?", KEY + "%"),
        "research_runs": q("SELECT COUNT(*) FROM research_runs WHERE id LIKE 'demo-%'"),
        "historical_screen": q("SELECT COUNT(*) FROM historical_screen WHERE run_id LIKE 'demo-%'"),
        "historical_findings": q("SELECT COUNT(*) FROM historical_findings WHERE run_id LIKE 'demo-%'"),
        "trading_sessions": q("SELECT COUNT(*) FROM trading_sessions WHERE id LIKE 'demo-%'"),
        "research_tasks": q("SELECT COUNT(*) FROM research_tasks WHERE evidence_version=?", MARK),
        "opportunity_records": q("SELECT COUNT(*) FROM opportunity_records WHERE strategy=?", MARK),
        "research_decisions": q("SELECT COUNT(*) FROM research_decisions WHERE candidate LIKE 'demo-%'"),
        "decisions": q("SELECT COUNT(*) FROM decisions WHERE reports LIKE ?", LIKE),
        "workstation_events": q("SELECT COUNT(*) FROM workstation_events WHERE dedupe LIKE 'demo:%'"),
        "investor_gate_verdicts": q("SELECT COUNT(*) FROM investor_gate_verdicts WHERE research_id=?", MARK),
        "intel_holds": q("SELECT COUNT(*) FROM intel_holds WHERE reason LIKE '[DEMO]%'"),
        "tracked_instruments": q("SELECT COUNT(*) FROM tracked_instruments WHERE source=?", MARK),
        "settings": q("SELECT COUNT(*) FROM settings WHERE key=?", MANIFEST),
    }
    return out


def purge(db):
    path = check_target(db)
    if not path.is_file():
        raise SystemExit(f"no such database: {path}")
    conn = sqlite3.connect(path, timeout=20)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute(TRACKED)  # created lazily by the app; make sure the table exists before counting
        row = conn.execute("SELECT value FROM settings WHERE key=?", (MANIFEST,)).fetchone()
        manifest = json.loads(row[0]) if row else {"orders": [], "positions": [], "audit_ids": [], "event_ids": []}
        conn.execute("BEGIN IMMEDIATE")
        orders, positions = manifest["orders"], manifest["positions"]
        marks = ",".join("?" * len(orders))
        extra = conn.execute(f"SELECT COUNT(*) FROM orders WHERE id NOT IN ({marks})", orders).fetchone()[0]
        if extra:  # later trades would be wiped by the symbol-wide position delete and the cash reset
            conn.execute("ROLLBACK")
            raise SystemExit(f"refusing to purge: {extra} order(s) exist that are not in the demo seed manifest")
        if orders:
            # reverse the fee/realized effect the seeded fills had on each trading day (core.execute adds orders.realized_paise)
            for day, realized in conn.execute(f"SELECT trading_day, SUM(realized_paise) FROM orders WHERE id IN ({marks}) GROUP BY trading_day", orders).fetchall():
                conn.execute("UPDATE trading_days SET realized_paise=realized_paise-? WHERE trading_day=?", (realized, day))
            for table, col in (("paper_fill_costs", "order_id"), ("paper_order_sizing", "order_id"), ("order_requests", "order_id"),
                               ("execution_intents", "order_id"), ("paper_trade_plans", "order_id")):
                conn.execute(f"DELETE FROM {table} WHERE {col} IN ({marks})", orders)
            conn.execute(f"DELETE FROM orders WHERE id IN ({marks})", orders)
        if positions:
            marks = ",".join("?" * len(positions))
            for table in ("paper_position_terms", "managed_positions", "positions"):
                conn.execute(f"DELETE FROM {table} WHERE symbol IN ({marks})", positions)
        if manifest.get("audit_ids"):
            marks = ",".join("?" * len(manifest["audit_ids"]))
            conn.execute(f"DELETE FROM audit_log WHERE id IN ({marks})", manifest["audit_ids"])
        if manifest.get("event_ids"):  # activity rows the paper fills published (derived from the audit log)
            marks = ",".join("?" * len(manifest["event_ids"]))
            conn.execute(f"DELETE FROM desktop_deliveries WHERE event_id IN ({marks})", manifest["event_ids"])
            conn.execute(f"DELETE FROM workstation_events WHERE id IN ({marks})", manifest["event_ids"])
        if "cash_before" in manifest:
            conn.execute("UPDATE settings SET value=? WHERE key='cash'", (manifest["cash_before"],))
        conn.execute("DELETE FROM research_decisions WHERE candidate LIKE 'demo-%'")
        conn.execute("DELETE FROM decisions WHERE reports LIKE ?", (LIKE,))
        conn.execute("DELETE FROM opportunity_records WHERE strategy=?", (MARK,))
        conn.execute("DELETE FROM research_tasks WHERE evidence_version=?", (MARK,))
        conn.execute("DELETE FROM trading_sessions WHERE id LIKE 'demo-%'")
        conn.execute("DELETE FROM workstation_events WHERE dedupe LIKE 'demo:%'")
        conn.execute("DELETE FROM investor_gate_verdicts WHERE research_id=?", (MARK,))
        conn.execute("DELETE FROM intel_holds WHERE reason LIKE '[DEMO]%'")
        conn.execute("DELETE FROM tracked_instruments WHERE source=?", (MARK,))
        conn.execute("DELETE FROM historical_findings WHERE run_id LIKE 'demo-%'")
        conn.execute("DELETE FROM historical_screen WHERE run_id LIKE 'demo-%'")
        conn.execute("DELETE FROM research_runs WHERE id LIKE 'demo-%'")
        conn.execute("DELETE FROM instrument_sectors WHERE instrument_key LIKE ?", (KEY + "%",))
        conn.execute("DELETE FROM candle_cache_bars WHERE instrument_key LIKE ?", (KEY + "%",))
        conn.execute("DELETE FROM candle_cache_ranges WHERE instrument_key LIKE ?", (KEY + "%",))
        conn.execute("DELETE FROM candle_cache_meta WHERE source=?", (MARK,))
        conn.execute("DELETE FROM settings WHERE key=?", (MANIFEST,))
        conn.execute("COMMIT")
        return count_demo(conn)
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    remaining = purge(parser.parse_args().db)
    print(json.dumps({"remaining_demo_rows": sum(remaining.values()), "detail": remaining}))


if __name__ == "__main__":
    main()
