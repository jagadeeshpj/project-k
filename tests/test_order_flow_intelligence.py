"""Comprehensive tests for Order Flow + Order Block Intelligence (Phases 1–9)."""

from __future__ import annotations

from datetime import datetime
from time import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import order_blocks as ob
from backend import order_flow_alerts as ofa
from backend import order_flow_backtest as ofb
from backend import order_flow_engine as ofe
from backend import order_flow_ranking as ofr
from backend import order_flow_store as ofs
from backend.core import SCHEMA_VERSION, Store, verify_audit_chain
from backend.engine import ROLES
from backend.lifecycle import IST
from backend.order_flow_routes import order_flow_router
from backend.order_flow_service import OrderFlowService


def _mk_bars(prices, *, start_ts=None, step=300, vol=1000):
    if start_ts is None:
        start_ts = int(datetime(2026, 12, 18, 10, 0, tzinfo=IST).timestamp())
    bars = []
    for i, (o, h, l, c) in enumerate(prices):
        bars.append({"time": start_ts + i * step, "open": o, "high": h, "low": l, "close": c, "volume": vol})
    return bars


def _bull_ob_bars(*, start_ts=None, step=300, forming_extra=False, mitigate=False, retest_hold=False, oversized=False):
    # 7 quiet bars around 100..101 (avg range ~1.0)
    seq = [
        (100.0, 100.8, 99.8, 100.5),
        (100.5, 101.0, 100.0, 100.3),
        (100.3, 100.9, 99.9, 100.6),
        (100.6, 101.0, 100.0, 100.2),
        (100.2, 100.8, 99.8, 100.4),
        (100.4, 101.0, 100.0, 100.5),
        (100.5, 100.9, 99.9, 100.3),
    ]
    # Origin bearish candle (OB zone)
    if oversized:
        seq.append((103.5, 103.8, 99.5, 99.8))  # width 4.3 > 2.5 ATR
    else:
        seq.append((100.4, 100.6, 99.6, 99.8))  # bearish origin candle (width 1.0 ~= 1.0 ATR)
    # Strong upward impulse breaking prior 7-bar high (101.0) by >= 1.8 * avg_range (~1.8)
    seq.append((99.9, 102.6, 99.8, 102.4))  # 102.4 - 99.6 = 2.8 >= 1.8
    # Follow-through away from zone
    seq.append((102.4, 102.8, 102.0, 102.5))
    if retest_hold:
        seq.append((102.2, 102.3, 100.2, 101.4))  # dips into 99.6..100.6 and holds above
    if mitigate:
        seq.append((101.0, 101.1, 98.8, 99.0))  # closes below 99.6 invalidation
    if forming_extra:
        # Still-forming huge bar that would create a fake block if not ignored
        seq.append((99.0, 110.0, 98.9, 109.5))
    return _mk_bars(seq, start_ts=start_ts, step=step, vol=2500)


# --- Phase 1: Order Flow & Volume Profile ---

def test_aggressor_tape_quote_and_tick_rules_and_session_reset():
    tape = ofe.AggressorTape(min_samples=3)
    t0 = int(datetime(2026, 12, 18, 10, 0, tzinfo=IST).timestamp())
    # Seed initial quote (ask=101, bid=100, vol=1000)
    tape.on_tick("INFY", {"price": 100.5, "volume": 1000, "trade_time": t0, "depth": ((100.0, 50, 101.0, 50),)})
    # Below minimum samples -> buy_pct MUST be None
    tape.on_tick("INFY", {"price": 101.0, "volume": 1200, "trade_time": t0 + 1, "depth": ((100.0, 50, 101.0, 50),)})
    s1 = tape.snapshot("INFY")
    assert s1["buy_pct"] is None and s1["buy_pct_source"] == "INSUFFICIENT_SAMPLES"
    # More aggressive buys lifting the ask (quote rule)
    tape.on_tick("INFY", {"price": 101.2, "volume": 1500, "trade_time": t0 + 2, "depth": ((100.5, 50, 101.5, 50),)})
    tape.on_tick("INFY", {"price": 100.5, "volume": 1600, "trade_time": t0 + 3, "depth": ((100.5, 50, 101.5, 50),)})
    s2 = tape.snapshot("INFY")
    assert s2["sample_count"] == 3
    assert s2["buy_pct"] is not None and s2["buy_pct"] > 50.0
    assert s2["buy_pct_source"] == "TAPE_QUOTE_RULE"
    assert s2["cvd"] == 400.0  # +200 + 300 - 100
    assert s2["coverage_pct"] == 100.0
    # Next day resets cleanly
    t_next = int(datetime(2026, 12, 19, 9, 20, tzinfo=IST).timestamp())
    tape.on_tick("INFY", {"price": 105.0, "volume": 100, "trade_time": t_next, "depth": ()})
    assert tape.snapshot("INFY")["sample_count"] == 0


