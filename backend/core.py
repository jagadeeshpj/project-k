from __future__ import annotations

import json
import logging
import os
from hashlib import sha256
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

from backend.intelligence import SCHEMA as INTEL_SCHEMA, held as intelligence_hold
from backend.activity import SCHEMA as ACTIVITY_SCHEMA, SECRET, project_audit
from backend.cash_equity_costs import (LEGACY_FEE_RATE, SCHEMA as FILL_COST_SCHEMA, PaperTerms,
                                       brokerage_for, legacy_charges, paper_charges, record_paper_cost, stored_terms, target_envelope)
from backend.execution_trace import SCHEMA as TRACE_SCHEMA, managed_candidate, record_stage
from backend.lifecycle import (SCHEMA as LIFECYCLE_SCHEMA, active as open_session, day_key,
                               guard_entry, guard_manual_order, guard_order_window, intraday_positions_to_close, liquidation_cutoff,
                               migration, paise, reconcile, round_div, settings_of)
from backend import daily_loss, strategy_book
from backend.strategy_book import SCHEMA as STRATEGY_BOOK_SCHEMA

SCHEMA_VERSION = 18
AUDIT_CHECKPOINT_EVERY = 50

INSTRUMENTS = {
    "RELIANCE": {"price": 2980.0, "volume_ratio": 1.8, "change_pct": 1.3},
    "TCS": {"price": 4125.0, "volume_ratio": 1.1, "change_pct": -0.2},
    "INFY": {"price": 1850.0, "volume_ratio": 2.1, "change_pct": 2.4},
    "HDFCBANK": {"price": 1710.0, "volume_ratio": 1.4, "change_pct": 0.8},
    "ICICIBANK": {"price": 1360.0, "volume_ratio": 2.3, "change_pct": 1.9},
}
FEE_RATE = LEGACY_FEE_RATE
PAPER_BUY_CAP = 2500
STARTING_CAPITAL = 10000


def momentum_score(quote: dict) -> float:
    raw = 50 + quote["change_pct"] * 15 + (quote["volume_ratio"] - 1) * 20
    return round(max(0, min(100, raw)), 1)


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


def audit_hash(seq, event_id, ts, event, actor, detail, prev_hash) -> str:
    # JSON array, not a "|" join: field boundaries cannot be shifted between event, actor and detail
    return sha256(json.dumps([seq, event_id, ts, event, actor, detail, prev_hash], separators=(",", ":")).encode()).hexdigest()


AUDIT_TRIGGERS = tuple(f"""CREATE TRIGGER IF NOT EXISTS audit_log_no_{action.lower()} BEFORE {action} ON audit_log
    BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END""" for action in ("UPDATE", "DELETE"))


