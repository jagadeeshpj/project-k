"""Unit tests for P5 cautionary auto-controls and drift monitors."""

from __future__ import annotations

import pytest

from backend import core, strategy_book
from backend.learning import get_active_version, register_strategy_version
from backend.learning.controls import (
    CONTROL_TYPES,
    FORBIDDEN_AUTO_ACTIONS,
    MONITOR_TYPES,
    apply_control,
    apply_repeated_failure_cooldown,
    disable_control,
    effective_regime_multiplier,
    expire_stale_controls,
    is_in_cooldown,
    list_controls,
    list_drift_alerts,
    run_drift_monitor,
)


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_p5_controls.db"))
    store.init()
    return store


def _audit_events(store: core.Store, event: str) -> list[dict]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT event, actor, detail FROM audit_log WHERE event=? ORDER BY id ASC",
            (event,),
        ).fetchall()
    return [dict(r) for r in rows]


def _seed_authorized_strategy(store: core.Store, strategy_id: str = "swing_default") -> dict:
    return register_strategy_version(
        store,
        strategy_id=strategy_id,
        version="V1.0",
        parent_version=None,
        horizon="swing",
        parameters={"min_score": 70, "min_reward_risk": 2.0, "stop_pct": 3.0, "target_pct": 6.0},
        status="PAPER_AUTHORIZED",
        data_source="PAPER",
        approver="owner",
        now=1000,
    )


def test_constants_match_contract():
    assert CONTROL_TYPES == ("COOLDOWN", "DOWNGRADE_TO_MONITOR", "REGIME_SIZE_CAP")
    assert MONITOR_TYPES == (
        "INDICATOR_DIST",
        "FEED_QUALITY",
        "STRATEGY_PERF",
        "AI_CALIBRATION",
        "PROVIDER_QUALITY",
        "MODEL_VERSION",
    )
    assert "UPGRADE_TO_PAPER_AUTHORIZED" in FORBIDDEN_AUTO_ACTIONS
    assert "RAISE_RISK_LIMIT" in FORBIDDEN_AUTO_ACTIONS
    assert "DISABLE_EMERGENCY_STOP" in FORBIDDEN_AUTO_ACTIONS
    assert "AUTO_APPROVE" in FORBIDDEN_AUTO_ACTIONS


def test_apply_cooldown_and_expiry(tmp_path):
    store = _make_store(tmp_path)
    t0 = 1_700_000_000
    ctrl = apply_control(
        store,
        control_type="COOLDOWN",
        scope_key="strategy:swing_default",
        reason="consecutive stops",
        trigger_metric={"streak": 3},
        now=t0,
    )
    assert ctrl["control_type"] == "COOLDOWN"
    assert ctrl["active"] is True
    assert ctrl["expires_at"] == t0 + 24 * 3600

    with store.connect() as conn:
        active = is_in_cooldown(conn, "strategy:swing_default", now=t0 + 60)
        assert active is not None
        assert active["id"] == ctrl["id"]
        assert active["trigger_metric"] == {"streak": 3}
        assert is_in_cooldown(conn, "strategy:swing_default", now=ctrl["expires_at"]) is None
        assert len(list_controls(conn, active_only=True)) == 1

    expired_count = expire_stale_controls(store, now=ctrl["expires_at"])
    assert expired_count == 1
    assert expire_stale_controls(store, now=ctrl["expires_at"] + 10) == 0

    with store.connect() as conn:
        assert list_controls(conn, active_only=True) == []
        all_rows = list_controls(conn, active_only=False)
        assert len(all_rows) == 1
        assert all_rows[0]["active"] is False

    assert len(_audit_events(store, "learning_control_applied")) == 1
    assert len(_audit_events(store, "learning_control_expired")) == 1


def test_invalid_expiry_rejected(tmp_path):
    store = _make_store(tmp_path)
    with pytest.raises(ValueError):
        apply_control(
            store,
            control_type="COOLDOWN",
            scope_key="sym:RELIANCE",
            reason="bad ttl",
            expiry_seconds=0,
        )
    with pytest.raises(ValueError):
        apply_control(
            store,
            control_type="COOLDOWN",
            scope_key="sym:RELIANCE",
            reason="negative ttl",
            expiry_seconds=-10,
        )


