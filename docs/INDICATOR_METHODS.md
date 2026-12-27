# Indicator Methods Inventory (NEXUS PRO)

This document catalogs every technical indicator and volatility calculation currently
implemented across NEXUS PRO, noting exact file paths, formulas, seeding/smoothing
choices, warm-up requirements, and known divergences.

> [!NOTE]
> Live scoring outputs are intentionally unchanged. Canonical pure-Python reference
> helpers for Wilder RSI, Wilder ATR, population std (`1/N`), and sample std (`1/(N-1)`)
> live in [`backend/indicators.py`](../backend/indicators.py).

---

## 1. RSI (14)

NEXUS PRO currently has **four** RSI implementations spanning two distinct families
(Wilder smoothed raw price changes vs. Cutler unsmoothed percentage-return sums):

| Location | Function / Field | Formula Type | Smoothing / Seed | Warm-up | Zero-Loss / Flat | Where Used |
| --- | --- | --- | --- | --- | --- | --- |
| `backend/indicators.py` | `wilder_rsi(closes, period=14)` | Canonical Wilder RSI on raw price deltas (`c[i] - c[i-1]`) | SMA seed of first `period` deltas, then `((p-1)*prev + cur)/p` | `len(closes) >= period + 1` (15 bars for 14) | `50.0` (both 0), `100.0` (loss 0, gain > 0) | Reference helper / tests |
| `backend/setup_score.py:39` | `rsi14(closes)` | Wilder RSI (14) in `Decimal` on raw price deltas (`right - left`) | SMA seed of first 14 deltas, then `(prev*13 + cur)/14`; rounded `0.01` (`ROUND_HALF_UP`) | `len(closes) >= 15` | `Decimal(50)` (flat), `Decimal(100)` (loss 0, gain > 0) | `setup_score.py:120` (setup review score), `trend_alignment.py:73` (`rsi_14_daily`) |
| `backend/fast_path.py:122-174` | `IncrementalIndicators.rsi` | Streaming Wilder RSI (14) in float on raw price deltas (`close - last_close`) | Running cumulative SMA for `1 <= count <= 14` (matches SMA seed at bar 15), then `(prev*13 + cur)/14` | `count >= 14` entering `if` (15th bar ingested, 14 deltas) | `50.0` (both 0), `100.0` (loss 0, gain > 0) | `fast_path.py:619-623` (fast-path candidate scoring) |
| `backend/static/chart-indicators.js:18-28` | `indicators(bars, "RSI")` | Wilder RSI (14) in JS on raw price deltas | Sums `max(diff,0)/14` for `index <= 14` (SMA seed at bar 15), then `prev*(13/14) + cur/14` | `index >= 14` (15th bar) | `50` (both 0), `100` (loss 0, gain > 0) | Client-side chart RSI pane |
| `backend/shortlist_features.py:180-196, 341-343` | `_feature_row` / `_metrics` (`rsi_14`) | **Cutler-style `%`-return sum**: `100 * sum(+pct_chg) / (sum(+pct_chg) + sum(-pct_chg))` over latest 14 daily `%` returns `(c[j]/c[j+1]-1)*100` | None (unsmoothed window sum; uses `%` returns, not raw deltas) | `n >= 15` (14 daily returns) | `50.0` when `gains + losses == 0` | `shortlist_features` table, `shortlist_rank.py:70-71` |
| `backend/research.py:113-123` | `daily_metrics` (`rsi_14`) | **Cutler-style `%`-return sum**: `round(100 * gains / (gains + losses), 2)` over `changes[-14:]` where `changes` are daily `%` returns | None (unsmoothed window sum; uses `%` returns, not raw deltas) | `len(bars) >= 21` (uses `bars[-21:]`) | `50` (`int`) when flat | Historical screen & research metrics (`buddy.py`, `market_board.py`) |

**Key divergence:** `shortlist_features.py` and `research.py` compute an unsmoothed Cutler-style ratio over **percentage** returns, so their `rsi_14` values will not match the Wilder `rsi_14` in `setup_score.py`, `trend_alignment.py`, `fast_path.py`, or `chart-indicators.js` (especially after large moves or high-volatility runs).

