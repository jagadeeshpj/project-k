import sqlite3

from backend.shortlist_store import (checkpoint_cycle, close_cycle, init, last_cycle_stats, latest_snapshot, open_cycle,
                                     publish, published, read_heartbeat, record_gap, snapshot, unpublish, write_heartbeat)


def db():
    c = sqlite3.connect(":memory:")
    init(c)
    return c


def row(sym, h="swing", rank=1):
    return {"horizon": h, "symbol": sym, "instrument_key": "K" + sym, "rank": rank, "score": 1.0, "status": "MONITOR",
            "freshness": "FRESH", "reasons": ["a"], "research": {"x": 1}, "cycle_id": "c"}


def test_heartbeat_roundtrip_and_corrupt_file(tmp_path):
    p = tmp_path / "nexus.monitor"
    assert read_heartbeat(p) is None
    write_heartbeat(p, pid=1, started_at=1.0, now=2.0)
    assert read_heartbeat(p)["pid"] == 1
    p.write_text('{"pid": 1, "sta')
    assert read_heartbeat(p) is None


def test_record_gap_idempotent():
    c = db()
    assert record_gap(c, from_at=1, to_at=2, kind="APP_CLOSED") is not None
    assert record_gap(c, from_at=1, to_at=3, kind="APP_CLOSED") is None
    assert c.execute("SELECT COUNT(*) FROM shortlist_gaps").fetchone()[0] == 1


def test_publish_revision_and_since():
    c = db()
    r1 = publish(c, [row("A"), row("B", rank=2)], now=10)
    r2 = publish(c, [row("A")], now=20)
    assert r2 == r1 + 1
    got = published(c, "swing", since_revision=r1)
    assert got["revision"] == r2 and [r["symbol"] for r in got["rows"]] == ["A"]
    assert len(published(c)["rows"]) == 2 and published(c)["rows"][0]["research"] == {"x": 1}
    assert unpublish(c, "swing", ["B"]) == 1 and len(published(c)["rows"]) == 1


def test_cycles():
    c = db()
    cid = open_cycle(c, window="market", trigger="t", now=1)
    checkpoint_cycle(c, cid, {"i": 3}, {"n": 3})
    close_cycle(c, cid, "DONE", {"n": 9})
    assert last_cycle_stats(c, "market") == {"n": 9} and last_cycle_stats(c, "overnight") == {}


def test_snapshot_keeps_30():
    c = db()
    publish(c, [row("A")], now=1)
    for i in range(35):
        snapshot(c, label=f"s{i}", now=i)
    assert c.execute("SELECT COUNT(*) FROM shortlist_snapshots WHERE horizon='swing'").fetchone()[0] == 30
    assert latest_snapshot(c, "swing")["label"] == "s34" and latest_snapshot(c, "intraday") is None


def test_helpers_keep_real_store_connection_open(tmp_path):
    from backend.core import Store
    conn = Store(str(tmp_path / "n.db")).connect()
    init(conn)
    publish(conn, [row("A")], now=1)
    assert published(conn, "swing")["rows"]  # would raise ProgrammingError if closed
    open_cycle(conn, window="w", trigger="t", now=1)
    assert unpublish(conn, "swing", ["A"]) == 1
    assert snapshot(conn, label="x", now=2) == 0
    assert not conn.in_transaction


def test_failed_publish_rolls_back_revision():
    c = db()
    try:
        publish(c, [{"symbol": "A"}], now=1)  # missing horizon -> KeyError
    except KeyError:
        pass
    assert published(c)["revision"] == 0 and not c.in_transaction


def test_concurrent_publishes_get_distinct_revisions(tmp_path):
    import threading
    path = str(tmp_path / "n.db")
    init(sqlite3.connect(path))
    revs, barrier = [], threading.Barrier(2)

    def work(sym):
        c = sqlite3.connect(path, timeout=10)
        barrier.wait()
        for i in range(25):
            revs.append(publish(c, [row(f"{sym}{i}")], now=i))
        c.close()

    ts = [threading.Thread(target=work, args=(s,)) for s in "AB"]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(revs) == 50 and len(set(revs)) == 50


def test_published_orders_deterministically_by_rank_score_symbol():
    c = db()
    publish(c, [
        {**row("ZED", rank=1), "score": 80.0},
        {**row("ALP", rank=1), "score": 95.0},
        {**row("BET", rank=1), "score": 95.0},
        {**row("NON", rank=None), "score": 99.0},
        {**row("MID", rank=2), "score": 70.0},
    ], now=10)
    assert [r["symbol"] for r in published(c, "swing")["rows"]] == ["ALP", "BET", "ZED", "MID", "NON"]