def test_forbidden_actions_fail_closed_and_audit(tmp_path):
    store = _make_store(tmp_path)
    for action in sorted(FORBIDDEN_AUTO_ACTIONS):
        with pytest.raises(PermissionError):
            apply_control(
                store,
                control_type=action,
                scope_key="global",
                reason="attempt forbidden",
            )
    with pytest.raises(PermissionError):
        apply_control(
            store,
            control_type="UNKNOWN_CONTROL",
            scope_key="global",
            reason="attempt unknown",
        )
    blocked = _audit_events(store, "learning_forbidden_action_blocked")
    assert len(blocked) == len(FORBIDDEN_AUTO_ACTIONS) + 1
    with store.connect() as conn:
        assert list_controls(conn) == []


def test_regime_size_cap_asymmetry_and_effective_multiplier(tmp_path):
    store = _make_store(tmp_path)
    t0 = 1_700_000_000

    for bad_mult in (None, 0.0, -0.5, 1.01, 2.0):
        with pytest.raises(PermissionError):
            apply_control(
                store,
                control_type="REGIME_SIZE_CAP",
                scope_key="regime:HIGH_VOL",
                regime="HIGH_VOL",
                multiplier=bad_mult,
                reason="invalid multiplier",
                now=t0,
            )
    blocked = _audit_events(store, "learning_forbidden_action_blocked")
    assert len(blocked) == 5

    with store.connect() as conn:
        assert effective_regime_multiplier(conn, "HIGH_VOL", now=t0) == 1.0

    c1 = apply_control(
        store,
        control_type="REGIME_SIZE_CAP",
        scope_key="regime:HIGH_VOL",
        regime="HIGH_VOL",
        multiplier=0.75,
        reason="moderate vol",
        expiry_seconds=3600,
        now=t0,
    )
    c2 = apply_control(
        store,
        control_type="REGIME_SIZE_CAP",
        scope_key="regime:HIGH_VOL",
        regime="HIGH_VOL",
        multiplier=0.4,
        reason="spike vol",
        expiry_seconds=1800,
        now=t0,
    )
    with store.connect() as conn:
        assert effective_regime_multiplier(conn, "HIGH_VOL", now=t0 + 60) == pytest.approx(0.4)
        assert effective_regime_multiplier(conn, "HIGH_VOL", now=t0 + 1800) == pytest.approx(0.75)
        assert effective_regime_multiplier(conn, "HIGH_VOL", now=t0 + 3600) == 1.0
        assert effective_regime_multiplier(conn, "NORMAL", now=t0 + 60) == 1.0
    assert c1["multiplier"] == 0.75
    assert c2["multiplier"] == 0.4


def test_downgrade_to_monitor_and_disable_never_auto_upgrades(tmp_path):
    store = _make_store(tmp_path)
    _seed_authorized_strategy(store, "swing_default")

    with store.connect() as conn:
        book_before = strategy_book.load(conn)

    t0 = 1_700_000_000
    ctrl = apply_control(
        store,
        control_type="DOWNGRADE_TO_MONITOR",
        scope_key="swing_default",
        strategy_id="swing_default",
        reason="drawdown breach",
        now=t0,
    )
    assert ctrl["downgraded_version"] == "V1.0"

    with store.connect() as conn:
        active = get_active_version(conn, "swing_default")
        assert active is not None
        assert active["status"] == "MONITOR"
        # Live strategy_book must remain untouched.
        book_after = strategy_book.load(conn)
        assert book_after == book_before

    disabled = disable_control(
        store,
        ctrl["id"],
        actor="owner",
        reason="reviewed",
        now=t0 + 120,
    )
    assert disabled["active"] is False
    assert disabled["disabled_by"] == "owner"
    assert "re-authorize" in disabled["note"].lower()

    # Strategy remains MONITOR after disabling control (no auto-upgrade).
    with store.connect() as conn:
        active_after = get_active_version(conn, "swing_default")
        assert active_after is not None
        assert active_after["status"] == "MONITOR"

    assert len(_audit_events(store, "learning_control_disabled")) == 1