def test_order_book_imbalance_never_counts_as_aggressive_buy_pct():
    imb = ofe.compute_order_book_imbalance(((100.0, 800, 100.5, 200),), ltp=100.2)
    assert imb["imbalance_pct"] == 60.0
    assert imb["book_buy_pct_display_only"] == 80.0
    assert imb["spread_bps"] is not None and imb["spread_bps"] > 0

    checks = ofe.evaluate_five_checks(
        ltp=100.2, vwap=100.0, poc=100.0,
        buy_pct=80.0, buy_pct_source="RESTING_BOOK",
        cvd=None, imbalance_pct=imb["imbalance_pct"],
    )
    buy_chk = next(c for c in checks["checks"] if c["name"] == "buy_pct")
    assert buy_chk["direction"] == "UNKNOWN"  # resting book explicitly refused!
    assert checks["unknown_count"] == 2  # buy_pct + cvd


def test_missing_data_is_unknown_never_bearish():
    checks = ofe.evaluate_five_checks(
        ltp=None, vwap=None, poc=None, buy_pct=None, cvd=None, imbalance_pct=None
    )
    assert checks["direction"] == "NEUTRAL"
    assert checks["bear_count"] == 0
    assert checks["unknown_count"] == 5
    assert checks["confluence"] == "0/0"


def test_volume_profile_poc_value_area_and_vwap():
    bars = _mk_bars([
        (100.0, 102.0, 99.0, 101.0),
        (101.0, 101.5, 100.5, 101.2),
        (101.0, 101.4, 100.6, 101.1),
        (101.0, 103.0, 100.8, 102.5),
    ], vol=5000)
    vp = ofe.build_volume_profile(bars)
    assert vp["source"] == "CANDLE_PROFILE"
    assert vp["poc"] is not None
    assert vp["val"] <= vp["poc"] <= vp["vah"]
    assert vp["vwap"] is not None
    assert vp["coverage_pct"] == 100.0


def test_flow_strength_cross_sectional_scoring():
    c1 = ofe.evaluate_five_checks(ltp=105, vwap=100, poc=101, buy_pct=65, buy_pct_source="TAPE_QUOTE_RULE", cvd=50000, imbalance_pct=35)
    c2 = ofe.evaluate_five_checks(ltp=95, vwap=100, poc=99, buy_pct=32, buy_pct_source="TAPE_QUOTE_RULE", cvd=-60000, imbalance_pct=-40)
    res = ofe.score_universe_flow([
        {"symbol": "BULL1", "buy_pct": 65, "rupee_flow_cr": 5.0, "imbalance_pct": 35, "vwap_pct": 5.0, "atr_pct": 1.5, "change_pct": 3.0, **c1},
        {"symbol": "BEAR1", "buy_pct": 32, "rupee_flow_cr": -6.0, "imbalance_pct": -40, "vwap_pct": -5.0, "atr_pct": 1.5, "change_pct": -3.2, **c2},
    ])
    assert len(res["bullish"]) == 1 and res["bullish"][0]["flow_strength"] >= 80.0
    assert len(res["bearish"]) == 1 and res["bearish"][0]["flow_strength"] >= 80.0


# --- Phase 2: Order Block Detection ---

def test_order_block_closed_candle_only_ignores_forming_bar():
    bars = _bull_ob_bars(forming_extra=True)
    last_bar_time = bars[-1]["time"]
    # `now` is inside the last bar -> it MUST be ignored
    res = ob.detect_order_blocks(bars, interval_seconds=300, now=last_bar_time + 60, enforce_distance_cap=False)
    assert res["ignored_forming_bar"] is True
    assert res["closed_bar_count"] == len(bars) - 1
    assert any(b["side"] == "BULL" and b["status"] == "UNTESTED" for b in res["active"])


