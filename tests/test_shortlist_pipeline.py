import asyncio
import json
import shutil
import socket
from datetime import date, datetime

import pytest

from backend import research_state
from backend import shortlist_brain as brain
from backend import shortlist_features as sf
from backend import shortlist_fixtures as fx
from backend import shortlist_pipeline as sp
from backend import shortlist_store as ss
from backend.core import Store
from backend.lifecycle import IST
from backend.shortlist_config import ShortlistSettings, Window, save_settings
from backend.shortlist_recovery import call, ensure_schema, recover
from backend.shortlist_research import ResearchDispatcher
from backend.shortlist_types import Candidate, Priority
from backend.upstox import MarketSettings, UpstoxMarket

END = date(2026, 12, 4)  # a past Friday
NOW = int(datetime(2026, 12, 11, 12, 0, tzinfo=IST).timestamp())  # Friday, market window
WRITES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP")


class Clock:
    def __init__(self, t=NOW):
        self.t, self.m = t, 1000.0

    def time(self):
        return self.t

    def monotonic(self):
        return self.m


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    real = socket.socket.connect

    def refuse(self, address, *a, **k):
        if address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError("network used")
        return real(self, address, *a, **k)
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    u = fx.make_universe(600, 140, end=END)  # 140 sessions cover the intraday, swing and short-term features
    path = tmp_path_factory.mktemp("tpl") / "t.db"
    store = Store(str(path))
    fx.write_bars(store, u)
    with store.connect() as c:
        c.executemany("INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)",
                      [(k, i["symbol"], i["exchange"], 1, 1, "2026-01-01", END.isoformat()) for k, i in u.instruments.items()])
        c.commit()
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return u, path


SMALL = dict(chunk_size=50, pool_size=60, detail_size=20, ai_size=10)  # keeps each cycle to a few dozen dossiers


def make(tmp_path, template, **settings):
    u, path = template
    shutil.copy(path, tmp_path / "t.db")
    store = Store(str(tmp_path / "t.db"))
    save_settings(store, ShortlistSettings(**{**SMALL, **settings}))
    with store.connect() as c:
        ensure_schema(c)
    return u, store


def pipeline(u, *, clock=None, fetch=None, **kw):
    f = fetch or fx.fixture_fetch(u)
    calls = []

    def begin(store, s):
        calls.append(s.symbols[0])
        return research_state.begin(store, s)
    p = sp.ShortlistPipeline(UpstoxMarket(fetch=f, token_store=fx.FixtureTokenStore()), None, clock=clock or Clock(),
                             dispatcher_factory=lambda s: ResearchDispatcher(s, begin=begin),
                             market_settings=lambda s: MarketSettings(enabled=True), **kw)
    return p, f, calls


def cycle(p, store, trigger="startup"):
    return asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger=trigger), 120))


def quote_calls(f):
    return [p["instrument_key"].split(",") for url, p in f.calls if url.endswith("/v3/market-quote/quotes")]


def add_position(store, symbol, price=100.0):
    with store.connect() as c:
        c.execute("INSERT INTO positions(symbol,quantity,average_price,updated_at) VALUES (?,?,?,?)", (symbol, 1, price, "x"))


def count(store, table):
    with store.connect() as c:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def traced(store):
    statements, real = [], store.connect

    def connect():
        conn = real()
        conn.set_trace_callback(statements.append)
        return conn
    store.connect = connect
    return statements


def writes(statements):
    return [s for s in statements if s.lstrip().upper().startswith(WRITES)]


def run_worker(p, store, seconds):
    async def go():
        shutdown = asyncio.Event()
        task = asyncio.create_task(p.worker(store, shutdown))
        await asyncio.sleep(seconds)
        shutdown.set()
        await asyncio.wait_for(task, 30)
    asyncio.run(go())


# ------------------------------------------------------------------ ordering and streaming

def test_positions_refreshed_first(tmp_path, template):
    u, store = make(tmp_path, template)
    held = ["NSE_EQ|INE000000003", "NSE_EQ|INE000000005"]
    for k in held:
        add_position(store, u.instruments[k]["symbol"])
    p, f, _ = pipeline(u)
    executed, real = [], p.scheduler._exec

    async def spy(item):
        executed.append((item["key"], int(item["priority"])))
        return await real(item)
    p.scheduler._exec = spy
    cycle(p, store)
    assert executed[0][1] == Priority.P0_POSITIONS
    assert set(quote_calls(f)[0]) == set(held)