---

## 2. ATR (14)

NEXUS PRO currently has **four** ATR implementations with different True Range definitions,
smoothing rules, and warm-up guards:

| Location | Function / Field | True Range Definition | Smoothing / Seed | Warm-up | Where Used |
| --- | --- | --- | --- | --- | --- |
| `backend/indicators.py` | `wilder_atr(h, l, c, period=14)` | `max(h - l, \|h - pc\|, \|l - pc\|)` | SMA seed of first `period` TRs (bars `1..period`), then `((p-1)*prev + tr)/p` | `len(closes) >= period + 1` (15 bars for 14) | Reference helper / tests |
| `backend/fast_path.py:156, 175-176` | `IncrementalIndicators.atr` | Bar 1: `max(0, h - l)`. Bars 2+: `max(h - l, \|h - pc\|, \|l - pc\|)` | Seeded with **bar 1 range** (not 14-bar SMA), then Wilder recursion `((self.atr or tr)*(p-1) + tr)/p` | None (emits from bar 1) | Streaming `IncrementalIndicators` state |
| `backend/shortlist_features.py:75, 198-215, 344` | `_feature_row` (`atr`) / `_metrics` (`atr14_pct`) | `max(h - l, \|h - pc\|, \|l - pc\|)` | **SMA** (simple arithmetic mean) of latest 14 TRs (`tr_sum / n_tr`); exposed as `atr / close * 100` | `_metrics`: `n >= 15` (raw SQL/Python computes from `n >= 2`) | `shortlist_features` table, `shortlist_rank.py:63`, `shortlist_triggers.py:46-54` |
| `backend/order_blocks.py:54-68` | `compute_atr_series(bars, period=14)` | **Gap-ignoring candle range**: `max(0.0, h - l)` (omits `\|h - pc\|`, `\|l - pc\|`) | Trailing **SMA** strictly over prior bars `[max(0, i-period)..i-1]` (zero look-ahead for origin bar `i`); `out[0] = ranges[0]` | None (emits from bar 0); `detect_order_blocks` requires `n >= 10` | `order_blocks.py:185`, `order_flow_backtest.py:24`, `order_flow_service.py:263` (`atr_pct`) |

**Key divergences:**
- `fast_path.py` seeds with a single bar's `high - low` and uses `(self.atr or tr)` (if bar 1 is flat with `atr == 0.0`, `0.0` is falsy and is replaced by bar 2's `tr`).
- `shortlist_features.py` uses an SMA of True Range rather than Wilder smoothing.
- `order_blocks.py` ignores overnight/intraday gaps (`high - low` only) and uses a strictly lagged trailing SMA (deliberately zero look-ahead).

---

## 3. Volatility, Variance & Standard Deviation

