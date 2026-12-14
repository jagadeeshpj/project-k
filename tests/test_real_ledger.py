import re
import sqlite3
from importlib import import_module
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import real_ledger
from backend.core import Store, execute
from tests.gate_helpers import seed_pass

server = import_module("backend.app")
PAPER = ("orders", "positions", "order_requests", "settings", "audit_log", "managed_positions")


def dump(path, tables=PAPER):
    with sqlite3.connect(path) as c:
        return {t: c.execute(f"SELECT * FROM {t} ORDER BY 1,2").fetchall() for t in tables}


def v15_db(path):
    """A paper DB with trades, rolled back to schema v15 (no real_* tables)."""
    store = Store(str(path))
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 1850)
    with store.connect() as c:
        for t in real_ledger.TABLES[::-1]:
            c.execute(f"DROP TABLE {t}")
        c.execute("PRAGMA user_version=15")
    return store


def test_migration_keeps_paper_rows_identical(tmp_path):
    path = tmp_path / "p.db"
    v15_db(path)
    before = dump(path)
    assert before["orders"] and before["positions"]
    Store(str(path))
    with sqlite3.connect(path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 17
    after = dump(path)
    for t in ("orders", "positions", "order_requests", "managed_positions"):
        assert after[t] == before[t], t
    assert len(after["audit_log"]) >= len(before["audit_log"])
    with Store(str(path)).connect() as c:
        assert real_ledger.summary(c)["counts"] == dict.fromkeys(real_ledger.TABLES, 0)


def test_migration_rerun_is_noop(tmp_path):
    path = tmp_path / "p.db"
    v15_db(path)
    Store(str(path))
    with sqlite3.connect(path) as c:
        schema = c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    snapshot = dump(path)
    Store(str(path))
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall() == schema
    assert dump(path) == snapshot
    # forced re-run of the v16 step over existing (populated) real tables keeps their rows
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO real_cash_events(kind,amount_paise,created_at) VALUES ('DEPOSIT',500,'t')")
        c.execute("PRAGMA user_version=15")
    Store(str(path))
    with Store(str(path)).connect() as c:
        assert real_ledger.summary(c)["cash_paise"] == 500


def test_paper_execute_writes_nothing_to_real(tmp_path):
    store = Store(str(tmp_path / "p.db"))
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 1850)
    execute(store, "INFY", "SELL", 1, 1850)
    with store.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2
        assert real_ledger.summary(c)["counts"] == dict.fromkeys(real_ledger.TABLES, 0)
        assert real_ledger.orders(c) == []


def test_paper_endpoints_never_touch_real_tables(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    store = Store(str(tmp_path / "p.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "worker", {"last_scan": None, "last_error": None})
    statements = []
    original = Store.connect

    def traced(self):
        conn = original(self)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(Store, "connect", traced)
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 1850)
    with TestClient(server.app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/dashboard").status_code == 200
    assert statements
    assert not [s for s in statements if re.search(r"\breal_(orders|positions|fills|cash_events)\b", s)]


def test_only_ledger_and_migration_reference_real_tables():
    pattern = re.compile(r"\breal_(orders|positions|fills|cash_events)\b")
    owners = {"real_ledger.py", "schema_migrate.py"}  # schema_migrate only names them in step descriptions
    for f in Path(server.__file__).parent.rglob("*.py"):
        if f.name not in owners and pattern.search(f.read_text(encoding="utf-8")):
            pytest.fail(f"{f.name} references real_* tables; paper code must not")