def test_previous_shortlist_reevaluated_before_scan(tmp_path, template):
    u, store = make(tmp_path, template)
    keys = ["NSE_EQ|INE000000010", "NSE_EQ|INE000000011", "NSE_EQ|INE000000012"]
    call(store, ss.publish, [{"horizon": "swing", "symbol": u.instruments[k]["symbol"], "instrument_key": k, "rank": i + 1,
                              "score": 60.0, "status": "MONITOR", "freshness": "AGING"} for i, k in enumerate(keys)], now=NOW - 86400)
    p, _, _ = pipeline(u)
    cycle(p, store)
    log = list(p.events)
    second_chunk = next(i for i, (kind, d) in enumerate(log) if kind == "chunk" and d["index"] >= 1)
    seeded = {u.instruments[k]["symbol"] for k in keys}
    firsts = [i for i, (kind, d) in enumerate(log) if kind == "dossier" and d["symbol"] in seeded and d["horizon"] == "swing"]
    assert len(firsts) >= 3 and max(firsts[:3]) < second_chunk
    assert all(d["priority"] == Priority.P2_REEVAL for kind, d in log[:second_chunk] if kind == "dossier")


def test_streaming_stage3_before_stage1_finishes(tmp_path, template):
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    cycle(p, store)
    first = next(d for kind, d in p.events if kind == "dossier")
    assert first["stage"] == "STAGE1" and first["remaining"] > 0


def test_rank_drop_preempts_queued_work(tmp_path, template):
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    key = "NSE_EQ|INE000000020"
    sym = u.instruments[key]["symbol"]

    async def go():
        ctx = sp._Cycle("c", "market", frozenset({"stage3", "stage4"}), False, ShortlistSettings(), NOW, {},
                        pool=sp.rank.Pool({h: {"pool": 5, "detail": 2, "ai": 1} for h in sp.HORIZONS}, warmup=0))
        p._dispatcher = ResearchDispatcher(store)
        p._by_key = {key: {"instrument_key": key, "symbol": sym, "isin": key.split("|")[1]}}
        with store.connect() as c:
            p._dispatcher.enqueue(c, type("D", (), {"symbol": sym, "horizon": "swing", "fingerprint": "f"})(),
                                  trigger_key=None, now=NOW)
        p._submit_stage3(store, ctx, Candidate("swing", key, sym, key.split("|")[1], 70.0, {}, None), Priority.P3_PROMOTION)
        fut = ctx.futures[("swing", key)]
        assert p.scheduler.pending()  # queued, not started (the scheduler is not running)
        await p._preempt(store, ctx, [("swing", key)])
        return fut
    fut = asyncio.run(go())
    assert fut.cancelled() and p.scheduler.pending() == []
    assert ("preempted", {"horizon": "swing", "key": key}) in list(p.events)
    with store.connect() as c:
        assert c.execute("SELECT state FROM shortlist_research").fetchone()[0] == "DROPPED"


# ------------------------------------------------------------------ restart and recovery

def test_resume_from_cursor_after_crash(tmp_path, template, monkeypatch):
    u, store = make(tmp_path, template)
    computed, real = [], sf.compute_features

    def spy(conn, keys, **kw):
        computed.append(list(keys))
        return real(conn, keys, **kw)
    monkeypatch.setattr(sf, "compute_features", spy)
    p1, _, _ = pipeline(u)

    async def crash(ctx, index):
        if index == 1:
            raise asyncio.CancelledError
    p1._after_chunk = crash
    with pytest.raises(asyncio.CancelledError):
        cycle(p1, store)
    keys = sorted(u.instruments)
    with store.connect() as c:
        state, cursor = c.execute("SELECT state,cursor FROM shortlist_cycles").fetchone()
    assert state == "INTERRUPTED" and json.loads(cursor)["last_key"] == keys[99]
    first = {k for part in computed for k in part}
    computed.clear()
    recover(store, now=NOW)
    p2, _, _ = pipeline(u)
    cycle(p2, store)
    second = {k for part in computed for k in part}
    assert not second & set(keys[:100])                     # committed chunks are never recomputed
    assert second == set(keys) - first                       # only the keys the crash left behind
    assert ("cycle", {"id": p2.events[0][1]["id"], "resumed": True, "window": "market", "trigger": "startup"}) == p2.events[0]
    assert count(store, "shortlist_cycles") == 1


def test_restart_no_duplicate_research_or_outcomes(tmp_path, template):
    u, store = make(tmp_path, template)
    head = lambda s: sp.default_universe(s)[:200]  # three full cycles: a 200-name slice keeps the restart check fast
    p, _, calls = pipeline(u, universe=head)
    cycle(p, store)
    assert count(store, "shortlist_research") > 0 and count(store, "shortlist_outcomes") > 0 and calls
    counts = []
    for _ in range(2):
        recover(store, now=NOW)
        p, _, _ = pipeline(u, universe=head)
        cycle(p, store)
        counts.append((count(store, "shortlist_research"), count(store, "shortlist_outcomes"), count(store, "research_runs")))
    assert counts[0] == counts[1]
    assert counts[0][2] <= 2  # outstanding proactive jobs stay within the cap


