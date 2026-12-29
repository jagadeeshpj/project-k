"""End-to-end five-specialist rule for AUTONOMOUS paper entries.

Drives the real Engine.candidate -> review (JSON validation) -> unanimity -> investor gate -> strategy_book ->
core.execute/RiskEngine path on a temp DB with a fixture tick. Only the specialists' raw provider replies and the
evidence fetch (network) are faked. No network, no real orders.
"""
import asyncio
import json
from time import time
from uuid import uuid4

import pytest

from backend.core import Store
from backend.engine import ROLES, Engine, EngineConfig, save_engine
from backend.ai_providers import Providers
from backend.lifecycle import SessionSettings, authorize
from backend.strategy_book import authorize as authorize_strategy
from backend.upstox import UpstoxMarket
from tests.test_upstox_engine import EQUITY_KEY, packet

CLEAN = {"earnings": {"data_state": "FRESH", "age_days": 40, "reporting_period_end": "2026-09-30"}, "red_flags": []}
CRITICAL_FLAG = {"id": "LEGAL:1", "code": "LEGAL", "severity": "CRITICAL", "confirmed": True, "subject": "probe",
                 "message": "Regulator probe", "evidence_key": "news", "as_of": "2026-12-01"}
KEY = {"News": "news", "Fundamental Research": "fundamental"}


def reply(role, decision="APPROVE", flag_reviews=None):
    body = {"decision": decision, "evidence": [KEY.get(role, "market")], "rationale": "ok", "limitations": "none", "objections": []}
    if role == "Critical Review":
        body["flag_reviews"] = flag_reviews or []
        body["objections_checked"] = ["fixture risk check"]
        body["unresolved_risks"] = []
    return json.dumps(body)


def run(tmp_path, monkeypatch, *, replies=None, analysis=CLEAN, authorized=True, session="open", stop=False,
        allow_entry=True):
    """replies: {role: raw provider string | None for default APPROVE}. Returns (store, result)."""
    store = Store(str(tmp_path / f"{uuid4().hex}.db"))
    if authorized:
        authorize_strategy(store, "intraday")
    config = EngineConfig(running=True, entries_paused=False, mode="paper", provider="ollama")
    save_engine(store, config)
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "investor_analysis": analysis, "evidence": {
            "market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]}, "fundamental": {}, "news": {}}}

    async def complete(_store, _provider, prompt, *_a, **_k):
        role = next(r for r in ROLES if f"Nexus {r} analyst" in prompt)
        raw = (replies or {}).get(role)
        return reply(role) if raw is None else raw

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine.providers, "complete", complete)
    session_id = authorize(store, SessionSettings(mode="paper"), int(time()) + 3600)
    if session == "ended":
        with store.connect() as conn:
            conn.execute("UPDATE trading_sessions SET state='ENDED'")
    elif session == "past_cutoff":  # window still ACTIVE, but inside the entry wind-down
        with store.connect() as conn:
            conn.execute("UPDATE trading_sessions SET ends=?", (int(time()) + 5,))
    if stop:
        store.set_setting("emergency_stop", "true")
    identifier = str(uuid4())
    row = {"symbol": "INFY", "price": 100, "momentum_score": 90}
    try:
        result = asyncio.run(engine.candidate(store, config, row, identifier, allow_entry=allow_entry, session_id=session_id))
    except ValueError as error:
        result = {"error": str(error)}
    result["identifier"], result["session_id"] = identifier, session_id
    return store, result


def rows(store, sql, *args):
    with store.connect() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def risk_reason(store, result):
    found = [json.loads(r["detail"]) for r in rows(store, "SELECT detail FROM audit_log WHERE event='risk_rejected'")]
    found = [d for d in found if d["candidate"] == result["identifier"]]
    assert len(found) == 1
    return found[0]["reason"]


def no_order(store):
    assert store.orders() == []
    assert rows(store, "SELECT 1 FROM paper_entry_policies") == []
    assert rows(store, "SELECT 1 FROM audit_log WHERE event='autonomous_paper_entry'") == []


def test_five_of_five_places_exactly_one_order_with_provenance(tmp_path, monkeypatch):
    store, result = run(tmp_path, monkeypatch)
    assert result["action"] == "BUY"
    orders = store.orders()
    assert [(o["symbol"], o["side"], o["status"]) for o in orders] == [("INFY", "BUY", "FILLED")]
    assert orders[0]["session_id"] == result["session_id"]
    # decision row: all five specialists recorded as BUY (approve), linked to the candidate
    decision = rows(store, "SELECT d.* FROM decisions d JOIN research_decisions r ON r.decision_id=d.id WHERE r.candidate=?",
                    result["identifier"])
    assert len(decision) == 1 and decision[0]["action"] == "BUY"
    assert [r["agent"] for r in json.loads(decision[0]["reports"])] == list(ROLES)
    assert {r["verdict"] for r in json.loads(decision[0]["reports"])} == {"BUY"}
    # gate PASS recorded for this candidate; order audit ties order to candidate
    gate = rows(store, "SELECT verdict,candidate_id FROM investor_gate_verdicts WHERE symbol='INFY'")
    assert gate and gate[-1]["verdict"] == "PASS" and gate[-1]["candidate_id"] == result["identifier"]
    audit = rows(store, "SELECT detail FROM audit_log WHERE event='autonomous_paper_entry'")
    assert len(audit) == 1 and json.loads(audit[0]["detail"]) == {"candidate": result["identifier"], "symbol": "INFY", "order": orders[0]["id"]}
    assert len(rows(store, "SELECT 1 FROM order_requests WHERE request_id=?", result["identifier"])) == 1
    # single-candidate re-evaluation is idempotent: no second order
    assert len(store.orders()) == 1


