from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from threading import Thread
from time import sleep, time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import app as server
from backend.ai_providers import ProviderConfig, ProviderError, Providers
from tests.gate_helpers import seed_pass
from backend.core import Store, execute
from backend.lifecycle import (SessionSettings, active_session, authorize, cached, claim, enqueue, entry_cutoff,
                               finish_session, memories, reconcile, recover, remember, task_result, transition)
from backend.recovery import DatabaseLock, backup, restore_isolated


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "paper.db"))


def session(store, **kwargs):
    return authorize(store, SessionSettings(mode="paper", **kwargs), int(time()) + 6 * 3600)


def test_authorization_wind_down_and_daily_losses_survive_multiple_sessions(store):
    first = session(store, max_daily_loss_rupees=1)
    with pytest.raises(ValueError, match="active session"):
        session(store)
    trade = str(uuid4())
    seed_pass(store, "INFY", trade)  # seed: test bypasses engine evaluation
    fill = execute(store, "INFY", "BUY", 1, 100.05, trade, issuer="INE000TEST01", managed=(90, 120), session_id=first)
    assert fill == execute(store, "INFY", "BUY", 1, 100.05, trade, issuer="INE000TEST01", managed=(90, 120), session_id=first)
    assert sqlite3.connect(store.path).execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    transition(store, first, "pause")
    execute(store, "INFY", "SELL", 1, 80, protective=True)
    transition(store, first, "end")
    assert finish_session(store) == first
    second = session(store, max_daily_loss_rupees=1)
    assert first != second
    with pytest.raises(ValueError, match="daily loss limit"):
        execute(store, "INFY", "BUY", 1, 100, issuer="INE000TEST01", managed=(90, 120), session_id=second)
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0] == 1
        assert sum(row["realized_paise"] for row in store.orders()) == -2012
        assert conn.execute("SELECT price_paise,fee_paise FROM orders WHERE id=?", (fill["id"],)).fetchone()[:] == (10005, 4)


def test_stale_lease_and_winddown_block_new_entries(store):
    identifier = session(store, duration="15")
    row = active_session(store)
    enqueue(store, row, {"symbol": "INFY"})
    intent = claim(store, identifier)
    with store.connect() as conn:
        conn.execute("UPDATE research_tasks SET expires=unixepoch()-1 WHERE id=?", (intent["id"],))
    with pytest.raises(ValueError, match="Proposal has expired"):
        execute(store, "INFY", "BUY", 1, 100, intent["id"], issuer="INE000TEST01", managed=(90, 120), session_id=identifier)
    with store.connect() as conn:
        current = int(time())
        conn.execute("UPDATE trading_sessions SET ends=? WHERE id=?", (current + 30, identifier))
    with pytest.raises(ValueError, match="entry window has expired"):
        execute(store, "INFY", "BUY", 1, 100, issuer="INE000TEST01", managed=(90, 120), session_id=identifier)
    assert not store.orders()


def test_priority_queue_dedup_expiry_and_recovery(store):
    identifier = session(store)
    row = active_session(store)
    now = int(time())
    enqueue(store, row, {"symbol": "TCS"}, 1, now=now)
    enqueue(store, row, {"symbol": "INFY"}, 5, now=now)
    enqueue(store, row, {"symbol": "INFY"}, 5, now=now)
    first = claim(store, identifier, now=now)
    assert first["symbol"] == "INFY"
    task_result(store, first, output=17)
    second = claim(store, identifier, now=now)
    assert second["symbol"] == "TCS"
    recover(store, now=now+1)
    assert active_session(store) is None
    with store.connect() as conn:
        states = dict(conn.execute("SELECT symbol,state FROM research_tasks"))
        assert states == {"INFY": "completed", "TCS": "recovery_required"}
        assert conn.execute("SELECT state FROM trading_sessions").fetchone()[0] == "INTERRUPTED"


def test_interrupted_transaction_rolls_back_under_wal(store):
    opening = store.setting("cash")
    with pytest.raises(RuntimeError):
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE settings SET value='0' WHERE key='cash'")
            raise RuntimeError("test crash before commit")
    assert Store(store.path).setting("cash") == opening


