"""Audit B4 (queue aging / EXPIRED_UNRUN) and A6 (shortlist settings audit log)."""
import json
from datetime import datetime
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import shortlist_brain, shortlist_research, shortlist_store, shortlist_triggers, tracking
from backend.core import Store
from backend.lifecycle import IST
from backend.shortlist_config import ShortlistSettings
from backend.shortlist_research import (
    ResearchDispatcher,
    VALID_STATES,
    expire_stale,
    next_ist_trading_day_boundary,
    oldest_queued_age_s,
)
from backend.shortlist_routes import shortlist_router


def _ts(y, m, d, hh, mm, ss=0) -> int:
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=IST).timestamp())


def _dossier(sym="INFY", horizon="swing", fp="fp1"):
    return SimpleNamespace(symbol=sym, horizon=horizon, fingerprint=fp)


def _dispatcher(tmp_path, name="b4.db"):
    calls = []

    def begin(store, settings):
        calls.append(settings.symbols[0])
        return f"rid-{len(calls)}"

    store = Store(str(tmp_path / name))
    return store, ResearchDispatcher(store, begin=begin), calls


def _client(store):
    conn = store.connect()
    shortlist_store.init(conn)
    shortlist_triggers.init(conn)
    conn.executescript(shortlist_brain.SCHEMA + shortlist_research.SCHEMA)
    conn.execute(tracking.SCHEMA)
    market = SimpleNamespace(status=lambda s: {"websocket": "CONNECTED", "rate_limit_count": 0, "retry_after_seconds": 0})
    pipe = SimpleNamespace(status=lambda: {}, wake=lambda reason: True)
    app = FastAPI()
    app.include_router(shortlist_router(pipe, lambda: store, market, SimpleNamespace()))
    return TestClient(app, base_url="http://127.0.0.1")


def test_next_ist_trading_day_boundary_handles_weekday_and_weekend():
    # Monday 08:00 -> Monday 09:15
    assert next_ist_trading_day_boundary(_ts(2026, 3, 9, 8, 0)) == _ts(2026, 3, 9, 9, 15)
    # Monday 09:15 -> Tuesday 09:15
    assert next_ist_trading_day_boundary(_ts(2026, 3, 9, 9, 15)) == _ts(2026, 3, 10, 9, 15)
    # Monday 14:00 -> Tuesday 09:15
    assert next_ist_trading_day_boundary(_ts(2026, 3, 9, 14, 0)) == _ts(2026, 3, 10, 9, 15)
    # Friday 10:00 -> Monday 09:15
    assert next_ist_trading_day_boundary(_ts(2026, 3, 13, 10, 0)) == _ts(2026, 3, 16, 9, 15)
    # Saturday 08:00 -> Monday 09:15
    assert next_ist_trading_day_boundary(_ts(2026, 3, 14, 8, 0)) == _ts(2026, 3, 16, 9, 15)
    # Sunday 22:00 -> Monday 09:15
    assert next_ist_trading_day_boundary(_ts(2026, 3, 15, 22, 0)) == _ts(2026, 3, 16, 9, 15)


def test_enqueue_sets_expires_at_min_of_boundary_and_horizon_ttl(tmp_path):
    assert "EXPIRED_UNRUN" in VALID_STATES
    store, d, _ = _dispatcher(tmp_path)
    now = _ts(2026, 3, 9, 10, 0)  # Monday 10:00 IST -> next boundary Tue 09:15 IST (+23h15m)
    with store.connect() as conn:
        d.enqueue(conn, _dossier("INTRA", "intraday", "f1"), trigger_key=None, now=now)
        d.enqueue(conn, _dossier("SWING", "swing", "f1"), trigger_key=None, now=now)
        d.enqueue(conn, _dossier("LONG", "long_term", "f1"), trigger_key=None, now=now)
        rows = {r["symbol"]: r["expires_at"] for r in conn.execute("SELECT symbol, expires_at FROM shortlist_research")}

    boundary = _ts(2026, 3, 10, 9, 15)
    assert rows["INTRA"] == now + 1800  # shorter than boundary
    assert rows["SWING"] == boundary  # boundary (23h15m) shorter than 86400s (24h)
    assert rows["LONG"] == boundary  # boundary shorter than 604800s


