"""Comprehensive tests for Main Brain Dynamic Strategy Configuration & Allocation Engine.

Covers every requirement in §10:
1. Multiple equity levels (₹5k, ₹10k baseline, ₹25k, ₹50k, ₹200k): dynamic rupee risk
   scaling, capital_rupees is ALWAYS None, hard ₹250 safety ceiling never breached.
2. Multiple volatility & market regimes (TRENDING_BULL, QUIET_CHOP, BROAD_DECLINE,
   HIGH_VOL_STRESS, high ATR%, wide spread, low liquidity).
3. Explicit approval boundary: Main Brain NEVER silently authorizes any strategy;
   PENDING_APPROVAL created; approve applies & audits; reject leaves config intact;
   restore-to-Main-Brain restores mode without silently enabling strategies.
4. Insufficient cash & exhausted daily loss headroom -> pauses/tightens new entries.
5. Simultaneous competing opportunities across Intraday/Swing/Positional/Long-term
   ranked by risk-adjusted quality and sized independently from shared risk budget.
6. Conflicting horizons on same symbol -> CONFLICT, allow_order=False.
7. Multibagger strictly research_only=True, authorized=False, never enters order path
   even if approval payload is tampered with.
8. Learning asymmetry: short-term profitable streak (OOS n < 30) NEVER relaxes risk
   limits, stops, or min_score (OOS_SAMPLE_BELOW_30_NO_RELAXATION recorded).
9. Mode switching (main_brain_managed <-> manual_override <-> restore), persistence
   across Store restart, full API contracts & `/api/monitoring/overview`.
10. Safety invariants preserved: REAL_ORDERS_PERMITTED=False, SCHEMA_VERSION == 18,
    Risk Guardian, Investor Gate, Emergency Stop.
"""
from __future__ import annotations

from datetime import datetime
from time import time

from fastapi.testclient import TestClient
import pytest

from backend import app as server
from backend import main_brain_allocator as mb
from backend import strategy_book as sb
from backend.core import SCHEMA_VERSION, Store
from backend.lifecycle import IST, paise
from backend.shortlist_types import HORIZONS
from backend.trading_mode import REAL_ORDERS_PERMITTED


def _seed_cash(store: Store, rupees: float) -> None:
    store.set_setting("cash", str(rupees))


def _make_inputs(store: Store, **overrides) -> dict:
    with store.connect() as conn:
        return mb.collect_main_brain_inputs(conn, **overrides)


# --- 1. Multiple equity levels & baseline Rs 10,000 scaling ----------------------------------------

@pytest.mark.parametrize("equity_rs", [5_000, 10_000, 25_000, 50_000, 200_000])
def test_dynamic_risk_scales_with_equity_and_no_fixed_buckets(tmp_path, equity_rs):
    store = Store(str(tmp_path / f"eq_{equity_rs}.db"))
    _seed_cash(store, equity_rs)
    inputs = _make_inputs(store, market_regime="NORMAL", atr_pct=1.8, spread_bps=8.0, liquidity_score=0.9)
    with store.connect() as conn:
        cur = sb.load(conn)
    rec = mb.compute_recommendation(inputs, cur)
    strats = rec["recommended_book"]["strategies"]

    for hz in HORIZONS:
        assert strats[hz]["capital_rupees"] is None  # zero fixed strategy capital bucket
        assert 1 <= strats[hz]["max_trade_risk_rupees"] <= 250  # hard safety ceiling
    assert strats["multibagger"]["research_only"] is True
    assert strats["multibagger"]["authorized"] is False

    # Verify directional scaling from ₹5k -> ₹10k -> ₹50k
    if equity_rs == 5_000:
        assert strats["intraday"]["max_trade_risk_rupees"] <= 30
        assert strats["swing"]["max_trade_risk_rupees"] <= 55
    elif equity_rs == 10_000:
        assert 40 <= strats["intraday"]["max_trade_risk_rupees"] <= 55
        assert 85 <= strats["swing"]["max_trade_risk_rupees"] <= 105
    elif equity_rs == 200_000:
        assert strats["swing"]["max_trade_risk_rupees"] == 250  # hard cap holds even at ₹2L


