"""Unit tests for the autonomous learning loop P1 foundation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend import core, strategy_book
from backend.learning import (
    LEARNING_ALLOWED_SOURCES,
    LEARNING_SETTINGS_KEY,
    TABLE_NAMES,
    VALID_DATA_SOURCES,
    LearningSettings,
    assert_learning_eligible,
    ensure_learning_schema,
    get_active_version,
    get_code_version,
    is_excluded_source,
    list_strategy_versions,
    list_trials,
    load_learning_settings,
    normalize_data_source,
    record_trial,
    register_strategy_version,
    rollback_strategy_version,
    save_learning_settings,
    seed_v1_from_strategy_book,
    trial_count,
    validate_strategy_params,
)


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_learning.db"))
    store.init()
    return store


def test_schema_idempotent_and_no_version_bump(tmp_path):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
        assert user_ver == 18
        assert core.SCHEMA_VERSION == 18
        ensure_learning_schema(conn)
        ensure_learning_schema(conn)
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for name in TABLE_NAMES:
            assert name in tables, f"Missing table: {name}"
        assert len(TABLE_NAMES) == 12


def test_provenance_normalization_and_exclusion():
    assert VALID_DATA_SOURCES == ("PAPER", "SHADOW", "BACKTEST", "SYNTHETIC")
    assert LEARNING_ALLOWED_SOURCES == ("PAPER", "SHADOW")

    assert normalize_data_source("PAPER") == "PAPER"
    assert normalize_data_source("PAPER_CLOSE") == "PAPER"
    assert normalize_data_source("SHADOW") == "SHADOW"
    assert normalize_data_source("SHADOW_CANDIDATE") == "SHADOW"
    assert normalize_data_source("BACKTEST") == "BACKTEST"
    assert normalize_data_source("UNKNOWN_SRC") == "SYNTHETIC"
    assert normalize_data_source(None) == "SYNTHETIC"
    assert normalize_data_source("") == "SYNTHETIC"

    for bad in ("SYNTHETIC", "FIXTURE", "LEGACY", "TEST", "MOCK", "DEMO", "SIMULATED_TEST", "PAPER_TEST", "SHADOW_LEGACY"):
        assert normalize_data_source(bad) == "SYNTHETIC"
        assert is_excluded_source(bad) is True
        with pytest.raises(ValueError):
            assert_learning_eligible(bad)

    assert is_excluded_source("BACKTEST") is True
    with pytest.raises(ValueError):
        assert_learning_eligible("BACKTEST")

    assert is_excluded_source("PAPER", symbol="TEST_SYM") is True
    assert is_excluded_source("SHADOW", symbol="TEST123") is True
    assert is_excluded_source("PAPER", symbol="FIXTURE-A") is True
    assert is_excluded_source("PAPER", symbol="RELIANCE") is False
    assert is_excluded_source("SHADOW", symbol="TCS") is False

    assert assert_learning_eligible("PAPER_CLOSE", symbol="INFY") == "PAPER"
    assert assert_learning_eligible("SHADOW_V1", symbol="HDFCBANK") == "SHADOW"


def test_learning_settings_validation_and_audit(tmp_path):
    store = _make_store(tmp_path)
    with store.connect() as conn:
        defaults = load_learning_settings(conn)
        assert defaults.paused is False
        assert defaults.advisory_notes_enabled is False
        assert defaults.min_total_signals == 300
        assert defaults.min_holdout_signals == 100
        assert defaults.slippage_stress_multipliers == [1.0, 1.5, 2.0]

    with pytest.raises(ValidationError):
        LearningSettings(extra_flag=True)

    with pytest.raises(ValidationError):
        LearningSettings(min_total_signals=100, min_holdout_signals=100)

    with pytest.raises(ValidationError):
        LearningSettings(slippage_stress_multipliers=[2.0, 1.0])

    with pytest.raises(ValidationError):
        LearningSettings(slippage_stress_multipliers=[])

    with pytest.raises(ValidationError):
        LearningSettings(slippage_stress_multipliers=[-1.0, 1.0])

    updated = LearningSettings(paused=True, min_total_signals=500, min_holdout_signals=150)
    saved = save_learning_settings(store, updated, actor="tester")
    assert saved.paused is True

    with store.connect() as conn:
        reloaded = load_learning_settings(conn)
        assert reloaded.paused is True
        assert reloaded.min_total_signals == 500
        assert reloaded.min_holdout_signals == 150
        raw_row = conn.execute("SELECT value FROM settings WHERE key=?", (LEARNING_SETTINGS_KEY,)).fetchone()
        assert raw_row is not None
        audit_row = conn.execute(
            "SELECT event, actor FROM audit_log WHERE event='learning_settings_updated' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit_row is not None
        assert audit_row[1] == "tester"


def test_bounded_strategy_params_validation():
    params = validate_strategy_params(
        {
            "min_score": 65,
            "min_reward_risk": 2.0,
            "stop_pct": 4.0,
            "target_pct": 8.0,
            "min_hold_days": 1,
            "max_hold_days": 30,
            "cooldown_minutes": 60,
        }
    )
    assert params["min_score"] == 65
    assert params["cooldown_minutes"] == 60

    for forbidden in ("authorized", "capital_rupees", "max_positions", "max_trade_risk_rupees"):
        with pytest.raises(ValueError, match="Forbidden"):
            validate_strategy_params({forbidden: True})

    with pytest.raises(ValidationError):
        validate_strategy_params({"min_hold_days": 10, "max_hold_days": 5})

    with pytest.raises(ValidationError):
        validate_strategy_params({"min_reward_risk": 1.0})


def test_seed_v1_from_strategy_book_faithful_and_idempotent(tmp_path):
    store = _make_store(tmp_path)
    strategy_book.authorize(store, "swing", min_score=70, stop_pct=6.0, target_pct=12.0)

    with store.connect() as conn:
        before_book = strategy_book.load(conn).model_dump()

    first = seed_v1_from_strategy_book(store, now=1700000000)
    assert len(first) == 5
    by_sid = {r["strategy_id"]: r for r in first}
    assert by_sid["swing_default"]["status"] == "PAPER_AUTHORIZED"
    assert by_sid["swing_default"]["parameters"]["min_score"] == 70
    assert by_sid["swing_default"]["parameters"]["stop_pct"] == 6.0
    assert by_sid["intraday_default"]["status"] == "MONITOR"
    assert by_sid["swing_default"]["data_source"] == "PAPER"

    second = seed_v1_from_strategy_book(store, now=1700000001)
    assert second == []

    with store.connect() as conn:
        after_book = strategy_book.load(conn).model_dump()
        assert after_book == before_book
        all_versions = list_strategy_versions(conn)
        assert len(all_versions) == 5
        seeded_audits = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event='learning_strategy_v1_seeded'"
        ).fetchone()[0]
        assert seeded_audits == 5


def test_trial_counter_atomic_and_isolated_by_lineage(tmp_path):
    store = _make_store(tmp_path)
    t1 = record_trial(store, lineage_id="swing_lin_1", strategy_id="swing_default", candidate_version="V1.1")
    t2 = record_trial(store, lineage_id="swing_lin_1", strategy_id="swing_default", candidate_version="V1.2")
    o1 = record_trial(store, lineage_id="intraday_lin_1", strategy_id="intraday_default", candidate_version="V1.1")

    assert t1["trial_number"] == 1
    assert t2["trial_number"] == 2
    assert o1["trial_number"] == 1

    with store.connect() as conn:
        assert trial_count(conn, "swing_lin_1") == 2
        assert trial_count(conn, "intraday_lin_1") == 1
        assert trial_count(conn, "missing") == 0
        assert [t["trial_number"] for t in list_trials(conn, "swing_lin_1")] == [1, 2]


def test_register_and_audited_rollback(tmp_path):
    store = _make_store(tmp_path)
    v1 = register_strategy_version(
        store,
        strategy_id="swing_default",
        version="V1.0",
        parent_version=None,
        horizon="swing",
        parameters={"min_score": 60, "min_reward_risk": 1.5, "stop_pct": 5.0, "target_pct": 10.0, "min_hold_days": 1, "max_hold_days": 30},
        status="RETIRED",
        data_source="PAPER",
        rollback_target=None,
        now=1700000000,
    )
    assert v1["version"] == "V1.0"

    v2 = register_strategy_version(
        store,
        strategy_id="swing_default",
        version="V2.0",
        parent_version="V1.0",
        horizon="swing",
        parameters={"min_score": 68, "min_reward_risk": 1.8, "stop_pct": 4.5, "target_pct": 11.0, "min_hold_days": 1, "max_hold_days": 30},
        status="PAPER_AUTHORIZED",
        data_source="PAPER",
        approver="operator",
        rollback_target="V1.0",
        now=1700000100,
    )
    assert v2["status"] == "PAPER_AUTHORIZED"

    res = rollback_strategy_version(store, "swing_default", actor="operator", reason="drawdown spike", now=1700000200)
    assert res["retired_version"] == "V2.0"
    assert res["restored_version"] == "V1.0"
    assert res["restored_status"] == "PAPER_AUTHORIZED"

    with store.connect() as conn:
        active = get_active_version(conn, "swing_default")
        assert active is not None
        assert active["version"] == "V1.0"
        assert active["status"] == "PAPER_AUTHORIZED"
        audit_row = conn.execute(
            "SELECT actor FROM audit_log WHERE event='learning_strategy_rolled_back' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit_row is not None
        assert audit_row[0] == "operator"

    # Now active V1.0 has no rollback_target -> must fail closed
    with pytest.raises(ValueError, match="no rollback_target"):
        rollback_strategy_version(store, "swing_default", actor="operator", reason="again")


def test_get_code_version_returns_non_empty_string():
    ver = get_code_version()
    assert isinstance(ver, str) and len(ver) > 0
