"""Phase 3A & 3C: Independent research snapshots and anti-false-consensus checks."""
import asyncio
import json
from time import time
from uuid import uuid4

from backend.ai_providers import Providers
from backend.core import Store
from backend.engine import (
    CriticalReview,
    Engine,
    EngineConfig,
    Review,
    save_engine,
)
from backend.hybrid_v3 import classify_consensus, synthesize_hybrid
from backend.lifecycle import SessionSettings, active_session, authorize, enqueue
from backend.strategy_book import authorize as authorize_strategy
from backend.upstox import UpstoxMarket
from test_upstox_engine import EQUITY_KEY, packet

CLEAN_ANALYSIS = {
    "earnings": {"data_state": "FRESH", "age_days": 40, "reporting_period_end": "2026-09-30"},
    "red_flags": [],
}


def _base_independent_reports() -> dict:
    return {
        "Momentum": {
            "decision": "APPROVE",
            "evidence": ["market"],
            "input_hash": "h-mom",
            "rationale": "Near-VWAP breakout with strong relative volume.",
        },
        "News": {
            "decision": "APPROVE",
            "evidence": ["news"],
            "input_hash": "h-news",
            "rationale": "Verified contract award announced via exchange filing.",
        },
        "Fundamental Research": {
            "decision": "APPROVE",
            "evidence": ["fundamental"],
            "input_hash": "h-fund",
            "rationale": "Profitable latest quarter with clean balance sheet.",
        },
        "Quantitative": {
            "decision": "APPROVE",
            "evidence": ["quant"],
            "input_hash": "h-quant",
            "rationale": "Positive risk-adjusted momentum inside stop buffer.",
        },
        "Critical Review": {
            "decision": "APPROVE",
            "evidence": ["market", "news"],
            "input_hash": "h-cr",
            "rationale": "No material unresolved red flags after independent check.",
            "objections_checked": ["stale_data", "pledge"],
            "unresolved_risks": [],
        },
    }


def test_classify_consensus_independent_agreement():
    out = classify_consensus(_base_independent_reports())
    assert out["classification"] == "INDEPENDENT_AGREEMENT"
    assert out["independent_confirmations"] == 5
    assert out["unique_evidence_scopes"] == 5
    assert out["unique_input_hashes"] == 5
    assert out["unique_rationales"] == 5
    assert out["reason"]


def test_classify_consensus_shared_source_agreement():
    reps = _base_independent_reports()
    reps["Momentum"]["evidence"] = ["market"]
    reps["Quantitative"]["evidence"] = ["market"]
    reps["Critical Review"]["evidence"] = ["market"]
    out = classify_consensus(reps)
    assert out["classification"] == "SHARED_SOURCE_AGREEMENT"
    assert out["independent_confirmations"] == 3
    assert out["unique_evidence_scopes"] == 3

    synth = synthesize_hybrid("INFY", reps)
    assert synth["consensus_classification"] == "SHARED_SOURCE_AGREEMENT"
    assert synth["independent_confirmations"] == 3
    assert synth["correlated_evidence_warning"] is True
    assert synth["action"] == "WATCH"


def test_classify_consensus_correlated_reasoning_same_input_hash():
    reps = _base_independent_reports()
    for role in reps:
        reps[role]["input_hash"] = "identical-hash-xyz"
    out = classify_consensus(reps)
    assert out["classification"] == "CORRELATED_REASONING"
    assert out["independent_confirmations"] == 1
    assert out["unique_input_hashes"] == 1

    synth = synthesize_hybrid("INFY", reps)
    assert synth["consensus_classification"] == "CORRELATED_REASONING"
    assert synth["independent_confirmations"] == 1
    assert synth["correlated_evidence_warning"] is True
    assert synth["action"] == "WATCH"
    assert synth["action"] != "BUY_CANDIDATE"


def test_classify_consensus_correlated_reasoning_same_normalized_rationale():
    reps = _base_independent_reports()
    variants = [
        "Clean setup with healthy volume.",
        "  clean   setup with healthy volume. ",
        "CLEAN SETUP WITH HEALTHY VOLUME.",
        "clean\tsetup\nwith healthy volume.",
        "Clean Setup  with  HEALTHY volume.",
    ]
    for role, rat in zip(reps, variants):
        reps[role]["rationale"] = rat
    out = classify_consensus(reps)
    assert out["classification"] == "CORRELATED_REASONING"
    assert out["independent_confirmations"] == 1
    assert out["unique_rationales"] == 1

    synth = synthesize_hybrid("INFY", reps)
    assert synth["consensus_classification"] == "CORRELATED_REASONING"
    assert synth["independent_confirmations"] == 1
    assert synth["action"] == "WATCH"


def test_classify_consensus_partial_hash_cluster_caps_confirmations():
    reps = _base_independent_reports()
    reps["Momentum"]["input_hash"] = "shared-h"
    reps["Quantitative"]["input_hash"] = "shared-h"
    reps["Critical Review"]["input_hash"] = "shared-h"
    out = classify_consensus(reps)
    assert out["classification"] == "CORRELATED_REASONING"
    assert out["independent_confirmations"] == 3
    assert out["unique_input_hashes"] == 3


def test_classify_consensus_genuine_disagreement():
    reps = _base_independent_reports()
    reps["Quantitative"]["decision"] = "HOLD"
    out = classify_consensus(reps)
    assert out["classification"] == "GENUINE_DISAGREEMENT"
    assert out["independent_confirmations"] == 4

    reps_mixed = _base_independent_reports()
    for role in reps_mixed:
        reps_mixed[role]["decision"] = "HOLD"
    reps_mixed["Critical Review"]["decision"] = "REJECT"
    out_mixed = classify_consensus(reps_mixed)
    assert out_mixed["classification"] == "GENUINE_DISAGREEMENT"
    assert out_mixed["independent_confirmations"] == 0