def test_budget_blocks_unconfirmed_cloud_and_preserves_calls(store):
    identifier = session(store, ai_calls=1)
    bridge = Providers()
    with pytest.raises(ProviderError, match="Confirm a free tier"):
        bridge.reserve_session(store, identifier, "News", "INFY", "openai", ProviderConfig(), 1, 1)
    with pytest.raises(ProviderError, match="budget"):
        bridge.reserve_session(store, identifier, "News", "INFY", "openai",
                               ProviderConfig(input_usd_per_million=1, output_usd_per_million=1), 1, 1)
    bridge.reserve_session(store, identifier, "News", "INFY", "openai",
                           ProviderConfig(free_tier_confirmed=True), 1, 1)
    with pytest.raises(ProviderError, match="budget"):
        bridge.reserve_session(Store(store.path), identifier, "News", "INFY", "ollama", ProviderConfig(), 1, 1)


def test_memory_search_and_cached_evidence_survive_restart(store):
    with store.connect() as conn:
        remember(conn, None, 1, "INFY", "Main Brain", "Revenue evidence was delayed", "HOLD", "v1")
    assert memories(Store(store.path), "INFY", query="Revenue delayed")[0]["evidence_version"] == "v1"
    assert cached(store, "news:key", lambda: {"sources": ["issuer"]}, 60) == {
        "sources": ["issuer"],
    }
    assert cached(Store(store.path), "news:key", lambda: pytest.fail("unexpected upstream refresh"), 60)


def test_backup_checksum_low_space_and_exclusive_ownership(store, monkeypatch):
    item = backup(store.path, min_free_mb=1)
    copy = Store(str(restore_isolated(store.path, item["name"])))
    assert copy.setting("cash") == store.setting("cash")
    path = Path(store.path).parent / "backups" / item["name"]
    path.write_bytes(b"corrupted fixture")
    with pytest.raises(ValueError, match="checksum"):
        restore_isolated(store.path, item["name"])
    with DatabaseLock(store.path):
        with pytest.raises(RuntimeError, match="already owns"):
            with DatabaseLock(store.path):
                pass
    from backend import recovery
    monkeypatch.setattr(recovery.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 32})())
    with pytest.raises(ValueError, match="free space"):
        backup(store.path, min_free_mb=1)


def test_shutdown_stays_blocked_for_positions_then_verifies_backup(store, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setattr(server, "store", store)
    with TestClient(server.app, base_url="http://localhost") as client:
        seed_pass(store, "INFY")
        client.post("/api/orders", json={"symbol": "INFY", "side": "BUY", "quantity": 1}).raise_for_status()
        assert client.post("/api/recovery/prepare").json()["shutdown"] == "BLOCKED"
        client.post("/api/orders", json={"symbol": "INFY", "side": "SELL", "quantity": 1}).raise_for_status()
        deadline = time() + 8
        while time() < deadline and client.get("/api/sessions").json()["shutdown"] != "READY":
            sleep(.15)
        assert client.get("/api/sessions").json()["shutdown"] == "READY"
        assert client.get("/api/recovery").json()["backups"][0]["label"] == "shutdown"


def test_recover_records_unmonitored_downtime_gap_without_fabricating_fills(store):
    now = int(time()) + 3600  # later than any audit row written by store init
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO worker_checkpoints VALUES('scanner',?, 'ACTIVE','{}')", (now - 600,))
        before = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    recover(Store(store.path), now=now)
    with store.connect() as conn:
        gap = json.loads(conn.execute("SELECT detail FROM worker_checkpoints WHERE worker='recovery'").fetchone()[0])["downtime_gap"]
        audited = json.loads(conn.execute("SELECT detail FROM audit_log WHERE event='downtime_gap'").fetchone()[0])
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == before
    assert gap == audited and gap["seconds"] == 600 and gap["intragap"] == "intragap path unknown"
    assert datetime.fromisoformat(gap["end"]) - datetime.fromisoformat(gap["start"]) == timedelta(seconds=600)