def test_expired_jobs_become_expired_unrun_and_never_dispatched(tmp_path):
    store, d, calls = _dispatcher(tmp_path)
    now = _ts(2026, 3, 9, 10, 0)
    with store.connect() as conn:
        d.enqueue(conn, _dossier("OLD_INTRA", "intraday", "f1"), trigger_key=None, now=now)
        d.enqueue(conn, _dossier("FRESH_SWING", "swing", "f2"), trigger_key=None, now=now + 1700)
        # Legacy row with expires_at IS NULL and queued_at + default swing TTL <= check_time
        conn.execute(
            "INSERT INTO shortlist_research(symbol,horizon,fingerprint,state,queued_at,expires_at) "
            "VALUES ('LEGACY_STALE','swing','f3','QUEUED',?,NULL)",
            (now - 90000,),
        )

    check_time = now + 1800
    started = d.dispatch_ready(
        window="market",
        cycle_dispatched=0,
        emergency_stop=False,
        settings=ShortlistSettings(),
        now=check_time,
    )
    assert calls == ["FRESH_SWING"]
    assert len(started) == 1
    with store.connect() as conn:
        states = {r["symbol"]: r["state"] for r in conn.execute("SELECT symbol, state FROM shortlist_research")}
        assert states["OLD_INTRA"] == "EXPIRED_UNRUN"
        assert states["LEGACY_STALE"] == "EXPIRED_UNRUN"
        assert states["FRESH_SWING"] == "DISPATCHED"


def test_expire_stale_and_legacy_table_migration(tmp_path):
    db_path = tmp_path / "legacy.db"
    store = Store(str(db_path))
    with store.connect() as conn:
        # Simulate pre-B4 table without expires_at or EXPIRED_UNRUN in CHECK
        conn.execute("""CREATE TABLE shortlist_research(
            id INTEGER PRIMARY KEY, symbol TEXT, horizon TEXT, fingerprint TEXT, trigger_key TEXT, research_id TEXT,
            state TEXT CHECK(state IN ('QUEUED','DISPATCHED','DONE','DROPPED','FAILED')),
            queued_at INT, dispatched_at INT, completed_at INT, outcome TEXT,
            UNIQUE(symbol,horizon,fingerprint))""")
        conn.execute(
            "INSERT INTO shortlist_research(symbol,horizon,fingerprint,state,queued_at) VALUES ('TCS','intraday','fp','QUEUED',1000)"
        )
    # Constructing ResearchDispatcher must migrate column + CHECK constraint safely
    ResearchDispatcher(store)
    with store.connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(shortlist_research)")}
        assert "expires_at" in cols
        assert expire_stale(conn, 2800) == 1
        row = conn.execute("SELECT state, outcome FROM shortlist_research WHERE symbol='TCS'").fetchone()
        assert row["state"] == "EXPIRED_UNRUN"
        assert json.loads(row["outcome"])["reason"] == "expired_unrun"


def test_oldest_queued_age_s_and_telemetry(tmp_path):
    store, d, _ = _dispatcher(tmp_path)
    client = _client(store)

    with store.connect() as conn:
        assert oldest_queued_age_s(conn, 5000) is None
    empty_ai = client.get("/api/shortlist/telemetry").json()["ai"]
    assert empty_ai["oldest_queued_age_s"] is None
    assert empty_ai["expired_unrun"] == 0

    now = int(datetime.now(IST).timestamp())
    with store.connect() as conn:
        d.enqueue(conn, _dossier("OLD", "swing", "f1"), trigger_key=None, now=now - 120)
        d.enqueue(conn, _dossier("NEW", "swing", "f2"), trigger_key=None, now=now - 30)
        conn.execute(
            "INSERT INTO shortlist_research(symbol,horizon,fingerprint,state,queued_at,expires_at) "
            "VALUES ('EXP','intraday','f3','EXPIRED_UNRUN',?,?)",
            (now - 3000, now - 1200),
        )
        assert oldest_queued_age_s(conn, now) == 120

    ai = client.get("/api/shortlist/telemetry").json()["ai"]
    assert ai["oldest_queued_age_s"] is not None and 118 <= ai["oldest_queued_age_s"] <= 130
    assert ai["expired_unrun"] == 1


def test_put_shortlist_settings_writes_audit_entry(tmp_path):
    store, _, _ = _dispatcher(tmp_path)
    client = _client(store)
    cur = client.get("/api/shortlist/settings").json()
    updated = {**cur, "pool_size": 250}
    resp = client.put("/api/shortlist/settings", json=updated)
    assert resp.status_code == 200
    assert resp.json()["pool_size"] == 250

    with store.connect() as conn:
        rows = conn.execute(
            "SELECT event, detail FROM audit_log WHERE event='shortlist_settings_updated'"
        ).fetchall()
    assert len(rows) == 1
    detail = json.loads(rows[0]["detail"])
    assert detail["pool_size"] == 250