def verify_audit_chain(conn: sqlite3.Connection, checkpoint_dir) -> dict:
    """Recompute the audit hash chain and compare it with the external checkpoints."""
    problems, hashes, prev = [], {}, ""
    for row in conn.execute("SELECT id,event_id,created_at,event,actor,detail,prev_hash,hash FROM audit_log ORDER BY id"):
        seq, *_, prev_hash, stored = row
        if stored is None:
            problems.append(f"audit row {seq} is not chained")
        elif prev_hash != prev:
            problems.append(f"audit row {seq} does not link to the previous hash (row removed or reordered)")
        elif audit_hash(*row[:7]) != stored:
            problems.append(f"audit row {seq} content does not match its hash")
        hashes[seq], prev = stored, stored or ""
    log = Path(checkpoint_dir) / "checkpoints.jsonl"
    for line in log.read_text().splitlines() if log.is_file() else []:
        try:
            point = json.loads(line)
            seq, expected = point["seq"], point["hash"]
        except (ValueError, KeyError, TypeError):
            problems.append("unreadable audit checkpoint line")
            continue
        if seq not in hashes:
            problems.append(f"checkpoint seq {seq}: audit row missing (log truncated)")
        elif hashes[seq] != expected:
            problems.append(f"checkpoint seq {seq}: hash does not match the checkpoint")
    return {"ok": not problems, "problems": problems}


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class Store:
    def __init__(self, path: str | None = None):
        db_path = Path(path or os.getenv("NEXUS_DATABASE_PATH", "data/nexus.db"))
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = str(db_path)
        if self.needs_backup(db_path):
            from backend.recovery import DatabaseLock, backup, index_backups

            with DatabaseLock(self.path):
                if self.needs_backup(db_path):
                    backup(self.path, keep=max(7, len(index_backups(self.path)) + 1), label=f"pre-schema-{SCHEMA_VERSION}")
                    self.init()
                    return
        self.init()

    @staticmethod
    def needs_backup(path):
        if not path.is_file() or path.stat().st_size == 0:
            return False
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return (conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION
                    and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='orders'").fetchone() is not None)

    def connect(self):
        conn = sqlite3.connect(self.path, factory=ClosingConnection, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA cache_size=-32000")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def init(self):
        from backend.candle_cache import SCHEMA as CANDLE_CACHE_SCHEMA
        from backend.holdings import SCHEMA as HOLDINGS_SCHEMA
        from backend.setup_score import SCHEMA as SETUP_SCHEMA
        from backend.watchlists import SCHEMA as WATCHLIST_SCHEMA
        from backend.trade_plan import SCHEMA as TRADE_PLAN_SCHEMA
        from backend.rotation import SCHEMA as ROTATION_SCHEMA
        from backend.portfolio_tools import JOURNAL_SCHEMA
        from backend.exchange_archive import SCHEMA as ARCHIVE_SCHEMA
        from backend.discovery_policy import SCHEMA as DISCOVERY_SCHEMA
        from backend.buddy import SCHEMA as BUDDY_SCHEMA
        from backend.market_intelligence import SCHEMA as MARKET_SCHEMA
        from backend.research_state import FEATURE_SCHEMA, JOB_SCHEMA, SCHEMA as RESEARCH_SCHEMA
        from backend.walkforward import SCHEMA as STRATEGY_SCHEMA
        with self.connect() as c:
            found = c.execute("PRAGMA user_version").fetchone()[0]
            if found > SCHEMA_VERSION:  # never downgrade or write a schema this build does not understand
                raise RuntimeError(f"Database {self.path} has schema version {found}, newer than this build "
                                   f"supports ({SCHEMA_VERSION}); refusing to open it. Install the newer Nexus build.")
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS positions (symbol TEXT PRIMARY KEY, quantity INTEGER NOT NULL, average_price REAL NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, side TEXT NOT NULL, quantity INTEGER NOT NULL, price REAL NOT NULL, fee REAL NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS order_requests (request_id TEXT PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id));
            CREATE TABLE IF NOT EXISTS ai_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, day TEXT NOT NULL, tokens INTEGER NOT NULL, cost REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS managed_positions (symbol TEXT PRIMARY KEY, stop REAL NOT NULL, target REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, score REAL NOT NULL, action TEXT NOT NULL, reports TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL);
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
            """)
            c.executescript(INTEL_SCHEMA)
            c.executescript(LIFECYCLE_SCHEMA)
            c.executescript(STRATEGY_BOOK_SCHEMA)
            c.execute("BEGIN IMMEDIATE")
            migration(c)
            if c.execute("PRAGMA user_version").fetchone()[0] < 2:
                for statement in (ACTIVITY_SCHEMA + MARKET_SCHEMA).split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=2")
            if c.execute("PRAGMA user_version").fetchone()[0] < 3:
                for statement in STRATEGY_SCHEMA.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=3")
            if c.execute("PRAGMA user_version").fetchone()[0] < 4:
                for statement in RESEARCH_SCHEMA.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=4")
            if c.execute("PRAGMA user_version").fetchone()[0] < 5:
                for statement in FEATURE_SCHEMA.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=5")
            if c.execute("PRAGMA user_version").fetchone()[0] < 6:
                for statement in JOB_SCHEMA.split(";"):
                    if statement.strip():
                        c.execute(statement)
                if "dispatched_at" not in {column["name"] for column in c.execute("PRAGMA table_info(research_ai_requests)")}:
                    c.execute("ALTER TABLE research_ai_requests ADD COLUMN dispatched_at INTEGER")
                c.execute("PRAGMA user_version=6")
            if c.execute("PRAGMA user_version").fetchone()[0] < 7:
                for statement in HOLDINGS_SCHEMA.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=7")
            if c.execute("PRAGMA user_version").fetchone()[0] < 8:
                for statement in (FILL_COST_SCHEMA + TRACE_SCHEMA).split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=8")
            if c.execute("PRAGMA user_version").fetchone()[0] < 9:
                c.execute(SETUP_SCHEMA)
                c.execute("PRAGMA user_version=9")
            if c.execute("PRAGMA user_version").fetchone()[0] < 10:
                for statement in (WATCHLIST_SCHEMA + TRADE_PLAN_SCHEMA + CANDLE_CACHE_SCHEMA).split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("""CREATE TABLE IF NOT EXISTS paper_order_sizing (
                    order_id INTEGER PRIMARY KEY REFERENCES orders(id), details TEXT NOT NULL
                )""")
                c.execute("PRAGMA user_version=10")
            if c.execute("PRAGMA user_version").fetchone()[0] < 11:
                for statement in (ROTATION_SCHEMA + JOURNAL_SCHEMA).split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=11")
            if c.execute("PRAGMA user_version").fetchone()[0] < 12:
                for statement in ARCHIVE_SCHEMA.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=12")
            if c.execute("PRAGMA user_version").fetchone()[0] < 13:
                for statement in (DISCOVERY_SCHEMA + BUDDY_SCHEMA).split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=13")
            if c.execute("PRAGMA user_version").fetchone()[0] < 14:
                if "dispatched_at" not in {row["name"] for row in c.execute("PRAGMA table_info(ai_requests)")}:
                    c.execute("ALTER TABLE ai_requests ADD COLUMN dispatched_at INTEGER")
                c.execute("PRAGMA user_version=14")
            if c.execute("PRAGMA user_version").fetchone()[0] < 15:
                from backend.investor_gate import SCHEMA as INVESTOR_GATE_SCHEMA
                for statement in INVESTOR_GATE_SCHEMA.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=15")
            if c.execute("PRAGMA user_version").fetchone()[0] < 16:
                from backend.real_ledger import SCHEMA as REAL_LEDGER_SCHEMA
                for statement in REAL_LEDGER_SCHEMA.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=16")
            if c.execute("PRAGMA user_version").fetchone()[0] < 17:  # S7: additive hash chain; existing rows kept as stored
                # ALTER TABLE autocommits, so a crash can leave columns without a complete backfill. Triggers and
                # user_version=17 come last, so while user_version < 17 the whole chain is (re)built from row 1.
                present = {row["name"] for row in c.execute("PRAGMA table_info(audit_log)")}
                for column in ("event_id", "actor", "prev_hash", "hash"):
                    if column not in present:
                        c.execute(f"ALTER TABLE audit_log ADD COLUMN {column} TEXT")
                prev = ""
                for row in c.execute("SELECT id,event_id,created_at,event,actor,detail,prev_hash,hash FROM audit_log ORDER BY id").fetchall():
                    eid = row["event_id"] or str(uuid4())
                    act = row["actor"] or "legacy"
                    chained = (row["id"], eid, row["created_at"], row["event"], act, row["detail"], prev)
                    expected = audit_hash(*chained)
                    if not (row["event_id"] is not None and row["actor"] is not None
                            and row["prev_hash"] == prev and row["hash"] == expected):
                        c.execute("UPDATE audit_log SET event_id=?,actor=?,prev_hash=?,hash=? WHERE id=?",
                                  (eid, act, prev, expected, row["id"]))
                    prev = expected
                for statement in AUDIT_TRIGGERS:
                    c.execute(statement)
                c.execute("PRAGMA user_version=17")
            if c.execute("PRAGMA user_version").fetchone()[0] < 18:  # M1a: additive effective-dated instruments & corporate actions
                from backend.market_schema.sql import SCHEMA_V18
                for statement in SCHEMA_V18.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("PRAGMA user_version=18")
            if "decision_id" not in {row["name"] for row in c.execute("PRAGMA table_info(orders)")}:
                c.execute("ALTER TABLE orders ADD COLUMN decision_id INTEGER")
            from backend.outcome_labeler import ensure_schema as ensure_outcome_schema
            ensure_outcome_schema(c)
            from backend.learning.schema import ensure_learning_schema
            ensure_learning_schema(c)
            from backend.main_brain_allocator import ensure_main_brain_schema
            ensure_main_brain_schema(c)
            from backend.learning.distributed_schema import ensure_distributed_learning_schema
            ensure_distributed_learning_schema(c)
            c.executemany("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", [
                ("cash", str(STARTING_CAPITAL)), ("emergency_stop", "false"), ("mode", "PAPER"),
                ("shutdown_prepared", "false"),
            ])
            for index_sql in (
                "CREATE INDEX IF NOT EXISTS market_observations_retrieved ON market_observations(retrieved)",
                "CREATE INDEX IF NOT EXISTS candle_cache_latest ON candle_cache_bars(instrument_key,interval,trade_date DESC,close)",
                "CREATE INDEX IF NOT EXISTS exchange_archive_latest ON exchange_archive_bars(instrument_key,session_date DESC,close)",
                "CREATE INDEX IF NOT EXISTS discovery_catalog_active ON discovery_catalog(active,eligible,instrument_key)",
                "CREATE INDEX IF NOT EXISTS historical_screen_key ON historical_screen(run_id,instrument_key,state)",
                "CREATE INDEX IF NOT EXISTS opportunity_records_sym ON opportunity_records(session_id,symbol,discovered DESC)",
                "DROP INDEX IF EXISTS one_running_research_per_lane",
                "CREATE UNIQUE INDEX IF NOT EXISTS one_running_screening_research ON research_runs((1)) WHERE state='RUNNING' AND (settings->>'mode'!='individual')",
            ):
                c.execute(index_sql)

    def setting(self, key: str) -> str:
        with self.connect() as c:
            return c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()[0]

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as c:
            c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (key, value))

    @property
    def checkpoint_dir(self) -> str:
        return str(Path(self.path).parent / "audit-checkpoints")

    def audit(self, event: str, detail: dict, conn: sqlite3.Connection | None = None, *, actor: str = "system") -> None:
        if conn is None:
            with self.connect() as c:
                self.audit(event, detail, c, actor=actor)
            return
        if not conn.in_transaction:  # hold the write lock while reading the chain head, so two writers cannot fork it
            conn.execute("BEGIN IMMEDIATE")
        text = SECRET.sub("[redacted]", json.dumps(detail))
        head = conn.execute("SELECT id,hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        used = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='audit_log'").fetchone()
        seq = max(head[0] if head else 0, used[0] if used else 0) + 1  # the id AUTOINCREMENT would assign
        row = (seq, str(uuid4()), utcnow(), event, actor, text, (head[1] or "") if head else "")
        conn.execute("INSERT INTO audit_log(id,event_id,created_at,event,actor,detail,prev_hash,hash) VALUES (?,?,?,?,?,?,?,?)",
                     (*row, audit_hash(*row)))
        project_audit(conn, event, json.loads(text), seq)
        if seq % AUDIT_CHECKPOINT_EVERY == 0:  # pins the committed head (read on its own connection; WAL allows it)
            self.checkpoint_audit()

    def checkpoint_audit(self) -> None:
        """Append the committed chain head to a file outside the DB (every AUDIT_CHECKPOINT_EVERY events and on shutdown).
        A checkpoint failure is logged, never raised: it must not undo or fail the business action being audited."""
        folder = Path(self.checkpoint_dir)
        log = folder / "checkpoints.jsonl"
        try:
            with self.connect() as c:
                head = c.execute("SELECT id,hash FROM audit_log WHERE hash IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
            # ponytail: reads the whole file for the last seq; one line per N events keeps it small for years
            lines = log.read_text().splitlines() if log.is_file() else []
            if head and head[0] > (json.loads(lines[-1])["seq"] if lines else 0):
                folder.mkdir(parents=True, exist_ok=True)
                with log.open("a") as handle:
                    handle.write(json.dumps({"seq": head[0], "hash": head[1], "ts": utcnow()}) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            logging.getLogger("nexus.audit").error("audit checkpoint not written (%s)", type(error).__name__)

    def positions(self) -> list[dict]:
        with self.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM positions ORDER BY symbol")]

    def orders(self) -> list[dict]:
        with self.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 50")]

    def decisions(self) -> list[dict]:
        with self.connect() as c:
            return [{**dict(row), "reports": json.loads(row["reports"])} for row in c.execute(
                "SELECT * FROM decisions ORDER BY id DESC LIMIT 50"
            )]

    def activity(self) -> list[dict]:
        with self.connect() as c:
            return [{**dict(row), "detail": json.loads(row["detail"])} for row in c.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT 25"
            )]


@dataclass
class AgentReport:
    agent: str
    score: float
    verdict: Literal["BUY", "HOLD", "REJECT"]
    rationale: str
    source: str
    duration_ms: float


def analyse(symbol: str) -> list[AgentReport]:
    quote = INSTRUMENTS[symbol]
    checks = {
        "Momentum": lambda: (momentum_score(quote), "Price change and relative volume"),
        "News": lambda: (0, "No verified news provider is connected"),
        "Fundamental Research": lambda: (0, "Verified company financials are unavailable"),
        "Quantitative": lambda: (min(90, 45 + quote["volume_ratio"] * 18), "Relative volume confirmation"),
        "Critical Review": lambda: (65 if quote["change_pct"] > 0 else 40, "Positive price-change check"),
    }

    def run(agent):
        start = perf_counter()
        score, reason = checks[agent]()
        verdict = "BUY" if score >= 60 else "HOLD" if score >= 45 else "REJECT"
        source = "Unavailable" if agent in {"News", "Fundamental Research"} else "Simulation quote"
        return AgentReport(agent, round(score, 1), verdict, reason, source, round((perf_counter() - start) * 1000, 3))

    with ThreadPoolExecutor(max_workers=5) as pool:
        return list(pool.map(run, checks))


def consensus(symbol: str, store: Store) -> dict:
    reports = analyse(symbol)
    score = round(sum(r.score for r in reports) / len(reports), 1)
    buys = sum(r.verdict == "BUY" for r in reports)
    action = "BUY" if buys == len(reports) and score >= 60 else "HOLD"
    payload = {"symbol": symbol, "score": score, "action": action, "reports": [asdict(r) for r in reports], "created_at": utcnow()}
    with store.connect() as c:
        cursor = c.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES (?,?,?,?,?)", (symbol, score, action, json.dumps(payload["reports"]), payload["created_at"]))
        payload["id"] = cursor.lastrowid
        store.audit("decision_created", {"symbol": symbol, "action": action, "score": score}, c)
    return payload


class EmergencyStopConfirmRequired(Exception):
    """Manual SELL of a held position during Emergency Stop: the user must choose Sell or Hold. Not a ValueError, so no
    REJECTED intent is recorded and the same request_id can be resent with confirmation."""

    def __init__(self, symbol: str, quantity: int, held: int):
        super().__init__("Emergency Stop is active. Choose Sell to reduce risk or Hold to keep the position.")
        self.detail = {"code": "EMERGENCY_STOP_CONFIRM_REQUIRED", "message": str(self), "symbol": symbol,
                       "quantity": quantity, "held": held}


class RiskEngine:
    def validate(self, conn: sqlite3.Connection, symbol: str, side: str, quantity: int, price: float, *, protective=False,
                 fees=None, emergency_exit=False, exempt_pending_id: str | None = None) -> tuple[bool, str]:
        if not protective and not (emergency_exit and side == "SELL") and conn.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()[0] == "true": return False, "Emergency stop is active"
        if not symbol or len(symbol) > 80: return False, "Instrument is not eligible"
        if side not in {"BUY", "SELL"}: return False, "Invalid side"
        if quantity <= 0 or quantity > 10000: return False, "Quantity must be between 1 and 10,000"
        if not isfinite(price) or price <= 0: return False, "Invalid price"
        position = conn.execute("SELECT quantity FROM positions WHERE symbol=?", (symbol,)).fetchone()
        if side == "BUY":
            from backend.paper_execution import pending_reserved_paise
            from backend.rotation import cash_reserved

            gross = paise(price) * quantity
            cost = gross + (legacy_charges(gross).total if fees is None else fees)
            cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
            reserved = cash_reserved(conn) + pending_reserved_paise(conn, except_id=exempt_pending_id)
            if cost > cash - reserved: return False, "Insufficient paper cash (accounting for reservations)"
            if cost > PAPER_BUY_CAP * 100: return False, "Per-trade risk cap of ₹2,500 exceeded"
        else:
            from backend.paper_execution import pending_sell_reserved_qty

            reserved_qty = pending_sell_reserved_qty(conn, symbol, except_id=exempt_pending_id) if not protective else 0
            if not position or position["quantity"] - reserved_qty < quantity:
                return False, "Cannot sell more than held (available after pending reservations)"
        return True, "Approved"


def pre_trade_buy_guard(conn: sqlite3.Connection, symbol: str, *, now: int, price_paise: int,
                        total_cost_paise: int, issuer: str | None = None, session=None,
                        require_manual_authorization: bool = False, require_trade_plan: bool = False,
                        trade_plan_id: str | None = None, quantity: int | None = None, terms=None,
                        autonomous: bool = False, candidate_id: str | None = None,
                        exempt_pending_id: str | None = None, check_position_cap: bool = False,
                        check_daily_loss: bool = True, check_investor: bool = True) -> dict | None:
    """Shared deterministic pre-trade BUY guard used by /api/orders, /api/paper-orders,
    evaluate_pending_orders, and rotations. Raises ValueError / DailyLossBlocked on failure."""
    from backend.investor_gate import require_investor_gate
    from backend.paper_execution import pending_reserved_paise
    from backend.rotation import cash_reserved

    estop = conn.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()
    if estop and estop[0] == "true":
        raise ValueError("Emergency stop is active")
    paused = conn.execute("SELECT value FROM settings WHERE key='shutdown_prepared'").fetchone()
    if paused and paused[0] == "true":
        raise ValueError("New entries are locked for shutdown")
    if require_manual_authorization:
        guard_manual_order(conn, session, symbol, "BUY", now)
    if check_daily_loss:
        verdict = daily_loss.check_buy(conn, "paper", now, marks={symbol: price_paise})
        if not verdict["ok"]:
            raise daily_loss.DailyLossBlocked(verdict)
    accepted_plan = None
    if require_trade_plan:
        from backend.trade_plan import verified_plan

        accepted_plan = verified_plan(conn, trade_plan_id, session, symbol, price_paise, quantity, now, terms)
    if intelligence_hold(conn, symbol, issuer):
        raise ValueError("Corporate intelligence compliance hold pending review")
    if check_position_cap:
        positions = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
        if positions >= 3:
            raise ValueError("Autonomous portfolio exposure limit")
    cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
    reserved = cash_reserved(conn) + pending_reserved_paise(conn, except_id=exempt_pending_id)
    if total_cost_paise > cash - reserved:
        raise ValueError("Insufficient paper cash (accounting for pending BUY reservations)")
    if total_cost_paise > PAPER_BUY_CAP * 100:
        raise ValueError(f"Per-trade risk cap of ₹{PAPER_BUY_CAP:,} exceeded")
    if unresolved := reconcile(conn)["unresolved"]:
        raise ValueError(f"Local order reconciliation is blocked ({unresolved} unresolved ledger issue(s))")
    if check_investor:
        require_investor_gate(conn, symbol, "BUY", protective=False, autonomous=autonomous, now=now,
                              issuer=issuer, candidate_id=candidate_id)
    return accepted_plan


def _correlated_exposure_paise(conn, symbol: str) -> int:
    """Sum open cost_paise in the same sector as symbol when sector metadata is available."""
    try:
        row = conn.execute("SELECT sector FROM market_instruments WHERE symbol=? AND sector IS NOT NULL LIMIT 1", (symbol,)).fetchone()
        if not row or not row[0]:
            return 0
        sector = row[0]
        total = conn.execute(
            """SELECT COALESCE(SUM(p.cost_paise), 0)
               FROM positions p
               JOIN market_instruments m ON m.symbol = p.symbol
               WHERE m.sector = ? AND p.symbol != ?""",
            (sector, symbol),
        ).fetchone()[0]
        return int(total or 0)
    except sqlite3.OperationalError:
        return 0


def size_managed_buy(conn, session, config, ticks, stop_ticks, volume, terms, day, *, rotation=None, requested=None,
                     strategy=None, marks=None, symbol=None, atr_pct=None, adv_shares=None):
    from backend.position_sizing import compute_dynamic_position_size
    from backend.rotation import cash_reserved

    cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
    committed = conn.execute("SELECT COALESCE(SUM(cost_paise),0) FROM positions").fetchone()[0]
    portfolio_equity = cash + committed
    # realized + unrealized - charges for the IST day; held symbols without a mark stay at their day basis
    day_pnl = daily_loss.daily_pnl(conn, "paper", day, marks)["total"]
    open_loss = 0
    for row in conn.execute("""SELECT symbol,quantity,cost_paise,stop FROM positions JOIN managed_positions USING(symbol)"""):
        stop_value = row["quantity"] * paise(row["stop"])
        open_loss += max(0, row["cost_paise"] - stop_value)
        if stop_value > 0:
            open_loss += paper_charges(conn, stored_terms(conn, row["symbol"]), day, "SELL", stop_value).total
    from backend.paper_execution import pending_reserved_paise
    reserved = cash_reserved(conn, rotation["id"] if rotation else None) + pending_reserved_paise(conn)
    cap_budget = cash if config.capital_rupees is None else min(cash, config.capital_rupees * 100 - committed)
    available = cap_budget - reserved
    if rotation:
        available = min(available, rotation["reserved_paise"])
    strat_cfg = None
    strategy_ceiling = None
    if strategy:
        canon = strategy_book.canonical_horizon(strategy)
        strat_cfg = strategy_book.load(conn).strategies[canon]
        if strat_cfg.capital_rupees is not None:
            strategy_ceiling = strategy_book.capital_room(conn, canon)
    daily_headroom = max(0, config.max_daily_loss_rupees * 100 + min(day_pnl, 0) - open_loss)
    correlated = _correlated_exposure_paise(conn, symbol) if symbol else 0

    sized = compute_dynamic_position_size(
        available_cash_paise=available,
        portfolio_equity_paise=portfolio_equity,
        existing_exposure_paise=committed,
        entry_paise=ticks,
        stop_paise=stop_ticks,
        volume=volume,
        strategy_config=strat_cfg,
        session_max_risk_paise=config.max_position_risk_rupees * 100,
        daily_loss_headroom_paise=daily_headroom,
        max_order_value_paise=PAPER_BUY_CAP * 100,
        buy_fee_fn=lambda gross: paper_charges(conn, terms, day, "BUY", gross),
        sell_fee_fn=lambda gross: paper_charges(conn, terms, day, "SELL", gross),
        atr_pct=atr_pct,
        adv_shares=adv_shares,
        correlated_exposure_paise=correlated,
        strategy_ceiling_paise=strategy_ceiling,
        requested_quantity=requested,
    )
    if sized["status"] != "OK":
        raise ValueError(sized["reason"])
    return {
        "sizing_method": sized["sizing_method"],
        "entry_paise": sized["entry_paise"],
        "stop_paise": sized["stop_paise"],
        "stop_distance_paise": sized["stop_distance_paise"],
        "estimated_stop_loss_paise": sized["estimated_stop_loss_paise"],
        "loss_budget_paise": sized["loss_budget_paise"],
        "quantity": sized["quantity"],
        "gross_paise": sized["gross_paise"],
        "settlement_paise": sized["settlement_paise"],
        "buying_power_paise": sized["buying_power_paise"],
        "volatility_factor": sized["volatility_factor"],
        "liquidity_cap_qty": sized["liquidity_cap_qty"],
        "binding_constraint": sized["binding_constraint"],
        "caps_applied": sized["caps_applied"],
    }


def paper_order_terms(conn, symbol, instrument, *, managed=False, session=None, strategy=None):
    if conn.execute("SELECT 1 FROM positions WHERE symbol=?", (symbol,)).fetchone():
        return stored_terms(conn, symbol)
    if not instrument:
        return None
    product = ("intraday" if managed and strategy in (None, "intraday") and session
               and settings_of(session).end_policy == "close_intraday" else "delivery")
    return PaperTerms(**instrument.model_dump(), product=product, plan=brokerage_for(conn))


def precheck_paper_costs(store, session, symbol, instrument, mark, spread_bps, *, replacement_budget=None):
    config = settings_of(session)
    with store.connect() as conn:
        if conn.execute("SELECT 1 FROM positions WHERE symbol=?", (symbol,)).fetchone():
            return {"conclusion": "WAIT", "reason": "A paper position is already open for this instrument"}
        terms = paper_order_terms(conn, symbol, instrument, managed=True, session=session)
        cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
        committed = conn.execute("SELECT COALESCE(SUM(cost_paise),0) FROM positions").fetchone()[0]
        cap_budget = cash if config.capital_rupees is None else min(cash, config.capital_rupees * 100 - committed)
        budget = (min(cap_budget, PAPER_BUY_CAP * 100)
                  if replacement_budget is None else min(replacement_budget, PAPER_BUY_CAP * 100))
        day = day_key()
        return target_envelope(budget, mark, round_div(mark * 104, 100), spread_bps,
                               lambda side, gross: paper_charges(conn, terms, day, side, gross))


@daily_loss.persist_breach
def execute(store: Store, symbol: str, side: str, quantity: int | None, price: float, request_id: str | None = None,
            *, managed: tuple[float, float] | None = None, protective=False, issuer=None,
            session_id=None, liquidation=False, require_manual_authorization=False, sizing_volume=None, instrument=None,
            quote_observed_at=None, trade_plan_id=None, require_trade_plan=False, execution_book=None, strategy=None,
            emergency_exit: bool | None = None, exempt_pending_id: str | None = None,
            decision_id: int | None = None) -> dict:
    """emergency_exit: None for engine paths (E-Stop refuses as before); the manual route passes False/True for Sell-or-Hold."""
    if not isfinite(price) or price <= 0:
        raise ValueError("Invalid price")
    request_id = request_id or str(uuid4())
    ticks = paise(price)
    if ticks <= 0:
        raise ValueError("Invalid price")
    if quantity is None and (not managed or side != "BUY" or protective or require_manual_authorization):
        raise ValueError("Automatic sizing applies only to managed paper buys")
    try:
        return commit_paper_order(store, symbol, side, quantity, ticks, request_id, managed,
                                  protective, issuer, session_id, liquidation, require_manual_authorization, sizing_volume, instrument,
                                  quote_observed_at, trade_plan_id, require_trade_plan, execution_book, strategy, emergency_exit,
                                  exempt_pending_id=exempt_pending_id, decision_id=decision_id)
    except ValueError as error:
        if str(error).startswith("Investor gate:"):  # fresh connection: the commit transaction rolled back
            store.audit("investor_gate_order_blocked", {"symbol": symbol, "side": side, "request_id": request_id,
                                                        "reason": str(error)[:300]})
        rejected_qty = 0 if quantity is None else quantity
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = open_session(conn)
            recorded = conn.execute("""INSERT OR IGNORE INTO execution_intents(id,session_id,symbol,side,quantity,price_paise,created,state)
                            VALUES(?,?,?,?,?,?,unixepoch(),'REJECTED')""",
                         (request_id, session["id"] if session else None, symbol, side, rejected_qty, ticks))
            if recorded.rowcount:
                conn.execute("INSERT INTO paper_order_rejections VALUES(?,?)", (request_id, str(error)[:300]))
        raise


def commit_paper_order(store, symbol, side, quantity, ticks, request_id, managed, protective, issuer,
                       session_id, liquidation, require_manual_authorization, sizing_volume, instrument, quote_observed_at,
                       trade_plan_id, require_trade_plan, execution_book=None, strategy=None, emergency_exit=None,
                       exempt_pending_id=None, decision_id: int | None = None):
    with store.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        return commit_paper_fill(store, c, symbol, side, quantity, ticks, request_id, managed=managed,
                                 protective=protective, issuer=issuer, session_id=session_id, liquidation=liquidation,
                                 require_manual_authorization=require_manual_authorization, sizing_volume=sizing_volume,
                                 instrument=instrument, quote_observed_at=quote_observed_at,
                                 trade_plan_id=trade_plan_id, require_trade_plan=require_trade_plan, execution_book=execution_book,
                                 strategy=strategy, emergency_exit=emergency_exit, exempt_pending_id=exempt_pending_id,
                                 decision_id=decision_id)


def commit_paper_fill(store, c, symbol, side, quantity, ticks, request_id, *, managed=None, protective=False,
                      issuer=None, session_id=None, liquidation=False, require_manual_authorization=False,
                      sizing_volume=None, instrument=None, quote_observed_at=None, trade_plan_id=None,
                      require_trade_plan=False, rotation=None, approved_quote_paise=None, execution_book=None, strategy=None,
                      emergency_exit=None, exempt_pending_id=None, decision_id: int | None = None):
    """Write a simulated fill inside the caller's immediate SQLite transaction."""
    from backend.rotation import guard_book

    price = ticks / 100
    if request_id is not None:
        prior = c.execute(
            "SELECT orders.* FROM order_requests JOIN orders ON orders.id=order_requests.order_id WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if prior is not None:
            if (symbol, side) != (prior["symbol"], prior["side"]) or quantity is not None and quantity != prior["quantity"]:
                raise ValueError("Order request ID already used for a different order")
            result = {key: prior[key] for key in ("id", "symbol", "side", "quantity", "price", "fee", "status")}
            recorded_sizing = c.execute("SELECT details FROM paper_order_sizing WHERE order_id=?", (prior["id"],)).fetchone()
            if recorded_sizing:
                result["sizing"] = json.loads(recorded_sizing[0])
            return result
    if c.execute("SELECT 1 FROM execution_intents WHERE id=?", (request_id,)).fetchone():
        raise ValueError("Order intent was already recorded without a fill")
    session = open_session(c)
    now_exact = c.execute("SELECT unixepoch('subsec')").fetchone()[0]
    if quote_observed_at is not None and not -5 <= now_exact - quote_observed_at <= (45 if managed else 60):
        raise ValueError("Market observation expired before the paper order transaction")
    now = int(now_exact)
    day = day_key(now)
    policy = c.execute("SELECT stop,target FROM managed_positions WHERE symbol=?", (symbol,)).fetchone()
    held = c.execute("SELECT quantity,cost_paise FROM positions WHERE symbol=?", (symbol,)).fetchone()
    accepted_plan = None
    if require_manual_authorization:
        guard_manual_order(c, session, symbol, side, now)
        if policy and side == "SELL":
            owner = c.execute("SELECT origin FROM paper_position_terms WHERE symbol=?", (symbol,)).fetchone()
            if not owner or owner[0] != "MANUAL":
                raise ValueError("This managed paper position can only exit through its existing protection or authorized wind-down")
    if strategy is not None and (not managed or side != "BUY"):
        raise ValueError("A strategy applies only to managed autonomous entries")
    time_exit = liquidation and protective and symbol in strategy_book.time_exits_due(c, now)
    if liquidation and not time_exit and (not session or session["id"] != session_id or now < liquidation_cutoff(session)
                                          or not protective or symbol not in intraday_positions_to_close(c, session)):
        raise ValueError("No authorized session liquidation")
    trigger_price = price
    if protective and execution_book is not None:
        if not 0 <= now_exact - execution_book["fetched_at"] <= 5:
            raise ValueError("Executable protective bid expired before the ledger transaction")
        trigger_price = execution_book["trigger_paise"] / 100
    if protective and (not policy or side != "SELL" or not held or quantity != held[0]
                       or not liquidation and policy["stop"] < trigger_price < policy["target"]):
        raise ValueError("Protective exit requires a triggered managed position")
    if managed and (side != "BUY" or held or not 0 < managed[0] < price < managed[1]):
        raise ValueError("Managed entries require a new position and valid protection levels")
    if side == "BUY" and not protective:  # every BUY path (manual, autonomous, rotation) passes here
        verdict = daily_loss.check_buy(c, "paper", now, marks={symbol: ticks})
        if not verdict["ok"]:
            raise daily_loss.DailyLossBlocked(verdict)
    terms = paper_order_terms(c, symbol, instrument, managed=bool(managed) or require_trade_plan, session=session, strategy=strategy)
    if require_trade_plan and side == "BUY":
        from backend.trade_plan import verified_plan
        accepted_plan = verified_plan(c, trade_plan_id, session, symbol, ticks, quantity, now, terms)
        if held:
            raise ValueError("A protected manual entry requires a new position")
        if intelligence_hold(c, symbol, instrument.isin if instrument else None):
            raise ValueError("Corporate intelligence compliance hold pending review")
    sizing = None
    if quantity is None or rotation and side == "BUY":
        config = guard_order_window(session, session_id, symbol, now)
        stop = paise(managed[0])
        if execution_book is not None:
            from backend.cash_equity_costs import adverse_price

            if not 0 <= now_exact - execution_book["fetched_at"] <= 5 or execution_book["ask_quantity"] < 1:
                raise ValueError("Executable ask depth is unavailable or expired")
            sizing_volume = min(sizing_volume, execution_book["ask_quantity"] * 1000)
            friction = {"spread_bps": execution_book["spread_bps"], "slippage_bps": execution_book.get("slippage_bps", 5),
                        "impact_bps": execution_book.get("impact_bps", 5)}
            stop = adverse_price(stop, "SELL", **friction)
        held_marks = {**daily_loss.marks_for_holdings(c, "paper", now)[0], symbol: ticks}  # unrealized loss on every holding
        sizing = size_managed_buy(c, session, config, ticks, stop, sizing_volume, terms, day,
                                  rotation=rotation, requested=quantity, strategy=strategy, marks=held_marks, symbol=symbol)
        quantity = sizing["quantity"]
        if execution_book is not None:
            from backend.trade_plan import price_economics

            target = adverse_price(paise(managed[1]), "SELL", **friction)
            *_, net_loss, net_reward, ratio = price_economics(c, terms, day, ticks, stop, target, quantity)
            floor = max(1.5, strategy_book.load(c).strategies[strategy].min_reward_risk) if strategy else 1.5
            if target <= ticks or net_reward * 2 < net_loss * 3 or net_reward < net_loss * floor:
                raise ValueError(f"Net reward-to-risk below {floor:g} after estimated execution costs and charges")
            sizing.update(net_reward_paise=net_reward, net_risk_paise=net_loss, net_reward_risk=float(ratio),
                          modeled_stop_fill_paise=stop, modeled_target_fill_paise=target,
                          observed_ask_paise=execution_book["ask_paise"], observed_ask_quantity=execution_book["ask_quantity"])
    gross = ticks * quantity
    if gross <= 0:
        raise ValueError("Order quantity must be positive")
    fees = paper_charges(c, terms, day, side, gross)
    charge = fees.total
    task_id = rotation["candidate"] if rotation and side == "BUY" else request_id
    if managed:
        if intelligence_hold(c, symbol, issuer):
            raise ValueError("Corporate intelligence compliance hold pending review")
        guard_entry(c, session_id, symbol, gross + charge, now=now, rotation_id=rotation["id"] if rotation else None)
        if strategy is not None:
            limits = strategy_book.guard(c, strategy, gross + charge, _defer_research_only=True)
            if not limits.research_only and quantity * (ticks - paise(managed[0])) > limits.max_trade_risk_rupees * 100:
                raise ValueError(f"Strategy {strategy} per-trade risk limit exceeded")
        task = c.execute("SELECT session_id,state,expires,lease_until FROM research_tasks WHERE id=?", (task_id,)).fetchone()
        if task and (task["session_id"] != session_id or task["state"] != "running"
                     or task["expires"] <= now or task["lease_until"] <= now):
            raise ValueError("Proposal has expired or the research lease ended")
        if task:
            proposal = c.execute("""SELECT state,expires,execution_check_at,execution_price_paise FROM opportunity_records
                                WHERE id=?""", (task_id,)).fetchone()
            associated = c.execute("SELECT 1 FROM session_scan_state WHERE session_id=?", (session_id,)).fetchone()
            if (associated or rotation) and (not proposal or proposal["state"] != "VALIDATED" or proposal["expires"] <= now
                               or not 0 <= now - (proposal["execution_check_at"] or 0) <= 5
                               or proposal["execution_price_paise"] != (approved_quote_paise if rotation else ticks)):
                raise ValueError("Independent market validation is missing or expired")
            if reconcile(c)["unresolved"]:
                raise ValueError("Local order reconciliation is blocked")
        elif rotation:
            raise ValueError("Rotation replacement requires a current research task")
        positions = c.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
        if positions >= 3:
            raise ValueError("Autonomous portfolio exposure limit")
    elif side == "BUY":
        if session:
            guard_entry(c, session["id"], symbol, gross + charge, now=now)
        paused = c.execute("SELECT value FROM settings WHERE key='shutdown_prepared'").fetchone()
        if paused and paused[0] == "true":
            raise ValueError("New entries are locked for shutdown")
        if unresolved := reconcile(c)["unresolved"]:  # S3: every manual BUY reconciles the ledger first
            raise ValueError(f"Local order reconciliation is blocked ({unresolved} unresolved ledger issue(s))")
    if policy and not protective and side == "BUY":
        raise ValueError("A managed position cannot be increased manually")
    from backend.investor_gate import require_investor_gate
    require_investor_gate(c, symbol, side, protective=protective, autonomous=bool(managed) or rotation is not None, now=now,
                          issuer=issuer, candidate_id=task_id if managed or rotation else None)
    stopped = c.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()[0] == "true"
    exit_held = stopped and emergency_exit is not None and side == "SELL" and not protective and held and quantity <= held[0]
    if exit_held and not emergency_exit:
        raise EmergencyStopConfirmRequired(symbol, quantity, held[0])
    ok, reason = RiskEngine().validate(c, symbol, side, quantity, price, protective=protective, fees=charge,
                                       emergency_exit=bool(exit_held), exempt_pending_id=exempt_pending_id)
    if not ok:
        raise ValueError(reason)
    if managed and strategy is not None:
        strategy_book.guard(c, strategy, gross + charge)
    guard_book(store, c, symbol, side, quantity, gross + charge, now, protective=protective, rotation=rotation,
               exempt_pending_id=exempt_pending_id)
    cash = paise(c.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
    if side == "SELL" and cash + gross < charge:
        raise ValueError("Settlement charges exceed paper cash and proceeds")
    old = held
    realized = -charge
    tracking = task_id if managed else managed_candidate(c, symbol) if protective else None
    if managed:
        record_stage(c, tracking, "SUBMISSION", {"price": price, "trade_time": quote_observed_at, "source": "PAPER_INTENT"})
    if side == "BUY":
        new_qty = quantity + (old[0] if old else 0)
        cost = (old[1] if old else 0) + gross
        c.execute("""INSERT INTO positions(symbol,quantity,average_price,updated_at,cost_paise) VALUES (?,?,?,?,?)
                  ON CONFLICT(symbol) DO UPDATE SET quantity=excluded.quantity,average_price=excluded.average_price,
                  updated_at=excluded.updated_at,cost_paise=excluded.cost_paise""",
                  (symbol, new_qty, cost / new_qty / 100, utcnow(), cost))
        if terms and not old:
            c.execute("INSERT INTO paper_position_terms VALUES(?,?,?,?,?,?)", (symbol, terms.model_dump_json(),
                      "AGENT" if managed else "MANUAL", "verified-momentum" if managed else None,
                      session["id"] if session else None, now))
        if managed:
            c.execute("INSERT INTO managed_positions(symbol,stop,target) VALUES (?,?,?)", (symbol, *managed))
            if strategy is not None:
                c.execute("INSERT INTO paper_position_strategy VALUES (?,?,?)", (symbol, strategy, now))
        elif accepted_plan:
            c.execute("INSERT INTO managed_positions(symbol,stop,target) VALUES (?,?,?)",
                      (symbol, accepted_plan["stop_paise"] / 100, accepted_plan["target_paise"] / 100))
        cash -= gross + charge
    else:
        new_qty = old[0] - quantity
        exit_basis = round_div(old[1] * quantity, old[0])
        realized += gross - exit_basis
        if new_qty:
            remaining = old[1] - exit_basis
            c.execute("UPDATE positions SET quantity=?,average_price=?,cost_paise=?,updated_at=? WHERE symbol=?",
                      (new_qty, remaining / new_qty / 100, remaining, utcnow(), symbol))
        else:
            c.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
            c.execute("DELETE FROM managed_positions WHERE symbol=?", (symbol,))
            c.execute("DELETE FROM paper_position_strategy WHERE symbol=?", (symbol,))
        cash += gross - charge
    c.execute("UPDATE settings SET value=? WHERE key='cash'", (f"{cash // 100}.{cash % 100:02d}",))
    current_session = session["id"] if session else None
    c.execute("""INSERT INTO orders(symbol,side,quantity,price,fee,status,created_at,price_paise,fee_paise,
                 realized_paise,session_id,trading_day,decision_id) VALUES (?,?,?,?,?,'FILLED',?,?,?,?,?,?,?)""",
              (symbol, side, quantity, price, charge / 100, utcnow(), ticks, charge, realized, current_session, day, decision_id))
    order_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    if terms:
        record_paper_cost(c, order_id, terms, day, fees)
    if sizing:
        c.execute("INSERT INTO paper_order_sizing VALUES (?,?)", (order_id, json.dumps(sizing)))
    if tracking:
        record_stage(c, tracking, "EXIT_FILL" if protective else "ENTRY_FILL", {"price": price, "source": "PAPER_FILL"})
    c.execute("""INSERT INTO execution_intents(id,session_id,symbol,side,quantity,price_paise,created,state,order_id)
                 VALUES (?,?,?,?,?,?,?,'FILLED',?)""", (request_id, current_session, symbol, side, quantity, ticks, now, order_id))
    c.execute("UPDATE trading_days SET realized_paise=realized_paise+? WHERE trading_day=?", (realized, day))
    if request_id is not None:
        c.execute("INSERT INTO order_requests(request_id,order_id) VALUES (?,?)", (request_id, order_id))
    if managed:
        c.execute("INSERT INTO paper_entry_policies VALUES(?,?,?)", (order_id, paise(managed[0]), paise(managed[1])))
        c.execute("UPDATE opportunity_records SET state='FILLED' WHERE id=?", (task_id,))
    elif accepted_plan:
        c.execute("INSERT INTO paper_entry_policies VALUES(?,?,?)", (order_id, accepted_plan["stop_paise"], accepted_plan["target_paise"]))
        c.execute("UPDATE paper_trade_plans SET order_id=? WHERE id=?", (order_id, accepted_plan["id"]))
    result = {"id": order_id, "symbol": symbol, "side": side, "quantity": quantity, "price": price, "fee": charge / 100, "status": "FILLED"}
    if sizing:
        result["sizing"] = sizing
    trigger = "stop" if protective and not liquidation and trigger_price <= policy["stop"] else "target" if protective and not liquidation else None
    if side == "SELL":  # a realized loss can breach the limit without any BUY attempt; keep that for the IST day
        daily_loss.check_buy(c, "paper", now, marks={symbol: ticks}, record=True)
        if old:
            try:
                from backend import outcome_labeler

                net_risk_paise = None
                entry_sizing = c.execute(
                    """SELECT s.details FROM paper_order_sizing s
                       JOIN orders o ON o.id=s.order_id
                       WHERE o.symbol=? AND o.side='BUY' AND o.status='FILLED'
                       ORDER BY o.id DESC LIMIT 1""",
                    (symbol,),
                ).fetchone()
                if entry_sizing and entry_sizing[0]:
                    parsed_sizing = json.loads(entry_sizing[0])
                    if isinstance(parsed_sizing, dict) and parsed_sizing.get("net_risk_paise") is not None:
                        net_risk_paise = int(parsed_sizing["net_risk_paise"])
                linked_decision = decision_id
                if linked_decision is None:
                    prior_dec = c.execute(
                        """SELECT decision_id FROM orders
                           WHERE symbol=? AND side='BUY' AND status='FILLED' AND decision_id IS NOT NULL
                           ORDER BY id DESC LIMIT 1""",
                        (symbol,),
                    ).fetchone()
                    if prior_dec:
                        linked_decision = prior_dec[0]
                # Pro-rate BUY-leg entry fees for the closed shares from the currently open lot
                # (replay prior FILLED orders for symbol so earlier flat cycles never leak in).
                prior_orders = c.execute(
                    """SELECT side, quantity, fee_paise FROM orders
                       WHERE symbol=? AND status='FILLED' AND id<?
                       ORDER BY id ASC""",
                    (symbol, order_id),
                ).fetchall()
                open_qty = 0
                open_fee_paise = 0
                for p_side, p_qty, p_fee in prior_orders:
                    p_qty_i = int(p_qty or 0)
                    p_fee_i = int(p_fee or 0)
                    if p_side == "BUY" and p_qty_i > 0:
                        open_qty += p_qty_i
                        open_fee_paise += p_fee_i
                    elif p_side == "SELL" and p_qty_i > 0 and open_qty > 0:
                        consumed = min(p_qty_i, open_qty)
                        if consumed >= open_qty:
                            open_qty = 0
                            open_fee_paise = 0
                        else:
                            open_fee_paise -= round_div(open_fee_paise * consumed, open_qty)
                            open_qty -= consumed
                entry_fee_paise = (
                    round_div(open_fee_paise * min(quantity, open_qty), open_qty)
                    if open_qty > 0
                    else 0
                )
                outcome_labeler.record_trade_close_outcome(
                    c,
                    symbol=symbol,
                    order_id=order_id,
                    decision_id=linked_decision,
                    opportunity_id=tracking,
                    exit_price=price,
                    total_charges_paise=charge + entry_fee_paise,
                    net_pnl_paise=realized - entry_fee_paise,
                    net_risk_paise=net_risk_paise,
                    reference_price=(old[1] / old[0] / 100) if old[0] > 0 else None,
                    horizon="intraday",
                    evaluated_at=now,
                    data_source="PAPER_CLOSE",
                    ensure=False,
                )
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).debug("outcome_labeler close hook skipped for %s order %s: %s", symbol, order_id, exc)
    store.audit("paper_order_filled", {**result, "trigger": trigger, "session_id": current_session, "remaining": new_qty}, c)
    if exit_held:
        store.audit("emergency_manual_exit_confirmed", {"order_id": order_id, "request_id": request_id, "symbol": symbol,
                                                        "quantity": quantity, "held": old[0]}, c, actor="user")
    return result


def snapshot(store: Store, quotes: dict | None = None, *, position_marks: dict | None = None) -> dict:
    from backend.rotation import cash_reserved

    with store.connect() as connection:
        connection.execute("BEGIN")
        settings = dict(connection.execute("SELECT key,value FROM settings WHERE key IN ('cash','mode','emergency_stop')").fetchall())
        positions = [dict(row) for row in connection.execute("SELECT * FROM positions ORDER BY symbol")]
        orders = [dict(row) for row in connection.execute("""SELECT o.*,c.product,c.charges,s.details AS sizing FROM orders o
                  LEFT JOIN paper_fill_costs c ON c.order_id=o.id LEFT JOIN paper_order_sizing s ON s.order_id=o.id
                  ORDER BY o.id DESC LIMIT 50""")]
        totals = connection.execute("""SELECT COALESCE(SUM(realized_paise),0),COALESCE(SUM(fee_paise),0)
                                    FROM orders WHERE status='FILLED'""").fetchone()
        today_totals = connection.execute("""SELECT COALESCE(SUM(realized_paise),0),COALESCE(SUM(fee_paise),0)
                                    FROM orders WHERE status='FILLED' AND trading_day=?""", (day_key(),)).fetchone()
        from backend.paper_execution import pending_reserved_paise
        reserved = cash_reserved(connection) + pending_reserved_paise(connection)
    for order in orders:
        order["charges"] = json.loads(order["charges"]) if order["charges"] else {"legacy": order["fee_paise"]}
        order["sizing"] = json.loads(order["sizing"]) if order["sizing"] else None
    quotes = INSTRUMENTS if quotes is None else quotes
    for position in positions:
        sym = position["symbol"]
        if position_marks is not None and sym in position_marks:
            pm = position_marks[sym]
            position["mark"] = pm["price"] if pm.get("valid") else None
            position["mark_source"] = pm.get("quote_source", "NONE")
            position["mark_timestamp"] = pm.get("timestamp")
            position["mark_fetched_at"] = pm.get("fetched_at")
            position["mark_freshness_s"] = pm.get("freshness_s")
            position["mark_fallback"] = bool(pm.get("fallback", False))
            position["mark_reject_reason"] = pm.get("reject_reason")
        else:
            tick = quotes.get(sym)
            position["mark"] = tick["price"] if tick and tick.get("source", "SIMULATED") != "STALE" else None
    market_value = (sum(p["quantity"] * p["mark"] for p in positions)
                    if all(p["mark"] is not None for p in positions) else None)
    cash = float(settings["cash"])
    return {"mode": settings["mode"], "cash": round(cash, 2), "reserved_cash_paise": reserved,
            "available_cash_paise": paise(cash) - reserved,
            "market_value": round(market_value, 2) if market_value is not None else None,
            "equity": round(cash + market_value, 2) if market_value is not None else None,
            "realized_net_paise": totals[0], "realized_before_charges_paise": totals[0] + totals[1], "total_fees_paise": totals[1],
            "today_realized_net_paise": today_totals[0], "today_fees_paise": today_totals[1],
            "emergency_stop": settings["emergency_stop"] == "true",
            "positions": positions, "orders": orders, "quotes": quotes}


def starting_capital_paise(conn: sqlite3.Connection) -> int:
    """Return configured paper starting capital in integer paise (fallback: STARTING_CAPITAL * 100)."""
    row = conn.execute("SELECT value FROM settings WHERE key='starting_capital_paise'").fetchone()
    if row and row[0] is not None:
        try:
            val = int(row[0])
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return STARTING_CAPITAL * 100


def set_paper_capital(store: Store, target_cash_rupees: float | int, *, actor: str = "user") -> dict:
    """Atomically set paper wallet cash and shift starting_capital_paise by the exact delta."""
    target = float(target_cash_rupees)
    if not isfinite(target) or target < 100 or target > 10_000_000:
        raise ValueError("Paper wallet capital must be between ₹100 and ₹1,00,00,000")
    target_paise = paise(target)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        running = conn.execute(
            "SELECT id, state FROM trading_sessions WHERE state IN ('ACTIVE','PAUSED','ENDING') LIMIT 1"
        ).fetchone()
        if running is not None:
            raise ValueError("Stop the active session before adjusting paper wallet capital")
        rec = reconcile(conn)
        if rec["unresolved"]:
            raise ValueError(f"Paper ledger reconciliation is blocked ({rec['unresolved']} unresolved issue(s))")
        if target_paise < rec["reserved_cash_paise"]:
            raise ValueError("Paper wallet capital cannot be less than reserved cash")
        current_paise = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
        prev_start_paise = starting_capital_paise(conn)
        delta_paise = target_paise - current_paise
        new_start_paise = max(1, prev_start_paise + delta_paise)
        conn.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES('cash',?)",
            (f"{target_paise // 100}.{target_paise % 100:02d}",),
        )
        conn.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES('starting_capital_paise',?)",
            (str(new_start_paise),),
        )
        result = {
            "cash": round(target_paise / 100, 2),
            "cash_paise": target_paise,
            "previous_cash_paise": current_paise,
            "delta_paise": delta_paise,
            "starting_capital_paise": new_start_paise,
        }
        store.audit("paper_capital_adjusted", result, conn, actor=actor)
    return result
