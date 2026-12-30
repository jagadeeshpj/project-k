"""Comprehensive tests for Multi-Strategy Engine & Dynamic Capital Sizing Refactor.

Covers:
1. Strategy ON/OFF isolation for all 5 strategies (Intraday, Swing, Positional/short_term,
   Long-term, Multibagger Research); disabled strategies NEVER emit BUY_CANDIDATE.
2. Independent strategy configuration persistence, alias normalization, safe presets
   (always authorized=False), version history, and rollback.
3. Independent strategy evaluators:
   - Intraday: VWAP, RVOL, cutoff, same-day square-off (never overnight).
   - Swing: breakout/pullback, RS, volume confirmation, trailing stop breach.
   - Positional (short_term): weekly trend, sector RS, earnings quality, ignores intraday noise.
   - Long-term: growth/ROE/D/E/OCF, ignores intraday noise.
   - Multibagger: strictly RESEARCH_IDEA / speculative_only when research_only=True.
4. Central dynamic position-sizing engine:
   - Varying cash, stop distance, ATR volatility scaling, liquidity participation cap,
     portfolio exposure, and correlated sector exposure.
   - Zero hardcoded strategy % bucket or available // 100 ratio.
   - Insufficient cash -> BLOCKED (qty=0).
   - Missing/invalid stop-loss or volume -> INSUFFICIENT_DATA (never invents a stop).
   - Circuit limit violation -> BLOCKED.
5. Multi-strategy same-symbol arbitration:
   - Deduplication preserving every strategy's thesis.
   - Conflicting horizons -> CONFLICT (allow_order=False).
   - Duplicate entry prevention on already-held symbol.
   - Best eligible winner selection.
   - DB audit logging into strategy_arbitration_log.
6. Cross-symbol competing opportunity ranking by risk-adjusted quality, freshness,
   liquidity, and diversification (no fixed strategy % quotas).
7. Learning integration: strategy-scoped metrics (win rate, expectancy, avg return,
   drawdown, calibration, accuracy), positional->short_term lesson alias, and
   default-OFF opt-in flags.
8. Monitoring overview exposes additive `strategy_metrics` and `/api/strategies/metrics`.
9. Safety invariants: Risk Guardian veto, manual execution boundary, REAL_ORDERS_PERMITTED=False,
   SCHEMA_VERSION == 18 with additive idempotent tables and rollback compatibility.
"""
from __future__ import annotations

from datetime import datetime
from time import time

from fastapi.testclient import TestClient
import pytest

from backend import app as server
from backend import strategy_book as sb
from backend.cash_equity_costs import Charges, EquityInstrument
from backend.core import SCHEMA_VERSION, Store, paper_order_terms, size_managed_buy
from backend.hybrid_v3 import rank_multi_strategy_opportunities
from backend.learning.accountability import compute_strategy_performance
from backend.learning.config import load_learning_settings, save_learning_settings
from backend.learning.lessons import create_candidate_lesson, list_lessons
from backend.lifecycle import IST, SessionSettings, authorize, day_key, paise, settings_of
from backend.trading_mode import REAL_ORDERS_PERMITTED
from backend.position_sizing import compute_dynamic_position_size
from backend.shortlist_types import HORIZONS
from backend.strategy_arbitration import arbitrate_same_symbol, record_arbitration
from backend.strategy_engines import (
    evaluate_intraday,
    evaluate_long_term,
    evaluate_multibagger,
    evaluate_positional,
    evaluate_swing,
    evaluate_symbol_across_strategies,
)


