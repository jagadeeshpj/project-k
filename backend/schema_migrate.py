"""Read-only inspection, planning and verified copy-upgrade of Nexus SQLite databases.

Nothing here ever writes the source database. upgrade_copy() works on a copy.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from backend import core

# Tables every Nexus database has had since the first schema (core.Store.init base block).
NEXUS_CORE_TABLES = frozenset({"settings", "positions", "orders", "audit_log"})

# One entry per user_version step in core.Store.init (version 1 = base tables + lifecycle migration).
STEP_DESCRIPTIONS: dict[int, str] = {
    1: "Base paper tables (settings, positions, orders, audit_log, decisions) and lifecycle/intelligence/strategy-book tables",
    2: "Activity projection and market-intelligence tables",
    3: "Walk-forward strategy tables",
    4: "Research state tables",
    5: "Research feature tables",
    6: "Research job tables; research_ai_requests.dispatched_at",
    7: "Holdings tables",
    8: "Fill-cost and execution-trace tables",
    9: "Setup-score table",
    10: "Watchlist, trade-plan and candle-cache tables; paper_order_sizing",
    11: "Rotation and portfolio-journal tables",
    12: "Exchange-archive tables",
    13: "Discovery-policy and buddy tables",
    14: "ai_requests.dispatched_at column",
    15: "Investor-gate tables",
    16: "Real-ledger tables (real_orders, real_positions, real_fills, real_cash_events)",
    17: "Audit hash chain: audit_log.event_id/actor/prev_hash/hash backfilled in id order; append-only triggers",
    18: "Canonical market schema tables (market_instruments, corporate_actions) — additive only",
}


class MigrationFailed(RuntimeError):
    """upgrade_copy failed; the destination (if created) carries a '<dst>.failed' marker."""


def _ro(db_path) -> sqlite3.Connection:
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _counts(conn: sqlite3.Connection, tables: list[str]) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {_quote(t)}").fetchone()[0] for t in tables}


def inspect(db_path) -> dict:
    """Describe a database without writing to it. Raises FileNotFoundError if missing."""
    if not Path(db_path).is_file():
        raise FileNotFoundError(str(db_path))
    try:
        with closing(_ro(db_path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = _tables(conn)
            counts = _counts(conn, tables)
    except sqlite3.DatabaseError as exc:
        return {"user_version": 0, "tables": [], "row_counts": {}, "is_nexus": False, "error": str(exc)}
    return {"user_version": version, "tables": tables, "row_counts": counts,
            "is_nexus": NEXUS_CORE_TABLES <= set(tables)}


def plan(db_path) -> dict:
    """Steps Store() would apply to bring db_path from its user_version to core.SCHEMA_VERSION."""
    info = inspect(db_path)
    current, target = info["user_version"], core.SCHEMA_VERSION
    steps = [{"version": v, "description": STEP_DESCRIPTIONS.get(v, f"Schema step {v} (undocumented)")}
             for v in range(max(current, 0) + 1, target + 1)] if info["is_nexus"] else []
    return {"from": current, "to": target, "steps": steps, "is_nexus": info["is_nexus"],
            "newer_than_build": current > target}


def upgrade_copy(src, dst) -> dict:
    """Copy src to dst with the SQLite backup API, migrate the copy via Store, verify it.

    Raises MigrationFailed (and writes '<dst>.failed') if any check fails. src is opened read-only.
    """
    src_p, dst_p = Path(src).resolve(), Path(dst).resolve()
    if src_p == dst_p:
        raise ValueError("dst must differ from src")
    if dst_p.exists():
        raise FileExistsError(str(dst_p))
    before = inspect(src_p)
    if not before["is_nexus"]:
        raise MigrationFailed(f"{src_p} is not a Nexus database")
    if before["user_version"] > core.SCHEMA_VERSION:
        raise MigrationFailed(f"{src_p} is schema v{before['user_version']}, newer than this build (v{core.SCHEMA_VERSION})")
    marker = Path(str(dst_p) + ".failed")
    marker.unlink(missing_ok=True)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    try:
        with closing(_ro(src_p)) as s, closing(sqlite3.connect(dst_p)) as d:
            s.backup(d)
        core.Store(str(dst_p))
        with closing(sqlite3.connect(dst_p)) as conn:
            integrity = [r[0] for r in conn.execute("PRAGMA integrity_check")]
            fk = [list(r) for r in conn.execute("PRAGMA foreign_key_check")]
            after_counts = _counts(conn, _tables(conn))
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        problems = []
        if integrity != ["ok"]:
            problems.append(f"integrity_check: {integrity[:5]}")
        if fk:
            problems.append(f"foreign_key_check: {len(fk)} violation(s), first {fk[0]}")
        if version != core.SCHEMA_VERSION:
            problems.append(f"user_version {version} != {core.SCHEMA_VERSION}")
        diffs = [{"table": t, "before": n, "after": after_counts.get(t)}
                 for t, n in before["row_counts"].items() if after_counts.get(t, -1) < n]
        if diffs:
            problems.append(f"row counts decreased: {diffs}")
        if problems:
            raise MigrationFailed("; ".join(problems))
    except Exception as exc:
        marker.write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        if isinstance(exc, MigrationFailed):
            raise
        raise MigrationFailed(f"{type(exc).__name__}: {exc}") from exc
    return {"ok": True, "src": str(src_p), "dst": str(dst_p), "from": before["user_version"], "to": version,
            "integrity": integrity, "foreign_key_violations": 0, "row_counts_before": before["row_counts"],
            "row_counts_after": after_counts, "diffs": [],
            "new_tables": sorted(set(after_counts) - set(before["row_counts"]))}
