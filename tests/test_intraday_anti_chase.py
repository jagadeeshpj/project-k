"""Regression tests for professional intraday anti-chase discipline, 14:00 IST cutoff, and extension telemetry."""

from datetime import datetime

from backend.engine import EngineConfig, ROLES, intraday_entry_guard
from backend.external_evidence import cloud_bundle
from backend.lifecycle import IST


def test_real_2026_12_29_losing_entries_are_blocked_pre_ai():
    cfg = EngineConfig()

    # SYNCOMF @ 11:01 IST: +2.63% above VWAP, +12.40% from open (98% day high) -> OVEREXTENDED_VWAP
    ok, code, reason = intraday_entry_guard(
        "intraday",
        {"vwap_distance_pct": 2.63, "day_move_from_open_pct": 12.40, "intraday_range_pos_pct": 98.0},
        config=cfg,
        now_ist=datetime(2026, 12, 29, 11, 1, tzinfo=IST),
        live_session=True,
    )
    assert not ok
    assert code == "OVEREXTENDED_VWAP"
    assert "Anti-chase guard" in reason and "VWAP" in reason

    # ARIHANTCAP @ 14:05 IST: +2.28% above VWAP, past 14:00 IST cutoff -> LATE_INTRADAY_CUTOFF
    ok, code, reason = intraday_entry_guard(
        "intraday",
        {"vwap_distance_pct": 2.28, "day_move_from_open_pct": 5.25, "intraday_range_pos_pct": 79.0},
        config=cfg,
        now_ist=datetime(2026, 12, 29, 14, 5, tzinfo=IST),
        live_session=True,
    )
    assert not ok
    assert code == "LATE_INTRADAY_CUTOFF"
    assert "14:00 IST" in reason

    # TIMEX @ 14:06 IST: +1.56% above VWAP (both late AND overextended) -> blocked
    ok, code, _ = intraday_entry_guard(
        "intraday",
        {"vwap_distance_pct": 1.56, "day_move_from_open_pct": 4.36, "intraday_range_pos_pct": 98.0},
        config=cfg,
        now_ist=datetime(2026, 12, 29, 14, 6, tzinfo=IST),
        live_session=True,
    )
    assert not ok
    assert code == "LATE_INTRADAY_CUTOFF"

    # TIMEX even if seen earlier at 11:30 IST still blocked for VWAP extension
    ok, code, _ = intraday_entry_guard(
        "intraday",
        {"vwap_distance_pct": 1.56, "day_move_from_open_pct": 4.36, "intraday_range_pos_pct": 98.0},
        config=cfg,
        now_ist=datetime(2026, 12, 29, 11, 30, tzinfo=IST),
        live_session=True,
    )
    assert not ok
    assert code == "OVEREXTENDED_VWAP"


def test_parabolic_day_move_without_vwap_extension_still_blocked():
    cfg = EngineConfig()
    ok, code, reason = intraday_entry_guard(
        "intraday",
        {"vwap_distance_pct": 0.9, "day_move_from_open_pct": 8.4},
        config=cfg,
        now_ist=datetime(2026, 12, 29, 11, 15, tzinfo=IST),
        live_session=True,
    )
    assert not ok
    assert code == "PARABOLIC_EXHAUSTION"
    assert "+8.40%" in reason


def test_clean_near_vwap_pullback_and_swing_horizon_pass():
    cfg = EngineConfig()
    # Clean near-VWAP continuation before 14:00 IST -> passes!
    assert intraday_entry_guard(
        "intraday",
        {"vwap_distance_pct": 0.65, "day_move_from_open_pct": 2.1, "intraday_range_pos_pct": 68.0},
        config=cfg,
        now_ist=datetime(2026, 12, 29, 10, 45, tzinfo=IST),
        live_session=True,
    ) == (True, None, None)

    # Swing horizon unaffected by intraday cutoff / VWAP anti-chase
    assert intraday_entry_guard(
        "swing",
        {"vwap_distance_pct": 3.5, "day_move_from_open_pct": 9.0},
        config=cfg,
        now_ist=datetime(2026, 12, 29, 14, 30, tzinfo=IST),
        live_session=True,
    ) == (True, None, None)

    # Disabled flag stays opt-out friendly
    assert intraday_entry_guard(
        "intraday",
        {"vwap_distance_pct": 3.5, "day_move_from_open_pct": 9.0},
        config=EngineConfig(intraday_anti_chase_enabled=False),
        now_ist=datetime(2026, 12, 29, 14, 30, tzinfo=IST),
        live_session=True,
    ) == (True, None, None)


def test_cloud_bundle_and_prompts_expose_extension_telemetry():
    out = cloud_bundle({
        "symbol": "SYNCOMF",
        "evidence": {
            "market": {
                "indicators": {
                    "return_pct": 10.4,
                    "relative_volume": 3.5,
                    "vwap_distance_pct": 2.63,
                    "day_move_from_open_pct": 12.40,
                    "intraday_range_pos_pct": 98.0,
                    "deterministic_metrics": {
                        "trend_state": "UP",
                        "vwap_side": "ABOVE",
                        "vwap_distance_pct": 2.63,
                        "day_move_from_open_pct": 12.40,
                        "intraday_range_pos_pct": 98.0,
                    },
                },
            },
        },
    })
    mkt = out["evidence"]["market"]
    assert mkt["vwap_distance_pct"] == 2.63
    assert mkt["day_move_from_open_pct"] == 12.40
    assert mkt["intraday_range_pos_pct"] == 98.0
    assert mkt["deterministic_metrics"]["vwap_distance_pct"] == 2.63
    assert "vwap_distance_pct" in ROLES["Momentum"]
    assert "vwap_distance_pct" in ROLES["Quantitative"]
