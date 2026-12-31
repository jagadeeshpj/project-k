"""Post-close helper to apply the owner-approved intraday Strategy Book configuration.

Approved parameters (for the NEXT session; never mutates an active session):
- intraday.stop_pct = 2.0
- intraday.target_pct = 4.5
- intraday.min_reward_risk = 1.5

Safety rules:
- Refuses to run if any trading session is ACTIVE, PAUSED, or ENDING.
- Preserves all other strategies (swing, short_term, long_term, multibagger).
- Records an immutable audit_log entry (`approved_intraday_config_applied`).
- Usage (after 15:30 IST close and with no active session):
    python scripts/apply_approved_intraday_config.py --db data/nexus.db
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import Store
from backend.lifecycle import active as active_session_row
from backend.strategy_book import load as load_book, save as save_book


def apply_approved_intraday(db_path: str) -> dict:
    store = Store(db_path)
    with store.connect() as conn:
        live = active_session_row(conn)
        if live is not None:
            raise RuntimeError(
                f"Refusing to modify Strategy Book while session {live['id']} is {live['state']}. "
                "Stop/end the active session after market close first."
            )
        book = load_book(conn)
        before = book.strategies["intraday"].model_dump()
    updated = book.strategies["intraday"].model_copy(
        update={
            "stop_pct": 2.0,
            "target_pct": 4.5,
            "min_reward_risk": 1.5,
        }
    )
    new_book = book.model_copy(update={"strategies": {**book.strategies, "intraday": updated}})
    save_book(store, new_book)
    after = updated.model_dump()
    store.audit(
        "approved_intraday_config_applied",
        {
            "horizon": "intraday",
            "before": {"stop_pct": before["stop_pct"], "target_pct": before["target_pct"], "min_reward_risk": before["min_reward_risk"]},
            "after": {"stop_pct": after["stop_pct"], "target_pct": after["target_pct"], "min_reward_risk": after["min_reward_risk"]},
        },
    )
    return {
        "updated": True,
        "db": str(Path(db_path).resolve()),
        "before": {"stop_pct": before["stop_pct"], "target_pct": before["target_pct"], "min_reward_risk": before["min_reward_risk"]},
        "after": {"stop_pct": after["stop_pct"], "target_pct": after["target_pct"], "min_reward_risk": after["min_reward_risk"]},
    }


def main() -> None:
    import json

    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, help="Path to SQLite database (must have no active session)")
    args = parser.parse_args()
    print(json.dumps(apply_approved_intraday(args.db), indent=2))


if __name__ == "__main__":
    main()
