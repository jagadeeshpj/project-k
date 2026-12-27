"""Pure-Python reference implementations for canonical technical indicators.

These helpers provide unambiguous, dependency-free definitions for cross-checking
or consolidating indicator variants across NEXUS PRO. They do not alter any live
scoring path on their own; see ``docs/INDICATOR_METHODS.md`` for the inventory of
all existing indicator implementations and where each is used.
"""

from __future__ import annotations

from collections.abc import Sequence
import math


def _all_finite(values: Sequence[float]) -> bool:
    return all(math.isfinite(float(v)) for v in values)


def wilder_rsi(closes: Sequence[float], period: int = 14) -> float | None:
    """Compute Wilder's Relative Strength Index (RSI) over ``closes``.

    - Seeded with the simple moving average (SMA) of the first ``period``
      bar-to-bar price changes (``closes[i] - closes[i - 1]``).
    - Subsequent steps use Wilder smoothing:
      ``avg = ((period - 1) * prev_avg + current) / period``.
    - Returns ``None`` if ``len(closes) < period + 1`` or any close is non-finite.
    - Returns ``50.0`` when both average gain and average loss are ``0.0``.
    - Returns ``100.0`` when average loss is ``0.0`` and average gain is ``> 0.0``.
    - Raises ``ValueError`` if ``period < 1``.
    """
    if period < 1:
        raise ValueError("period must be >= 1")
    n = len(closes)
    if n < period + 1 or not _all_finite(closes):
        return None

    gain_sum = 0.0
    loss_sum = 0.0
    for i in range(1, period + 1):
        delta = float(closes[i]) - float(closes[i - 1])
        if delta > 0.0:
            gain_sum += delta
        elif delta < 0.0:
            loss_sum -= delta

    avg_gain = gain_sum / period
    avg_loss = loss_sum / period

    scale = float(period - 1)
    for i in range(period + 1, n):
        delta = float(closes[i]) - float(closes[i - 1])
        gain = delta if delta > 0.0 else 0.0
        loss = -delta if delta < 0.0 else 0.0
        avg_gain = (scale * avg_gain + gain) / period
        avg_loss = (scale * avg_loss + loss) / period

    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def wilder_atr(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    period: int = 14,
) -> float | None:
    """Compute Wilder's Average True Range (ATR).

    - True Range for bar ``i >= 1``:
      ``max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))``.
    - Seeded with the SMA of the first ``period`` True Ranges (bars ``1..period``).
    - Subsequent steps use Wilder smoothing:
      ``atr = ((period - 1) * prev_atr + tr) / period``.
    - Returns ``None`` if fewer than ``period + 1`` bars are provided or any input
      value is non-finite.
    - Raises ``ValueError`` if ``period < 1`` or series lengths do not match.
    """
    if period < 1:
        raise ValueError("period must be >= 1")
    n = len(closes)
    if len(highs) != n or len(lows) != n:
        raise ValueError("highs, lows, and closes must have equal length")
    if n < period + 1 or not (_all_finite(highs) and _all_finite(lows) and _all_finite(closes)):
        return None

    tr_sum = 0.0
    for i in range(1, period + 1):
        h = float(highs[i])
        l = float(lows[i])
        pc = float(closes[i - 1])
        tr = max(h - l, abs(h - pc), abs(l - pc))
        tr_sum += tr

    atr = tr_sum / period
    scale = float(period - 1)
    for i in range(period + 1, n):
        h = float(highs[i])
        l = float(lows[i])
        pc = float(closes[i - 1])
        tr = max(h - l, abs(h - pc), abs(l - pc))
        atr = (scale * atr + tr) / period

    return atr


def population_std(values: Sequence[float]) -> float | None:
    """Compute population standard deviation (``1/N`` denominator).

    Returns ``None`` if ``values`` is empty or contains non-finite numbers.
    Uses a demeaned two-pass sum of squares to avoid cancellation error.
    """
    n = len(values)
    if n == 0 or not _all_finite(values):
        return None
    floats = [float(v) for v in values]
    mean = math.fsum(floats) / n
    var = math.fsum((x - mean) ** 2 for x in floats) / n
    return math.sqrt(var)


def sample_std(values: Sequence[float]) -> float | None:
    """Compute sample standard deviation (``1/(N-1)`` denominator, Bessel-corrected).

    Returns ``None`` if ``len(values) < 2`` or contains non-finite numbers.
    Uses a demeaned two-pass sum of squares to avoid cancellation error.
    """
    n = len(values)
    if n < 2 or not _all_finite(values):
        return None
    floats = [float(v) for v in values]
    mean = math.fsum(floats) / n
    var = math.fsum((x - mean) ** 2 for x in floats) / (n - 1)
    return math.sqrt(var)
