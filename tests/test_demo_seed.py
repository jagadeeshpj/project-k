"""Demo dataset (testing only): deterministic, marked on every row, fully purgeable, never touches a real DB."""
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import demo_purge  # noqa: E402
import demo_seed  # noqa: E402
from backend.core import Store  # noqa: E402

AS_OF = 1796980000
EXEMPT = {"sqlite_sequence", "tracked_instruments"}  # tracked_instruments is created lazily by the app and may stay (empty)


@pytest.fixture()
def tmpdb():
    folder = Path(tempfile.mkdtemp(prefix="nexus-demo-test-"))
    db = folder / "demo.db"
    Store(str(db))
    yield db
    shutil.rmtree(folder, ignore_errors=True)


def counts(db):
    with sqlite3.connect(db) as conn:
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in demo_seed.tables(conn) if t not in EXEMPT}


def fingerprint(db):
    with sqlite3.connect(db) as conn:
        return [conn.execute(q).fetchall() for q in (
            "SELECT * FROM candle_cache_bars ORDER BY instrument_key,time", "SELECT symbol,score,action,reports,created_at FROM decisions ORDER BY id",
            "SELECT run_id,symbol,state,score,metrics FROM historical_screen ORDER BY symbol",
            "SELECT created,type,message,dedupe FROM workstation_events WHERE dedupe LIKE 'demo:%' ORDER BY id")]


def test_seed_is_deterministic(tmpdb):
    other = tmpdb.parent / "other.db"
    Store(str(other))
    demo_seed.seed(tmpdb, AS_OF)
    demo_seed.seed(other, AS_OF)
    assert fingerprint(tmpdb) == fingerprint(other)


def test_candles_cover_a_year_weekdays_only_and_are_plausible(tmpdb):
    summary = demo_seed.seed(tmpdb, AS_OF)
    assert summary["symbols"] == 20
    with sqlite3.connect(tmpdb) as conn:
        rows = conn.execute("SELECT trade_date,open,high,low,close FROM candle_cache_bars WHERE instrument_key=? AND interval='1d' ORDER BY time",
                            (demo_seed.KEY + "RELIANCE",)).fetchall()
    assert len(rows) >= 252
    assert all(__import__("datetime").date.fromisoformat(r[0]).weekday() < 5 for r in rows)
    assert all(r[3] <= min(r[1], r[4]) and r[2] >= max(r[1], r[4]) and r[3] > 0 for r in rows)
    assert rows[-1][4] == 2980.0  # anchored to the fixture quote


def test_every_new_row_is_marked_and_purge_removes_all(tmpdb):
    before = counts(tmpdb)
    demo_seed.seed(tmpdb, AS_OF)
    after = counts(tmpdb)
    changed = {t for t in after if after[t] != before.get(t)}
    with sqlite3.connect(tmpdb) as conn:
        marked = demo_purge.count_demo(conn)
        manifest = json.loads(conn.execute("SELECT value FROM settings WHERE key=?", (demo_seed.MANIFEST,)).fetchone()[0])
        for table in changed - {"settings", "workstation_events"}:
            added = after[table] - before.get(table, 0)
            if table in marked:
                assert marked[table] == added, f"{table}: {added} rows added but {marked[table]} marked"
        # paper fills have no free-text column; the manifest lists exactly the rows the fills created
        manifest_tables = {"orders": len(manifest["orders"]), "positions": len(manifest["positions"]), "managed_positions": len(manifest["positions"]),
                           "audit_log": len(manifest["audit_ids"]), "order_requests": len(manifest["orders"]), "execution_intents": len(manifest["orders"])}
        for table, n in manifest_tables.items():
            assert after[table] - before[table] == n, table
        unexplained = changed - set(marked) - set(manifest_tables) - {"workstation_events"}
        assert not unexplained, unexplained
        events_added = after["workstation_events"] - before["workstation_events"]
        assert events_added == marked["workstation_events"] + len(manifest["event_ids"])
        assert all(r[0].startswith("[DEMO]") for r in conn.execute("SELECT message FROM workstation_events WHERE dedupe LIKE 'demo:%'"))
    assert sum(marked.values()) > 0
    remaining = demo_purge.purge(tmpdb)
    assert sum(remaining.values()) == 0
    after_purge = counts(tmpdb)
    # the database is back to its pre-seed state, cash included; audit rows are append-only (S7) and stay
    assert after_purge.pop("audit_log") == before["audit_log"] + len(manifest["audit_ids"])
    assert after_purge == {table: n for table, n in before.items() if table != "audit_log"}
    with sqlite3.connect(tmpdb) as conn:
        assert conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0] == "10000"