@pytest.mark.parametrize("role", list(ROLES))
@pytest.mark.parametrize("vote", ["HOLD", "REJECT"])
def test_four_of_five_places_no_order_and_records_reason(tmp_path, monkeypatch, role, vote):
    store, result = run(tmp_path, monkeypatch, replies={role: reply(role, vote)})
    assert result["action"] == "HOLD"
    no_order(store)
    consensus = json.loads(rows(store, "SELECT detail FROM audit_log WHERE event='consensus_completed'")[0]["detail"])
    assert consensus["decision"] == "HOLD" and role in consensus["reason"]


MALFORMED = {"not json": "I think this is a buy!", "empty": "", "bad decision": json.dumps({"decision": "BUY", "evidence": ["market"], "rationale": "x", "limitations": "y", "objections": []}),
             "missing fields": json.dumps({"decision": "APPROVE"}), "unknown evidence key": json.dumps({"decision": "APPROVE", "evidence": ["secret"], "rationale": "x", "limitations": "y", "objections": []}),
             "extra field": json.dumps({"decision": "APPROVE", "evidence": ["market"], "rationale": "x", "limitations": "y", "objections": [], "quantity": 999}),
             "no required evidence cited": json.dumps({"decision": "APPROVE", "evidence": [], "rationale": "x", "limitations": "y", "objections": []}),
             "approve with objections": json.dumps({"decision": "APPROVE", "evidence": ["market"], "rationale": "x", "limitations": "y", "objections": ["too risky"]})}


@pytest.mark.parametrize("name", MALFORMED)
@pytest.mark.parametrize("role", ["Momentum", "Critical Review"])
def test_malformed_specialist_counts_as_not_approved(tmp_path, monkeypatch, role, name):
    store, result = run(tmp_path, monkeypatch, replies={role: MALFORMED[name]})
    assert result["action"] != "BUY"
    no_order(store)


def test_malformed_response_is_recorded_as_failed_review(tmp_path, monkeypatch):
    store, result = run(tmp_path, monkeypatch, replies={"Quantitative": "garbage"})
    assert rows(store, "SELECT 1 FROM audit_log WHERE event='agent_review_failed'")
    reports = json.loads(rows(store, "SELECT reports FROM decisions")[0]["reports"])
    assert next(r for r in reports if r["agent"] == "Quantitative")["verdict"] == "INCOMPLETE"


def test_unauthorized_strategy_places_no_order(tmp_path, monkeypatch):
    store, result = run(tmp_path, monkeypatch, authorized=False)
    assert result["action"] == "BUY"  # research verdict stands; execution is refused
    no_order(store)
    assert "not authorized" in risk_reason(store, result)


def test_emergency_stop_places_no_order(tmp_path, monkeypatch):
    store, result = run(tmp_path, monkeypatch, stop=True)
    no_order(store)
    assert "stop" in risk_reason(store, result).lower()


def test_investor_gate_fail_places_no_order(tmp_path, monkeypatch):
    store, result = run(tmp_path, monkeypatch, analysis={})  # no earnings data -> gate not PASS
    assert result["action"] == "HOLD"
    no_order(store)
    gate = rows(store, "SELECT verdict FROM investor_gate_verdicts WHERE symbol='INFY'")
    assert gate and gate[-1]["verdict"] != "PASS"


@pytest.mark.parametrize("critical_says", ["unaddressed", "resolved"])
def test_critical_news_flag_places_no_order_even_if_ai_says_resolved(tmp_path, monkeypatch, critical_says):
    flag_reviews = [] if critical_says == "unaddressed" else [{"id": "LEGAL:1", "evidence": ["news"], "assessment": "Looks fine", "status": "RESOLVED"}]
    store, result = run(tmp_path, monkeypatch, analysis={**CLEAN, "red_flags": [CRITICAL_FLAG]},
                        replies={"Critical Review": reply("Critical Review", flag_reviews=flag_reviews)})
    assert result["action"] == "HOLD"
    no_order(store)
    gate = rows(store, "SELECT verdict FROM investor_gate_verdicts WHERE symbol='INFY'")
    assert gate and gate[-1]["verdict"] != "PASS"


@pytest.mark.parametrize("session", ["ended", "past_cutoff"])
def test_outside_session_places_no_order(tmp_path, monkeypatch, session):
    store, result = run(tmp_path, monkeypatch, session=session)
    assert "error" in result and "expired" in result["error"]
    no_order(store)


def test_no_session_id_places_no_order(tmp_path, monkeypatch):
    # an engine call without any session cannot place an autonomous order
    store = Store(str(tmp_path / "nosession.db"))
    authorize_strategy(store, "intraday")
    config = EngineConfig(running=True, entries_paused=False, mode="paper", provider="ollama")
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "investor_analysis": CLEAN, "evidence": {
            "market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]}, "fundamental": {}, "news": {}}}

    async def complete(_store, _provider, prompt, *_a, **_k):
        return reply(next(r for r in ROLES if f"Nexus {r} analyst" in prompt))

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine.providers, "complete", complete)
    asyncio.run(engine.candidate(store, config, {"symbol": "INFY", "price": 100, "momentum_score": 90}, str(uuid4())))
    no_order(store)


def test_research_activation_alone_places_no_order(tmp_path, monkeypatch):
    # public-event / research-only candidates run with allow_entry=False: full 5/5 + PASS still must not trade
    store, result = run(tmp_path, monkeypatch, allow_entry=False)
    assert result["action"] == "BUY"
    no_order(store)