def test_all_six_drift_monitors(tmp_path):
    store = _make_store(tmp_path)
    t0 = 1_700_000_000

    # 1. INDICATOR_DIST
    ok = run_drift_monitor(store, "INDICATOR_DIST", {"psi": 0.1, "z_shift": 1.0}, now=t0)
    assert ok["alerted"] is False
    bad = run_drift_monitor(store, "INDICATOR_DIST", {"psi": 0.25, "z_shift": 1.0}, now=t0)
    assert bad["alerted"] is True
    assert bad["triggered_control"] is None

    # 2. FEED_QUALITY (with strategy_id -> auto DOWNGRADE_TO_MONITOR)
    _seed_authorized_strategy(store, "feed_strat")
    fq_ok = run_drift_monitor(store, "FEED_QUALITY", {"stale_ratio": 0.05, "missing_ratio": 0.05}, now=t0)
    assert fq_ok["alerted"] is False
    fq_bad = run_drift_monitor(
        store,
        "FEED_QUALITY",
        {"stale_ratio": 0.25, "missing_ratio": 0.0},
        strategy_id="feed_strat",
        now=t0,
    )
    assert fq_bad["alerted"] is True
    assert fq_bad["triggered_control"]["control_type"] == "DOWNGRADE_TO_MONITOR"
    with store.connect() as conn:
        assert get_active_version(conn, "feed_strat")["status"] == "MONITOR"

    # 3. STRATEGY_PERF -> auto DOWNGRADE_TO_MONITOR
    _seed_authorized_strategy(store, "perf_strat")
    sp_ok = run_drift_monitor(
        store,
        "STRATEGY_PERF",
        {"lcb_r": 0.2, "drawdown_pct": 5.0},
        strategy_id="perf_strat",
        now=t0,
    )
    assert sp_ok["alerted"] is False
    sp_bad = run_drift_monitor(
        store,
        "STRATEGY_PERF",
        {"lcb_r": -0.25, "drawdown_pct": 5.0},
        strategy_id="perf_strat",
        now=t0,
    )
    assert sp_bad["alerted"] is True
    assert sp_bad["triggered_control"]["control_type"] == "DOWNGRADE_TO_MONITOR"
    with store.connect() as conn:
        assert get_active_version(conn, "perf_strat")["status"] == "MONITOR"

    # 4. AI_CALIBRATION
    ai_ok = run_drift_monitor(store, "AI_CALIBRATION", {"brier_delta": 0.01, "brier_score": 0.18}, now=t0)
    assert ai_ok["alerted"] is False
    ai_bad = run_drift_monitor(store, "AI_CALIBRATION", {"brier_delta": 0.06, "brier_score": 0.22}, now=t0)
    assert ai_bad["alerted"] is True

    # 5. PROVIDER_QUALITY
    pq_ok = run_drift_monitor(store, "PROVIDER_QUALITY", {"error_rate": 0.05, "invalid_schema_rate": 0.02}, now=t0)
    assert pq_ok["alerted"] is False
    pq_bad = run_drift_monitor(store, "PROVIDER_QUALITY", {"error_rate": 0.30, "invalid_schema_rate": 0.0}, now=t0)
    assert pq_bad["alerted"] is True

    # 6. MODEL_VERSION -> auto DOWNGRADE_TO_MONITOR
    _seed_authorized_strategy(store, "model_strat")
    mv_ok = run_drift_monitor(
        store,
        "MODEL_VERSION",
        {"previous_version": "m-v1", "current_version": "m-v1"},
        strategy_id="model_strat",
        now=t0,
    )
    assert mv_ok["alerted"] is False
    mv_bad = run_drift_monitor(
        store,
        "MODEL_VERSION",
        {"previous_version": "m-v1", "current_version": "m-v2"},
        strategy_id="model_strat",
        now=t0,
    )
    assert mv_bad["alerted"] is True
    assert mv_bad["triggered_control"]["control_type"] == "DOWNGRADE_TO_MONITOR"
    with store.connect() as conn:
        assert get_active_version(conn, "model_strat")["status"] == "MONITOR"
        alerts = list_drift_alerts(conn)
        assert len(alerts) == 6
        assert len(list_drift_alerts(conn, monitor_type="MODEL_VERSION")) == 1


def test_repeated_failure_cooldown_helper(tmp_path):
    store = _make_store(tmp_path)
    assert apply_repeated_failure_cooldown(store, "sym:TCS", 2, threshold=3) is None
    ctrl = apply_repeated_failure_cooldown(store, "sym:TCS", 3, threshold=3)
    assert ctrl is not None
    assert ctrl["control_type"] == "COOLDOWN"
    assert ctrl["scope_key"] == "sym:TCS"
    assert ctrl["trigger_metric"] == {"failure_count": 3, "threshold": 3}
    with store.connect() as conn:
        assert is_in_cooldown(conn, "sym:TCS") is not None
