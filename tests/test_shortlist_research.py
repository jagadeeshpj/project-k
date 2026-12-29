import json
import time
from datetime import datetime
from types import SimpleNamespace

from backend import research_state
from backend.core import Store
from backend.lifecycle import IST
from backend.shortlist_config import ShortlistSettings
from backend.shortlist_research import ResearchDispatcher, research_settings

NOW = int(time.time())


def setup(tmp_path):
    calls = []

    def begin(store, s):
        calls.append(s.symbols[0])
        return research_state.begin(store, s)

    store = Store(str(tmp_path / "t.db"))
    return store, ResearchDispatcher(store, begin=begin), calls


def dossier(sym, fp="f1", h="swing"):
    return SimpleNamespace(symbol=sym, horizon=h, fingerprint=fp)


def enqueue(store, d, syms, **kw):
    with store.connect() as c:
        return [d.enqueue(c, dossier(s, **kw), trigger_key=None, now=NOW) for s in syms]


def go(d, **kw):
    a = dict(window="market", cycle_dispatched=0, emergency_stop=False, settings=ShortlistSettings(), now=NOW)
    return d.dispatch_ready(**{**a, **kw})


def runs(store):
    with store.connect() as c:
        return c.execute("SELECT COUNT(*) FROM research_runs").fetchone()[0]


def test_outstanding_cap_2(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, list("ABCDE"))
    assert len(go(d)) == 2
    assert go(d) == []