def test_seeded_positions_and_verdicts_use_the_real_paths(tmpdb):
    demo_seed.seed(tmpdb, AS_OF)
    with sqlite3.connect(tmpdb) as conn:
        assert {r[0] for r in conn.execute("SELECT symbol FROM positions")} == set(demo_seed.POSITIONS)
        verdicts = {r[0] for r in conn.execute("SELECT verdict FROM investor_gate_verdicts WHERE research_id=?", (demo_seed.MARK,))}
    assert {"PASS", "HOLD", "INSUFFICIENT_DATA"} <= verdicts
    with pytest.raises(SystemExit):
        demo_seed.seed(tmpdb, AS_OF)  # never seeds twice


@pytest.mark.parametrize("path", ["data/nexus.db", "nexus.db", str(ROOT / "data" / "nexus.db"), str(ROOT / "scratch.db"), "C:/Windows/demo.db"])
def test_refuses_real_or_non_temp_database(path):
    with pytest.raises(SystemExit):
        demo_seed.check_target(path)
    with pytest.raises(SystemExit):
        demo_seed.seed(path, AS_OF)
    with pytest.raises(SystemExit):
        demo_purge.purge(path)
    assert not (ROOT / "scratch.db").exists()


def test_forecast_route_serves_seeded_history_only_when_opted_in(tmpdb, monkeypatch):
    from fastapi.testclient import TestClient
    from backend import app as server
    demo_seed.seed(tmpdb, AS_OF)
    monkeypatch.setattr(server, "store", Store(str(tmpdb)))
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    client = TestClient(server.app, base_url="http://localhost")
    monkeypatch.delenv("NEXUS_DEMO_SEED", raising=False)
    assert client.get("/api/forecast/INFY").json()["status"] == "unavailable"  # default fixture behaviour unchanged
    monkeypatch.setenv("NEXUS_DEMO_SEED", "1")
    data = client.get("/api/forecast/INFY").json()
    assert data["status"] == "ok" and data["data_source"] == "DEMO_SIMULATED" and data["label"].startswith("[DEMO SIMULATED DATA]")
    assert set(data["scenarios"]) == {"bear", "base", "bull"}


def test_demo_banner_flag_follows_env(tmpdb, monkeypatch):
    from fastapi.testclient import TestClient
    from backend import app as server
    client = TestClient(server.app, base_url="http://localhost")
    monkeypatch.delenv("NEXUS_DEMO_SEED", raising=False)
    assert client.get("/api/demo-status").json() == {"demo": False}
    monkeypatch.setenv("NEXUS_DEMO_SEED", "1")
    assert client.get("/api/demo-status").json() == {"demo": True}


def test_purge_reverses_fees_and_cash_exactly(tmpdb):
    from backend.lifecycle import day_key
    import time
    day = day_key(int(time.time()))
    with sqlite3.connect(tmpdb) as conn:
        conn.execute("INSERT OR IGNORE INTO trading_days VALUES (?,?,?,?,5)", (day, 0, 1000000, None))
        pre = conn.execute("SELECT * FROM trading_days").fetchall()
        cash = conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0]
    demo_seed.seed(tmpdb, AS_OF)
    with sqlite3.connect(tmpdb) as conn:
        assert conn.execute("SELECT * FROM trading_days").fetchall() != pre  # fees were booked
    assert sum(demo_purge.purge(tmpdb).values()) == 0
    with sqlite3.connect(tmpdb) as conn:
        assert conn.execute("SELECT * FROM trading_days").fetchall() == pre
        assert conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0] == cash
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_purge_refuses_when_non_manifest_order_exists(tmpdb):
    demo_seed.seed(tmpdb, AS_OF)
    with sqlite3.connect(tmpdb) as conn:
        conn.execute("INSERT INTO orders(symbol,side,quantity,price,fee,status,created_at) VALUES ('TCS','BUY',1,1,0,'FILLED','x')")
    before = counts(tmpdb)
    with pytest.raises(SystemExit) as e:
        demo_purge.purge(tmpdb)
    assert "not in the demo seed manifest" in str(e.value)
    assert counts(tmpdb) == before