def _seed_research(store, symbol, horizon, *, ref_close, completed_at, fingerprint="old"):
    reports = [{"agent": a, "state": "APPROVE", "objections": []} for a in ("A", "B", "C", "D", "E")]
    outcome = {"symbol": symbol, "horizon": horizon, "fingerprint": fingerprint, "research_id": "r-old", "stage": "COMPLETE",
               "completed_at": completed_at, "reports": reports, "evidence": {"market": {"quote": ref_close}}}
    with store.connect() as c:
        c.execute("INSERT INTO shortlist_research(symbol,horizon,fingerprint,research_id,state,queued_at,completed_at,outcome)"
                  " VALUES (?,?,?,?,?,?,?,?)", (symbol, horizon, fingerprint, "r-old", "DONE", completed_at, completed_at,
                                                json.dumps(outcome)))


def test_reopen_after_move_marks_stale_and_no_hint(tmp_path, template):
    u, store = make(tmp_path, template)
    key = "NSE_EQ|INE000000030"
    sym = u.instruments[key]["symbol"]
    close = u.bars[key][max(u.bars[key])][3]  # what the fixture quote returns as last_price
    call(store, ss.publish, [{"horizon": "intraday", "symbol": sym, "instrument_key": key, "rank": 1, "score": 70.0,
                              "status": "ENGINE_ELIGIBLE", "freshness": "FRESH"}], now=NOW - 86400)
    _seed_research(store, sym, "intraday", ref_close=round(close / 1.03, 2), completed_at=NOW - 86400)  # laptop closed yesterday
    p, _, calls = pipeline(u)
    cycle(p, store)
    seen = [d for kind, d in p.events if kind == "outcome" and d["symbol"] == sym and d["horizon"] == "intraday"]
    assert seen and all(d["freshness"] == "STALE" and d["status"] != "ENGINE_ELIGIBLE" for d in seen)
    with store.connect() as c:
        assert brain.engine_hints(c, now=NOW) == {}
        row = c.execute("SELECT freshness,status FROM shortlist_published WHERE horizon='intraday' AND symbol=?", (sym,)).fetchone()
    assert row is None or (row[0] == "STALE" and row[1] != "ENGINE_ELIGIBLE")
    assert len(set(calls)) <= 2  # any new research only within the outstanding cap


def test_later_verdict_on_same_evidence_supersedes_hint(tmp_path, template):
    u, store = make(tmp_path, template)
    key = "NSE_EQ|INE000000050"
    sym = u.instruments[key]["symbol"]
    with store.connect() as c:
        brain.record_outcome(c, brain.Outcome(sym, "intraday", "ENGINE_ELIGIBLE", [], {}), "fp", now=NOW - 60)
        c.commit()
    p, _, _ = pipeline(u)
    ctx = sp._Cycle("c", "market", frozenset(), False, ShortlistSettings(), NOW, {}, pool=None)
    p._keys, p._by_key = {}, {}
    dossier = type("D", (), {"symbol": sym, "horizon": "intraday", "fingerprint": "fp", "passes": True, "status": "PASS",
                             "blockers": [], "score": 70.0})()
    view = {"status": "COMPLETE", "approvals": 5, "objections": 0, "finding_id": "r:x", "fingerprint": "fp",
            "completed_at": NOW - 86400, "ref_close": 100.0}
    out = p._consolidate(store, ctx, Candidate("intraday", key, sym, "INE000000050", 70.0, {}, None), dossier, view, 103.0, 0)
    assert out.status != "ENGINE_ELIGIBLE"
    with store.connect() as c:
        assert brain.engine_hints(c, now=NOW) == {}
        assert c.execute("SELECT COUNT(*) FROM shortlist_outcomes").fetchone()[0] == 1


def test_research_freshness_drift_and_fingerprint():
    s = ShortlistSettings()
    view = {"ref_close": 100.0, "completed_at": NOW - 60, "fingerprint": "fp"}
    f = lambda **kw: sp.research_freshness(view, **{**dict(fingerprint="fp", horizon="swing", price=101.0, now=NOW,
                                                            triggers_since=0, settings=s), **kw})
    assert f() == "FRESH"
    assert f(price=103.0) == "STALE"            # 3% move beyond the 2.5% drift limit
    assert f(fingerprint="other") == "STALE"    # evidence changed (review C2)
    assert f(triggers_since=1) == "STALE"
    assert f(price=None) == "UNAVAILABLE"
    assert sp.research_freshness(None, fingerprint="fp", horizon="swing", price=1.0, now=NOW, triggers_since=0, settings=s) is None