def test_market_cycle_cap_10(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    assert go(d, cycle_dispatched=10) == []
    assert len(go(d, cycle_dispatched=9)) == 1


def test_daily_cap_from_research_ai_requests(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A", "B"])
    rid = go(d, settings=ShortlistSettings(outstanding_ai_jobs=1))[0]
    day = datetime.fromtimestamp(NOW, IST).strftime("%Y-%m-%d")
    with store.connect() as c:
        c.execute("""INSERT INTO research_ai_requests(id,session_id,agent,symbol,provider,day,state,input_tokens,output_tokens,
                     reserved_microusd,estimated_microusd,started) VALUES('r1',?,'a','A','p',?,'COMPLETED',5,7,0,0,1)""", (rid, day))
        assert d.usage_today(c, now=NOW) == {"calls": 1, "input_tokens": 5, "output_tokens": 7, "usd": 0.0}
        research_state.finish(c, rid, "STOPPED", NOW, "x")
    assert go(d, settings=ShortlistSettings(ai_daily_calls=1)) == []
    assert len(go(d)) == 1


def test_dedup_same_fingerprint(tmp_path):
    store, d, _ = setup(tmp_path)
    assert enqueue(store, d, ["A"])[0] is not None
    assert enqueue(store, d, ["A"]) == [None]
    assert enqueue(store, d, ["A"], fp="f2")[0] is not None


def test_begin_returns_existing_job_no_duplicate_runs(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    rid = go(d)[0]
    n = runs(store)
    enqueue(store, d, ["A"], h="long_term")  # different key, same symbol, same settings
    assert go(d, settings=ShortlistSettings(outstanding_ai_jobs=1)) == [] and runs(store) == n  # joins: no slot, no run
    with store.connect() as c:
        assert d.latest(c, "A", "long_term")["research_id"] == rid and d._outstanding(c) == 1


def test_siblings_share_one_slot_and_larger_groups_go_first(tmp_path):
    store, d, calls = setup(tmp_path)
    enqueue(store, d, ["B"])
    for h in ("swing", "long_term", "multibagger"):
        enqueue(store, d, ["A"], h=h)
    enqueue(store, d, ["C"])
    assert len(go(d, settings=ShortlistSettings(outstanding_ai_jobs=1))) == 1
    assert set(calls) == {"A"} and runs(store) == 1  # A's three horizons ran as one job, B and C wait
    with store.connect() as c:
        states = [r[0] for r in c.execute("SELECT state FROM shortlist_research WHERE symbol='A'")]
        assert states == ["DISPATCHED"] * 3 and d._outstanding(c) == 1


def test_resume_interrupted_same_id(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    rid = go(d)[0]
    research_state.recover_research(store)
    assert d.resume_interrupted(emergency_stop=False, window="market", cycle_dispatched=0,
                                settings=ShortlistSettings(), now=NOW) == [rid]


def test_collect_maps_findings(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    rid = go(d)[0]
    assert d.collect(now=NOW) == []
    with store.connect() as c:
        c.execute("INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)", (rid, "A", "K", "A"))
        c.execute("INSERT INTO historical_findings(run_id,symbol,started,completed,state,summary,evidence,reports) VALUES(?,?,?,?,?,?,?,?)",
                  (rid, "A", 1, 2, "COMPLETE", "s", "{}", json.dumps([{"state": "APPROVE"}] * 5)))
    out = d.collect(now=NOW)
    assert out[0]["status"] == "COMPLETE" and out[0]["approvals"] == 5
    with store.connect() as c:
        assert d.latest(c, "A", "swing")["state"] == "DONE"
        assert d.drop(c, "A", "swing", "x") == 0


def test_emergency_stop_dispatches_nothing(tmp_path):
    store, d, calls = setup(tmp_path)
    enqueue(store, d, ["A"])
    assert go(d, emergency_stop=True) == [] and calls == [] and runs(store) == 0


def test_drop_queued(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    with store.connect() as c:
        assert d.drop(c, "A", "swing", "blocked") == 1
    assert go(d) == []


def test_settings_are_free_only():
    s = research_settings("ABC")
    assert s.ai_paid_usd == 0 and s.mode == "individual" and s.ai_daily_usd == 0 and s.ai_monthly_usd == 0


# --- review fixes (C1, C3, I3-I7) ---
from backend import shortlist_brain as brain  # noqa: E402


def finding(store, rid, sym, reports, evidence=None, state="COMPLETE", completed=NOW - 60):
    with store.connect() as c:
        c.execute("INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES(?,?,?,?)", (rid, sym, "K", sym))
        c.execute("INSERT INTO historical_findings(run_id,symbol,started,completed,state,summary,evidence,reports) VALUES(?,?,?,?,?,?,?,?)",
                  (rid, sym, 1, completed, state, "s", json.dumps(evidence or {}), json.dumps(reports)))


AGENTS = ["Market", "Fundamental", "News", "Risk", "Critical Review"]


def test_collect_contract_counts_approve_verdicts_not_finished_reports(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    rid = go(d)[0]
    reports = [{"agent": a, "state": "APPROVE", "objections": []} for a in AGENTS]
    reports[0]["state"] = "REJECT"                       # finished, but not an approval
    reports[1]["objections"] = ["thin data"]             # approve with an objection does not count
    finding(store, rid, "A", reports, {"market": {"quote": 101.5}, "investor_gate": {"verdict": "HOLD"}})
    out = d.collect(now=NOW)[0]
    assert set(out) == {"symbol", "horizon", "research_id", "finding_id", "status", "approvals", "objections",
                        "fingerprint", "completed_at", "ref_close", "summary"}
    # Critical Review loses its support when the gate is not PASS (research.py rule)
    assert out["status"] == "COMPLETE" and out["approvals"] == 2 and out["objections"] == 1
    assert out["finding_id"] == f"{rid}:A" and out["completed_at"] == NOW - 60 and out["ref_close"] == 101.5
    assert out["fingerprint"] == "f1"


def test_contract_feeds_brain(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    rid = go(d)[0]
    finding(store, rid, "A", [{"agent": a, "state": "APPROVE", "objections": []} for a in AGENTS],
            {"market": {"quote": 100.0}, "investor_gate": {"verdict": "PASS"}})
    out = d.collect(now=NOW)[0]
    dos = SimpleNamespace(symbol="A", horizon="swing", fingerprint="f1", passes=True, status="PASS", blockers=[])
    g = brain.GateReads(verdicts=[{"id": 1, "symbol": "NSE:A", "verdict": "PASS", "expires_at": NOW + 100}], news_checked=True)
    o = brain.consolidate(dos, out, g, freshness="FRESH", now=NOW)
    assert o.status == "ALERT" and o.evidence["finding_id"] == f"{rid}:A"
    dos.fingerprint = "f2"
    assert brain.consolidate(dos, out, g, freshness="FRESH", now=NOW).status == "MONITOR"


def test_resume_respects_estop_and_caps(tmp_path):
    store, d, calls = setup(tmp_path)
    enqueue(store, d, ["A", "B", "C"])
    rids = go(d)
    research_state.recover_research(store)
    n = len(calls)
    assert d.resume_interrupted(emergency_stop=True, window="market", cycle_dispatched=0,
                                settings=ShortlistSettings(), now=NOW) == [] and len(calls) == n
    assert d.resume_interrupted(emergency_stop=False, window="market", cycle_dispatched=10,
                                settings=ShortlistSettings(), now=NOW) == []
    assert d.resume_interrupted(emergency_stop=False, window="market", cycle_dispatched=0,
                                settings=ShortlistSettings(ai_daily_calls=40), now=NOW) == []  # under the reserves
    assert d.resume_interrupted(emergency_stop=False, window="market", cycle_dispatched=0,
                                settings=ShortlistSettings(), now=NOW) == rids[:min(len(rids), research_state.MAX_CONCURRENT_INDIVIDUAL)]


def test_daily_cap_counts_outstanding_jobs_and_reserves(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A", "B"])
    # 45 reserved (Buddy/positions/risk) + 10 for one in-flight job: 64 leaves room for only one job
    assert len(go(d, settings=ShortlistSettings(ai_daily_calls=64))) == 1
    assert go(d, settings=ShortlistSettings(ai_daily_calls=64)) == []
    # material-risk work may use the position/risk reserve, never the Buddy reserve
    with store.connect() as c:
        d.enqueue(c, dossier("C"), trigger_key="risk:C:h", now=NOW)
    assert len(go(d, settings=ShortlistSettings(ai_daily_calls=64, outstanding_ai_jobs=2))) == 1


def test_drop_never_releases_a_running_job(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, list("ABC"))
    go(d)
    with store.connect() as c:
        assert d.drop(c, "A", "swing", "rank") == 0
    assert go(d) == []


def test_concurrent_dispatch_cannot_exceed_outstanding(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    inner = []

    def begin(st, s):
        if not inner:
            inner.append(d.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False,
                                          settings=ShortlistSettings(), now=NOW))
        return research_state.begin(st, s)

    d = ResearchDispatcher(store, begin=begin)
    enqueue(store, d, list("ABCD"))
    outer = go(d)
    assert len(outer) + len(inner[0]) == 2


def test_invalid_symbol_fails_row_queue_continues(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["???", "B"])
    assert len(go(d)) == 1
    with store.connect() as c:
        assert d.latest(c, "???", "swing")["state"] == "FAILED"


def test_requeue_after_drop_fail_or_expiry(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    with store.connect() as c:
        d.drop(c, "A", "swing", "x")
    assert enqueue(store, d, ["A"])[0] is not None
    rid = go(d)[0]
    finding(store, rid, "A", [], state="COMPLETE", completed=NOW - 4000)
    d.collect(now=NOW)
    with store.connect() as c:
        assert d.enqueue(c, dossier("A"), trigger_key=None, now=NOW, ttl_s=86400) is None  # still fresh
        assert d.enqueue(c, dossier("A"), trigger_key=None, now=NOW, ttl_s=1800) is not None  # expired


def test_new_symbols_before_refreshes(tmp_path):
    store, d, calls = setup(tmp_path)
    enqueue(store, d, ["A"])
    with store.connect() as c:
        c.execute("UPDATE shortlist_research SET state='DONE',completed_at=1")
    enqueue(store, d, ["A"], fp="f2")  # refresh of a finished symbol, queued first
    enqueue(store, d, ["B"])
    go(d, settings=ShortlistSettings(outstanding_ai_jobs=1))
    assert calls == ["B"]


def test_joined_rows_spend_no_extra_budget_and_estop_blocks_joining(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    one_job = ShortlistSettings(ai_daily_calls=60, outstanding_ai_jobs=2)  # 60 - 45 held = room for exactly one job
    assert len(go(d, settings=one_job)) == 1
    enqueue(store, d, ["A"], h="long_term")
    enqueue(store, d, ["B"])
    assert go(d, settings=one_job, emergency_stop=True) == []  # Emergency Stop: nothing joins, nothing starts
    assert go(d, settings=one_job) == []  # B has no budget; A's sibling joins the open job for free
    with store.connect() as c:
        st = {(r[0], r[1]): r[2] for r in c.execute("SELECT symbol,horizon,state FROM shortlist_research")}
        assert st[("A", "long_term")] == "DISPATCHED" and st[("B", "swing")] == "QUEUED" and d._outstanding(c) == 1


def spend(store, rid, n, day, sym="A"):
    with store.connect() as c:
        for k in range(n):
            c.execute("""INSERT INTO research_ai_requests(id,session_id,agent,symbol,provider,day,state,input_tokens,output_tokens,
                         reserved_microusd,estimated_microusd,started) VALUES(?,?,'a',?,'p',?,'COMPLETED',1,1,0,0,1)""",
                      (f"{rid}-{day}-{k}", rid, sym, day))


def test_requeue_keeps_spent_calls_counted(tmp_path):  # C23
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    rid = go(d)[0]
    spend(store, rid, 5, datetime.fromtimestamp(NOW, IST).strftime("%Y-%m-%d"))
    finding(store, rid, "A", [], state="COMPLETE", completed=NOW - 4000)
    d.collect(now=NOW)
    with store.connect() as c:
        assert d.enqueue(c, dossier("A"), trigger_key=None, now=NOW, ttl_s=1800) is not None  # research_id cleared
        assert c.execute("SELECT research_id FROM shortlist_research").fetchone()[0] is None
        assert d.usage_today(c, now=NOW)["calls"] == 5
        assert d.usage_today(c, now=NOW)["input_tokens"] == 5


def test_sibling_horizons_sharing_a_run_count_once(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    enqueue(store, d, ["A"], h="long_term")
    started = go(d)
    assert len(started) == 1
    spend(store, started[0], 3, datetime.fromtimestamp(NOW, IST).strftime("%Y-%m-%d"))
    with store.connect() as c:
        assert d.usage_today(c, now=NOW)["calls"] == 3


def test_usage_day_boundary_is_ist(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    rid = go(d)[0]
    before = int(datetime(2026, 3, 10, 23, 59, tzinfo=IST).timestamp())
    after = int(datetime(2026, 3, 11, 0, 1, tzinfo=IST).timestamp())
    spend(store, rid, 2, "2026-03-10")
    spend(store, rid, 4, "2026-03-11")
    with store.connect() as c:
        assert d.usage_today(c, now=before)["calls"] == 2
        assert d.usage_today(c, now=after)["calls"] == 4


def test_runs_table_is_additive_and_idempotent(tmp_path):
    store, d, _ = setup(tmp_path)
    enqueue(store, d, ["A"])
    rid = go(d)[0]
    ResearchDispatcher(store)  # re-open: CREATE IF NOT EXISTS, no error, no row loss
    with store.connect() as c:
        assert c.execute("SELECT research_id FROM shortlist_research_runs").fetchall()[0][0] == rid
        assert c.execute("SELECT COUNT(*) FROM shortlist_research_runs").fetchone()[0] == 1


def test_claim_drops_ineligible_non_held_catalog_symbol(tmp_path):
    store, d, _ = setup(tmp_path)
    with store.connect() as c:
        c.execute(
            "INSERT INTO discovery_catalog(instrument_key,symbol,exchange,eligible,active,first_seen,last_seen) "
            "VALUES('NSE_EQ|INE_BAD','AERONEU','NSE',0,1,'2026-01-01','2026-12-24')"
        )
        c.execute(
            "INSERT INTO discovery_catalog(instrument_key,symbol,exchange,eligible,active,first_seen,last_seen) "
            "VALUES('NSE_EQ|INE_OK','GOODCO','NSE',1,1,'2026-01-01','2026-12-24')"
        )
        c.commit()
    enqueue(store, d, ["AERONEU", "GOODCO"])
    go(d)
    with store.connect() as c:
        rows = {r[0]: (r[1], r[2]) for r in c.execute("SELECT symbol,state,outcome FROM shortlist_research")}
    assert rows["AERONEU"][0] == "DROPPED" and "ineligible_in_catalog" in rows["AERONEU"][1]
    assert rows["GOODCO"][0] == "DISPATCHED"
