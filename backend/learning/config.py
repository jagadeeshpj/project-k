"""Validated configuration and audited persistence for the learning loop."""

from __future__ import annotations

import sqlite3

from pydantic import BaseModel, ConfigDict, Field, model_validator

LEARNING_SETTINGS_KEY = "learning_loop_v2"


class LearningSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool = False
    advisory_notes_enabled: bool = False
    agent_predictions_enabled: bool = False
    min_total_signals: int = Field(300, ge=30, le=50000)
    min_holdout_signals: int = Field(100, ge=10, le=20000)
    min_lesson_sample: int = Field(30, ge=5, le=5000)
    min_calibration_sample: int = Field(100, ge=30, le=5000)
    lesson_expiry_days: int = Field(30, ge=1, le=365)
    control_expiry_days: int = Field(14, ge=1, le=180)
    cooldown_hours: int = Field(24, ge=1, le=720)
    max_drawdown_pct: float = Field(12.0, gt=0, le=70.0)
    downgrade_lcb_floor_r: float = Field(0.0, ge=-5.0, le=2.0)
    random_control_percentile: float = Field(95.0, ge=50.0, le=99.9)
    bootstrap_resamples: int = Field(500, ge=100, le=5000)
    learning_ai_daily_calls: int = Field(100, ge=0, le=5000)
    use_full_verified_free_capacity: bool = True
    max_advisory_note_chars: int = Field(220, ge=40, le=220)
    slippage_stress_multipliers: list[float] = Field(default_factory=lambda: [1.0, 1.5, 2.0])

    @model_validator(mode="after")
    def _validate_bounds(self) -> LearningSettings:
        if self.min_holdout_signals >= self.min_total_signals:
            raise ValueError("min_holdout_signals must be strictly less than min_total_signals")
        mults = self.slippage_stress_multipliers
        if not mults:
            raise ValueError("slippage_stress_multipliers must not be empty")
        if any(m <= 0 for m in mults):
            raise ValueError("slippage_stress_multipliers values must be positive")
        if any(mults[i] > mults[i + 1] for i in range(len(mults) - 1)):
            raise ValueError("slippage_stress_multipliers must be non-decreasing")
        return self


def load_learning_settings(conn: sqlite3.Connection) -> LearningSettings:
    """Load LearningSettings from settings table, returning defaults if absent."""
    row = conn.execute(
        "SELECT value FROM settings WHERE key=?",
        (LEARNING_SETTINGS_KEY,),
    ).fetchone()
    if not row:
        return LearningSettings()
    return LearningSettings.model_validate_json(row[0])


def save_learning_settings(
    store,
    settings: LearningSettings,
    *,
    actor: str = "operator",
    conn: sqlite3.Connection | None = None,
) -> LearningSettings:
    """Persist validated LearningSettings and emit an audit entry."""
    validated = LearningSettings.model_validate(settings.model_dump())
    payload = validated.model_dump_json()
    if conn is not None:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
            (LEARNING_SETTINGS_KEY, payload),
        )
        store.audit("learning_settings_updated", validated.model_dump(), conn, actor=actor)
        return validated
    with store.connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
            (LEARNING_SETTINGS_KEY, payload),
        )
        store.audit("learning_settings_updated", validated.model_dump(), c, actor=actor)
    return validated


def enable_advisory_learning_flags(
    store,
    *,
    advisory_notes_enabled: bool = True,
    agent_predictions_enabled: bool = True,
    actor: str = "operator",
) -> dict[str, bool]:
    """Explicitly opt in to specialist prediction recording and advisory note retrieval.

    Preserves safe Pydantic defaults (False) while enabling both flags through the
    existing audited settings mechanisms for learning_loop_v2 and engine settings.
    """
    from backend.engine import engine_config, save_engine

    with store.connect() as conn:
        current = load_learning_settings(conn)
    updated_learning = current.model_copy(
        update={
            "advisory_notes_enabled": bool(advisory_notes_enabled),
            "agent_predictions_enabled": bool(agent_predictions_enabled),
        }
    )
    save_learning_settings(store, updated_learning, actor=actor)

    eng_cfg = engine_config(store).model_copy(
        update={
            "learning_advisory_notes_enabled": bool(advisory_notes_enabled),
            "agent_predictions_enabled": bool(agent_predictions_enabled),
        }
    )
    save_engine(store, eng_cfg)
    return {
        "advisory_notes_enabled": bool(advisory_notes_enabled),
        "agent_predictions_enabled": bool(agent_predictions_enabled),
    }
