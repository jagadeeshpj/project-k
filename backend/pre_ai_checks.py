"""Item 7: Skip-only cheap deterministic checks executed BEFORE any AI call.

These checks may ONLY skip unnecessary AI calls — they can NEVER approve a trade.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Mapping


class PreAICheckTracker:
    """Tracks calls saved by cheap deterministic pre-AI checks."""

    def __init__(self, *, calls_per_review: int = 5):
        self.calls_per_review = max(1, int(calls_per_review))
        self.skips_by_reason: dict[str, int] = defaultdict(int)

    def check(
        self,
        *,
        quote_fresh: bool,
        closed_5m_bars: int,
        has_cached_financials: bool,
        investor_gate_skip: str | None = None,
        cost_feasible: bool = True,
        strategy_authorized: bool = True,
        min_5m_bars: int = 8,
    ) -> tuple[bool, str | None]:
        """Return `(proceed_to_ai, skip_reason)`. Never returns an approval."""
        reason: str | None = None
        if not strategy_authorized:
            reason = "STRATEGY_NOT_AUTHORIZED"
        elif not quote_fresh:
            reason = "STALE_QUOTE"
        elif closed_5m_bars < min_5m_bars:
            reason = "INSUFFICIENT_5M_BARS"
        elif not has_cached_financials:
            reason = "MISSING_CACHED_FINANCIALS"
        elif investor_gate_skip:
            reason = str(investor_gate_skip)
        elif not cost_feasible:
            reason = "COST_INFEASIBLE"
        if reason is not None:
            self.skips_by_reason[reason] += 1
            return False, reason
        return True, None

    def stats(self) -> dict:
        skipped = sum(self.skips_by_reason.values())
        return {
            "skipped_candidates": skipped,
            "estimated_calls_saved": skipped * self.calls_per_review,
            "by_reason": dict(self.skips_by_reason),
        }
