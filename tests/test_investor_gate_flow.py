import asyncio
import json
from time import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend import engine as engine_module
from backend.ai_providers import Providers
from backend.core import Store
from backend.engine import CriticalReview, Engine, EngineConfig, Review, gate_check, save_engine
from backend.investor_gate import GateSettings, latest_verdict, save_gate_settings
from backend.lifecycle import SessionSettings, active_session, authorize, enqueue
from backend.research import ResearchService
from backend.research_state import ResearchSettings, begin
from backend.upstox import UpstoxMarket
from test_investor_evidence import KEY, STAMP, QUARTERLY, run, setup as evidence_setup
from test_upstox_engine import EQUITY_KEY, packet

FRESH = {"data_state": "FRESH", "age_days": 40, "reporting_period_end": "2026-09-30", "source_retrieved_at": "2026-12-10T00:00:00Z"}
STALE = {**FRESH, "data_state": "STALE", "age_days": 200, "reporting_period_end": "2026-05-23"}


def analysis(earnings):
    return {"earnings": earnings, "red_flags": []}


def entry_engine(tmp_path, monkeypatch, earnings, queued=False):
    database = Store(str(tmp_path / "gate.db"))
    from backend.strategy_book import authorize as authorize_strategy
    authorize_strategy(database, "intraday")  # decision 1: autonomous entries need the strategy authorized
    config = EngineConfig(running=True, entries_paused=False, mode="paper")
    save_engine(database, config)
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "investor_analysis": analysis(earnings), "evidence": {
            "market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]}, "fundamental": {}, "news": {}}}

    async def review(_store, role, *_):
        key = {"News": "news", "Fundamental Research": "fundamental"}.get(role, "market")
        model = CriticalReview if role == "Critical Review" else Review
        return model(decision="APPROVE", evidence=[key], rationale="Test", limitations="Test", objections=[]), 1, None

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine, "review", review)
    session = authorize(database, SessionSettings(mode="paper"), int(time()) + 7200)
    stock = {"symbol": "INFY", "price": 100, "momentum_score": 90}
    proposal = enqueue(database, active_session(database), stock) if queued else str(uuid4())
    result = asyncio.run(engine.candidate(database, config, stock, proposal, session_id=session))
    return database, proposal, result


def test_llm_approve_despite_failed_gate(tmp_path, monkeypatch):
    database, proposal, result = entry_engine(tmp_path, monkeypatch, STALE, queued=True)
    assert result["action"] == "HOLD" and result["investor_gate"]["verdict"] == "HOLD"
    with database.connect() as conn:
        task = json.loads(conn.execute("SELECT payload FROM research_tasks WHERE id=?", (proposal,)).fetchone()[0])
        row = latest_verdict(conn, "INFY")
        stored = json.loads(conn.execute("SELECT reports FROM decisions WHERE id=?", (result["id"],)).fetchone()[0])
        events = [r[0] for r in conn.execute("SELECT event FROM audit_log")]
    assert task["reason_code"] == "INVESTOR_GATE"
    assert json.loads(row["original_reviews"])["Critical Review"]["decision"] == "APPROVE"
    assert json.loads(row["forced"])["forced_decision"] == "HOLD" and row["candidate_id"] == proposal
    critical = next(r for r in stored if r["agent"] == "Critical Review")
    assert critical["verdict"] == "BUY" and critical["forced_decision"] == "HOLD" and critical["gate"]["verdict"] == "HOLD"
    assert database.orders() == [] and "investor_gate_blocked" in events


def test_gate_pass_allows_consensus(tmp_path, monkeypatch):
    database, proposal, result = entry_engine(tmp_path, monkeypatch, FRESH)
    assert result["action"] == "BUY"
    with database.connect() as conn:
        row = latest_verdict(conn, "INFY")
        events = [r[0] for r in conn.execute("SELECT event FROM audit_log")]
    assert row["verdict"] == "PASS" and row["expires_at"] == row["evaluated_at"] + 300
    assert row["candidate_id"] == proposal and row["issuer"] == "INE009A01021" and row["forced"] is None
    assert [o["side"] for o in database.orders()] == ["BUY"] and "investor_gate_passed" in events


def research_engine(monkeypatch, earnings, approve=True):
    engine = Engine(UpstoxMarket(), Providers())
    engine.router = SimpleNamespace(assignments={})

    async def evidence(_store, row, *, historical):
        items = {"market": historical, "fundamental": {"source": "s"}, "news": {"articles": []}}
        return {"symbol": row["symbol"], "issuer": "INE009A01021", "evidence": items, "investor_analysis": analysis(earnings)}

    async def review(_store, role, *_, **__):
        key = {"News": "news", "Fundamental Research": "fundamental"}.get(role, "market")
        model = CriticalReview if role == "Critical Review" else Review
        return model(decision="APPROVE", evidence=[key], rationale="Test", limitations="Test", objections=[]), 1, None

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine, "review", review)
    return engine