| Location | Function / Field | Denominator / Type | Return Series | Window / Warm-up | Notes / Where Used |
| --- | --- | --- | --- | --- | --- |
| `backend/indicators.py` | `population_std(values)` | Population `1/N` (two-pass demeaned) | Caller-defined | `len >= 1` | Canonical reference helper |
| `backend/indicators.py` | `sample_std(values)` | Sample `1/(N-1)` (two-pass demeaned) | Caller-defined | `len >= 2` | Canonical reference helper |
| `backend/engine.py:711` | `pstdev(returns)` (`bar_volatility_pct`) | Population `1/N` (`statistics.pstdev`) | Fractional simple returns `cur/prev - 1`, scaled `× 100` (4 dp) | `>= 8` completed 5m bars (`>= 7` returns), cap last 40 bars | Intraday market evidence block |
| `backend/research.py:118-122` | `daily_metrics` (`bar_volatility_pct`) | Population `1/N` (manual two-pass) | Percentage simple returns `(r/l - 1) * 100` (3 dp) | Last 21 daily bars (20 returns) | Research screen, `market_intelligence.py:140` |
| `backend/shortlist_features.py:330-331, 351-355` | `_std(total, squares, n)` (`vol_21`, `vol_10_50_ratio`) | Population `1/N` via single-pass `sqrt(max(0, E[X²] - E[X]²))` | Percentage simple returns `(c[j]/c[j+1] - 1) * 100` | `vol_21`: `n >= 21` (20 returns); `vol_10_50_ratio`: `n >= 51` (10 / 50 returns) | Shortlist ranking (`shortlist_rank.py:74, 91`); single-pass formula is less numerically accurate under tiny variance |
| `backend/intelligence_sources.py:218` | `market_items` (z-score `sd`) | **Sample** `1/(N-1)` (`statistics.stdev`) | Percentage simple returns `100 * (r/l - 1)` | `21` contiguous 5m bars; `stdev` over prior 19 returns | Intraday anomaly z-score (`(r[-1] - mean)/sd`) |
| `backend/forecasting/engine.py:40-44` | `ewma_sigma(r, lam=0.94)` | **Population** variance seed `statistics.pvariance` (`1/N`) + RiskMetrics EWMA recursion `var = λ*var + (1-λ)*x²` | Daily log returns `ln(c_t / c_{t-1})` | Seeded on `r[:30]` (or all `r` if `< 30`), then recurses over **all** `x in r` (including the seed window) | Note: docstring says "sample variance", code uses `pvariance` (zero-mean recursion) |
| `backend/forecasting/engine.py:48-55` | `interval_methods` (`naive`, `drift`) | **Sample** `1/(N-1)` (`statistics.stdev`) | Daily log returns `ln(c_t / c_{t-1})` | `MIN_RETURNS = 252` (`forecast`), `WF_MIN_TRAIN = 126` (`walk_forward`) | Terminal price bands: `last * exp(centre ± Z80 * sd * sqrt(h))`, `Z80 = 1.28155...` |
| `backend/forecasting/engine.py:90-99` | `vol_cone(r)` | **Uncentered RMS** `sqrt(sum(x²)/w) * sqrt(252) * 100` (zero-mean assumption, `1/w`) | Daily log returns `ln(c_t / c_{t-1})` | Windows `(10, 21, 42, 63, 126, 252)`; requires `len(r) >= w + 5` | Annualized volatility cone percentiles |

---

## 4. EMA, SMA & MACD

### EMA Seeding Differences
| Location | Function / Field | Periods | Seeding Method | Formula | Warm-up |
| --- | --- | --- | --- | --- | --- |
| `backend/fast_path.py:124-125, 150-159` | `IncrementalIndicators.ema_fast` / `ema_slow` | `9`, `21` | **First close** (`ema = close` on bar 1) | `close * k + prev * (1 - k)`, `k = 2 / (period + 1)` | None (emits from bar 1) |
| `backend/static/chart-indicators.js:1-12` | `ema(values, period)` | `20` (overlay), `12`/`26`/`9` (MACD) | **SMA of first `period` values** | `avg += k * (value - avg)`, `k = 2 / (period + 1)` | `values.length >= period` |

### MACD
- `backend/static/chart-indicators.js:30-37`: `MACD(12, 26, 9)` computed as `ema(closes, 12) - ema(closes, 26)` (starting at index 25) with signal line `ema(macd, 9)` — both using the SMA-seeded `ema()` helper. Client-side chart only.

### SMA
- `backend/shortlist_features.py:258-260, 345-348`: `sma20` (`c[:20]`, dist `%` requires `n >= 20`), `sma50a` (`c[:50]`) vs. `sma50b` (`c[10:60]`) for `sma50_slope_pct` (requires `n >= 60`).
- `backend/research.py:117`: `sma_20 = fmean(closes[-20:])` (requires `>= 21` daily bars); `trend_distance_pct`.
- `backend/setup_score.py:92-98`: `SMA 50` in `Decimal` on both stock and Nifty daily closes (requires `>= 50` bars).
- `backend/trend_alignment.py:15-31, 66-68`: `direction(bars, period)` in `Decimal` — 3 consecutive SMAs (`weekly`: 20, `daily`: 50, `hourly`: 20); requires `period + 2` bars; sideways deadband `±0.5%` around MA.
- `backend/backtest.py:163-165`: close vs. trailing `window`-bar SMA (inclusive of current bar `index`).
- `backend/walkforward.py:64-65`: `previous[-1].close` vs. strictly prior `window`-bar SMA (`bars[index-window:index]`).
- `backend/static/ws/ai-research.js:198-209`: client-side rolling `SMA 20` overlay (requires `>= 20` bars, rounded to 2 dp).

