"""Tests for audit Tasks D5 (factor coverage), B3 (deterministic gate hint), and B6 (early no-data check)."""
from types import SimpleNamespace

from backend.shortlist_config import ShortlistSettings
from backend.shortlist_detail import EvidenceSources, MIN_FUNDAMENTAL_COVERAGE, build_dossier, evaluate_deterministic_gate
from backend.shortlist_rank import score
from backend.shortlist_types import Candidate


def _features(session_date, metrics, sessions=120):
    return SimpleNamespace(session_date=session_date, metrics=metrics, sessions=sessions)


def _settings():
    return ShortlistSettings()


def _metrics(**overrides):
    base = {
        "close": 100.0,
        "prior_close": 98.0,
        "median_turnover_21": 5_000_000.0,
        "rel_volume": 1.5,
        "atr14_pct": 2.0,
        "return_21": 6.0,
        "rsi_14": 58.0,
        "sma20_dist_pct": 2.0,
        "high_20_breakout": True,
        "vol_21": 1.5,
        "return_63": 12.0,
        "sma50_slope_pct": 2.0,
        "dist_52w_high_pct": -4.0,
        "rs_63": 5.0,
        "vol_10_50_ratio": 0.8,
        "return_126": 18.0,
        "return_252": 32.0,
        "max_drawdown_252": -12.0,
    }
    base.update(overrides)
    return base


def _candidate(horizon="swing"):
    return Candidate(horizon=horizon, instrument_key="NSE_EQ|INE001A01001", symbol="TESTCO", isin="INE001A01001",
                     score=65.0, factors={}, reason=None)


def test_d5_missing_factors_are_none_and_coverage_reported():
    # Drop optional swing factors: rsi_14, sma20_dist_pct, high_20_breakout
    m = _metrics(rsi_14=None, sma20_dist_pct=None, high_20_breakout=None)
    pts, factors, _ = score("swing", m, settings=_settings())
    assert pts is not None
    assert factors["rsi"] is None
    assert factors["sma20"] is None
    assert factors["breakout"] is None
    assert 0.0 < factors["factor_coverage"] < 1.0
    # Renormalization: full metrics score != silent-zero drop
    pts_full, factors_full, _ = score("swing", _metrics(), settings=_settings())
    assert factors_full["factor_coverage"] == 1.0
    assert pts_full is not None


def test_d5_long_term_low_factor_coverage_blocks_ai():
    # Only momentum + liquidity present (14 + 8 = 22 / 56 = 0.3929 < 0.50)
    m = _metrics(max_drawdown_252=None, vol_21=None)
    fund = {"roe": None, "debt_equity": None, "revenue_growth": None}
    sources = EvidenceSources(financials=lambda isin: fund)
    dossier = build_dossier(_candidate("long_term"), _features("2026-12-04", m, 260), quote=None,
                            sources=sources, settings=_settings(), now=1_700_000_000, policy_digest="d")
    assert dossier.factor_coverage < MIN_FUNDAMENTAL_COVERAGE
    assert dossier.ai_eligible is False
    assert dossier.status == "INCOMPLETE"
    assert any("coverage" in b.lower() for b in dossier.blockers)


def test_b6_missing_fundamentals_marks_long_term_incomplete_and_ineligible():
    sources = EvidenceSources(financials=lambda isin: None)
    dossier = build_dossier(_candidate("long_term"), _features("2026-12-04", _metrics(), 260), quote=None,
                            sources=sources, settings=_settings(), now=1_700_000_000, policy_digest="d")
    assert dossier.ai_eligible is False
    assert dossier.status == "INCOMPLETE"
    assert "Fundamentals unavailable" in dossier.blockers


def test_b3_deterministic_gate_hint_blocks_hold_and_preserves_cold_start_swing():
    # HOLD red flag blocks even swing horizon
    bad_analysis = {
        "earnings_view": {"data_state": "FRESH", "age_days": 30, "reporting_period_end": "2026-11-01"},
        "red_flags": [{"id": "LEGAL:1", "code": "LEGAL", "severity": "CRITICAL", "confirmed": True,
                       "subject": "probe", "message": "Probe", "evidence_key": "news", "as_of": "2026-12-01"}],
    }
    det = evaluate_deterministic_gate(bad_analysis, None)
    assert det["verdict"] == "HOLD"

    sources_hold = EvidenceSources(analysis=lambda isin: bad_analysis)
    d_hold = build_dossier(_candidate("swing"), _features("2026-12-04", _metrics(), 120), quote=None,
                           sources=sources_hold, settings=_settings(), now=1_700_000_000, policy_digest="d")
    assert d_hold.status == "BLOCKED"
    assert d_hold.ai_eligible is False
    assert any("deterministic HOLD" in b for b in d_hold.blockers)

    # Cold-start missing analysis on swing records deterministic_gate diagnostic without starving Stage-4 fetch
    sources_empty = EvidenceSources(analysis=lambda isin: {"earnings_view": {"data_state": "MISSING"}, "red_flags": []})
    d_swing = build_dossier(_candidate("swing"), _features("2026-12-04", _metrics(), 120), quote=None,
                            sources=sources_empty, settings=_settings(), now=1_700_000_000, policy_digest="d")
    assert d_swing.checks["deterministic_gate"]["verdict"] == "INSUFFICIENT_DATA"
    assert d_swing.ai_eligible is True
    assert d_swing.status == "PASS"

    # Same missing analysis on long_term marks INCOMPLETE + ai_eligible=False
    fund_ok = {"roe": 18.0, "debt_equity": 0.3, "revenue_growth": 15.0}
    sources_lt = EvidenceSources(financials=lambda isin: fund_ok,
                                 analysis=lambda isin: {"earnings_view": {"data_state": "MISSING"}, "red_flags": []})
    d_lt = build_dossier(_candidate("long_term"), _features("2026-12-04", _metrics(), 260), quote=None,
                         sources=sources_lt, settings=_settings(), now=1_700_000_000, policy_digest="d")
    assert d_lt.ai_eligible is False
    assert d_lt.status == "INCOMPLETE"
    assert "INVESTOR_GATE_INSUFFICIENT_DATA" in d_lt.blockers


def test_b3_deterministic_gate_pass_when_fresh_and_clean():
    ok = {"earnings_view": {"data_state": "FRESH", "age_days": 20, "reporting_period_end": "2026-11-15"}, "red_flags": []}
    det = evaluate_deterministic_gate(ok, None)
    assert det["verdict"] == "PASS"