def test_research_view_contract_from_real_collect(tmp_path):
    store = Store(str(tmp_path / "c.db"))
    d = ResearchDispatcher(store)
    with store.connect() as c:
        d.enqueue(c, type("D", (), {"symbol": "ABC", "horizon": "swing", "fingerprint": "fp"})(), trigger_key=None, now=NOW)
    rid = d.dispatch_ready(window="overnight", cycle_dispatched=0, emergency_stop=False, settings=ShortlistSettings(), now=NOW)[0]
    reports = [{"agent": a, "state": "APPROVE", "objections": []} for a in ("A", "B", "C", "D")]
    reports.append({"agent": "Critical Review", "state": "APPROVE", "objections": ["thin evidence"]})
    with store.connect() as c:
        c.execute("INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)", (rid, "ABC", "K", "A"))
        c.execute("INSERT INTO historical_findings(run_id,symbol,started,completed,state,summary,evidence,reports) "
                  "VALUES(?,?,?,?,?,?,?,?)", (rid, "ABC", NOW - 10, NOW - 5, "COMPLETE", "s",
                                              json.dumps({"market": {"quote": 123.4}}), json.dumps(reports)))
    d.collect(now=NOW)
    with store.connect() as c:
        view = sp.research_view(sp._latest_done(c, "ABC", "swing"))
    assert view["status"] == "COMPLETE" and view["approvals"] == 4 and view["objections"] == 1
    assert view["finding_id"] == f"{rid}:ABC" and view["fingerprint"] == "fp" and view["ref_close"] == 123.4
    assert view["completed_at"] == NOW - 5  # the finding time, not the collect time


# ------------------------------------------------------------------ modes and safety

def test_emergency_stop_only_positions(tmp_path, template):
    u, store = make(tmp_path, template)
    store.set_setting("emergency_stop", "true")
    key = "NSE_EQ|INE000000040"
    add_position(store, u.instruments[key]["symbol"])
    p, f, calls = pipeline(u)
    cycle(p, store)
    assert quote_calls(f) and all(batch == [key] for batch in quote_calls(f))
    assert [url for url, _ in f.calls if "/market-quote/quotes" not in url] == []
    assert calls == [] and count(store, "shortlist_research") == 0 and count(store, "shortlist_dossiers") == 0


def test_disabled_writes_nothing(tmp_path, template):
    u, store = make(tmp_path, template, enabled=False)
    p, f, _ = pipeline(u, poll_s=0.05)
    statements = traced(store)
    run_worker(p, store, 0.4)
    assert any("proactive_shortlisting" in s for s in statements)  # it did loop and read its settings
    assert writes(statements) == [] and f.calls == []
    assert not ss.heartbeat_path(store).exists()


def test_scheduled_only_outside_window_idle(tmp_path, template):
    u, store = make(tmp_path, template, continuous=False, on_demand=False, scheduled=True,
                    windows={"market": Window(start="09:15", end="15:30")})
    night = int(datetime(2026, 12, 11, 22, 0, tzinfo=IST).timestamp())
    p, f, _ = pipeline(u, clock=Clock(night), poll_s=0.05)
    statements = traced(store)
    run_worker(p, store, 0.4)
    assert [s for s in writes(statements)] == [] and f.calls == []
    assert p.status()["pipeline"]["stage"] == "IDLE"


def test_status_shape_matches_routes(tmp_path, template):
    u, store = make(tmp_path, template)
    store.set_setting("emergency_stop", "true")
    p, _, _ = pipeline(u)
    cycle(p, store)
    st = p.status()
    assert st["pipeline"]["emergency_stop"] is True and st["pipeline"]["stage"] == "IDLE"
    assert st["stage1"] == {"universe": 600, "scanned": 600, "remaining": 0}
    assert st["speed"]["samples"] == 12 and st["speed"]["instruments_per_s"] > 0 and st["speed"]["reviews_per_h"] is None
    assert all({"code", "message", "since"} <= set(d) for d in st["delays"])
    assert st["blocked"] == [] and st["next"]["reassessment_at"] > NOW and st["lanes"]


def test_wake_rate_limited(tmp_path, template):
    u, _ = template
    clock = Clock()
    p, _, _ = pipeline(u, clock=clock)
    assert p.wake("mission control") is True
    assert p.wake("mission control") is False
    clock.m += 61
    assert p.wake("mission control") is True


def test_heartbeat_written_and_stopped_at_on_shutdown(tmp_path, template):
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u, poll_s=0.05, universe=lambda s: [])
    run_worker(p, store, 0.5)
    beat = ss.read_heartbeat(ss.heartbeat_path(store))
    assert beat["stopped_at"] == NOW and beat["reason"] == "app_closed" and beat["started_at"] == NOW and beat["pid"]


