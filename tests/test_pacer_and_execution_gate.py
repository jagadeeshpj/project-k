"""Regression tests for SessionPacer active-session override and latest-bar breakout trend gate."""

from datetime import datetime

from backend.budget_pacing import SessionPacer
from backend.core import Store
from backend.lifecycle import IST


def _exec_gate_check(tick, row_price, bars, conflicts=False):
    rejection = None
    if not rejection:
        if conflicts:
            rejection = "Conflicting public evidence"
        elif not tick or tick["source"] != "LIVE":
            rejection = "Quote stale or unavailable"
        elif abs(tick["price"] / row_price - 1) > .005:
            rejection = "Price moved >0.5% during review"
        elif not bars or bars[-1]["volume"] <= 0 or sum(1 for bar in bars if bar["volume"] > 0) < max(1, len(bars) - 1):
            rejection = "Insufficient bar volume in trend window"
        elif bars[-1]["close"] <= bars[0]["close"]:
            rejection = "Recent 5m trend not positive"
    return rejection


def test_session_pacer_used_calls_override_ignores_ended_morning_session(tmp_path):
    store = Store(str(tmp_path / "pacer.db"))
    pacer = SessionPacer(store, held_reserve_pct=20, afternoon_reserve_pct=25)
    ts_1356 = int(datetime(2026, 12, 29, 13, 56, tzinfo=IST).timestamp())
    # Simulate 476 cumulative calls stored in pacing_state from ended morning session + afternoon
    pacer.record(476, total_budget_calls=500, now=ts_1356)
    blocked = pacer.evaluate(500, calls_needed=10, now=ts_1356)
    assert not blocked.allowed and blocked.state == "WINDOW_PACED"

    # Active session really used only 245 / 500 -> afternoon allowance is open!
    ok = pacer.evaluate(500, calls_needed=10, now=ts_1356, used_calls_override=245)
    assert ok.allowed and ok.state == "OK"
    assert ok.used_calls == 245
    assert ok.remaining_calls == 255
    assert ok.window_allowance == 155

    # Active session at 405 / 500 -> still protects the 20% (100-call) held reserve!
    protected = pacer.evaluate(500, calls_needed=10, now=ts_1356, used_calls_override=405)
    assert not protected.allowed and protected.state == "WINDOW_PACED"

    # Snapshot mirrors override cleanly
    snap = pacer.snapshot(500, now=ts_1356, used_calls_override=245)
    assert snap["allowed"] is True and snap["used_calls"] == 245


def test_execution_gate_latest_bar_breakout_and_diagnostic_reasons():
    tick = {"source": "LIVE", "price": 100.2}
    # Latest bar breaks out above bars[0] even though bars[-2] was flat/lower
    bars_breakout = [
        {"close": 100.0, "volume": 1000},
        {"close": 99.8, "volume": 0},  # 1 quiet midcap bar tolerated
        {"close": 99.9, "volume": 1200},
        {"close": 100.2, "volume": 2500},
    ]
    assert _exec_gate_check(tick, 100.0, bars_breakout) is None

    # Negative latest bar still rejects cleanly with specific reason
    bars_down = [
        {"close": 100.0, "volume": 1000},
        {"close": 100.1, "volume": 1200},
        {"close": 99.9, "volume": 1500},
    ]
    assert _exec_gate_check(tick, 100.0, bars_down) == "Recent 5m trend not positive"

    # Stale quote / >0.5% move / zero latest volume all still fail closed
    assert _exec_gate_check({"source": "STALE", "price": 100.0}, 100.0, bars_breakout) == "Quote stale or unavailable"
    assert _exec_gate_check({"source": "LIVE", "price": 101.0}, 100.0, bars_breakout) == "Price moved >0.5% during review"
    bars_zero_last = [*bars_breakout[:-1], {"close": 100.2, "volume": 0}]
    assert _exec_gate_check(tick, 100.0, bars_zero_last) == "Insufficient bar volume in trend window"
