"""Known-answer and edge-case tests for canonical reference helpers in backend.indicators."""

from __future__ import annotations

from decimal import Decimal
import math

import pytest

from backend.indicators import population_std, sample_std, wilder_atr, wilder_rsi
from backend.setup_score import rsi14 as setup_rsi14


class TestWilderRSI:
    def test_short_series_returns_none(self):
        assert wilder_rsi([], period=14) is None
        assert wilder_rsi([100.0] * 14, period=14) is None
        assert wilder_rsi([1.0, 2.0, 3.0], period=3) is None

    def test_invalid_period_raises(self):
        with pytest.raises(ValueError):
            wilder_rsi([1.0, 2.0, 3.0], period=0)
        with pytest.raises(ValueError):
            wilder_rsi([1.0, 2.0, 3.0], period=-5)

    def test_non_finite_returns_none(self):
        assert wilder_rsi([1.0, math.nan, 2.0, 3.0], period=2) is None
        assert wilder_rsi([1.0, math.inf, 2.0, 3.0], period=2) is None

    def test_flat_prices_return_50(self):
        assert wilder_rsi([100.0] * 15, period=14) == 50.0
        assert wilder_rsi([42.5] * 25, period=14) == 50.0

    def test_zero_loss_positive_gain_returns_100(self):
        closes = [100.0 + i for i in range(15)]
        assert wilder_rsi(closes, period=14) == 100.0
        assert wilder_rsi([10.0, 11.0, 12.0, 13.0, 14.0], period=3) == 100.0

    def test_zero_gain_positive_loss_returns_0(self):
        closes = [100.0 - i for i in range(15)]
        assert wilder_rsi(closes, period=14) == 0.0

    def test_hand_checked_wilder_smoothing_period_3(self):
        # closes: [10, 12, 11, 14, 13, 16] -> deltas: [+2, -1, +3, -1, +3]
        # Seed (first 3 deltas): avg_gain = 5/3, avg_loss = 1/3 -> RS = 5 -> 83.333333...
        assert wilder_rsi([10.0, 12.0, 11.0, 14.0], period=3) == pytest.approx(100.0 - 100.0 / 6.0, rel=1e-12)
        # Step 4 (delta -1): avg_gain = 10/9, avg_loss = 5/9 -> RS = 2 -> 66.666666...
        assert wilder_rsi([10.0, 12.0, 11.0, 14.0, 13.0], period=3) == pytest.approx(100.0 - 100.0 / 3.0, rel=1e-12)
        # Step 5 (delta +3): avg_gain = 47/27, avg_loss = 10/27 -> RS = 4.7 -> 100 - 100/5.7
        assert wilder_rsi([10.0, 12.0, 11.0, 14.0, 13.0, 16.0], period=3) == pytest.approx(
            100.0 - 100.0 / 5.7, rel=1e-12
        )

    def test_matches_setup_score_wilder_rsi14(self):
        closes = [
            100.0, 102.0, 101.0, 103.5, 104.0, 102.5, 101.0, 100.5,
            102.0, 104.5, 105.0, 103.0, 104.0, 106.0, 105.5, 107.0,
            108.5, 106.0, 107.5, 109.0,
        ]
        ref = wilder_rsi(closes, period=14)
        existing = float(setup_rsi14([Decimal(str(c)) for c in closes]))
        assert ref is not None
        assert round(ref, 2) == existing


class TestWilderATR:
    def test_short_series_returns_none(self):
        assert wilder_atr([], [], [], period=14) is None
        assert wilder_atr([11.0] * 14, [9.0] * 14, [10.0] * 14, period=14) is None
        assert wilder_atr([11.0] * 3, [9.0] * 3, [10.0] * 3, period=3) is None

    def test_invalid_inputs_raise(self):
        with pytest.raises(ValueError):
            wilder_atr([1.0, 2.0], [0.5, 1.5], [1.0, 1.8], period=0)
        with pytest.raises(ValueError):
            wilder_atr([1.0, 2.0], [0.5], [1.0, 1.8], period=1)

    def test_non_finite_returns_none(self):
        assert wilder_atr([10.0, math.inf, 12.0], [8.0, 9.0, 10.0], [9.0, 10.0, 11.0], period=2) is None

    def test_flat_prices_return_zero(self):
        vals = [100.0] * 15
        assert wilder_atr(vals, vals, vals, period=14) == 0.0

    def test_hand_checked_with_gaps_period_3(self):
        # Bar 0: h=10, l=8, c=9 (prev_close baseline)
        # Bar 1: h=12, l=10, c=11 -> TR = max(2, |12-9|=3, |10-9|=1) = 3  (gap up)
        # Bar 2: h=11, l=7,  c=8  -> TR = max(4, |11-11|=0, |7-11|=4) = 4
        # Bar 3: h=7,  l=5,  c=6  -> TR = max(2, |7-8|=1, |5-8|=3) = 3    (gap down)
        # Seed ATR (bars 0..3): (3 + 4 + 3) / 3 = 10/3
        highs = [10.0, 12.0, 11.0, 7.0]
        lows = [8.0, 10.0, 7.0, 5.0]
        closes = [9.0, 11.0, 8.0, 6.0]
        assert wilder_atr(highs, lows, closes, period=3) == pytest.approx(10.0 / 3.0, rel=1e-12)

        # Bar 4: h=10, l=6, c=9 -> TR = max(4, |10-6|=4, |6-6|=0) = 4
        # Wilder ATR: (2 * (10/3) + 4) / 3 = 32/9
        highs.append(10.0)
        lows.append(6.0)
        closes.append(9.0)
        assert wilder_atr(highs, lows, closes, period=3) == pytest.approx(32.0 / 9.0, rel=1e-12)

    def test_constant_range_no_gaps(self):
        highs = [102.0] * 20
        lows = [98.0] * 20
        closes = [100.0] * 20
        assert wilder_atr(highs, lows, closes, period=14) == pytest.approx(4.0, rel=1e-12)


class TestStdHelpers:
    def test_population_std_edge_cases(self):
        assert population_std([]) is None
        assert population_std([5.0]) == 0.0
        assert population_std([7.0, 7.0, 7.0]) == 0.0
        assert population_std([1.0, math.nan]) is None

    def test_sample_std_edge_cases(self):
        assert sample_std([]) is None
        assert sample_std([5.0]) is None
        assert sample_std([7.0, 7.0, 7.0]) == 0.0
        assert sample_std([1.0, math.inf]) is None

    def test_known_answer_textbook_dataset(self):
        # Mean = 5, sum((x - 5)^2) = 32
        data = [2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]
        assert population_std(data) == pytest.approx(2.0, rel=1e-12)
        assert sample_std(data) == pytest.approx(math.sqrt(32.0 / 7.0), rel=1e-12)

    def test_large_offset_numerical_stability(self):
        # Constant offset should not suffer catastrophic cancellation
        base = 1e9
        data = [base + 1.0, base + 2.0, base + 3.0]
        assert population_std(data) == pytest.approx(math.sqrt(2.0 / 3.0), rel=1e-12)
        assert sample_std(data) == pytest.approx(1.0, rel=1e-12)
