"""Archive legacy/synthetic decisions rows into decisions_legacy_archive.

Dry-run by default: opens the target SQLite database read-only and prints
matching row IDs, action breakdown, and research_decisions references.

Pass --apply to:
1. Create a timestamped SQLite .backup() file next to the target DB.
2. Create the additive decisions_legacy_archive table.
3. Copy matching legacy/synthetic rows into decisions_legacy_archive.
4. Delete matching rows from decisions ONLY if not referenced by research_decisions.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.decision_routes import (
    LEGACY_AGENT_NAMES,
    SYNTHETIC_NEWS_BASELINE,
    is_legacy_synthetic_decision,
)

ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions_legacy_archive (
    id INTEGER PRIMARY KEY,
    symbol TEXT NOT NULL,
    score REAL NOT NULL,
    action TEXT NOT NULL,
    reports TEXT NOT NULL,
    created_at TEXT NOT NULL,
    archived_at TEXT NOT NULL,
    archive_reason TEXT NOT NULL
);
"""


def _archive_reason(row: sqlite3.Row) -> str:
    raw_reports = row["reports"] if isinstance(row["reports"], str) else ""
    reasons = []
    if SYNTHETIC_NEWS_BASELINE in raw_reports.lower():
        reasons.append("synthetic_news_baseline")
    try:
        parsed = json.loads(raw_reports) if raw_reports else []
    except (ValueError, TypeError):
        parsed = []
    if isinstance(parsed, list) and any(
        isinstance(r, dict) and r.get("agent") in LEGACY_AGENT_NAMES for r in parsed
    ):
        reasons.append("legacy_agent_names")
    return "+".join(reasons) or "legacy_synthetic"


def _referenced_decision_ids(conn: sqlite3.Connection) -> set[int]:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_decisions'"
    ).fetchone()
    if not has_table:
        return set()
    rows = conn.execute(
        "SELECT decision_id FROM research_decisions WHERE decision_id IS NOT NULL"
    ).fetchall()
    return {int(r[0]) for r in rows}


def _find_matches(conn: sqlite3.Connection) -> tuple[list[sqlite3.Row], set[int]]:
    rows = conn.execute(
        "SELECT id, symbol, score, action, reports, created_at FROM decisions ORDER BY id"
    ).fetchall()
    matches = [r for r in rows if is_legacy_synthetic_decision(r)]
    refs = _referenced_decision_ids(conn)
    return matches, refs


def _make_backup(db_path: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_path = db_path.with_name(f"{db_path.stem}.backup-{stamp}{db_path.suffix}")
    counter = 1
    while backup_path.exists():
        backup_path = db_path.with_name(f"{db_path.stem}.backup-{stamp}-{counter}{db_path.suffix}")
        counter += 1
    src_uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with closing(sqlite3.connect(src_uri, uri=True)) as src, closing(sqlite3.connect(backup_path)) as dst:
        src.backup(dst)
    return backup_path


def run_archive(db_path: Path, *, apply: bool = False) -> dict:
    db_path = db_path.resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"Database file not found: {db_path}")

    if not apply:
        ro_uri = f"file:{db_path.as_posix()}?mode=ro"
        with closing(sqlite3.connect(ro_uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            matches, refs = _find_matches(conn)
            matched_ids = [int(r["id"]) for r in matches]
            buy_ids = [int(r["id"]) for r in matches if str(r["action"]).upper() == "BUY"]
            referenced_ids = [i for i in matched_ids if i in refs]
            action_counts = dict(Counter(str(r["action"]).upper() for r in matches))
        return {
            "mode": "dry-run",
            "db": str(db_path),
            "matched_count": len(matches),
            "matched_ids": matched_ids,
            "buy_ids": buy_ids,
            "action_counts": action_counts,
            "referenced_ids": referenced_ids,
            "rows": [
                {
                    "id": int(r["id"]),
                    "symbol": r["symbol"],
                    "action": r["action"],
                    "score": r["score"],
                    "created_at": r["created_at"],
                    "referenced": int(r["id"]) in refs,
                    "reason": _archive_reason(r),
                }
                for r in matches
            ],
        }

    backup_path = _make_backup(db_path)
    archived_at = datetime.now(UTC).isoformat()
    archived_ids: list[int] = []
    deleted_ids: list[int] = []
    skipped_ids: list[int] = []

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(ARCHIVE_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        matches, refs = _find_matches(conn)
        for row in matches:
            row_id = int(row["id"])
            conn.execute(
                """INSERT OR IGNORE INTO decisions_legacy_archive
                   (id, symbol, score, action, reports, created_at, archived_at, archive_reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row_id,
                    row["symbol"],
                    row["score"],
                    row["action"],
                    row["reports"],
                    row["created_at"],
                    archived_at,
                    _archive_reason(row),
                ),
            )
            archived_ids.append(row_id)
            if row_id in refs:
                skipped_ids.append(row_id)
            else:
                conn.execute("DELETE FROM decisions WHERE id=?", (row_id,))
                deleted_ids.append(row_id)
        conn.commit()

    return {
        "mode": "apply",
        "db": str(db_path),
        "backup": str(backup_path),
        "matched_count": len(matches),
        "archived_ids": archived_ids,
        "deleted_ids": deleted_ids,
        "skipped_referenced_ids": skipped_ids,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archive legacy/synthetic decisions rows.")
    parser.add_argument("--db", required=True, help="Path to SQLite database")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Create backup, copy matches to decisions_legacy_archive, and delete unreferenced rows.",
    )
    args = parser.parse_args(argv)
    result = run_archive(Path(args.db), apply=bool(args.apply))

    if result["mode"] == "dry-run":
        print(f"DRY-RUN (read-only): {result['db']}")
        print(f"Matched legacy/synthetic rows: {result['matched_count']}")
        print(f"Matched IDs: {result['matched_ids']}")
        print(f"Legacy BUY IDs ({len(result['buy_ids'])}): {result['buy_ids']}")
        print(f"Action counts: {result['action_counts']}")
        print(f"Referenced by research_decisions (would be skipped on delete): {result['referenced_ids']}")
        for item in result["rows"]:
            print(
                f"  id={item['id']} symbol={item['symbol']} action={item['action']} "
                f"score={item['score']} referenced={item['referenced']} reason={item['reason']}"
            )
    else:
        print(f"APPLY COMPLETE: {result['db']}")
        print(f"Backup created: {result['backup']}")
        print(f"Matched rows: {result['matched_count']}")
        print(f"Archived IDs: {result['archived_ids']}")
        print(f"Deleted IDs: {result['deleted_ids']}")
        if result["skipped_referenced_ids"]:
            print(f"SKIPPED (referenced by research_decisions): {result['skipped_referenced_ids']}")
        else:
            print("SKIPPED (referenced by research_decisions): []")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