def test_classify_consensus_insufficient_evidence():
    reps_missing = _base_independent_reports()
    del reps_missing["News"]
    out_missing = classify_consensus(reps_missing)
    assert out_missing["classification"] == "INSUFFICIENT_EVIDENCE"
    assert out_missing["independent_confirmations"] == 4

    reps_incomplete = _base_independent_reports()
    reps_incomplete["Fundamental Research"]["decision"] = "INCOMPLETE"
    out_incomplete = classify_consensus(reps_incomplete)
    assert out_incomplete["classification"] == "INSUFFICIENT_EVIDENCE"
    assert out_incomplete["independent_confirmations"] == 4


def test_synthesize_hybrid_independent_agreement_allows_buy_candidate():
    out = synthesize_hybrid("INFY", _base_independent_reports())
    assert out["consensus_classification"] == "INDEPENDENT_AGREEMENT"
    assert out["independent_confirmations"] == 5
    assert out["correlated_evidence_warning"] is False
    assert out["action"] == "BUY_CANDIDATE"


def _run_engine_eval(tmp_path, monkeypatch, *, initial_map, clarification_obj=None, rationale_fn=None):
    store = Store(str(tmp_path / f"{uuid4().hex}.db"))
    authorize_strategy(store, "intraday")
    config = EngineConfig(running=True, entries_paused=False, mode="paper", clarification_rounds=1)
    save_engine(store, config)
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())

    ev_dict = {
        "market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]},
        "fundamental": {"ratio": 1},
        "news": {"articles": [], "headlines": {"untrusted": True, "items": []}},
    }

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "investor_analysis": CLEAN_ANALYSIS, "evidence": ev_dict}

    key_map = {"News": "news", "Fundamental Research": "fundamental"}

    async def fake_review(_store, role, _provider, ev, *_a, **_kw):
        if "contradictions" in ev:
            return clarification_obj, 7, None
        dec = initial_map.get(role, "APPROVE")
        ev_refs = [key_map.get(role, "market")]
        if role == "Critical Review":
            engine.visible["Critical Review"] = {"market"}
            return CriticalReview(
                decision=dec,
                evidence=ev_refs,
                rationale=rationale_fn(role, dec) if rationale_fn else f"first pass {role} {dec}",
                limitations="l",
                objections=[] if dec == "APPROVE" else ["initial objection"],
                objections_checked=["stale data check"] if dec == "APPROVE" else [],
                unresolved_risks=[],
            ), 5, None
        return Review(
            decision=dec,
            evidence=ev_refs,
            rationale=rationale_fn(role, dec) if rationale_fn else f"first pass {role} {dec}",
            limitations="l",
            objections=[] if dec == "APPROVE" else ["initial objection"],
        ), 5, None

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine, "review", fake_review)

    session = authorize(store, SessionSettings(mode="paper"), int(time()) + 3600)
    stock = {"symbol": "INFY", "price": 100, "momentum_score": 90}
    proposal = enqueue(store, active_session(store), stock)
    result = asyncio.run(engine.candidate(store, config, stock, proposal, session_id=session))
    with store.connect() as conn:
        audit_row = conn.execute(
            "SELECT detail FROM audit_log WHERE event='consensus_completed' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    audit_detail = json.loads(audit_row["detail"])
    return result, audit_detail


def test_engine_captures_immutable_first_pass_reports_before_clarification(tmp_path, monkeypatch):
    clarification = CriticalReview(
        decision="REJECT",
        evidence=["market"],
        rationale="clarification escalated risk to reject",
        limitations="l",
        objections=["new contradiction"],
        objections_checked=["stale data check"],
        unresolved_risks=["unresolved risk"],
    )
    result, audit_detail = _run_engine_eval(
        tmp_path,
        monkeypatch,
        initial_map={"Momentum": "HOLD", "Critical Review": "APPROVE"},
        clarification_obj=clarification,
    )

    assert result["action"] == "HOLD"
    # Final report reflects clarification downgrade
    final_cr = next(r for r in result["reports"] if r["agent"] == "Critical Review")
    assert final_cr["verdict"] == "REJECT"
    # First-pass snapshot preserves original pre-clarification APPROVE
    first_cr = result["first_pass_reports"]["Critical Review"]
    assert first_cr["decision"] == "APPROVE"
    assert first_cr["rationale"] == "first pass Critical Review APPROVE"
    assert result["consensus_classification"] == "GENUINE_DISAGREEMENT"
    assert result["independent_confirmations"] == 3

    # Audit payload matches and is isolated from caller mutation
    result["first_pass_reports"]["Critical Review"]["decision"] = "MUTATED"
    assert audit_detail["first_pass_reports"]["Critical Review"]["decision"] == "APPROVE"
    assert audit_detail["consensus_classification"] == "GENUINE_DISAGREEMENT"
    assert audit_detail["independent_confirmations"] == 3


def test_engine_attaches_correlated_reasoning_without_altering_unanimity(tmp_path, monkeypatch):
    result, audit_detail = _run_engine_eval(
        tmp_path,
        monkeypatch,
        initial_map={},
        rationale_fn=lambda _r, _d: "Same   repeated  rationale",
    )
    assert result["consensus_classification"] == "CORRELATED_REASONING"
    assert result["independent_confirmations"] == 1
    assert audit_detail["consensus_classification"] == "CORRELATED_REASONING"
    assert audit_detail["independent_confirmations"] == 1
    assert len(result["first_pass_reports"]) == 5
