from time import time

import pytest
from fastapi.testclient import TestClient

from backend import app as server
from backend.hybrid_v3 import (
    MAX_FULL_COMBINED,
    MAX_LTPC_COMBINED,
    MaterialChangeGate,
    OutcomeAttributionLedger,
    UpstoxCombinedLimitAllocator,
    evaluate_sell_thesis,
    rank_capital_allocation,
    revalidate_manual_proposal,
    synthesize_hybrid,
)


def test_combined_limit_allocator_enforces_upstox_v3_limits():
    alloc = UpstoxCombinedLimitAllocator()
    t3 = [f"NSE_EQ|P{i}" for i in range(10)]
    t2 = [f"NSE_EQ|C{i}" for i in range(2000)]
    t1 = [f"NSE_EQ|B{i}" for i in range(3000)]
    res = alloc.allocate(t3, t2, t1)
    util = res.utilization()
    assert util["mode"] == "combined"
    assert util["full_used"] == MAX_FULL_COMBINED
    assert util["ltpc_used"] == MAX_LTPC_COMBINED
    assert util["dropped"] > 0
    # Tier 3 positions are NEVER dropped
    assert all(p in res.full for p in t3)


def test_material_change_gate_suppresses_unchanged_ticks_and_triggers_on_material():
    gate = MaterialChangeGate(price_pct_threshold=1.0, rvol_threshold=1.5, min_cooldown_s=60.0)
    ok, rsn = gate.should_research("INFY", price=1500.0, now=100.0)
    assert ok and rsn == "initial_research"
    # Unchanged tick within cooldown -> suppressed
    ok2, rsn2 = gate.should_research("INFY", price=1501.0, now=110.0)
    assert not ok2 and rsn2 == "cooldown"
    # New verified news bypasses cooldown
    ok3, rsn3 = gate.should_research("INFY", price=1501.0, news_hash="h1", now=115.0)
    assert ok3 and rsn3 == "new_verified_news"
    # Position risk bypasses cooldown
    ok4, rsn4 = gate.should_research("INFY", price=1490.0, position_risk=True, now=116.0)
    assert ok4 and rsn4 == "position_risk_trigger"


def test_synthesize_hybrid_detects_disagreement_correlation_and_blocks():
    # All approve with checked objections & diverse evidence -> BUY_CANDIDATE
    rep_ok = {
        "Momentum": {"decision": "APPROVE", "evidence": ["market"]},
        "News": {"decision": "APPROVE", "evidence": ["news"]},
        "Fundamental Research": {"decision": "APPROVE", "evidence": ["fundamental"]},
        "Quantitative": {"decision": "APPROVE", "evidence": ["quant"]},
        "Critical Review": {"decision": "APPROVE", "evidence": ["market", "news"], "objections_checked": ["stale"], "unresolved_risks": []},
    }
    out = synthesize_hybrid("INFY", rep_ok, inference_source="cached_ai", provider="groq", model="gpt-oss-120b")
    assert out["action"] == "BUY_CANDIDATE"
    assert not out["correlated_evidence_warning"]
    assert out["inference_source"] == "cached_ai"

    # Correlated single evidence across >=3 roles downgrades to WATCH
    rep_corr = {r: {"decision": "APPROVE", "evidence": ["market"], "objections_checked": ["x"], "unresolved_risks": []} for r in rep_ok}
    out_corr = synthesize_hybrid("INFY", rep_corr)
    assert out_corr["correlated_evidence_warning"] and out_corr["action"] == "WATCH"

    # Missing News -> INSUFFICIENT_DATA
    rep_miss = {k: v for k, v in rep_ok.items() if k != "News"}
    assert synthesize_hybrid("INFY", rep_miss)["action"] == "INSUFFICIENT_DATA"

    # Critical Review unresolved risk -> BLOCKED
    rep_blk = {**rep_ok, "Critical Review": {"decision": "BLOCK_RECOMMENDATION", "evidence": ["market"], "unresolved_risks": ["pledge"]}}
    assert synthesize_hybrid("INFY", rep_blk)["action"] == "BLOCKED"


def test_horizon_sell_thesis_ignores_intraday_noise_for_long_term():
    lt = evaluate_sell_thesis("INFY", horizon="LONG_TERM", entry_price=1500.0, current_price=1490.0,
                              stop_loss=1300.0, thesis_intact=True, intraday_noise_only=True)
    assert lt["action"] == "HOLD"
    st = evaluate_sell_thesis("INFY", horizon="SHORT_TERM", entry_price=1500.0, current_price=1400.0,
                              stop_loss=1450.0, thesis_intact=True)
    assert st["action"] == "URGENT_REVIEW"
    stale = evaluate_sell_thesis("INFY", horizon="SWING", entry_price=1500.0, current_price=1500.0,
                                 stop_loss=1400.0, thesis_intact=True, stale_data=True)
    assert stale["action"] == "INSUFFICIENT_DATA"


def test_capital_allocator_respects_cash_and_sector_cap():
    cands = [
        {"symbol": "A", "sector": "IT", "entry_price": 100.0, "qty": 10, "base_score": 80, "reward_risk": 2.0},
        {"symbol": "B", "sector": "BANK", "entry_price": 100.0, "qty": 10, "base_score": 85, "reward_risk": 1.8},
        {"symbol": "C", "sector": "IT", "entry_price": 100.0, "qty": 100, "base_score": 99, "reward_risk": 3.0},  # over cash
    ]
    ranked = rank_capital_allocation(cands, available_cash=5000.0, max_sector_pct=30.0)
    syms = [r["symbol"] for r in ranked]
    assert "C" not in syms  # exceeds available cash
    assert "A" in syms and "B" in syms


def test_manual_proposal_revalidation_and_outcome_ledger():
    now = time()
    prop = {"side": "BUY", "qty": 5, "expires_at": now + 60}
    ok, reasons = revalidate_manual_proposal(prop, live_price=100.0, quote_age_s=2.0, available_cash=1000.0, emergency_stop=False, now=now)
    assert ok and reasons == []

    bad, breasons = revalidate_manual_proposal(prop, live_price=100.0, quote_age_s=30.0, available_cash=200.0, emergency_stop=True, now=now + 120)
    assert not bad and len(breasons) == 4

    ledger = OutcomeAttributionLedger()
    with pytest.raises(ValueError, match="Look-ahead"):
        ledger.record(symbol="INFY", strategy="SWING", entry_ts=200, exit_ts=100, entry_price=100, exit_price=110, qty=1, cost_rupees=1)
    ledger.record(symbol="INFY", strategy="SWING", entry_ts=100, exit_ts=200, entry_price=100, exit_price=112, qty=10, cost_rupees=20)
    ledger.record(symbol="TCS", strategy="SWING", entry_ts=210, exit_ts=300, entry_price=200, exit_price=195, qty=5, cost_rupees=10)
    s = ledger.summary()
    assert s["n"] == 2 and s["win_rate_pct"] == 50.0 and s["net_pnl"] == 65.0
    train, oos = ledger.walk_forward_split(0.5)
    assert len(train) == 1 and len(oos) == 1


def test_hybrid_status_endpoint_exposes_safety_locks():
    client = TestClient(server.app, base_url="http://127.0.0.1")
    r = client.get("/api/hybrid/status")
    assert r.status_code == 200
    d = r.json()
    assert d["read_only_upstox"] is True
    assert d["real_orders_permitted"] is False
    assert d["combined_limits"] == {"ltpc": 2000, "full": 1500}