# ------------------------------------------------------------------ P1-B1: supervision, partial quotes, clock, cursor

def _stub_dossier(sym):
    return type("D", (), {"symbol": sym, "horizon": "intraday", "fingerprint": "fp", "passes": True, "status": "PASS",
                          "blockers": [], "score": 70.0})()


def test_stage1_producer_error_does_not_strand_consumer(tmp_path, template):
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    real, n = p._compute_chunk, []

    def boom(store, part, reference):
        n.append(1)
        if len(n) == 2:
            raise RuntimeError("feature chunk failed")
        return real(store, part, reference)
    p._compute_chunk = boom
    with pytest.raises(RuntimeError, match="feature chunk failed"):
        asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 20))
    st = p.status()
    assert st["pipeline"]["stage"] == "INTERRUPTED" and any(d["code"] == "stage1" for d in st["delays"])
    with store.connect() as c:
        assert c.execute("SELECT state FROM shortlist_cycles").fetchone()[0] == "INTERRUPTED"


def test_stalled_stage_is_interrupted_and_next_cycle_runs(tmp_path, template):
    u, store = make(tmp_path, template)
    clock = Clock()
    p, _, _ = pipeline(u, clock=clock, stall_after_s=0.2)

    async def hang(ctx, index):
        clock.m += 5  # no chunk progress for longer than the threshold
        await asyncio.sleep(3600)
    p._after_chunk = hang
    out = asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 20))
    assert out["ran"] is False and out["reason"] == "stalled"
    st = p.status()
    assert st["pipeline"]["stage"] == "INTERRUPTED" and any(d["code"] == "stalled" for d in st["delays"])
    with store.connect() as c:
        assert c.execute("SELECT state FROM shortlist_cycles").fetchone()[0] == "INTERRUPTED"
    p2, _, _ = pipeline(u)
    recover(store, now=NOW)
    assert cycle(p2, store)["ran"] is True


def test_status_reports_stage_progress_age(tmp_path, template):
    u, store = make(tmp_path, template)
    clock = Clock()
    p, _, _ = pipeline(u, clock=clock)
    assert p.status()["progress"] == {"last_chunk_at": None, "age_s": None}
    seen = []

    async def look(ctx, index):
        clock.m += 7
        seen.append(p.status()["progress"])
    p._after_chunk = look
    cycle(p, store)
    assert seen[0]["last_chunk_at"] == NOW and seen[0]["age_s"] == 7 and seen[1]["age_s"] == 7  # age resets per chunk


def test_cursor_mismatch_restarts_from_zero(tmp_path, template, monkeypatch):
    u, store = make(tmp_path, template)
    computed, real = [], sf.compute_features
    monkeypatch.setattr(sf, "compute_features", lambda conn, keys, **kw: (computed.append(list(keys)), real(conn, keys, **kw))[1])
    p1, _, _ = pipeline(u)

    async def crash(ctx, index):
        if index == 1:
            raise asyncio.CancelledError
    p1._after_chunk = crash
    with pytest.raises(asyncio.CancelledError):
        cycle(p1, store)
    with store.connect() as c:
        cur = json.loads(c.execute("SELECT cursor FROM shortlist_cycles").fetchone()[0])
        assert cur["count"] == 600 and cur["hash"] and cur["reference"]
        cur["hash"] = "stale-universe"
        c.execute("UPDATE shortlist_cycles SET cursor=?", (json.dumps(cur),))
    keys = sorted(u.instruments)
    first = {k for part in computed for k in part}
    computed.clear()
    # Features are cached by chunk, so observe the start through the cursor the new run commits first.
    recover(store, now=NOW)
    p2, _, _ = pipeline(u)
    commits = []
    real_cp = ss.checkpoint_cycle
    monkeypatch.setattr(ss, "checkpoint_cycle", lambda conn, cid, cursor, prog: (commits.append(cursor["index"]), real_cp(conn, cid, cursor, prog))[1])
    cycle(p2, store)
    assert commits[0] == 50 and len(commits) == 12 and first <= set(keys)  # restarted at chunk 0, not after 100


def test_partial_quotes_keep_records_and_mark_failures(tmp_path, template, monkeypatch):
    u, store = make(tmp_path, template)
    store.set_setting("emergency_stop", "true")
    held, lost = "NSE_EQ|INE000000040", "NSE_EQ|INE000000041"
    add_position(store, u.instruments[held]["symbol"])

    class Partial(Exception):
        records = {held: {"price": 101.0, "trade_time": NOW}}
        failed = {lost: "429 exhausted"}

    async def fake(*a, **k):
        raise Partial()
    monkeypatch.setattr(sp.data, "PartialQuoteError", Partial, raising=False)
    monkeypatch.setattr(sp.data, "bulk_quotes", fake)
    p, _, _ = pipeline(u)
    cycle(p, store)
    st = p.status()
    assert st["last_ok"]["positions_at"] == NOW                       # P0 quote kept
    assert st["data"]["quotes_failed"] == {lost: "429 exhausted"}      # explicit, not "no data"
    assert any(d["code"] == "quotes:P0_POSITIONS" for d in st["delays"])