---

## 5. VWAP (Reset Differences)

| Location | Function / Field | Price Input | Session Reset Behavior | Where Used |
| --- | --- | --- | --- | --- |
| `backend/fast_path.py:182-186` | `IncrementalIndicators.vwap` | Typical price `(high + low + close) / 3` | **No reset** — accumulates cumulatively for the lifetime of the object | Streaming `IncrementalIndicators` state |
| `backend/order_flow_engine.py:134-150, 185-186, 256` | `AggressorTape.snapshot()["vwap"]` | **Trade LTP × `delta_vol`** | Resets on **IST session day change** (`datetime.fromtimestamp(ts, IST).date().isoformat()`) | Live order-flow tape snapshot & `build_volume_profile` (`LIVE_TAPE`) |
| `backend/order_flow_engine.py:338-347` | `build_volume_profile` (`candle_vwap`) | Typical price `(high + low + close) / 3` | **No reset** — sums over all `bars` passed in | `order_flow_service.py` fallback (`CANDLE_PROFILE`), Order Blocks VWAP alignment |
| `backend/order_flow_backtest.py:29-42` | `_session_vwap_at(bars, end_idx)` | Typical price `(high + low + close) / 3` | Resets on **IST calendar day boundary** walking backwards from `end_idx` | Historical Order Flow + OB backtest |
| `backend/static/chart-indicators.js:38-50` | `indicators(bars, "VWAP", intraday)` | Typical price `(high + low + close) / 3` | Resets daily at **IST midnight** (`Math.floor((bar.time + 19800) / 86400)`) | Client-side intraday chart overlay |
| `backend/paper_execution.py:248` | Quote execution fill VWAP | Order-book level price × filled qty | Per-order execution fill across depth levels (not a session indicator) | Simulated paper order fills |

---

## 6. Volume & Order-Flow Indicators

### OBV (On-Balance Volume)
- `backend/fast_path.py:177-180`: `IncrementalIndicators.obv` starts at `0.0`; adds `volume` when `close > last_close`, subtracts `volume` when `close < last_close`, unchanged when equal. No reset; only updated on bars where `count > 0`.

### RVOL (Relative Volume)
| Location | Field | Formula | Baseline | Warm-up / Notes |
| --- | --- | --- | --- | --- |
| `backend/fast_path.py:187-192` | `IncrementalIndicators.rvol` | `volume / mean(_vols)` | Rolling `vol_window=20` **including** the current bar | Emits from bar 1 (`1.0` on first bar) |
| `backend/shortlist_features.py:74, 261, 350` | `rel_volume` | `v1 / mean(v2..v21)` | Prior 20 sessions (**excluding** current bar) | Requires `n >= 21` |
| `backend/research.py:116, 124` | `relative_volume` | `volumes[-1] / fmean(volumes[:-1])` | Prior 20 daily sessions (**excluding** current bar) | Requires `len(bars) >= 21` |
| `backend/engine.py:709-712` | `relative_volume` | `complete[-1].volume / fmean(prev)` | Prior completed 5m bars (up to 39, **excluding** current) | Requires `>= 8` completed 5m bars |
| `backend/setup_score.py:103-109` | Relative volume condition | `today_volume * 20 / sum(daily[-20:])` | Last 20 completed full daily sessions | Requires 20 non-null daily volumes |
| `backend/intelligence_sources.py:216-217` | `market_items` (`ratio`) | `recent.volume / median(sample[:-1])` | **Median** of prior 20 completed 5m bars | Requires 21 contiguous 5m bars |
| `backend/nse_mcp.py:300` | `relative_volume` | Pass-through `volume_ratio` / `relative_volume` from MCP payload | External | Defaults to `0.0` |

