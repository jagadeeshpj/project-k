"""Additive SQLite schema for distributed free-tier learning execution.

All statements execute individually via conn.execute(...) with
CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS. No SCHEMA_VERSION bump,
no executescript() calls, and no mutation of backend.learning.schema.TABLE_NAMES.
"""

from __future__ import annotations

import sqlite3

DISTRIBUTED_TABLE_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS learning_provider_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        day_ist TEXT NOT NULL,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        task_id TEXT,
        task_type TEXT,
        tokens_in INTEGER NOT NULL DEFAULT 0,
        tokens_out INTEGER NOT NULL DEFAULT 0,
        latency_ms REAL,
        status TEXT NOT NULL,
        error TEXT,
        quota_remaining INTEGER,
        prediction_id TEXT,
        lesson_id INTEGER,
        validation_result TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS learning_task_queue (
        task_id TEXT PRIMARY KEY,
        task_type TEXT NOT NULL,
        evidence_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 5,
        state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','COMPLETED','FAILED','QUEUED_NEXT_WINDOW','DEDUPED')),
        assigned_provider TEXT,
        assigned_model TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        started_at INTEGER,
        finished_at INTEGER,
        next_retry_at INTEGER,
        error TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS learning_task_results (
        result_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        task_type TEXT NOT NULL,
        evidence_hash TEXT NOT NULL,
        provider TEXT,
        model TEXT,
        deterministic_json TEXT NOT NULL,
        ai_findings_json TEXT,
        challenger_provider TEXT,
        challenger_model TEXT,
        challenge_json TEXT,
        conflict_detected INTEGER NOT NULL DEFAULT 0,
        validation_status TEXT NOT NULL,
        prediction_id TEXT,
        lesson_id INTEGER,
        created_at INTEGER NOT NULL
    )""",
)

DISTRIBUTED_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_learning_provider_usage_day_provider_model ON learning_provider_usage(day_ist, provider, model)",
    "CREATE INDEX IF NOT EXISTS idx_learning_task_queue_state_priority_created ON learning_task_queue(state, priority, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_learning_task_queue_type_evidence ON learning_task_queue(task_type, evidence_hash)",
    "CREATE INDEX IF NOT EXISTS idx_learning_task_results_type_evidence ON learning_task_results(task_type, evidence_hash)",
    "CREATE INDEX IF NOT EXISTS idx_learning_task_results_task_id ON learning_task_results(task_id)",
)

DISTRIBUTED_TABLE_NAMES: tuple[str, ...] = (
    "learning_provider_usage",
    "learning_task_queue",
    "learning_task_results",
)


def ensure_distributed_learning_schema(conn: sqlite3.Connection) -> None:
    """Idempotently create additive distributed learning tables and indexes."""
    for statement in DISTRIBUTED_TABLE_STATEMENTS:
        conn.execute(statement)
    for index_sql in DISTRIBUTED_INDEX_STATEMENTS:
        conn.execute(index_sql)
