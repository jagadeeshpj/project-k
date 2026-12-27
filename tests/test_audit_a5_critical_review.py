"""Task A5: Critical Review prompt/schema alignment, FlagReview id->code normalization,
stricter-only clarification round, and sealing after apply_news_policy."""
import asyncio
import json
from time import time
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend import engine as engine_module
from backend.ai_providers import Providers
from backend.core import Store
from backend.engine import (
    CriticalReview,
    Engine,
    EngineConfig,
    NEWS_UNVERIFIED,
    ROLES,
    Review,
    evidence_snapshot,
    save_engine,
    sealed_votes,
)
from backend.investor_gate import FlagReview
from backend.lifecycle import SessionSettings, active_session, authorize, enqueue
from backend.strategy_book import authorize as authorize_strategy
from backend.upstox import UpstoxMarket
from test_upstox_engine import EQUITY_KEY, packet

CLEAN_ANALYSIS = {"earnings": {"data_state": "FRESH", "age_days": 40, "reporting_period_end": "2026-09-30"}, "red_flags": []}
KEY = {"News": "news", "Fundamental Research": "fundamental"}


def test_critical_review_prompt_aligned_with_flag_review_schema():
    prompt = ROLES["Critical Review"]
    for token in ("code", "issue", "evidence", "assessment", "status", "RESOLVED/UNRESOLVED", "id"):
        assert token in prompt


def test_flag_review_validation_and_id_normalization():
    compliant = {
        "code": "LEGAL:1",
        "issue": "Pending regulatory inquiry",
        "evidence": ["news"],
        "assessment": "Inquiry confirmed in filing; awaiting response from management.",
        "status": "UNRESOLVED",
    }
    parsed = FlagReview.model_validate(compliant)
    assert parsed.code == "LEGAL:1" and parsed.status == "UNRESOLVED"

    legacy = {
        "id": "LEGAL:2",
        "issue": "Auditor remark",
        "evidence": ["fundamental"],
        "assessment": "Auditor flagged emphasis of matter in the latest consolidated report.",
        "status": "RESOLVED",
    }
    legacy_copy = dict(legacy)
    normalized = FlagReview.model_validate(legacy)
    assert normalized.code == "LEGAL:2"
    assert legacy == legacy_copy  # must not mutate caller dict

    # Both id and code present -> extra="forbid" rejects id
    with pytest.raises(ValidationError):
        FlagReview.model_validate({**compliant, "id": "LEGAL:1"})

    # id-keyed dict with arbitrary extra key -> extra="forbid" still rejects it
    with pytest.raises(ValidationError):
        FlagReview.model_validate({**legacy, "unexpected": "nope"})

    # code-keyed dict with arbitrary extra key -> extra="forbid" rejects it
    with pytest.raises(ValidationError):
        FlagReview.model_validate({**compliant, "unexpected": "nope"})


def _run_candidate(tmp_path, monkeypatch, *, initial_decisions, clarification_review=None,
                   headlines=None, clarification_rounds=1, initial_cr_obj=None):
    store = Store(str(tmp_path / f"{uuid4().hex}.db"))
    authorize_strategy(store, "intraday")
    config = EngineConfig(
        running=True, entries_paused=False, mode="paper",
        clarification_rounds=clarification_rounds,
    )
    save_engine(store, config)
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())

    ev_dict = {
        "market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]},
        "fundamental": {},
        "news": {"articles": [], "headlines": {"untrusted": True, "items": headlines}} if headlines is not None else {},
    }

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "investor_analysis": CLEAN_ANALYSIS, "evidence": ev_dict}

    review_calls = []

    async def fake_review(_store, role, _provider, ev, *_a, **_kw):
        review_calls.append((role, "contradictions" in ev))
        if "contradictions" in ev:
            if clarification_review is None:
                return None, 5, "timeout"
            return clarification_review, 7, None
        if role == "Critical Review" and initial_cr_obj is not None:
            if initial_cr_obj == "NONE":
                return None, 5, "failed"
            engine.visible["Critical Review"] = {"market"}
            return initial_cr_obj, 5, None
        dec = initial_decisions.get(role, "APPROVE")
        key = KEY.get(role, "market")
        if role == "Critical Review":
            engine.visible["Critical Review"] = {"market"}
            return CriticalReview(
                decision=dec, evidence=[key], rationale=f"initial {dec}", limitations="l",
                objections=[] if dec == "APPROVE" else [f"initial {dec} objection"],
                objections_checked=["stale data check"] if dec == "APPROVE" else [],
                unresolved_risks=[],
            ), 5, None
        return Review(
            decision=dec, evidence=[key], rationale=f"initial {dec}", limitations="l",
            objections=[] if dec == "APPROVE" else [f"initial {dec} objection"],
        ), 5, None

    seal_calls = []
    orig_seal = engine_module.seal

    def spy_seal(report, *, owner, symbol, snapshot, attempt, now=None):
        sealed_item = orig_seal(report, owner=owner, symbol=symbol, snapshot=snapshot, attempt=attempt, now=now)
        seal_calls.append(sealed_item)
        return sealed_item

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine, "review", fake_review)
    monkeypatch.setattr(engine_module, "seal", spy_seal)

    session = authorize(store, SessionSettings(mode="paper"), int(time()) + 3600)
    stock = {"symbol": "INFY", "price": 100, "momentum_score": 90}
    proposal = enqueue(store, active_session(store), stock)
    result = asyncio.run(engine.candidate(store, config, stock, proposal, session_id=session))
    latest_by_role = {}
    for item in seal_calls:
        latest_by_role[item["agent"]] = item
    snapshot = evidence_snapshot("INFY", ev_dict)
    votes_map = sealed_votes(list(latest_by_role.values()), "INFY", snapshot)
    expected_roles = {
        r for r in ROLES
        if not (r == "Critical Review" and initial_cr_obj == "NONE" and (clarification_review is None or clarification_review.decision == "APPROVE"))
    }
    assert set(votes_map) == expected_roles
    # For News downgrade test, verify News was NEVER sealed as APPROVE before policy ran
    return result, votes_map, review_calls, seal_calls


