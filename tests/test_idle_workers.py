"""BE-3 / A1-4: background workers must not write or take a write lock while there is nothing to do."""
import asyncio
import re
from types import SimpleNamespace

from backend.buddy import Buddy
from backend.core import Store
from backend.investment import ipo_worker
from backend.research import ResearchService
from backend.session_routes import SessionService

WRITE = re.compile(r"^\s*(BEGIN IMMEDIATE|INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)", re.I)


def traced(store):
    statements, real = [], store.connect

    def connect():
        conn = real()
        conn.set_trace_callback(statements.append)
        return conn
    store.connect = connect
    return statements


def market():
    return SimpleNamespace(enabled=False, connection="DISCONNECTED", lock=asyncio.Lock(), segments={},
                           quote_snapshot=lambda: ({}, 0))


async def run_idle(tmp_path, build, seconds=1.2):
    store = Store(tmp_path / "idle.db")
    statements = traced(store)
    shutdown = asyncio.Event()
    task = asyncio.create_task(build(store, shutdown))
    await asyncio.sleep(seconds)
    shutdown.set()
    await asyncio.wait_for(task, 5)
    return statements


def writes(statements):
    return [s for s in statements if WRITE.match(s)]


def test_buddy_worker_idle_takes_no_write_lock(tmp_path):
    buddy = Buddy(market(), None)
    statements = asyncio.run(run_idle(tmp_path, buddy.worker))
    assert any("buddy_turns" in s for s in statements), "worker did not poll"
    assert writes(statements) == []


def test_session_worker_idle_takes_no_write_lock(tmp_path):
    service = SessionService(market(), None, None)
    statements = asyncio.run(run_idle(tmp_path, service.worker))
    assert any("trading_sessions" in s for s in statements), "worker did not poll"
    assert writes(statements) == []
    assert not any("orders" in s or "positions" in s for s in statements), "idle worker reconciled the ledger"


def test_research_worker_idle_takes_no_write_lock(tmp_path):
    service = ResearchService(market(), None)
    statements = asyncio.run(run_idle(tmp_path, service.worker))
    assert any("research_runs" in s for s in statements), "worker did not poll"
    assert writes(statements) == []


def test_ipo_worker_idle_stops_after_one_read(tmp_path):
    statements = asyncio.run(run_idle(tmp_path, lambda store, stop: ipo_worker(store, market(), stop)))
    assert writes(statements) == []
    assert not any("ipo_research_preferences" in s for s in statements), "disabled market data should skip IPO settings"


def test_buddy_worker_still_runs_queued_turn(tmp_path):
    async def scenario():
        store = Store(tmp_path / "work.db")
        buddy = Buddy(market(), None)
        started = []

        async def work(_store, turn):
            started.append(turn["id"])
        buddy.work = work
        with store.connect() as conn:
            conn.execute("INSERT INTO buddy_chats VALUES('c','t',unixepoch(),unixepoch())")
            conn.execute("INSERT INTO buddy_turns VALUES('t1','c','q','x','{}','QUEUED',unixepoch(),unixepoch()+600,NULL,NULL)")
        shutdown = asyncio.Event()
        task = asyncio.create_task(buddy.worker(store, shutdown))
        await asyncio.sleep(.5)
        shutdown.set()
        await asyncio.wait_for(task, 5)
        return started
    assert asyncio.run(scenario()) == ["t1"]


def test_shortlist_pipeline_idle_when_disabled(tmp_path):
    from backend.shortlist_config import ShortlistSettings, save_settings
    from backend.shortlist_pipeline import ShortlistPipeline

    async def scenario():
        store = Store(tmp_path / "idle.db")
        save_settings(store, ShortlistSettings(enabled=False))
        statements = traced(store)
        shutdown = asyncio.Event()
        task = asyncio.create_task(ShortlistPipeline(market(), None).worker(store, shutdown))
        await asyncio.sleep(1.2)
        shutdown.set()
        await asyncio.wait_for(task, 5)
        return statements
    statements = asyncio.run(scenario())
    assert any("settings" in s for s in statements), "worker did not poll"
    assert writes(statements) == []