def test_consolidate_uses_clock_now_and_venue_reference(tmp_path, template, monkeypatch):
    u, store = make(tmp_path, template)
    clock = Clock()
    p, _, _ = pipeline(u, clock=clock)
    key = "BSE_EQ|INE000000060"
    sym = "BSE:X"
    seen = {}
    real = brain.consolidate

    def spy(dossier, view, gates, *, freshness, now):
        seen["now"] = now
        return real(dossier, view, gates, freshness=freshness, now=now)
    monkeypatch.setattr(brain, "consolidate", spy)
    monkeypatch.setattr(sp.data, "data_freshness", lambda conn, keys, *, session: seen.update(session=session) or {keys[0]: "FRESH"})
    ctx = sp._Cycle("c", "market", frozenset(), False, ShortlistSettings(), NOW, {"NSE": "2026-12-11", "BSE": "2026-12-04"}, pool=None)
    clock.t = NOW + 500
    p._consolidate(store, ctx, Candidate("intraday", key, sym, "INE000000060", 70.0, {}, None), _stub_dossier(sym), None, 100.0, 0)
    assert seen["now"] == NOW + 500 and seen["session"] == "2026-12-04"   # BSE's own session, not the newest venue's


def test_missing_venue_reference_is_not_fresh(tmp_path, template, monkeypatch):
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    monkeypatch.setattr(sp.data, "data_freshness", lambda conn, keys, *, session: dict.fromkeys(keys, "FRESH"))
    ctx = sp._Cycle("c", "market", frozenset(), False, ShortlistSettings(), NOW, {"NSE": "2026-12-11"}, pool=None)
    out = p._consolidate(store, ctx, Candidate("intraday", "BSE_EQ|INE000000060", "BSE:X", "INE000000060", 70.0, {}, None),
                         _stub_dossier("BSE:X"), None, 100.0, 0)
    assert out.status != "ENGINE_ELIGIBLE"
    with store.connect() as c:
        assert c.execute("SELECT freshness FROM shortlist_published WHERE symbol='BSE:X'").fetchone()[0] == "UNAVAILABLE"


@pytest.mark.parametrize("message,code", [("database is locked", "db_locked"), ("no such table: x", "db_missing_table"),
                                          ("database disk image is malformed", "db_corrupt")])
def test_gate_db_error_surfaces_delay_and_stays_fail_closed(tmp_path, template, monkeypatch, message, code):
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)

    def broken(*a, **k):
        raise sp.sqlite3.OperationalError(message)
    monkeypatch.setattr(brain, "read_gates", broken)
    ctx = sp._Cycle("c", "market", frozenset(), False, ShortlistSettings(), NOW, {}, pool=None)
    out = p._consolidate(store, ctx, Candidate("intraday", "NSE_EQ|INE000000070", "X", "INE000000070", 70.0, {}, None),
                         _stub_dossier("X"), None, 100.0, 0)
    assert out.status != "ENGINE_ELIGIBLE"
    assert any(d["code"] == code for d in p.status()["delays"])


def test_resident_snapshot_matches_the_cycle_pool(tmp_path, template):
    """The resident generation published after Stage 1 equals the streaming pool the same cycle persisted."""
    from backend import shortlist_rank as rank
    from backend.shortlist_config import quotas
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    assert p.resident.current() is None
    cycle(p, store)
    snap = p.resident.current()
    with store.connect() as c:
        pool = rank.load_pool(c, quotas(ShortlistSettings(**SMALL), "market"))
    assert snap.generation == 1 and snap.listings == 600
    for h in ("intraday", "swing", "short_term", "long_term", "multibagger"):
        assert [(x.instrument_key, x.score) for x in snap.horizons[h]] == [(x.instrument_key, x.score) for x in pool.ranked(h)]
    assert any(snap.horizons[h] for h in snap.horizons)
    assert p.status()["resident"]["generation"] == 1


def _fill_queue_then(p, clock, action):
    """Hold the consumer after its first chunk until the producer is blocked on a full Stage-1 queue, then act."""
    real, computed = p._compute_chunk, []

    def counted(store, part, reference):
        computed.append(1)
        return real(store, part, reference)
    p._compute_chunk = counted

    async def hold(ctx, index):
        while len(computed) < sp.QUEUE_SIZE + 2:  # 1 consumed + 8 queued + 1 waiting on put
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        action()
        await asyncio.sleep(3600)
    p._after_chunk = hold