def test_apply_news_policy_downgrade_is_reflected_inside_sealed_record(tmp_path, monkeypatch):
    headlines = [{"title": "INFY bags big deal", "verified": False, "stance": "positive", "category": "contracts", "story_id": 42}]
    result, votes_map, _calls, seal_calls = _run_candidate(
        tmp_path, monkeypatch, initial_decisions={}, headlines=headlines, clarification_rounds=0,
    )
    assert result["action"] == "HOLD"
    news_seals = [s for s in seal_calls if s["agent"] == "News"]
    assert len(news_seals) == 1  # sealed once AFTER apply_news_policy, never as APPROVE first
    news_sealed = votes_map["News"]
    assert news_sealed["state"] == "HOLD"
    assert NEWS_UNVERIFIED in news_sealed["objections"]


@pytest.mark.parametrize("clarify_decision", ["HOLD", "REJECT"])
def test_clarification_downgrades_approve_and_reseals(tmp_path, monkeypatch, clarify_decision):
    clarification = CriticalReview(
        decision=clarify_decision, evidence=["market"],
        rationale=f"downgraded to {clarify_decision}", limitations="l",
        objections=[f"new {clarify_decision} risk"],
        objections_checked=["stale data check"],
        unresolved_risks=["margin uncertainty"],
    )
    result, votes_map, calls, _snap = _run_candidate(
        tmp_path, monkeypatch,
        initial_decisions={"Momentum": "HOLD", "Critical Review": "APPROVE"},
        clarification_review=clarification,
    )
    assert ("Critical Review", True) in calls
    assert result["action"] == "HOLD"
    cr_sealed = votes_map["Critical Review"]
    assert cr_sealed["state"] == clarify_decision
    assert f"new {clarify_decision} risk" in cr_sealed["objections"]
    assert cr_sealed["attempt"].endswith(":clarification")
    cr_report = next(r for r in result["reports"] if r["agent"] == "Critical Review")
    assert cr_report["verdict"] == clarify_decision


def test_clarification_adding_objections_or_unresolved_risks_downgrades_approve(tmp_path, monkeypatch):
    clarification = CriticalReview(
        decision="APPROVE", evidence=["market"],
        rationale="still approve text", limitations="l",
        objections=["liquidity thin"],
        objections_checked=["stale data check"],
        unresolved_risks=["unverified gap risk"],
    )
    result, votes_map, _calls, _snap = _run_candidate(
        tmp_path, monkeypatch,
        initial_decisions={"Momentum": "HOLD", "Critical Review": "APPROVE"},
        clarification_review=clarification,
    )
    assert result["action"] == "HOLD"
    cr_sealed = votes_map["Critical Review"]
    assert cr_sealed["state"] == "HOLD"
    assert "liquidity thin" in cr_sealed["objections"]
    assert cr_sealed["attempt"].endswith(":clarification")


@pytest.mark.parametrize("initial_state", ["HOLD", "REJECT", "NONE"])
def test_clarification_never_upgrades_hold_reject_or_none_to_approve(tmp_path, monkeypatch, initial_state):
    approve_clarify = CriticalReview(
        decision="APPROVE", evidence=["market"],
        rationale="try to upgrade", limitations="l",
        objections=[], objections_checked=["stale data check"], unresolved_risks=[],
    )
    result, votes_map, calls, _snap = _run_candidate(
        tmp_path, monkeypatch,
        initial_decisions={"Momentum": "HOLD" if initial_state == "NONE" else "APPROVE",
                           "Critical Review": initial_state if initial_state != "NONE" else "HOLD"},
        initial_cr_obj="NONE" if initial_state == "NONE" else None,
        clarification_review=approve_clarify,
    )
    assert ("Critical Review", True) in calls
    assert result["action"] != "BUY"
    if initial_state == "NONE":
        assert "Critical Review" not in votes_map
        cr_report = next(r for r in result["reports"] if r["agent"] == "Critical Review")
        assert cr_report["verdict"] == "INCOMPLETE"
    else:
        assert votes_map["Critical Review"]["state"] == initial_state
        cr_report = next(r for r in result["reports"] if r["agent"] == "Critical Review")
        assert cr_report["verdict"] == initial_state


def test_clarification_can_tighten_hold_to_reject_and_reseals(tmp_path, monkeypatch):
    reject_clarify = CriticalReview(
        decision="REJECT", evidence=["market"],
        rationale="escalated to reject", limitations="l",
        objections=["critical contradiction"],
        objections_checked=["stale data check"],
        unresolved_risks=["unresolved contradiction"],
    )
    result, votes_map, _calls, _snap = _run_candidate(
        tmp_path, monkeypatch,
        initial_decisions={"Momentum": "APPROVE", "Critical Review": "HOLD"},
        clarification_review=reject_clarify,
    )
    assert result["action"] == "HOLD"
    assert votes_map["Critical Review"]["state"] == "REJECT"
    assert votes_map["Critical Review"]["attempt"].endswith(":clarification")
    cr_report = next(r for r in result["reports"] if r["agent"] == "Critical Review")
    assert cr_report["verdict"] == "REJECT"
