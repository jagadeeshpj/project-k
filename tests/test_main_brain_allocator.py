"""Comprehensive tests for Main Brain Dynamic Strategy Controller v2.

Covers:
1. Multiple equity levels (₹5k, ₹10k baseline, ₹25k, ₹50k, ₹200k): dynamic rupee risk
   scaling, capital_rupees is ALWAYS None, hard ₹250 safety ceiling never breached.
2. Volatility & market regimes (TRENDING_BULL, QUIET_CHOP, HIGH_VOL_STRESS, ATR, spread, liq).
3. Explicit approval boundary & restore-to-Main-Brain safety (never silently authorizes).
4. Intraday negative OOS expectancy (-0.25R, n=407): recommends temporary suspension,
   caps/cuts risk <= current, NEVER increases risk until validated OOS recovers.
5. Multibagger Research: ALWAYS ₹0 order risk, max_positions=0, research_only=True,
   authorized=False, isolated from executable risk budget and order allocation.
6. Central shared risk budget enforcement across concurrent opportunities (strategy risk
   figures are ceilings, NOT additive), plus all 6 required risk display metrics.
7. Overlapping & correlated holdings across Swing, Positional, and Long-term
   (same-symbol blocked; same-sector multi-horizon cluster detected & penalized).
8. Historical confidence calibration (low sample shrinks toward 0.50; negative OOS edge
   caps <= 0.45 DEGRADED_NEGATIVE_EDGE; strong prediction history raises confidence;
   never uses LLM self-reported confidence).
9. Partial fills (open filled qty in allocated risk + unfilled remainder in pending risk).
10. Stop-gap stress buffer (+15%) reserves gap slippage inside shared risk budget.
11. Daily-loss exhaustion blocks all new entries & pauses recommendations.
12. Evidence & calculation breakdowns present on portfolio and every strategy.
13. Safety invariants preserved (REAL_ORDERS_PERMITTED False, SCHEMA_VERSION == 18).
"""
from __future__ import annotations

from datetime import datetime
from time import time

from fastapi.testclient import TestClient
import pytest

from backend import app as server
from backend import main_brain_allocator as mb
from backend import paper_execution
from backend import strategy_book as sb
from backend.core import SCHEMA_VERSION, Store
from backend.lifecycle import IST
from backend.shortlist_types import HORIZONS
from backend.trading_mode import REAL_ORDERS_PERMITTED


def _seed_cash(store: Store, rupees: float) -> None:
    store.set_setting("cash", str(rupees))


def _make_inputs(store: Store, **overrides) -> dict:
    with store.connect() as conn:
        return mb.collect_main_brain_inputs(conn, **overrides)


# --- 1. Multiple equity levels & ₹0 research-only Multibagger --------------------------------------

@pytest.mark.parametrize("equity_rs", [5_000, 10_000, 25_000, 50_000, 200_000])
def test_dynamic_risk_scales_with_equity_and_multibagger_is_zero_risk(tmp_path, equity_rs):
    store = Store(str(tmp_path / f"eq_{equity_rs}.db"))
    _seed_cash(store, equity_rs)
    inputs = _make_inputs(store, market_regime="NORMAL", atr_pct=1.8, spread_bps=8.0, liquidity_score=0.9)
    with store.connect() as conn:
        cur = sb.load(conn)
    rec = mb.compute_recommendation(inputs, cur)
    strats = rec["recommended_book"]["strategies"]
    budget = rec["shared_risk_budget"]

    for hz in HORIZONS:
        assert strats[hz]["capital_rupees"] is None
    assert strats["multibagger"]["research_only"] is True
    assert strats["multibagger"]["authorized"] is False
    assert strats["multibagger"]["max_positions"] == 0
    assert strats["multibagger"]["max_trade_risk_rupees"] == 0
    assert strats["multibagger"]["risk_per_trade_pct"] == 0.0
    assert budget["research_order_risk_rupees"] == 0.0
    assert budget["per_strategy_max_risk_rupees"]["multibagger"] == 0
    assert budget["ceilings_not_additive"] is True

    # All 6 required risk display metrics present
    for key in (
        "portfolio_risk_rupees",
        "allocated_risk_rupees",
        "remaining_risk_rupees",
        "pending_order_risk_rupees",
        "risk_after_proposed_entries_rupees",
        "per_strategy_max_risk_rupees",
    ):
        assert key in budget

    if equity_rs == 5_000:
        assert strats["intraday"]["max_trade_risk_rupees"] <= 30
        assert strats["swing"]["max_trade_risk_rupees"] <= 55
    elif equity_rs == 10_000:
        assert 40 <= strats["intraday"]["max_trade_risk_rupees"] <= 55
        assert 85 <= strats["swing"]["max_trade_risk_rupees"] <= 105
    elif equity_rs == 200_000:
        assert strats["swing"]["max_trade_risk_rupees"] == 250


