"""T17: the shortlist ENGINE_ELIGIBLE hint only reorders engine.schedule; it never bypasses a filter, cap or gate."""
import asyncio
import json
from time import time

import pytest

from backend import shortlist_brain as brain
from backend.ai_providers import Providers
from backend.ai_router import AIRouter
from backend.core import Store
from backend.engine import ROLES, CriticalReview, Engine, EngineConfig, Review, save_engine
from backend.lifecycle import SessionSettings, active_session, authorize, enqueue
from backend.market_intelligence import MarketDiscovery, quote_data
from backend.upstox import UpstoxMarket
from test_p0_fixes import _StubMarket, _fresh_quote_payload
from test_upstox_engine import EQUITY_KEY, packet

QUOTES = [("INFY", "NSE_EQ|INE009A01021", 1550.0, 1470.0), ("TCS", "NSE_EQ|INE467B01029", 1530.0, 1470.0),
          ("WIPRO", "NSE_EQ|INE075A01022", 520.0, 500.0)]
CAPACITY_KEYS = ("used", "limit", "queued", "shortlist_cap", "remaining_ai_calls", "reserved_ai_calls",
                 "complete_reviews_remaining", "candidates_after_cooldown")


def hint(store, *symbols, now=None):
    with store.connect() as c:
        c.executescript(brain.SCHEMA)
        for s in symbols:
            brain.record_outcome(c, brain.Outcome(s, "intraday", "ENGINE_ELIGIBLE", [], {}), "fp", now=now or int(time()))
        c.commit()


def tick(tmp_path, monkeypatch, name, hints=(), stopped=False):
    monkeypatch.setattr("backend.engine.precheck_paper_costs", lambda *_a, **_k: {"conclusion": "REVIEW"})
    store = Store(tmp_path / f"{name}.sqlite")
    market = _StubMarket()
    seen = []
    market.prioritize = seen.append
    providers = Providers()
    engine = Engine(market, providers, AIRouter(providers), MarketDiscovery(market))
    now = int(time())
    authorize(store, SessionSettings(mode="paper", duration="60", ai_calls=10), now + 3600, now=now)
    session = active_session(store)
    save_engine(store, EngineConfig(minimum_score=0, shortlist=1, cooldown=600, max_reviews_per_day=5))
    prev = enqueue(store, session, {"symbol": "INFY", "price": 1550.0, "momentum_score": 82.0, "spread": 0.001, "turnover": 10_000_000})
    with store.connect() as conn:
        conn.execute("UPDATE opportunity_records SET state='REJECTED', completed=? WHERE id=?", (now - 10, prev))
        conn.execute("UPDATE research_tasks SET state='completed' WHERE id=?", (prev,))
        for sym, key, price, close in QUOTES:
            q, _ = quote_data(_fresh_quote_payload(key, price=price, prev=close, now=now), now)
            conn.execute("INSERT INTO market_observations VALUES(?,?,?,?,?)", (session["id"], sym, now, None, json.dumps(q)))
        conn.execute("INSERT INTO session_scan_state VALUES(?,3,'[]',1,'MIXED',?)", (session["id"], now))
    hint(store, *hints)
    store.set_setting("emergency_stop", "true" if stopped else "false")

    async def run():
        shutdown = asyncio.Event()
        task = asyncio.create_task(engine.schedule(store, shutdown))
        await asyncio.sleep(0.25)
        shutdown.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run())
    with store.connect() as conn:
        picked = [r[0] for r in conn.execute("SELECT symbol FROM opportunity_records WHERE id<>? ORDER BY id", (prev,))]
        tasks = conn.execute("SELECT COUNT(*) FROM research_tasks").fetchone()[0]
    return engine, picked, tasks, seen


def test_hint_only_reorders(tmp_path, monkeypatch):
    base, picked, _, _ = tick(tmp_path, monkeypatch, "plain")
    assert len(picked) == 1  # shortlist cap 1
    other = ({"TCS", "WIPRO"} - set(picked)).pop()
    hinted, picked_h, _, seen = tick(tmp_path, monkeypatch, "hinted", hints=("INFY", other))
    assert picked_h == [other]  # the hint moved it to the front ...
    reasons = {d["symbol"]: d["reason"] for d in hinted.admission["dropped_candidates"]}
    assert reasons["INFY"] == "COOLDOWN"  # ... but a hinted symbol in cooldown is still dropped
    assert {k: hinted.admission[k] for k in CAPACITY_KEYS} == {k: base.admission[k] for k in CAPACITY_KEYS}
    assert seen and other in seen[-1]  # stream priority includes the hint


def test_hint_ignored_under_emergency_stop(tmp_path, monkeypatch):
    engine, picked, tasks, _ = tick(tmp_path, monkeypatch, "stop", hints=("TCS", "WIPRO"), stopped=True)
    assert engine.admission is None and picked == [] and tasks == 1  # only the pre-seeded, completed task


def test_evaluate_candidate_still_runs_five_reviews(tmp_path, monkeypatch):
    database = Store(str(tmp_path / "five.db"))
    config = EngineConfig(running=True, entries_paused=False, mode="paper")
    save_engine(database, config)
    hint(database, "INFY")
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())
    calls = []

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "investor_analysis": {"earnings": {"data_state": "FRESH"}, "red_flags": []},
                "evidence": {"market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]}, "fundamental": {},
                             "news": {"articles": [], "headlines": {"untrusted": True, "items": []}}}}

    async def review(_store, role, *_, **__):
        calls.append(role)
        key = {"News": "news", "Fundamental Research": "fundamental"}.get(role, "market")
        model = CriticalReview if role == "Critical Review" else Review
        return model(decision="APPROVE", evidence=[key], rationale="r", limitations="l", objections=[]), 1, None

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine, "review", review)
    session = authorize(database, SessionSettings(mode="paper"), int(time()) + 7200)
    stock = {"symbol": "INFY", "price": 100, "momentum_score": 90}
    proposal = enqueue(database, active_session(database), stock)
    asyncio.run(engine.candidate(database, config, stock, proposal, session_id=session))
    assert sorted(calls) == sorted(ROLES) and len(calls) == 5  # the hint skipped no specialist
