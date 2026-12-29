"""Autonomous learning loop foundation package (P1)."""

from backend.learning.config import (
    LEARNING_SETTINGS_KEY,
    LearningSettings,
    load_learning_settings,
    save_learning_settings,
)
from backend.learning.provenance import (
    EXCLUDED_SOURCE_TOKENS,
    LEARNING_ALLOWED_SOURCES,
    VALID_DATA_SOURCES,
    assert_learning_eligible,
    is_excluded_source,
    normalize_data_source,
)
from backend.learning.registry import (
    BoundedStrategyParams,
    get_active_version,
    get_code_version,
    list_strategy_versions,
    list_trials,
    record_trial,
    register_strategy_version,
    rollback_strategy_version,
    seed_v1_from_strategy_book,
    trial_count,
    validate_strategy_params,
)
from backend.learning.schema import TABLE_NAMES, ensure_learning_schema

__all__ = [
    "BoundedStrategyParams",
    "EXCLUDED_SOURCE_TOKENS",
    "LEARNING_ALLOWED_SOURCES",
    "LEARNING_SETTINGS_KEY",
    "LearningSettings",
    "TABLE_NAMES",
    "VALID_DATA_SOURCES",
    "assert_learning_eligible",
    "ensure_learning_schema",
    "get_active_version",
    "get_code_version",
    "is_excluded_source",
    "list_strategy_versions",
    "list_trials",
    "load_learning_settings",
    "normalize_data_source",
    "record_trial",
    "register_strategy_version",
    "rollback_strategy_version",
    "save_learning_settings",
    "seed_v1_from_strategy_book",
    "trial_count",
    "validate_strategy_params",
]