def test_order_block_retest_held_mitigation_and_oversized_exclusion():
    now_end = int(datetime(2026, 12, 18, 13, 0, tzinfo=IST).timestamp())
    held_res = ob.detect_order_blocks(_bull_ob_bars(retest_hold=True), interval_seconds=300, now=now_end, current_price=101.2, enforce_distance_cap=False)
    assert any(b["status"] == "RETESTED_HELD" and b["active"] for b in held_res["active"])

    mit_res = ob.detect_order_blocks(_bull_ob_bars(mitigate=True), interval_seconds=300, now=now_end, enforce_distance_cap=False)
    assert not any(b["status"] == "MITIGATED" for b in mit_res["active"])
    assert any(b["status"] == "MITIGATED" and "MITIGATED" in b["exclusion_reason"] for b in mit_res["excluded"])

    big_res = ob.detect_order_blocks(_bull_ob_bars(oversized=True), interval_seconds=300, now=now_end, enforce_distance_cap=False)
    assert all(b["zone_width_atr"] < ob.MAX_ZONE_ATR for b in big_res["active"])


# --- Phase 3: Setup Ranking & Gates ---

def test_setup_ranking_modes_freshness_gate_and_impulse_penalty():
    now = int(time())
    items = [
        {"symbol": "GOOD", "direction": "BULL", "agree": 5, "available_checks": 5, "flow_strength": 82.0, "change_pct": 2.1,
         "data_source": "LIVE", "data_age_seconds": 5, "liquidity_score": 70, "as_of": now,
         "best_ob": {"active": True, "side": "BULL", "status": "IN_ZONE", "distance_pct": 0.0, "quality_score": 88, "impulse_strength": 2.1}},
        {"symbol": "EXHAUSTED", "direction": "BULL", "agree": 5, "available_checks": 5, "flow_strength": 82.0, "change_pct": 2.1,
         "data_source": "LIVE", "data_age_seconds": 5, "liquidity_score": 70, "as_of": now,
         "best_ob": {"active": True, "side": "BULL", "status": "IN_ZONE", "distance_pct": 0.0, "quality_score": 60, "impulse_strength": 6.8}},
        {"symbol": "STALE", "direction": "BULL", "agree": 5, "available_checks": 5, "flow_strength": 95.0, "change_pct": 4.0,
         "data_source": "LIVE", "data_age_seconds": 600, "liquidity_score": 70, "as_of": now - 600},
    ]
    r_best = ofr.rank_setups(items, mode="best_setup", allow_historical=False)
    assert [x["symbol"] for x in r_best["bullish"]] == ["GOOD", "EXHAUSTED"]
    assert all(x["buy_eligible"] is False for x in r_best["bullish"])
    assert r_best["excluded"][0]["symbol"] == "STALE"
    r_flow = ofr.rank_setups(items, mode="strongest_flow")
    assert r_flow["mode"] == "strongest_flow"
    r_mom = ofr.rank_setups(items, mode="momentum_flow")
    assert r_mom["mode"] == "momentum_flow"


# --- Phase 4: Smart Alerts & Cooldown Suppression ---

def test_smart_alerts_cooldown_suppression_and_ack(tmp_path):
    store = Store(str(tmp_path / "alerts.db"))
    now = int(time())
    prev = {"ltp": 99.5, "vwap": 100.0, "poc": 99.8, "cvd": 1000.0, "liquidity_score": 80.0}
    curr = {
        "symbol": "INFY", "exchange": "NSE", "data_source": "LIVE", "data_age_seconds": 2.0,
        "ltp": 101.0, "vwap": 100.0, "poc": 100.2, "buy_pct": 72.0, "buy_pct_source": "TAPE_QUOTE_RULE",
        "cvd": 4000.0, "imbalance_pct": 65.0, "liquidity_score": 30.0, "flow_strength": 85.0,
        "agree": 5, "confluence": "5/5", "direction": "BULL",
        "best_ob": {"active": True, "side": "BULL", "status": "IN_ZONE", "zone_low": 100.5, "zone_high": 101.2,
                    "distance_pct": 0.0, "quality_score": 82, "invalidation_level": 100.0, "reference_stop": 99.7, "vwap_aligned": True},
    }
    cands = ofa.evaluate_alerts_for_symbol(curr, prev, now=now)
    types = {c["alert_type"] for c in cands}
    assert {"STRONG_BULLISH_FLOW", "OB_RETEST", "VWAP_RECLAIM", "POC_RECLAIM", "AGGRESSIVE_DOMINANCE", "ABNORMAL_OB_IMBALANCE", "LIQUIDITY_DETERIORATION"} <= types

    with store.connect() as conn:
        first = ofa.persist_alerts(conn, cands, cooldown_seconds=300, now=now)
        second = ofa.persist_alerts(conn, cands, cooldown_seconds=300, now=now + 60)
        assert len(first) == len(cands)
        assert second == []  # duplicate cooldown suppressed!
        acked = ofs.acknowledge_alert(conn, first[0]["id"], now=now + 10)
        assert acked["acknowledged"] is True