def test_stall_cancel_with_full_queue_finishes_promptly(tmp_path, template):
    """C1: the producer must not block on put(None) once cancelled with the queue full."""
    u, store = make(tmp_path, template)
    clock = Clock()
    p, _, _ = pipeline(u, clock=clock, stall_after_s=0.2)

    def stall():
        clock.m += 5
    _fill_queue_then(p, clock, stall)
    out = asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 30))
    assert out["ran"] is False and out["reason"] == "stalled"


def test_consumer_error_with_full_queue_does_not_hang(tmp_path, template):
    u, store = make(tmp_path, template)
    clock = Clock()
    p, _, _ = pipeline(u, clock=clock)

    def boom():
        raise RuntimeError("stage 2 failed")
    _fill_queue_then(p, clock, boom)
    with pytest.raises(RuntimeError, match="stage 2 failed"):
        asyncio.run(asyncio.wait_for(p.run_cycle(store, trigger="startup"), 30))
    assert p.status()["pipeline"]["stage"] == "INTERRUPTED"


def test_gap_recovery_progress_is_not_a_stall(tmp_path, template):
    """I3: a long recovery whose candle ranges keep completing is progress; only a silent one is a stall."""
    u, store = make(tmp_path, template)
    for k in ("NSE_EQ|INE000000003", "NSE_EQ|INE000000005", "NSE_EQ|INE000000007"):
        add_position(store, u.instruments[k]["symbol"])
    clock = Clock()
    p, _, _ = pipeline(u, clock=clock, stall_after_s=0.5)
    real, calls = p.market.candles, []

    def slow(*a, **k):
        calls.append(1)
        clock.m += 0.4  # each range takes 0.4 s of the 0.5 s allowance; together they exceed it
        return real(*a, **k)
    p.market.candles = slow
    out = cycle(p, store)
    assert out["ran"] is True and len(calls) >= 3


def test_data_summary_merges_db_features_when_ctx_partial(tmp_path, template):
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    k_fresh, k_stale1, k_stale2, k_empty = list(u.instruments)[:4]
    p._by_key = {k: u.instruments[k] for k in (k_fresh, k_stale1, k_stale2, k_empty)}
    with store.connect() as conn:
        sf.init(conn)
        sf.save_features(conn, [
            sf.FeatureRow(k_fresh, "FRESH", "2026-12-21", 50, "TEST", {}, None, "h1"),
            sf.FeatureRow(k_stale1, "STALE1", "2026-12-21", 50, "TEST", {}, None, "h2"),
            sf.FeatureRow(k_stale2, "STALE2", "2026-12-18", 50, "TEST", {}, None, "h3"),
            sf.FeatureRow(k_empty, "EMPTY", "", 0, "", {}, "No bars available", "h4"),
        ])
        conn.commit()
    ctx = sp._Cycle("c", "overnight", frozenset(), False, ShortlistSettings(), NOW, {}, pool=None)
    ctx.features = {k_fresh: sf.FeatureRow(k_fresh, "FRESH", "2026-12-24", 51, "TEST", {}, None, "h1-new")}
    summary = p._build_data_summary(store, ctx)
    bars = summary["bars"]
    assert bars["reference_imported"] is False
    assert bars["latest_session"] == "2026-12-24"
    assert (bars["total"], bars["processed"], bars["fresh"], bars["stale"], bars["missing"], bars["unavailable"]) == (4, 4, 1, 2, 1, 1)
    assert list(ctx.features.keys()) == [k_fresh]


def test_consolidate_ranks_from_pool_candidate_score(tmp_path, template):
    from backend.shortlist_rank import Pool
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    pool = Pool({"intraday": {"pool": 5, "detail": 5, "ai": 2}}, warmup=0)
    k1, k2 = "NSE_EQ|INE000000080", "NSE_EQ|INE000000081"
    c1 = Candidate("intraday", k1, "ONE", "INE000000080", 99.0, {}, None)
    c2 = Candidate("intraday", k2, "TWO", "INE000000081", 95.0, {}, None)
    pool.offer(c1)
    pool.offer(c2)
    ctx = sp._Cycle("c", "market", frozenset(), False, ShortlistSettings(), NOW, {"NSE": "2026-12-04"}, pool=pool)
    # Even if dossier.score is inflated to 100.0 (e.g. stale pool generation), ranks stay unique (1 and 2).
    d1 = _stub_dossier("ONE"); d1.score = 100.0
    d2 = _stub_dossier("TWO"); d2.score = 100.0
    p._consolidate(store, ctx, c1, d1, None, 100.0, 0)
    p._consolidate(store, ctx, c2, d2, None, 100.0, 0)
    with store.connect() as c:
        rows = ss.published(c, "intraday")["rows"]
    assert [(r["symbol"], r["rank"]) for r in rows] == [("ONE", 1), ("TWO", 2)]