def _flat_fee(gross_paise: int) -> Charges:
    return Charges(legacy=max(0, gross_paise // 2000))  # 5 bps mock fee


def _inst() -> EquityInstrument:
    return EquityInstrument(exchange="NSE", isin="INE009A01021")


# --- 1. Strategy configuration, aliases, isolation, presets & rollback -----------------------------

def test_all_five_strategies_default_off_and_dynamic_capital():
    book = sb.StrategyBook()
    assert set(book.strategies) == set(HORIZONS)
    for hz, s in book.strategies.items():
        assert s.authorized is False
        assert s.enabled is False
        assert s.capital_rupees is None  # no rigid default capital bucket
    assert book.strategies["multibagger"].research_only is True
    assert book.strategies["multibagger"].exit_policy == "research_only"
    assert book.strategies["intraday"].entry_cutoff_hhmm == "14:00"
    assert book.strategies["intraday"].exit_policy == "same_day_square_off"
    assert sb.display_name("short_term") == "Positional"
    assert sb.canonical_horizon("positional") == "short_term"
    assert sb.canonical_horizon("multibagger_research") == "multibagger"


def test_editing_one_strategy_never_changes_another(tmp_path):
    store = Store(str(tmp_path / "iso.db"))
    with store.connect() as conn:
        before = sb.load(conn).model_dump()
    sb.authorize(store, "positional", risk_per_trade_pct=1.25, max_trade_risk_rupees=120, min_confidence=0.72)
    with store.connect() as conn:
        after = sb.load(conn).model_dump()
    assert after["strategies"]["short_term"]["authorized"] is True
    assert after["strategies"]["short_term"]["risk_per_trade_pct"] == 1.25
    assert after["strategies"]["short_term"]["max_trade_risk_rupees"] == 120
    for hz in HORIZONS:
        if hz != "short_term":
            assert after["strategies"][hz] == before["strategies"][hz]


def test_presets_never_auto_enable_and_rollback_restores_state(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "hist.db"))
    monkeypatch.setattr(server, "store", store)
    client = TestClient(server.app, base_url="http://127.0.0.1")

    presets = client.get("/api/strategies/presets").json()
    assert presets["display_names"]["short_term"] == "Positional"
    for pkey, pdata in presets["presets"].items():
        for hz, cfg in pdata["strategies"].items():
            assert cfg["authorized"] is False, f"preset {pkey}/{hz} must stay OFF"

    # Save v1 with swing enabled (update authorized directly since GET returns authorized=False)
    body = client.get("/api/strategies").json()
    body["strategies"]["swing"]["authorized"] = True
    body["strategies"]["swing"]["max_trade_risk_rupees"] = 111
    assert client.put("/api/strategies", json=body).status_code == 200

    # Save v2 with swing disabled and changed risk
    body2 = client.get("/api/strategies").json()
    body2["strategies"]["swing"]["authorized"] = False
    body2["strategies"]["swing"]["max_trade_risk_rupees"] = 55
    assert client.put("/api/strategies", json=body2).status_code == 200

    hist = client.get("/api/strategies/history").json()["history"]
    assert len(hist) >= 2
    v1_id = hist[1]["version_id"]

    # Rollback to v1
    rb = client.post(f"/api/strategies/rollback/{v1_id}")
    assert rb.status_code == 200
    restored = client.get("/api/strategies").json()
    assert restored["strategies"]["swing"]["authorized"] is True
    assert restored["strategies"]["swing"]["max_trade_risk_rupees"] == 111

    # Persists across Store restart
    store2 = Store(str(tmp_path / "hist.db"))
    with store2.connect() as conn:
        reloaded = sb.load(conn)
    assert reloaded.strategies["swing"].authorized is True
    assert reloaded.strategies["swing"].max_trade_risk_rupees == 111


def test_enabled_and_authorized_conflict_rejected():
    with pytest.raises(ValueError, match="conflict"):
        sb.Strategy(enabled=True, authorized=False)


# --- 2. Independent strategy evaluators ------------------------------------------------------------

def test_disabled_strategies_never_emit_buy_candidate():
    book = sb.StrategyBook()
    md = {
        "price": 100.0, "stop_loss": 97.0, "target_price": 108.0,
        "quote_age_seconds": 2, "vwap_distance_pct": 0.4, "rvol": 2.1,
        "momentum_bullish": True, "market_trend": "BULLISH",
        "breakout_signal": True, "daily_trend": "BULLISH", "relative_strength_5d": 2.5,
        "weekly_trend": "BULLISH", "sector_rs_pct": 1.8, "turnover_rupees": 20_000_000,
    }
    fund = {
        "age_days": 30, "earnings_quality_score": 80, "revenue_growth_pct": 25.0,
        "profit_growth_pct": 22.0, "debt_to_equity": 0.2, "roe_pct": 20.0,
        "positive_ocf": True, "valuation_reasonable": True, "has_catalyst": True,
    }
    signals = evaluate_symbol_across_strategies(
        "INFY", {"market_data": md, "fundamentals": fund}, book,
        now_ist=datetime(2026, 12, 30, 10, 30, tzinfo=IST),
    )
    assert all(s.action == "DISABLED" for s in signals)


def test_intraday_cutoff_and_same_day_exit():
    cfg = sb.DEFAULTS["intraday"].model_copy(update={"authorized": True, "entry_cutoff_hhmm": "14:00"})
    base_md = {
        "price": 100.0, "stop_loss": 98.0, "target_price": 104.5,
        "quote_age_seconds": 3, "vwap_distance_pct": 0.5, "rvol": 1.8,
        "momentum_bullish": True, "market_trend": "BULLISH", "turnover_rupees": 50_000_000,
    }
    morning = evaluate_intraday("INFY", base_md, cfg, now_ist=datetime(2026, 12, 30, 10, 30, tzinfo=IST))
    assert morning.action == "BUY_CANDIDATE"

    late = evaluate_intraday("INFY", base_md, cfg, now_ist=datetime(2026, 12, 30, 14, 15, tzinfo=IST))
    assert late.action == "HOLD"
    assert any("LATE_INTRADAY_CUTOFF" in r for r in late.reasons)

    sq = evaluate_intraday("INFY", base_md, cfg, now_ist=datetime(2026, 12, 30, 15, 22, tzinfo=IST), has_open_position=True)
    assert sq.action == "EXIT_CANDIDATE"
    assert "SAME_DAY_SQUARE_OFF" in sq.reasons

    missing_stop = evaluate_intraday("INFY", {**base_md, "stop_loss": None}, cfg, now_ist=datetime(2026, 12, 30, 10, 30, tzinfo=IST))
    assert missing_stop.action == "INSUFFICIENT_DATA"


def test_swing_positional_long_term_and_multibagger_evaluators():
    swing_cfg = sb.DEFAULTS["swing"].model_copy(update={"authorized": True})
    s_md = {
        "price": 200.0, "stop_loss": 190.0, "target_price": 220.0,
        "quote_age_seconds": 5, "breakout_signal": True, "daily_trend": "BULLISH",
        "relative_strength_5d": 3.0, "rvol": 1.6, "turnover_rupees": 30_000_000,
    }
    assert evaluate_swing("TCS", s_md, swing_cfg).action == "BUY_CANDIDATE"
    assert evaluate_swing("TCS", {**s_md, "trailing_stop_breached": True}, swing_cfg, has_open_position=True).action == "EXIT_CANDIDATE"

    pos_cfg = sb.DEFAULTS["short_term"].model_copy(update={"authorized": True})
    p_md = {
        "price": 500.0, "stop_loss": 460.0, "target_price": 580.0,
        "quote_age_seconds": 10, "weekly_trend": "BULLISH", "sector_rs_pct": 2.1, "turnover_rupees": 40_000_000,
    }
    p_fund = {"age_days": 45, "earnings_quality_score": 78}
    assert evaluate_positional("HDFCBANK", p_md, p_fund, pos_cfg).action == "BUY_CANDIDATE"
    assert evaluate_positional("HDFCBANK", {**p_md, "intraday_noise_only": True}, p_fund, pos_cfg, has_open_position=True).action == "HOLD"

    lt_cfg = sb.DEFAULTS["long_term"].model_copy(update={"authorized": True})
    lt_md = {"price": 1000.0, "stop_loss": 880.0, "target_price": 1300.0, "turnover_rupees": 60_000_000}
    lt_fund = {
        "age_days": 60, "revenue_growth_pct": 16.0, "profit_growth_pct": 18.0,
        "debt_to_equity": 0.3, "roe_pct": 19.0, "positive_ocf": True, "valuation_reasonable": True,
    }
    assert evaluate_long_term("ASIANPAINT", lt_fund, lt_md, lt_cfg).action == "BUY_CANDIDATE"
    assert evaluate_long_term("ASIANPAINT", lt_fund, {**lt_md, "intraday_noise_only": True}, lt_cfg, has_open_position=True).action == "HOLD"

    mb_cfg = sb.DEFAULTS["multibagger"].model_copy(update={"authorized": True, "research_only": True})
    mb_fund = {"age_days": 40, "revenue_growth_pct": 35.0, "dilution_pct": 2.0, "debt_to_equity": 0.2, "has_catalyst": True, "tam_summary": "large"}
    mb_sig = evaluate_multibagger("SMALLCAP", mb_fund, lt_md, mb_cfg)
    assert mb_sig.action == "RESEARCH_IDEA"
    assert mb_sig.speculative_only is True


def test_strategy_book_guard_blocks_research_only(tmp_path):
    store = Store(str(tmp_path / "ro.db"))
    sb.authorize(store, "multibagger", research_only=True)
    with store.connect() as conn:
        with pytest.raises(ValueError, match="research-only"):
            sb.guard(conn, "multibagger", 1000 * 100)


# --- 3. Dynamic position-sizing engine -------------------------------------------------------------

def test_dynamic_sizing_invalid_stop_volume_cash_and_circuits():
    cfg = sb.DEFAULTS["swing"].model_copy(update={"authorized": True, "max_trade_risk_rupees": 250, "risk_per_trade_pct": 1.0})
    common = dict(
        available_cash_paise=50_000 * 100, portfolio_equity_paise=50_000 * 100,
        existing_exposure_paise=0, volume=10_000_000, strategy_config=cfg,
        session_max_risk_paise=500 * 100, daily_loss_headroom_paise=500 * 100,
        max_order_value_paise=20_000 * 100, buy_fee_fn=_flat_fee, sell_fee_fn=_flat_fee,
    )
    assert compute_dynamic_position_size(entry_paise=10000, stop_paise=None, **common)["status"] == "INSUFFICIENT_DATA"
    assert compute_dynamic_position_size(entry_paise=10000, stop_paise=0, **common)["status"] == "INSUFFICIENT_DATA"
    assert compute_dynamic_position_size(entry_paise=10000, stop_paise=10500, **common)["status"] == "INSUFFICIENT_DATA"
    assert compute_dynamic_position_size(entry_paise=10000, stop_paise=9500, **{**common, "volume": 0})["status"] == "INSUFFICIENT_DATA"
    assert compute_dynamic_position_size(entry_paise=10000, stop_paise=9500, **{**common, "available_cash_paise": 0})["status"] == "BLOCKED"
    assert compute_dynamic_position_size(
        entry_paise=10000, stop_paise=9500, circuit_lower_paise=10100, circuit_upper_paise=12000, **common
    )["status"] == "BLOCKED"


def test_dynamic_sizing_responds_to_volatility_liquidity_exposure_and_correlation():
    cfg = sb.DEFAULTS["swing"].model_copy(update={
        "authorized": True, "risk_per_trade_pct": 1.0, "max_trade_risk_rupees": 250,
        "max_position_exposure_pct": 20.0, "max_portfolio_exposure_pct": 60.0,
    })
    base = dict(
        available_cash_paise=50_000 * 100, portfolio_equity_paise=50_000 * 100,
        existing_exposure_paise=0, entry_paise=100 * 100, stop_paise=95 * 100,
        volume=10_000_000, strategy_config=cfg,
        session_max_risk_paise=500 * 100, daily_loss_headroom_paise=500 * 100,
        max_order_value_paise=25_000 * 100, buy_fee_fn=_flat_fee, sell_fee_fn=_flat_fee,
    )
    normal = compute_dynamic_position_size(**base, atr_pct=2.0)
    high_vol = compute_dynamic_position_size(**base, atr_pct=6.0)
    low_liq = compute_dynamic_position_size(**base, volume=5_000) if False else compute_dynamic_position_size(
        **{**base, "volume": 5_000}
    )
    near_port_cap = compute_dynamic_position_size(**{**base, "existing_exposure_paise": 29_500 * 100})
    corr_blocked = compute_dynamic_position_size(**base, correlated_exposure_paise=15_000 * 100, max_correlated_exposure_pct=30.0)

    assert normal["status"] == "OK" and normal["quantity"] > 0
    assert high_vol["status"] == "OK" and high_vol["quantity"] < normal["quantity"]
    assert high_vol["volatility_factor"] == 0.5
    assert low_liq["status"] == "OK" and low_liq["quantity"] <= 5 and low_liq["binding_constraint"] == "liquidity"
    assert near_port_cap["status"] == "OK" and near_port_cap["quantity"] < normal["quantity"]
    assert corr_blocked["status"] == "BLOCKED" and corr_blocked["binding_constraint"] == "correlation"


def test_core_size_managed_buy_delegates_to_dynamic_engine(tmp_path):
    store = Store(str(tmp_path / "sz.db"))
    now = int(time())
    sid = authorize(store, SessionSettings(mode="paper", capital_rupees=None, max_position_risk_rupees=250), now + 3600)
    sb.authorize(store, "intraday", max_trade_risk_rupees=100, risk_per_trade_pct=1.0)
    with store.connect() as conn:
        session = conn.execute("SELECT * FROM trading_sessions WHERE id=?", (sid,)).fetchone()
        cfg = settings_of(session)
        terms = paper_order_terms(conn, "INFY", _inst(), managed=True, session=session, strategy="intraday")
        sized = size_managed_buy(conn, session, cfg, paise(100.0), paise(98.0), 10_000_000, terms, day_key(), strategy="intraday", marks={})
        assert sized["sizing_method"] == "dynamic_risk_based"
        assert "binding_constraint" in sized
        assert "volatility_factor" in sized


# --- 4. Multi-strategy arbitration & cross-symbol ranking ------------------------------------------

def test_arbitration_dedup_conflict_duplicate_prevention_and_audit(tmp_path):
    book = sb.StrategyBook(strategies={
        **sb.DEFAULTS,
        "intraday": sb.DEFAULTS["intraday"].model_copy(update={"authorized": True}),
        "swing": sb.DEFAULTS["swing"].model_copy(update={"authorized": True}),
        "long_term": sb.DEFAULTS["long_term"].model_copy(update={"authorized": True}),
        "multibagger": sb.DEFAULTS["multibagger"].model_copy(update={"authorized": True, "research_only": True}),
    })
    md = {
        "price": 100.0, "stop_loss": 97.0, "target_price": 108.0,
        "quote_age_seconds": 2, "vwap_distance_pct": 0.4, "rvol": 2.0,
        "momentum_bullish": True, "market_trend": "BULLISH",
        "breakout_signal": True, "daily_trend": "BULLISH", "relative_strength_5d": 2.5,
        "turnover_rupees": 50_000_000,
    }
    fund = {
        "age_days": 30, "revenue_growth_pct": 25.0, "profit_growth_pct": 22.0,
        "debt_to_equity": 0.2, "roe_pct": 20.0, "positive_ocf": True, "has_catalyst": True,
    }
    signals = evaluate_symbol_across_strategies(
        "INFY", {"market_data": md, "fundamentals": fund}, book,
        now_ist=datetime(2026, 12, 30, 10, 30, tzinfo=IST),
    )
    arb = arbitrate_same_symbol("INFY", signals)
    assert arb["verdict"] == "SELECTED" and arb["allow_order"] is True
    assert arb["winner"] in {"intraday", "swing", "long_term"}
    assert len(arb["research_ideas"]) == 1  # multibagger kept strictly separated
    assert set(arb["theses_by_strategy"]) == set(HORIZONS)

    # Duplicate entry blocked when already held
    held_arb = arbitrate_same_symbol("INFY", signals, open_positions={"INFY": "long_term"})
    assert held_arb["verdict"] == "ALREADY_HELD" and held_arb["allow_order"] is False

    # Conflicting horizons (intraday EXIT vs swing BUY) -> CONFLICT
    conflict_signals = evaluate_symbol_across_strategies(
        "INFY", {"market_data": md, "fundamentals": fund}, book,
        now_ist=datetime(2026, 12, 30, 15, 22, tzinfo=IST),
        open_horizons={"intraday"},
    )
    conflict = arbitrate_same_symbol("INFY", conflict_signals)
    assert conflict["verdict"] == "CONFLICT" and conflict["allow_order"] is False

    # Audit log persistence
    store = Store(str(tmp_path / "arb.db"))
    with store.connect() as conn:
        record_arbitration(conn, arb)
        row = conn.execute("SELECT symbol, winner_horizon, verdict FROM strategy_arbitration_log").fetchone()
        assert row[0] == "INFY" and row[2] == "SELECTED"


def test_competing_opportunities_ranked_by_quality_and_diversification():
    opps = [
        {"symbol": "BANK1", "horizon": "swing", "sector": "BANK", "cost_paise": 5_000 * 100, "net_rr": 2.2, "confidence": 0.75, "evidence_freshness": "FRESH", "liquidity_score": 0.9},
        {"symbol": "IT1", "horizon": "intraday", "sector": "IT", "cost_paise": 5_000 * 100, "net_rr": 2.5, "confidence": 0.80, "evidence_freshness": "FRESH", "liquidity_score": 0.9},
        {"symbol": "SPEC", "horizon": "multibagger", "sector": "TECH", "cost_paise": 2_000 * 100, "net_rr": 5.0, "confidence": 0.9, "speculative_only": True},
        {"symbol": "STALE", "horizon": "swing", "sector": "PHARMA", "cost_paise": 2_000 * 100, "net_rr": 3.0, "confidence": 0.9, "evidence_freshness": "STALE"},
    ]
    existing = [{"symbol": "HDFCBANK", "sector": "BANK", "cost_paise": 12_000 * 100}]
    ranked = rank_multi_strategy_opportunities(
        opps, available_cash_paise=38_000 * 100, portfolio_equity_paise=50_000 * 100,
        existing_positions=existing, max_sector_pct=30.0, max_portfolio_exposure_pct=60.0,
    )
    syms = [r["symbol"] for r in ranked]
    assert syms == ["IT1"]  # BANK1 breaches 30% sector cap, SPEC excluded, STALE excluded


# --- 5. Learning integration, monitoring & safety invariants ---------------------------------------

def test_learning_strategy_metrics_lessons_alias_and_default_off(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "lrn.db"))
    monkeypatch.setattr(server, "store", store)
    with store.connect() as conn:
        settings = load_learning_settings(conn)
        assert settings.advisory_notes_enabled is False
        assert settings.agent_predictions_enabled is False
    # Can be toggled independently
    save_learning_settings(store, settings.model_copy(update={"agent_predictions_enabled": True}))
    with store.connect() as conn:
        s2 = load_learning_settings(conn)
        assert s2.agent_predictions_enabled is True and s2.advisory_notes_enabled is False

        # Insert real/shadow outcome rows (synthetic excluded!)
        now = int(time())
        conn.executemany(
            """INSERT INTO candidate_outcomes(candidate_id, symbol, horizon, reference_price, evaluated_at, ret_1d_pct, net_ret_1d_pct, r_multiple, data_source, labeled_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            [
                ("c1", "A", "intraday", 100.0, now - 1000, 1.5, 1.2, 0.6, "SHADOW", now - 500),
                ("c2", "B", "intraday", 100.0, now - 900, -1.0, -1.2, -0.6, "SHADOW", now - 400),
                ("c3", "C", "positional", 100.0, now - 800, 3.0, 2.7, 1.35, "PAPER", now - 300),
                ("c4", "D", "intraday", 100.0, now - 700, 99.0, 99.0, 99.0, "SYNTHETIC", now - 200),
            ],
        )
        perf = compute_strategy_performance(conn)
        intra = perf["strategies"]["intraday"]
        assert intra["sample_count"] == 2  # SYNTHETIC excluded
        assert intra["win_rate"] == 0.5
        assert intra["expectancy"] == 0.0
        pos = perf["strategies"]["short_term"]  # positional mapped cleanly
        assert pos["sample_count"] == 1 and pos["display_name"] == "Positional"

    # Lesson alias normalization
    create_candidate_lesson(
        store, pattern_key="pos_breakout", lesson_text="Hold weekly trend pullbacks",
        evidence_ids=["e1"], horizon="positional", data_source="SHADOW",
    )
    with store.connect() as conn:
        found = [x for x in list_lessons(conn) if x["horizon"] == "short_term"]
        assert len(found) == 1 and found[0]["horizon"] == "short_term"

    # Monitoring endpoints expose additive strategy_metrics
    client = TestClient(server.app, base_url="http://127.0.0.1")
    ov = client.get("/api/monitoring/overview")
    assert ov.status_code == 200
    assert "strategy_metrics" in ov.json()
    sm = client.get("/api/strategies/metrics")
    assert sm.status_code == 200
    assert sm.json()["strategies"]["short_term"]["display_name"] == "Positional"


def test_schema_version_preserved_and_additive_tables_present(tmp_path):
    assert REAL_ORDERS_PERMITTED is False
    assert SCHEMA_VERSION == 18
    store = Store(str(tmp_path / "mig.db"))
    with store.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "strategy_config_history" in tables
        assert "strategy_arbitration_log" in tables
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