# --- 2. Intraday negative OOS expectancy (-0.25R, n=407) suspension & no risk increase -------------

def test_intraday_negative_oos_recommends_suspension_and_never_raises_risk(tmp_path):
    store = Store(str(tmp_path / "neg_oos.db"))
    _seed_cash(store, 50_000)
    sb.authorize(store, "intraday", max_trade_risk_rupees=50, risk_per_trade_pct=0.5)
    now = int(time())
    with store.connect() as conn:
        rows = [
            (f"o{i}", "INFY", "intraday", 100.0, now - 5000 - i, -0.5, -0.5, -0.25, "PAPER", now - 4000 - i)
            for i in range(407)
        ]
        conn.executemany(
            """INSERT INTO candidate_outcomes(candidate_id, symbol, horizon, reference_price, evaluated_at, ret_1d_pct, net_ret_1d_pct, r_multiple, data_source, labeled_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        cur = sb.load(conn)
    rec = mb.compute_recommendation(_make_inputs(store, market_regime="TRENDING_BULL"), cur)
    intra = rec["recommended_book"]["strategies"]["intraday"]
    assert intra["authorized"] is False
    assert intra["max_positions"] == 0
    assert intra["max_trade_risk_rupees"] <= 25  # cut from Rs 50, NEVER raised to Rs 154!
    assert intra["min_score"] >= 75
    assert intra["min_reward_risk"] >= 1.9
    assert any("INTRADAY:NEGATIVE_OOS_NO_RISK_INCREASE" in x for x in rec["safety_clamps"])
    assert any("INTRADAY:NEGATIVE_OOS_SUSPENSION_RECOMMENDED" in x for x in rec["safety_clamps"])
    assert rec["calculation_breakdown"]["intraday"]["suspension_recommended"] is True
    assert rec["calculation_breakdown"]["intraday"]["negative_oos_cap_applied"] is True
    # Calibrated confidence MUST drop on negative OOS edge
    assert rec["confidence"] <= 0.45
    assert rec["confidence_calibration"]["calibration_status"] == "DEGRADED_NEGATIVE_EDGE"
    assert rec["confidence_calibration"]["llm_self_report_used"] is False


# --- 3. Volatility, regimes, insufficient cash, daily loss exhaustion & E-Stop ---------------------

def test_regimes_volatility_spread_and_liquidity_tighten_safely(tmp_path):
    store = Store(str(tmp_path / "reg.db"))
    _seed_cash(store, 10_000)
    with store.connect() as conn:
        cur = sb.load(conn)

    bull = mb.compute_recommendation(_make_inputs(store, market_regime="TRENDING_BULL", atr_pct=1.5), cur)
    chop = mb.compute_recommendation(_make_inputs(store, market_regime="QUIET_CHOP", atr_pct=1.5), cur)
    stress = mb.compute_recommendation(_make_inputs(store, market_regime="HIGH_VOL_STRESS", atr_pct=6.0, spread_bps=40.0, liquidity_score=0.35), cur)

    b_int = bull["recommended_book"]["strategies"]["intraday"]
    c_int = chop["recommended_book"]["strategies"]["intraday"]
    s_int = stress["recommended_book"]["strategies"]["intraday"]

    assert c_int["risk_per_trade_pct"] < b_int["risk_per_trade_pct"]
    assert c_int["min_score"] > b_int["min_score"]
    assert c_int["min_reward_risk"] > b_int["min_reward_risk"]
    assert s_int["authorized"] is False and s_int["max_positions"] == 0
    assert stress["recommended_book"]["strategies"]["swing"]["authorized"] is False
    assert stress["recommended_book"]["strategies"]["short_term"]["authorized"] is False
    assert any("ATR_TIGHTENING" in x for x in stress["safety_clamps"])
    assert any("WIDE_SPREAD_TIGHTENING" in x for x in stress["safety_clamps"])
    assert any("LOW_LIQUIDITY_TIGHTENING" in x for x in stress["safety_clamps"])


def test_insufficient_cash_daily_loss_exhaustion_and_emergency_stop(tmp_path):
    store = Store(str(tmp_path / "cash.db"))
    _seed_cash(store, 200)
    with store.connect() as conn:
        cur = sb.load(conn)
    low_cash_rec = mb.compute_recommendation(_make_inputs(store, market_regime="TRENDING_BULL"), cur)
    assert all(not low_cash_rec["recommended_book"]["strategies"][hz]["authorized"] for hz in HORIZONS)
    assert any("INSUFFICIENT_AVAILABLE_CASH" in x for x in low_cash_rec["safety_clamps"])

    _seed_cash(store, 50_000)
    exhausted_inputs = _make_inputs(store, market_regime="TRENDING_BULL")
    exhausted_inputs["daily_loss_headroom_paise"] = 0
    ex_rec = mb.compute_recommendation(exhausted_inputs, cur)
    assert ex_rec["shared_risk_budget"]["portfolio_risk_rupees"] == 0.0
    assert ex_rec["shared_risk_budget"]["remaining_risk_rupees"] == 0.0
    assert all(not ex_rec["recommended_book"]["strategies"][hz]["authorized"] for hz in HORIZONS)

    store.set_setting("emergency_stop", "true")
    estop_rec = mb.compute_recommendation(_make_inputs(store, market_regime="TRENDING_BULL"), cur)
    assert all(not estop_rec["recommended_book"]["strategies"][hz]["authorized"] for hz in HORIZONS)
    assert "EMERGENCY_STOP_ACTIVE" in estop_rec["safety_clamps"]


# --- 4. Explicit approval boundary, multibagger ₹0 enforcement & restore ---------------------------

def test_never_silently_authorizes_and_approval_lifecycle(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "ap.db"))
    _seed_cash(store, 20_000)
    monkeypatch.setattr(server, "store", store)
    client = TestClient(server.app, base_url="http://127.0.0.1")

    st = client.get("/api/main-brain/state").json()
    assert st["control"]["mode"] == "main_brain_managed"
    assert "confidence_calibration" in st
    assert "calculation_breakdown" in st
    assert "budget_calculations" in st
    assert "correlation_report" in st
    assert all(not cfg["authorized"] for cfg in st["current_config"]["strategies"].values())

    rec_resp = client.post("/api/main-brain/recommend", json={"market_regime": "TRENDING_BULL", "atr_pct": 1.8})
    assert rec_resp.status_code == 200
    pending = rec_resp.json()["pending_approval"]
    assert pending is not None and pending["status"] == "PENDING_APPROVAL"
    assert all(not cfg["authorized"] for cfg in rec_resp.json()["current_config"]["strategies"].values())

    rej = client.post(f"/api/main-brain/proposals/{pending['proposal_id']}/reject", json={"reason": "test_reject"})
    assert rej.status_code == 200 and rej.json()["status"] == "REJECTED"
    assert all(not cfg["authorized"] for cfg in client.get("/api/strategies").json()["strategies"].values())

    body2 = client.post("/api/main-brain/recommend", json={"market_regime": "TRENDING_BULL", "atr_pct": 1.8}).json()
    pid2 = body2["pending_approval"]["proposal_id"]
    assert client.post(f"/api/main-brain/proposals/{pid2}/approve", json={"reason": "test_approve"}).status_code == 200
    applied = client.get("/api/strategies").json()["strategies"]
    assert applied["intraday"]["authorized"] is True
    assert applied["swing"]["authorized"] is True
    assert applied["multibagger"]["authorized"] is False
    assert applied["multibagger"]["research_only"] is True
    assert applied["multibagger"]["max_trade_risk_rupees"] == 0
    assert applied["multibagger"]["risk_per_trade_pct"] == 0.0
    assert all(v["capital_rupees"] is None for v in applied.values())

    # Manual override -> Restore NEVER silently re-enables a disabled strategy
    assert client.put("/api/main-brain/mode", json={"mode": "manual_override", "reason": "test"}).status_code == 200
    s_cur = client.get("/api/strategies").json()
    s_cur["strategies"]["intraday"]["authorized"] = False
    assert client.put("/api/strategies", json=s_cur).status_code == 200

    restored = client.post("/api/main-brain/restore").json()
    assert restored["control"]["mode"] == "main_brain_managed"
    assert restored["current_config"]["strategies"]["intraday"]["authorized"] is False
    assert restored["current_config"]["strategies"]["multibagger"]["max_trade_risk_rupees"] == 0


# --- 5. Shared risk enforcement, partial fills, stop gaps & multi-horizon correlation --------------

def test_partial_fills_and_pending_orders_reduce_remaining_shared_risk(tmp_path):
    store = Store(str(tmp_path / "pf.db"))
    _seed_cash(store, 50_000)
    now = int(time())
    with store.connect() as conn:
        paper_execution.init(conn)
        # Open filled portion (partial fill #1: 5 shares of INFY at Rs 100, stop Rs 96 -> Rs 20 base * 1.15 = Rs 23)
        conn.execute(
            "INSERT INTO positions(symbol, quantity, average_price, updated_at, cost_paise) VALUES (?,?,?,?,?)",
            ("INFY", 5, 100.0, "2026-12-30T10:00:00Z", 50_000),
        )
        conn.execute("INSERT INTO managed_positions(symbol, stop, target) VALUES (?,?,?)", ("INFY", 96.0, 112.0))
        conn.execute("INSERT INTO paper_position_strategy(symbol, horizon, entered) VALUES (?,?,?)", ("INFY", "swing", now))
        # Remaining unfilled portion (5 shares pending at Rs 100, stop Rs 96 -> Rs 20 base * 1.15 = Rs 23)
        conn.execute(
            """INSERT INTO paper_pending_orders
               (id, symbol, side, order_type, quantity, filled_quantity, remaining_quantity,
                limit_price_paise, stop_paise, state, reserved_paise, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("pf-1", "INFY", "BUY", "LIMIT", 10, 5, 5, 10_000, 9_600, "PARTIALLY_FILLED", 50_000, now, now),
        )
        inputs = mb.collect_main_brain_inputs(conn, market_regime="NORMAL", stop_gap_buffer_pct=15.0)
    assert inputs["allocated_risk_paise"] == 2_300  # Rs 23 (includes 15% stop-gap buffer)
    assert inputs["pending_order_risk_paise"] == 2_300  # Rs 23 (unfilled remainder + 15% stop-gap buffer)
    assert inputs["available_cash_paise"] == 5_000_000 - 50_000


def test_overlapping_correlated_holdings_and_shared_budget_enforcement(tmp_path):
    store = Store(str(tmp_path / "corr.db"))
    _seed_cash(store, 50_000)
    sb.authorize(store, "intraday", max_trade_risk_rupees=200, risk_per_trade_pct=1.0)
    sb.authorize(store, "swing", max_trade_risk_rupees=200, risk_per_trade_pct=1.0)
    sb.authorize(store, "short_term", max_trade_risk_rupees=200, risk_per_trade_pct=1.0)
    sb.authorize(store, "long_term", max_trade_risk_rupees=200, risk_per_trade_pct=1.0)
    sb.authorize(store, "multibagger", research_only=True, max_trade_risk_rupees=0, risk_per_trade_pct=0.0)

    # Multi-horizon overlap detection across Swing, Positional, Long-term
    overlap = mb.detect_overlapping_exposure(
        [
            {"symbol": "HDFCBANK", "horizon": "swing", "sector": "BANKING", "cost_paise": 500_000, "risk_paise": 10_000},
            {"symbol": "ICICIBANK", "horizon": "short_term", "sector": "BANKING", "cost_paise": 500_000, "risk_paise": 10_000},
            {"symbol": "SBIN", "horizon": "long_term", "sector": "BANKING", "cost_paise": 500_000, "risk_paise": 10_000},
        ]
    )
    assert len(overlap["multi_horizon_overlaps"]) == 1
    assert overlap["correlated_risk_penalty_paise"] > 0
    assert any("BANKING" in w for w in overlap["warnings"])

    # Simultaneous opportunities with tight shared risk budget + stop-gap buffer
    contexts = [
        {
            "symbol": "INFY", "sector": "IT",
            "market_data": {
                "price": 100.0, "stop_loss": 98.0, "target_price": 106.0, "volume": 5_000_000,
                "quote_age_seconds": 2, "vwap_distance_pct": 0.4, "rvol": 2.0,
                "momentum_bullish": True, "market_trend": "BULLISH", "turnover_rupees": 50_000_000,
            },
        },
        {
            "symbol": "TCS", "sector": "IT",
            "market_data": {
                "price": 200.0, "stop_loss": 190.0, "target_price": 225.0, "volume": 2_000_000,
                "quote_age_seconds": 3, "breakout_signal": True, "daily_trend": "BULLISH",
                "relative_strength_5d": 2.5, "rvol": 1.6, "turnover_rupees": 40_000_000,
            },
        },
        {
            "symbol": "SMALLCAP", "sector": "TECH",
            "market_data": {"price": 50.0, "stop_loss": 40.0, "target_price": 120.0, "volume": 500_000, "turnover_rupees": 5_000_000},
            "fundamentals": {"age_days": 30, "revenue_growth_pct": 40.0, "dilution_pct": 1.0, "debt_to_equity": 0.1, "has_catalyst": True},
        },
    ]

    with store.connect() as conn:
        book = sb.load(conn)
        inputs = mb.collect_main_brain_inputs(conn, market_regime="TRENDING_BULL", stop_gap_buffer_pct=15.0)
        # Force tight shared risk via daily loss headroom so budget genuinely constrains simultaneous entries
        inputs["daily_loss_headroom_paise"] = 18_000  # Rs 180 shared cap across both IT setups
        result = mb.allocate_opportunities(
            conn, contexts, inputs, book,
            now_ist=datetime(2026, 12, 30, 10, 30, tzinfo=IST),
        )
    ledger = result["risk_ledger"]
    assert ledger["research_order_risk_rupees"] == 0.0
    assert ledger["risk_after_proposed_entries_rupees"] <= ledger["shared_risk_budget_rupees"]
    assert all(a["symbol"] != "SMALLCAP" for a in result["allocations"])
    assert len(result["research_ideas"]) >= 1
    # Verify stop-gap buffer was applied to allocated entries
    ok_allocs = [a for a in result["allocations"] if a["sizing"]["status"] == "OK"]
    assert len(ok_allocs) >= 1
    assert ok_allocs[0]["sizing"]["gap_adjusted_stop_risk_paise"] > ok_allocs[0]["sizing"]["estimated_stop_loss_paise"]

    # Conflicting horizons on same symbol (intraday EXIT vs swing BUY) -> CONFLICT
    conflict_contexts = [
        {**contexts[0], "market_data": {**contexts[0]["market_data"], "breakout_signal": True, "daily_trend": "BULLISH", "relative_strength_5d": 2.5}},
        *contexts[1:],
    ]
    conflict_inputs = {**inputs, "open_positions": [{"symbol": "INFY", "quantity": 1, "cost_paise": 10000, "horizon": "intraday", "sector": "IT", "risk_paise": 200}]}
    with store.connect() as conn:
        c_res = mb.allocate_opportunities(
            conn, conflict_contexts, conflict_inputs, book,
            now_ist=datetime(2026, 12, 30, 15, 22, tzinfo=IST),
        )
    assert any(c["symbol"] == "INFY" and c["verdict"] == "CONFLICT" for c in c_res["conflicts"])


# --- 6. Historical confidence calibration & safety invariants --------------------------------------

def test_confidence_calibration_from_historical_accuracy(tmp_path):
    assert REAL_ORDERS_PERMITTED is False
    assert SCHEMA_VERSION == 18

    store = Store(str(tmp_path / "cal.db"))
    _seed_cash(store, 10_000)
    now = int(time())
    # No data -> humble prior 0.50 (INSUFFICIENT_SAMPLE)
    with store.connect() as conn:
        inp0 = mb.collect_main_brain_inputs(conn)
    assert inp0["confidence_calibration"]["calibration_status"] == "INSUFFICIENT_SAMPLE"
    assert inp0["confidence_calibration"]["calibrated_confidence"] == 0.50
    assert inp0["confidence_calibration"]["llm_self_report_used"] is False

    # 60 accurate, well-calibrated resolved predictions -> CALIBRATED & > 0.50
    with store.connect() as conn:
        conn.executemany(
            """INSERT INTO learning_agent_predictions
               (symbol, agent, direction, horizon, probability, abstain, realized_outcome, brier_score, data_source, created_at, scored_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [("INFY", "Momentum", "UP", "intraday", 0.78, 0, 1.2 if i < 48 else -0.5, 0.05 if i < 48 else 0.61, "PAPER", now - 2000 - i, now - 1000 - i) for i in range(60)],
        )
        inp1 = mb.collect_main_brain_inputs(conn)
    cal1 = inp1["confidence_calibration"]
    assert cal1["calibration_status"] == "CALIBRATED"
    assert cal1["source"] == "RESOLVED_PREDICTIONS"
    assert cal1["calibrated_confidence"] > 0.55
    assert cal1["empirical_accuracy"] == pytest.approx(0.80, abs=0.01)