def test_gap_recovery_marks_deferred_when_no_broad_fetch_but_respects_estop(tmp_path, template):
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    with store.connect() as c:
        ensure_schema(c)
        ss.record_gap(c, from_at=NOW - 60, to_at=NOW - 10, kind="UNEXPECTED_STOP")
    # Under Emergency Stop: gap remains unrecovered.
    ctx_stop = sp._Cycle("c1", "overnight", frozenset({"positions"}), True, ShortlistSettings(), NOW, {}, pool=None)
    asyncio.run(p._gap_recovery(store, ctx_stop, "startup"))
    with store.connect() as c:
        assert c.execute("SELECT recovered_at FROM shortlist_gaps").fetchone()[0] is None
    # Clean overnight startup (no broad_fetch, no estop): gap recorded as recovered with deferred_network metadata.
    ctx_ok = sp._Cycle("c2", "overnight", frozenset({"positions", "stage1", "stage3", "stage4"}), False,
                       ShortlistSettings(), NOW, {}, pool=None)
    asyncio.run(p._gap_recovery(store, ctx_ok, "startup"))
    with store.connect() as c:
        rec_at, rec_json = c.execute("SELECT recovered_at, recovery FROM shortlist_gaps").fetchone()
    assert rec_at == NOW
    rec = json.loads(rec_json)
    assert rec["deferred_network"] is True and rec["reason"] == "no_broad_fetch_in_window"


def test_consolidate_labels_stage3_vs_stage4_without_weakening_incomplete(tmp_path, template):
    from backend.shortlist_rank import Pool
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    pool = Pool({"intraday": {"pool": 5, "detail": 2, "ai": 1}}, warmup=0)
    c_ai = Candidate("intraday", "NSE_EQ|INE000000090", "AIQ", "INE000000090", 95.0, {}, None)
    c_d3 = Candidate("intraday", "NSE_EQ|INE000000091", "D3O", "INE000000091", 90.0, {}, None)
    pool.offer(c_ai)
    pool.offer(c_d3)
    pool.members["intraday"]["detail"].update({"INE000000090", "INE000000091"})
    pool.members["intraday"]["ai"].add("INE000000090")
    ctx = sp._Cycle("c", "market", frozenset(), False, ShortlistSettings(), NOW, {"NSE": "2026-12-04"}, pool=pool)
    out_ai = p._consolidate(store, ctx, c_ai, _stub_dossier("AIQ"), None, 100.0, 0)
    out_d3 = p._consolidate(store, ctx, c_d3, _stub_dossier("D3O"), None, 100.0, 0)
    # Fail-closed outcome stays INCOMPLETE with exact brain reason.
    assert out_ai.status == out_d3.status == "INCOMPLETE"
    assert out_ai.reasons == out_d3.reasons == ["no investor gate verdict on record"]
    with store.connect() as c:
        by_sym = {r["symbol"]: r["reasons"] for r in ss.published(c, "intraday")["rows"]}
    assert "awaiting AI research dispatch" in by_sym["AIQ"]
    assert "stage 3 detail only: not selected for AI research yet" in by_sym["D3O"]


def test_open_drops_ineligible_and_zero_quota_pool_rows(tmp_path, template):
    from backend.shortlist_rank import Pool, persist_pool
    u, store = make(tmp_path, template)
    p, _, _ = pipeline(u)
    with store.connect() as c:
        ensure_schema(c)
        pool = Pool({"swing": {"pool": 5, "detail": 5, "ai": 2}, "short_term": {"pool": 5, "detail": 5, "ai": 2}}, warmup=0)
        pool.offer(Candidate("swing", "NSE_EQ|INE000000001", "SWG", "INE000000001", 80.0, {}, None))
        pool.offer(Candidate("short_term", "NSE_EQ|INE_INELIG", "AERONEU", "INE_INELIG", 85.0, {}, None))
        pool.offer(Candidate("short_term", "NSE_EQ|INE000000002", "KEEP", "INE000000002", 75.0, {}, None))
        persist_pool(c, pool, now=NOW)
    # Weekend window has swing quota == 0.0; INE_INELIG is not in universe.
    ctx = p._open(store, ShortlistSettings(), "weekend_holiday", frozenset({"positions", "stage1", "stage3", "stage4"}), False, "startup", NOW)
    assert ctx.pool.items["swing"] == {}
    assert set(ctx.pool.items["short_term"].keys()) == {"INE000000002"}
