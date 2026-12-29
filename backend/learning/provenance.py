"""Data provenance guards for the autonomous learning loop.

Ensures synthetic, fixture, legacy, test, mock, demo, and non-live backtest
records never contaminate PAPER or SHADOW learning statistics.
"""

from __future__ import annotations

import re

VALID_DATA_SOURCES: tuple[str, ...] = ("PAPER", "SHADOW", "BACKTEST", "SYNTHETIC")
LEARNING_ALLOWED_SOURCES: tuple[str, ...] = ("PAPER", "SHADOW")
EXCLUDED_SOURCE_TOKENS: tuple[str, ...] = (
    "SYNTHETIC",
    "FIXTURE",
    "LEGACY",
    "TEST",
    "MOCK",
    "DEMO",
    "SIMULATED_TEST",
)

_SYMBOL_EXCLUDED_RE = re.compile(
    r"^(SIMULATED_TEST|SYNTHETIC|FIXTURE|LEGACY|TEST|MOCK|DEMO)($|[^A-Z]|[0-9])",
    re.IGNORECASE,
)


_EXCLUDED_TOKEN_RE = re.compile(
    r"(^|[^A-Z0-9])(SIMULATED_TEST|SYNTHETIC|FIXTURE|LEGACY|TEST|MOCK|DEMO)([^A-Z0-9]|$)",
    re.IGNORECASE,
)


def _contains_excluded_token(value: str) -> bool:
    return bool(_EXCLUDED_TOKEN_RE.search(value.upper()))


def normalize_data_source(raw: str | None) -> str:
    """Normalize a raw source label into VALID_DATA_SOURCES.

    Unknown, empty, or excluded/fixture-like sources fail safe to 'SYNTHETIC'.
    """
    if not raw or not isinstance(raw, str):
        return "SYNTHETIC"
    cleaned = raw.strip().upper()
    if not cleaned or _contains_excluded_token(cleaned):
        return "SYNTHETIC"
    if cleaned in VALID_DATA_SOURCES:
        return cleaned
    if cleaned == "PAPER_CLOSE" or cleaned.startswith("PAPER_"):
        return "PAPER"
    if cleaned.startswith("SHADOW_"):
        return "SHADOW"
    if cleaned.startswith("BACKTEST_"):
        return "BACKTEST"
    return "SYNTHETIC"


def is_excluded_source(data_source: str | None, symbol: str | None = None) -> bool:
    """Return True if the record must be excluded from live learning."""
    if not data_source or not isinstance(data_source, str) or not data_source.strip():
        return True
    if _contains_excluded_token(data_source):
        return True
    if symbol and isinstance(symbol, str) and _SYMBOL_EXCLUDED_RE.match(symbol.strip()):
        return True
    normalized = normalize_data_source(data_source)
    return normalized not in LEARNING_ALLOWED_SOURCES


def assert_learning_eligible(data_source: str | None, symbol: str | None = None) -> str:
    """Validate provenance for learning ingestion and return normalized source.

    Raises ValueError if the data source or symbol is excluded or not allowed.
    """
    if is_excluded_source(data_source, symbol):
        raise ValueError(
            f"Record excluded from learning loop: data_source={data_source!r}, symbol={symbol!r}"
        )
    normalized = normalize_data_source(data_source)
    if normalized not in LEARNING_ALLOWED_SOURCES:
        raise ValueError(
            f"Data source {normalized!r} is not eligible for learning "
            f"(allowed: {', '.join(LEARNING_ALLOWED_SOURCES)})"
        )
    return normalized
