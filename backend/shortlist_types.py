"""Shared types for proactive shortlisting."""
from dataclasses import dataclass
from enum import IntEnum
from typing import Literal

HORIZONS = ("intraday", "swing", "short_term", "long_term", "multibagger")
Horizon = Literal["intraday", "swing", "short_term", "long_term", "multibagger"]
FRESHNESS = ("FRESH", "AGING", "STALE", "UNAVAILABLE", "BLOCKED")
OUTCOMES = ("ENGINE_ELIGIBLE", "ALERT", "MONITOR", "BLOCKED", "INCOMPLETE")


class Priority(IntEnum):
    P0_POSITIONS = 0
    P1_MATERIAL = 1
    P2_REEVAL = 2
    P3_PROMOTION = 3
    P4_RESUME = 4
    P5_BACKFILL = 5


@dataclass(frozen=True)
class Candidate:
    horizon: str
    instrument_key: str
    symbol: str
    isin: str | None
    score: float | None
    factors: dict
    reason: str | None
