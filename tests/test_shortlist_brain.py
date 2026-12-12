import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import shortlist_brain as b
from backend.shortlist_types import HORIZONS

NOW = 1_000_000
OK = {"status": "COMPLETE", "approvals": 5, "objections": 0, "finding_id": "f1", "fingerprint": "fp"}
PASS = {"id": 1, "symbol": "NSE:X", "verdict": "PASS", "expires_at": NOW + 100}


def dos(horizon="intraday", passes=True, status="PASSED", blockers=()):
    return SimpleNamespace(symbol="X", horizon=horizon, passes=passes, status=status, blockers=list(blockers), fingerprint="fp")


def gates(**kw):
    base = dict(verdicts=[PASS], session={"state": "ACTIVE"}, entry_cutoff=NOW + 500, paper_mode=True, news_checked=True,
                authorized=frozenset(HORIZONS))
    return b.GateReads(**{**base, **kw})


CASES = [
    ("4of5", dos(), {**OK, "approvals": 4}, gates(), "FRESH", "MONITOR"),
    ("objection", dos(), {**OK, "objections": 1}, gates(), "FRESH", "MONITOR"),
    ("other venue hold", dos(), OK, gates(verdicts=[PASS, {**PASS, "id": 2, "symbol": "BSE:X", "verdict": "HOLD"}]), "FRESH", "BLOCKED"),
    ("expired pass", dos(), OK, gates(verdicts=[{**PASS, "expires_at": NOW - 1}]), "FRESH", "BLOCKED"),
    ("estop", dos(), OK, gates(emergency_stop=True), "FRESH", "BLOCKED"),
    ("intel hold", dos(), OK, gates(intel_hold=True), "FRESH", "BLOCKED"),
    ("news block", dos(), OK, gates(news_block={"x": 1}), "FRESH", "BLOCKED"),
    ("no session", dos(), OK, gates(session=None), "FRESH", "ALERT"),
    ("past cutoff", dos(), OK, gates(entry_cutoff=NOW - 1), "FRESH", "ALERT"),
    ("not paper", dos(), OK, gates(paper_mode=False), "FRESH", "ALERT"),
    ("eligible", dos(), OK, gates(), "AGING", "ENGINE_ELIGIBLE"),
    ("swing eligible when authorized", dos("swing"), OK, gates(), "FRESH", "ENGINE_ELIGIBLE"),
    ("strategy unauthorized", dos("swing"), OK, gates(authorized=frozenset({"intraday"})), "FRESH", "ALERT"),
    ("nothing authorized", dos(), OK, gates(authorized=frozenset()), "FRESH", "ALERT"),
    ("stale", dos(), OK, gates(), "STALE", "MONITOR"),
    ("no research", dos(), None, gates(), "FRESH", "MONITOR"),
    ("dossier incomplete", dos(passes=False, status="INCOMPLETE"), OK, gates(), "FRESH", "INCOMPLETE"),
    ("dossier blocked", dos(passes=False, status="BLOCKED"), OK, gates(), "FRESH", "BLOCKED"),
    ("no verdicts", dos(), OK, gates(verdicts=[]), "FRESH", "INCOMPLETE"),
    ("evidence changed (C2)", dos(), {**OK, "fingerprint": "older"}, gates(), "FRESH", "MONITOR"),
    ("fingerprint missing (C2)", dos(), {k: v for k, v in OK.items() if k != "fingerprint"}, gates(), "FRESH", "MONITOR"),
    ("news unchecked (I8)", dos(), OK, gates(news_checked=False), "FRESH", "MONITOR"),
    ("news unchecked swing (I8)", dos("swing"), OK, gates(news_checked=False), "FRESH", "MONITOR"),
]