### Volume Profile (POC, VAH, VAL)
- `backend/order_flow_engine.py:290-450` (`_compute_value_area`, `build_volume_profile`):
  - **Value Area**: Default `DEFAULT_VALUE_AREA_SHARE = 0.70` (70%). Starts at the highest-volume bin (`POC`) and iteratively expands to the neighboring higher-volume side (tie breaks upward) until cumulative volume `>= 70%` of total.
  - **`LIVE_TAPE` mode**: Preferred when `AggressorTape` has `>= MIN_TAPE_SAMPLES` (20) samples. Uses trade-side quote rule (prevailing bid/ask before update) with tick-rule fallback; ambiguous volume stays `UNKNOWN`. Bins re-bucketed to `max_bins=36`.
  - **`CANDLE_PROFILE` mode**: Deterministic fallback when tape samples are insufficient. Splits each bar's volume using close-location value `(close - low) / (high - low)` and distributes uniformly across bins spanning `[low, high]` (default `min(max_bins, 24)` bins). Explicitly tagged `CANDLE_PROFILE` so it is never confused with live tape aggression.
  - Exposed via `backend/order_flow_routes.py:60` (`/volume-profile/{symbol}`).

### Order Blocks
- `backend/order_blocks.py:161-368` (`detect_order_blocks`):
  - **Closed bars only**: `filter_closed_bars` strips forming bars (`time + interval_seconds > now`).
  - **Look-ahead-free trailing range**: `compute_atr_series` averages `high - low` (gap-ignoring) strictly over `[max(0, i-14)..i-1]`.
  - **Detection**: Requires `n >= LOOKBACK_EXTREME + 3` (`10`) closed bars. Bullish OB = down candle (`close < open`) followed within `IMPULSE_WINDOW = 3` bars by a close above the prior 7-bar high with `(c - o_low) / trailing_avg >= 1.8`. Bearish OB is symmetric.
  - **Lifecycle**: Tracks `UNTESTED`, `RETESTED_HELD`, `IN_ZONE`, and `MITIGATED` strictly on subsequent closed bars.
  - **Filters / Exclusions**: Excludes mitigated blocks, oversized zones (`zone_width_atr >= 2.5`), and (when `enforce_distance_cap=True`) zones farther than `1.5%` from price.
  - **Quality Score (0–100)**: Freshness (30) + controlled impulse (20, penalizes `>= 5.0 ATR` exhausted moves) + zone width in ATR (20, ideal `0.5–1.5 ATR`) + VWAP alignment (15) + IST session timing (10) + retest status (5).
  - **Reference levels**: Stop at `0.5 * ATR` beyond the far edge; target at `1.5R`.

### Forecasting Engine Summary (`backend/forecasting/engine.py`)
- Pure stdlib daily log-return scenario engine (`HORIZONS = {"1M": 21, "3M": 63, "6M": 126, "1Y": 252}`, `MIN_RETURNS = 252`, `PATHS = 4000`, `WF_PATHS = 400`, `WF_MIN_TRAIN = 126`, `WF_MIN_ORIGINS = 10`).
- **Four methods**:
  - `naive`: Zero drift, normal `p10/p50/p90` band from `statistics.stdev(r)` (`1/(N-1)`) × `Z80 * sqrt(h)`.
  - `drift`: Mean drift `statistics.fmean(r) * h`, same `stdev(r)` band.
  - `ewma`: Zero drift, normal band from `ewma_sigma(r, lam=0.94)` seeded with `statistics.pvariance(r[:30])` (`1/N`) and iterated over all `r`.
  - `bootstrap`: Deterministic seeded Monte Carlo sum of `h` IID draws from `r` (`zlib.crc32(f"{symbol}:{days}")`); linear-interpolated `p10/p50/p90` (`pct`).
- **Volatility cone**: Uncentered RMS `sqrt(sum(x²)/w) * sqrt(252) * 100` across windows `(10, 21, 42, 63, 126, 252)`.
- **Walk-forward**: Expanding-window evaluation over up to 40 evenly spaced origins reporting 80% interval coverage, MAE, `mae_vs_naive`, and mean interval width.