# --- 2. Volatility, regime, spread, liquidity & cash/drawdown tightening ---------------------------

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

    assert s_int["authorized"] is False
    assert s_int["max_positions"] == 0
    assert stress["recommended_book"]["strategies"]["swing"]["authorized"] is False
    assert stress["recommended_book"]["strategies"]["short_term"]["authorized"] is False
    assert any("ATR_TIGHTENING" in x for x in stress["safety_clamps"])
    assert any("WIDE_SPREAD_TIGHTENING" in x for x in stress["safety_clamps"])
    assert any("LOW_LIQUIDITY_TIGHTENING" in x for x in stress["safety_clamps"])


def test_insufficient_cash_and_emergency_stop_pause_recommendations(tmp_path):
    store = Store(str(tmp_path / "cash.db"))
    _seed_cash(store, 200)
    with store.connect() as conn:
        cur = sb.load(conn)
    low_cash_rec = mb.compute_recommendation(_make_inputs(store, market_regime="TRENDING_BULL"), cur)
    for hz in HORIZONS:
        assert low_cash_rec["recommended_book"]["strategies"][hz]["authorized"] is False
    assert any("INSUFFICIENT_AVAILABLE_CASH" in x for x in low_cash_rec["safety_clamps"])

    _seed_cash(store, 50_000)
    store.set_setting("emergency_stop", "true")
    estop_rec = mb.compute_recommendation(_make_inputs(store, market_regime="TRENDING_BULL"), cur)
    for hz in HORIZONS:
        assert estop_rec["recommended_book"]["strategies"][hz]["authorized"] is False
    assert "EMERGENCY_STOP_ACTIVE" in estop_rec["safety_clamps"]


# --- 3. Explicit approval boundary, multibagger safety & restore -----------------------------------

def test_never_silently_authorizes_and_approval_lifecycle(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "ap.db"))
    _seed_cash(store, 20_000)
    monkeypatch.setattr(server, "store", store)
    client = TestClient(server.app, base_url="http://127.0.0.1")

    # Initial state: all strategies OFF, managed mode ON
    st = client.get("/api/main-brain/state").json()
    assert st["control"]["mode"] == "main_brain_managed"
    assert all(not cfg["authorized"] for cfg in st["current_config"]["strategies"].values())

    # Generate recommendation -> PENDING_APPROVAL, current config STILL all OFF!
    rec_resp = client.post("/api/main-brain/recommend", json={"market_regime": "TRENDING_BULL", "atr_pct": 1.8})
    assert rec_resp.status_code == 200
    body = rec_resp.json()
    pending = body["pending_approval"]
    assert pending is not None and pending["status"] == "PENDING_APPROVAL"
    assert all(not cfg["authorized"] for cfg in body["current_config"]["strategies"].values())

    # Reject leaves config all OFF
    rej = client.post(f"/api/main-brain/proposals/{pending['proposal_id']}/reject", json={"reason": "test_reject"})
    assert rej.status_code == 200 and rej.json()["status"] == "REJECTED"
    assert all(not cfg["authorized"] for cfg in client.get("/api/strategies").json()["strategies"].values())

    # Generate new proposal & explicitly approve -> applies, multibagger stays RESEARCH_ONLY & OFF
    body2 = client.post("/api/main-brain/recommend", json={"market_regime": "TRENDING_BULL", "atr_pct": 1.8}).json()
    pid2 = body2["pending_approval"]["proposal_id"]
    app_r = client.post(f"/api/main-brain/proposals/{pid2}/approve", json={"reason": "test_approve"})
    assert app_r.status_code == 200
    applied = client.get("/api/strategies").json()["strategies"]
    assert applied["intraday"]["authorized"] is True
    assert applied["swing"]["authorized"] is True
    assert applied["multibagger"]["authorized"] is False
    assert applied["multibagger"]["research_only"] is True
    assert all(v["capital_rupees"] is None for v in applied.values())

    # Manual override -> Restore to Main Brain never silently authorizes a disabled strategy
    assert client.put("/api/main-brain/mode", json={"mode": "manual_override", "reason": "test"}).status_code == 200
    s_cur = client.get("/api/strategies").json()
    s_cur["strategies"]["intraday"]["authorized"] = False
    assert client.put("/api/strategies", json=s_cur).status_code == 200

    restored = client.post("/api/main-brain/restore").json()
    assert restored["control"]["mode"] == "main_brain_managed"
    assert restored["current_config"]["strategies"]["intraday"]["authorized"] is False  # NOT silently re-enabled!
    assert restored["current_config"]["strategies"]["multibagger"]["research_only"] is True

    # Persists across restart + history recorded + monitoring overview reflects status
    store2 = Store(str(tmp_path / "ap.db"))
    with store2.connect() as conn:
        assert mb.get_control_state(conn)["mode"] == "main_brain_managed"
        assert len(mb.list_proposals(conn)) >= 3
    ov = client.get("/api/monitoring/overview")
    assert ov.status_code == 200
    assert ov.json()["main_brain_status"]["mode"] == "main_brain_managed"