@pytest.mark.parametrize("d,r,g,f,want", [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_consolidate_table(d, r, g, f, want):
    assert b.consolidate(d, r, g, freshness=f, now=NOW).status == want


def test_issuer_wide_gate_hold_blocks():
    o = b.consolidate(dos(), OK, gates(verdicts=[PASS, {**PASS, "symbol": "BSE:X", "verdict": "HOLD"}]), freshness="FRESH", now=NOW)
    assert o.status == "BLOCKED" and "BSE:X" in o.reasons[0]


def test_estop_and_stale_reasons():
    assert b.consolidate(dos(), OK, gates(emergency_stop=True), freshness="FRESH", now=NOW).reasons == ["Emergency Stop"]
    assert b.consolidate(dos(), OK, gates(), freshness="STALE", now=NOW).reasons == ["research stale"]


def db():
    c = sqlite3.connect(":memory:")
    c.executescript(b.SCHEMA)
    return c


def test_record_outcome_idempotent():
    c = db()
    o = b.Outcome("X", "intraday", "ALERT", ["r"], {})
    assert b.record_outcome(c, o, "fp", now=1) is True
    assert b.record_outcome(c, o, "fp", now=2) is False


def test_record_outcome_upserts_later_verdict_on_same_evidence():
    c = db()
    assert b.record_outcome(c, b.Outcome("X", "intraday", "ENGINE_ELIGIBLE", [], {}), "fp", now=NOW - 60) is True
    assert b.engine_hints(c, now=NOW) == {"X": "intraday"}
    assert b.record_outcome(c, b.Outcome("X", "intraday", "BLOCKED", ["news risk block"], {}), "fp", now=NOW - 30) is True
    assert b.engine_hints(c, now=NOW) == {}
    rows = c.execute("SELECT status, decided_at, reasons FROM shortlist_outcomes").fetchall()
    assert rows == [("BLOCKED", NOW - 30, '["news risk block"]')]


def test_no_execution_path():
    src = Path(b.__file__).read_text(encoding="utf-8")
    for bad in ("execute(", "commit_paper", "INSERT INTO orders", "INSERT INTO decisions"):
        assert bad not in src.replace("conn.execute(", "").replace("c.execute(", ""), bad


def test_engine_hints_fresh_only_every_horizon():
    c = db()
    E = lambda s, h, st: b.Outcome(s, h, st, [], {})
    b.record_outcome(c, E("OLD", "intraday", "ENGINE_ELIGIBLE"), "a", now=NOW - 5000)
    b.record_outcome(c, E("A", "intraday", "ENGINE_ELIGIBLE"), "a", now=NOW - 100)
    b.record_outcome(c, E("B", "intraday", "ENGINE_ELIGIBLE"), "a", now=NOW - 10)
    b.record_outcome(c, E("S", "swing", "ENGINE_ELIGIBLE"), "a", now=NOW - 10)
    b.record_outcome(c, E("C", "intraday", "ENGINE_ELIGIBLE"), "a", now=NOW - 50)
    b.record_outcome(c, E("C", "intraday", "BLOCKED"), "b", now=NOW - 5)  # later block supersedes
    assert b.engine_hints(c, now=NOW) == {"B": "intraday", "S": "swing", "A": "intraday"}


def test_read_gates_issuer_wide_and_estop(tmp_path):
    from backend import intelligence, investor_gate
    from backend.core import Store
    store = Store(str(tmp_path / "s.db"))
    store.set_setting("emergency_stop", "true")
    with store.connect() as c:
        c.executescript(intelligence.SCHEMA)
        res = {"data_state": "FRESH", "reasons": [], "flags": []}
        for sym, verdict in (("NSE:X", "PASS"), ("BSE:X", "HOLD")):
            investor_gate.record_verdict(c, symbol=sym, issuer="INE1", result={**res, "verdict": verdict},
                                         original_reviews={}, forced=None, threshold_days=135, now=NOW)
        g = b.read_gates(c, store, "NSE:X", "INE1", now=NOW, news_block=lambda s, i: None)
    assert {v["symbol"] for v in g.verdicts} == {"NSE:X", "BSE:X"} and g.emergency_stop and g.session is None
    assert b.consolidate(dos(), OK, g, freshness="FRESH", now=NOW).status == "BLOCKED"


def test_unwired_news_is_unknown_never_clear():
    import inspect
    assert inspect.signature(b.read_gates).parameters["news_block"].default is inspect.Parameter.empty
    assert b.GateReads().news_checked is False
    o = b.consolidate(dos(), OK, gates(news_checked=False), freshness="FRESH", now=NOW)
    assert o.reasons == ["news risk unchecked"]


def test_read_gates_news_none_callable_is_unchecked(tmp_path):
    from backend import intelligence
    from backend.core import Store
    store = Store(str(tmp_path / "s.db"))
    with store.connect() as c:
        c.executescript(intelligence.SCHEMA)
        assert b.read_gates(c, store, "NSE:X", None, now=NOW, news_block=None).news_checked is False
        assert b.read_gates(c, store, "NSE:X", None, now=NOW, news_block=lambda s, i: None).news_checked is True