# --- Phase 5: Cost-Aware Backtester ---

def test_backtest_costs_is_oos_split_and_honest_verdict():
    bars = []
    start = int(datetime(2026, 11, 2, 10, 0, tzinfo=IST).timestamp())
    for i in range(180):
        base = 100.0 + (i % 15) * 0.4 + (i // 15) * 0.3
        if i % 12 == 7:
            bars.append({"time": start + i * 300, "open": base + 0.3, "high": base + 0.5, "low": base - 0.5, "close": base - 0.3, "volume": 3000})
        elif i % 12 == 8:
            bars.append({"time": start + i * 300, "open": base - 0.2, "high": base + 2.8, "low": base - 0.3, "close": base + 2.6, "volume": 5000})
        else:
            bars.append({"time": start + i * 300, "open": base, "high": base + 0.6, "low": base - 0.4, "close": base + 0.1, "volume": 2000})
    bt = ofb.run_order_flow_backtest({"INFY": bars}, mode="flow_only", min_confluence=3, slippage_bps=5.0, product="intraday")
    assert bt["overall"]["sample_count"] > 0
    assert bt["overall"]["total_cost_pct"] > 0.10  # brokerage/STT/fees + 10bps round-trip slippage
    assert bt["in_sample"]["sample_count"] + bt["out_of_sample"]["sample_count"] == bt["overall"]["sample_count"]
    assert bt["edge_verdict"] in ("INSUFFICIENT_EVIDENCE", "POSITIVE_OOS_CANDIDATE", "BEATS_CONTROL_BELOW_COSTS", "NO_EDGE_AFTER_COSTS")


# --- Phases 6, 7, 8, 9: API, AI Specialist Integration, Schema & Safety ---

def test_order_flow_api_ai_evidence_and_safety_invariants(tmp_path):
    store = Store(str(tmp_path / "of_api.db"))
    with store.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert verify_audit_chain(conn, store.checkpoint_dir)["ok"] is True

    svc = OrderFlowService(lambda: store, None, lambda: True)
    app = FastAPI()
    app.include_router(order_flow_router(svc))
    client = TestClient(app, base_url="http://127.0.0.1:8000")

    r_flow = client.get("/api/order-flow/market-flow?mode=best_setup")
    assert r_flow.status_code == 200
    d_flow = r_flow.json()
    assert d_flow["real_broker_order_available"] is False
    assert d_flow["quote_overall"] == "SIMULATED"
    assert d_flow["counts"]["total"] >= 1

    r_vp = client.get("/api/order-flow/volume-profile/INFY?interval=5m")
    assert r_vp.status_code == 200
    assert r_vp.json()["profile"]["poc"] is not None

    r_ob = client.get("/api/order-flow/order-blocks?interval=5m")
    assert r_ob.status_code == 200 and "active" in r_ob.json()

    r_bt = client.post("/api/order-flow/backtest", json={"mode": "flow_only", "min_confluence": 3})
    assert r_bt.status_code == 200 and "edge_verdict" in r_bt.json()

    r_edge = client.get("/api/order-flow/edge")
    assert r_edge.status_code == 200 and len(r_edge.json()["backtests"]) == 1

    # AI Specialist integration: deterministic (0 LLM tokens), exact 5 roles preserved
    assert len(ROLES) == 5
    assert "order-flow" in ROLES["Momentum"].lower()
    assert "order-flow" in ROLES["Quantitative"].lower()
    ev = svc.symbol_ai_evidence("INFY")
    assert ev is not None and "confluence" in ev and ev["data_source"] == "SIMULATED"