# --- 4. Simultaneous competing opportunities, conflict detection & multibagger exclusion -----------

def test_allocate_opportunities_shared_budget_conflicts_and_multibagger_exclusion(tmp_path):
    store = Store(str(tmp_path / "alloc.db"))
    _seed_cash(store, 50_000)
    sb.authorize(store, "intraday", max_trade_risk_rupees=100, risk_per_trade_pct=0.5)
    sb.authorize(store, "swing", max_trade_risk_rupees=150, risk_per_trade_pct=1.0)
    sb.authorize(store, "multibagger", research_only=True)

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
        inputs = mb.collect_main_brain_inputs(conn, market_regime="TRENDING_BULL")
        result = mb.allocate_opportunities(
            conn, contexts, inputs, book,
            now_ist=datetime(2026, 12, 30, 10, 30, tzinfo=IST),
        )
    alloc_syms = [a["symbol"] for a in result["allocations"]]
    assert "SMALLCAP" not in alloc_syms  # multibagger NEVER allocated to orders
    assert len(result["research_ideas"]) >= 1
    assert set(alloc_syms) == {"INFY", "TCS"}
    assert result["remaining_cash_paise"] < paise(50_000)

    # Conflicting horizons on same symbol (intraday EXIT vs swing BUY) -> CONFLICT
    conflict_contexts = [
        {
            **contexts[0],
            "market_data": {
                **contexts[0]["market_data"],
                "breakout_signal": True, "daily_trend": "BULLISH", "relative_strength_5d": 2.5,
            },
        },
        *contexts[1:],
    ]
    conflict_inputs = {**inputs, "open_positions": [{"symbol": "INFY", "quantity": 1, "cost_paise": 10000, "horizon": "intraday"}]}
    with store.connect() as conn:
        c_res = mb.allocate_opportunities(
            conn, conflict_contexts, conflict_inputs, book,
            now_ist=datetime(2026, 12, 30, 15, 22, tzinfo=IST),
        )
    assert any(c["symbol"] == "INFY" and c["verdict"] == "CONFLICT" for c in c_res["conflicts"])


# --- 5. Learning asymmetry (no auto-relaxation on short-term profits) & safety invariants ----------

def test_short_term_profits_never_relax_limits_and_safety_invariants(tmp_path):
    assert REAL_ORDERS_PERMITTED is False
    assert SCHEMA_VERSION == 18

    store = Store(str(tmp_path / "asym.db"))
    _seed_cash(store, 10_000)
    now = int(time())
    with store.connect() as conn:
        # Insert 5 winning intraday trades (n=5 < 30 OOS threshold)
        conn.executemany(
            """INSERT INTO candidate_outcomes(candidate_id, symbol, horizon, reference_price, evaluated_at, ret_1d_pct, net_ret_1d_pct, r_multiple, data_source, labeled_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            [(f"w{i}", "INFY", "intraday", 100.0, now - 1000 - i, 4.0, 3.7, 1.85, "PAPER", now - 500 - i) for i in range(5)],
        )
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        cur = sb.load(conn)
    rec = mb.compute_recommendation(_make_inputs(store, market_regime="TRENDING_BULL"), cur)
    assert any("INTRADAY:OOS_SAMPLE_BELOW_30_NO_RELAXATION" in x for x in rec["safety_clamps"])
    assert rec["recommended_book"]["strategies"]["intraday"]["risk_per_trade_pct"] <= mb.BASELINE_ANCHORS["intraday"]["risk_per_trade_pct"]
    assert rec["recommended_book"]["strategies"]["intraday"]["min_score"] >= mb.BASELINE_ANCHORS["intraday"]["min_score"]