def analyse(tmp_path, engine, metrics='{"close":100,"session_date":"2026-12-04"}'):
    store = Store(tmp_path / "r.db")
    service = ResearchService(UpstoxMarket(), engine)
    identifier = begin(store, ResearchSettings(mode="individual", symbols=["INFY"]))
    with store.connect() as conn:
        conn.execute("""INSERT INTO historical_screen(run_id,symbol,instrument_key,name,state,score,metrics)
                     VALUES(?,'INFY','NSE_EQ|INE009A01021','Infosys','RANKED',60,?)""", (identifier, metrics))
        row = conn.execute("SELECT * FROM research_runs WHERE id=?", (identifier,)).fetchone()
        item = conn.execute("SELECT * FROM historical_screen WHERE run_id=?", (identifier,)).fetchone()
    asyncio.run(service.analyse(store, row, item))
    with store.connect() as conn:
        found = conn.execute("SELECT * FROM historical_findings WHERE run_id=?", (identifier,)).fetchone()
        verdict = latest_verdict(conn, "INFY")
    return identifier, found, verdict


def test_research_records_gate_and_excludes_critical_review(tmp_path, monkeypatch):
    identifier, found, verdict = analyse(tmp_path, research_engine(monkeypatch, STALE))
    assert verdict["verdict"] == "HOLD" and verdict["research_id"] == identifier and verdict["candidate_id"] is None
    assert json.loads(found["evidence"])["investor_gate"]["verdict"] == "HOLD"
    assert "Investor gate HOLD" in found["summary"] and "4 of five" in found["summary"]
    assert next(r for r in json.loads(found["reports"]) if r["agent"] == "Critical Review")["state"] == "APPROVE"


def test_research_staleness_uses_today_not_session_date(tmp_path, monkeypatch):
    # quarter ended 2026-03-31: fresh on the 2026-04-10 session date, stale on the real current date
    quarterly = {"units_in": "Crore", "income_statement": [
        {"category": c, "history": [{"period": "Mar 2026", "value": 100}]} for c in ("revenue", "operating_profit", "net_profit")]}
    store, engine, _ = evidence_setup(tmp_path, monkeypatch, quarterly=quarterly)
    service = ResearchService(engine.market, engine)
    identifier = begin(store, ResearchSettings(mode="individual", symbols=["INFY"]))
    with store.connect() as conn:
        conn.execute("""INSERT INTO historical_screen(run_id,symbol,instrument_key,name,state,score,metrics)
                     VALUES(?,'INFY',?,'Infosys','RANKED',60,'{"close":100,"session_date":"2026-04-10"}')""", (identifier, KEY))
        row = conn.execute("SELECT * FROM research_runs WHERE id=?", (identifier,)).fetchone()
        item = conn.execute("SELECT * FROM historical_screen WHERE run_id=?", (identifier,)).fetchone()
    asyncio.run(service.analyse(store, row, item))
    with store.connect() as conn:
        verdict = latest_verdict(conn, "INFY")
        found = conn.execute("SELECT state,evidence FROM historical_findings WHERE run_id=?", (identifier,)).fetchone()
    assert found["state"] == "DETERMINISTIC"  # no reviews, yet the gate still ran
    assert verdict["verdict"] == "HOLD" and verdict["data_state"] == "STALE" and verdict["reporting_period_end"] == "2026-03-31"


def test_custom_stale_setting_honoured(tmp_path, monkeypatch):
    store, engine, _ = evidence_setup(tmp_path, monkeypatch)
    evidence = run(engine, store)  # Sep 2026 quarter is 68 days old at the patched clock
    assert gate_check(store, evidence, None, set(evidence["evidence"]))[0]["verdict"] == "HOLD"  # critical flags unresolved
    clean = {**evidence, "investor_analysis": {**evidence["investor_analysis"], "red_flags": []}}
    assert gate_check(store, clean, None, set(clean["evidence"]))[0]["verdict"] == "PASS"
    save_gate_settings(store, GateSettings(stale_after_days=30))
    result = gate_check(store, clean, None, set(clean["evidence"]))[0]
    assert result["verdict"] == "HOLD" and result["data_state"] == "STALE" and result["threshold_days"] == 30


def test_projected_red_flag_keeps_iso_as_of(tmp_path, monkeypatch):
    from backend.external_evidence import cloud_bundle
    store, engine, _ = evidence_setup(tmp_path, monkeypatch)
    evidence = run(engine, store)
    projected = cloud_bundle({"symbol": "INFY", "evidence": evidence["evidence"]})["evidence"]["red_flags"]
    assert all(flag["as_of"] != "—" for flag in projected) and any(len(flag["as_of"]) == 10 for flag in projected)


def test_gate_check_visible_none_addresses_nothing(tmp_path):
    from test_investor_gate import _analysis, _cr, _flag, _fr
    store = Store(tmp_path / "v.db")
    evidence = {"evidence": {"market": {}}, "investor_analysis": {**_analysis(flags=[_flag(1, "ACME", severity="WARNING")])}}
    critical = _cr(_fr("PLEDGE_UP:1", evidence=("market",)))
    unseen = gate_check(store, evidence, critical, None)[0]
    seen = gate_check(store, evidence, critical, {"market"})[0]
    assert not unseen["flags"][0]["addressed"] and seen["flags"][0]["addressed"]


def test_stored_critical_review_keeps_flag_reviews_and_redaction(tmp_path, monkeypatch):
    _, _, verdict = analyse(tmp_path, research_engine(monkeypatch, STALE))
    stored = json.loads(verdict["original_reviews"])["Critical Review"]
    assert "flag_reviews" in stored and stored["decision"] == "APPROVE" and "rationale" in stored
