"""Additive quantitative features: calendar-aware RVOL, cumulative TOD RVOL, and regime smoothing.

Read-only, zero REST calls, and never mutates existing scoring weights or gates.
"""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, datetime
import json
import math
import sqlite3
from statistics import fmean, median, pstdev
from typing import Iterable, Mapping, Sequence

from backend.lifecycle import IST

REGULAR_START_MINUTE = 9 * 60 + 15   # 09:15 IST
REGULAR_END_MINUTE = 15 * 60 + 25    # 15:25 IST (last regular 5m bar of 75-bar session)
FULL_SESSION_MIN_MINUTES = 360.0     # standard NSE/BSE session is 375 min (09:15-15:30)
REGULAR_5M_SLOTS: tuple[tuple[int, int], ...] = tuple(
    (m // 60, m % 60) for m in range(REGULAR_START_MINUTE, REGULAR_END_MINUTE + 1, 5)
)
# Empirical NSE U-shaped cumulative intraday volume curve knots: (minute_of_day_ist, cum_fraction).
_INTRADAY_CUM_CURVE_KNOTS: tuple[tuple[int, float], ...] = (
    (9 * 60 + 15, 0.00),
    (10 * 60, 0.24),
    (11 * 60 + 30, 0.42),
    (14 * 60 + 30, 0.72),
    (15 * 60 + 30, 1.00),
)


def intraday_cum_volume_fraction(dt_ist: datetime) -> float:
    """Return expected cumulative fraction of daily NSE volume by `dt_ist`, clamped to `[0.03, 1.0]`.

    Piecewise linear U-shaped curve:
      09:15-10:00 -> 0.00..0.24
      10:00-11:30 -> 0.24..0.42
      11:30-14:30 -> 0.42..0.72
      14:30-15:30 -> 0.72..1.00
    """
    if dt_ist.tzinfo is not None:
        dt_ist = dt_ist.astimezone(IST)
    minutes = dt_ist.hour * 60.0 + dt_ist.minute + dt_ist.second / 60.0
    if minutes <= _INTRADAY_CUM_CURVE_KNOTS[0][0]:
        return 0.03
    if minutes >= _INTRADAY_CUM_CURVE_KNOTS[-1][0]:
        return 1.0
    frac = 1.0
    for (m0, f0), (m1, f1) in zip(_INTRADAY_CUM_CURVE_KNOTS, _INTRADAY_CUM_CURVE_KNOTS[1:]):
        if m0 <= minutes <= m1:
            t = (minutes - m0) / float(m1 - m0)
            frac = f0 + t * (f1 - f0)
            break
    return max(0.03, min(1.0, frac))


def load_adv20_daily(
    store,
    instrument_key: str,
    *,
    before_date: date | str | None = None,
    min_days: int = 5,
) -> float | None:
    """Read-only ADV20 lookup from the last 20 completed `1d` bars (`volume > 0`, `< before_date`)."""
    if not instrument_key:
        return None
    if isinstance(before_date, datetime):
        before_iso = before_date.date().isoformat()
    elif isinstance(before_date, date):
        before_iso = before_date.isoformat()
    elif before_date:
        before_iso = str(before_date)[:10]
    else:
        before_iso = None
    try:
        with store.connect() as conn:
            if before_iso:
                rows = conn.execute(
                    """
                    SELECT volume
                    FROM candle_cache_bars
                    WHERE instrument_key = ? AND interval = '1d' AND volume > 0 AND trade_date < ?
                    ORDER BY trade_date DESC
                    LIMIT 20
                    """,
                    (instrument_key, before_iso),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT volume
                    FROM candle_cache_bars
                    WHERE instrument_key = ? AND interval = '1d' AND volume > 0
                    ORDER BY trade_date DESC
                    LIMIT 20
                    """,
                    (instrument_key,),
                ).fetchall()
    except sqlite3.OperationalError:
        return None
    vols: list[float] = []
    for (vol_v,) in rows:
        vf = _finite_nonneg(vol_v)
        if vf is not None and vf > 0.0:
            vols.append(vf)
    if len(vols) < min_days:
        return None
    return fmean(vols)


def _finite_nonneg(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) and f >= 0.0 else None


def _normalize_dates(items: Iterable[date | str] | None) -> set[date]:
    out: set[date] = set()
    for item in items or ():
        if isinstance(item, date) and not isinstance(item, datetime):
            out.add(item)
        elif isinstance(item, str):
            try:
                out.add(date.fromisoformat(item[:10]))
            except ValueError:
                continue
    return out


def _cap_ratio(value: float | str, cap: float | None) -> float | str:
    if cap is None or not isinstance(value, (int, float)):
        return value
    return round(min(float(value), float(cap)), 3)


def load_session_calendar(
    store, years: Iterable[int], exchange: str = "NSE"
) -> tuple[set[date], set[date]]:
    """Read-only lookup of `(closed_holidays, shortened_sessions)` from cached Upstox calendars.

    Shortened sessions are identified strictly from exchange-calendar `open_exchanges`
    `(end_time - start_time)` timings (< `FULL_SESSION_MIN_MINUTES`), never from bar counts.
    """
    ex = str(exchange or "NSE").upper()
    if ex not in {"NSE", "BSE"}:
        ex = "NSE"
    closed_days: set[date] = set()
    shortened_days: set[date] = set()
    unique_years = sorted({int(y) for y in years if isinstance(y, int)})
    if not unique_years:
        return closed_days, shortened_days
    try:
        with store.connect() as conn:
            for year in unique_years:
                try:
                    row = conn.execute(
                        "SELECT body FROM research_cache WHERE key=?",
                        (f"upstox-cash-calendar:{year}",),
                    ).fetchone()
                except sqlite3.OperationalError:
                    return set(), set()
                if not row or not row[0]:
                    continue
                try:
                    items = json.loads(row[0])
                except (ValueError, TypeError):
                    continue
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    try:
                        day = date.fromisoformat(str(item["date"])[:10])
                    except (KeyError, ValueError, TypeError):
                        continue
                    closed_ex = item.get("closed_exchanges") or ()
                    open_map = {
                        rec.get("exchange"): rec
                        for rec in (item.get("open_exchanges") or ())
                        if isinstance(rec, dict)
                    }
                    if ex in open_map:
                        rec = open_map[ex]
                        st, et = rec.get("start_time"), rec.get("end_time")
                        if (
                            isinstance(st, (int, float))
                            and not isinstance(st, bool)
                            and isinstance(et, (int, float))
                            and not isinstance(et, bool)
                            and et > st
                        ):
                            duration_min = (float(et) - float(st)) / 60_000.0
                            if duration_min < FULL_SESSION_MIN_MINUTES:
                                shortened_days.add(day)
                    elif ex in closed_ex:
                        closed_days.add(day)
    except sqlite3.OperationalError:
        return set(), set()
    return closed_days, shortened_days


def load_closed_holidays(store, years: Iterable[int], exchange: str = "NSE") -> set[date]:
    """Backwards-compatible wrapper returning closed exchange holidays only."""
    return load_session_calendar(store, years, exchange)[0]


def compute_volume_features(
    complete: Sequence[dict],
    history_bars: Iterable[dict] = (),
    *,
    tz=IST,
    max_sessions: int = 20,
    min_sessions: int = 10,
    accel_window: int = 6,
    holidays: Iterable[date | str] | None = None,
    shortened_sessions: Iterable[date | str] | None = None,
    regular_session_only: bool = True,
    ratio_cap: float | None = None,
) -> dict:
    """Compute additive `rvol_tod` (mean & median baselines) and `volume_acceleration`.

    - Uses **exchange-calendar** `holidays` and `shortened_sessions` only; never infers
      shortened sessions from bar counts.
    - A missing 5-minute bar in a known full prior trading session is treated as `0.0` volume.
    - Computes both `rvol_tod` (mean baseline) and `rvol_tod_median` (median baseline) across
      the most recent `max_sessions` usable full prior sessions strictly before `target_date`.
    - Returns `"MISSING"` when fewer than `min_sessions` usable prior sessions exist or the
      corresponding baseline is zero.
    """
    out: dict = {
        "rvol_tod": "MISSING",
        "rvol_tod_median": "MISSING",
        "rvol_tod_sessions": 0,
        "rvol_tod_skipped_sessions": 0,
        "rvol_tod_status": "INSUFFICIENT_BARS",
        "rvol_tod_median_status": "INSUFFICIENT_BARS",
        "volume_acceleration": None,
    }
    if not complete:
        return out

    target = complete[-1]
    target_ts = target.get("time")
    target_vol = _finite_nonneg(target.get("volume"))
    if isinstance(target_ts, bool) or not isinstance(target_ts, (int, float)) or not math.isfinite(target_ts):
        out["rvol_tod_status"] = "INVALID_TIMESTAMP"
        out["rvol_tod_median_status"] = "INVALID_TIMESTAMP"
        return out
    if target_vol is None:
        out["rvol_tod_status"] = "INVALID_VOLUME"
        out["rvol_tod_median_status"] = "INVALID_VOLUME"
        return out

    target_dt = datetime.fromtimestamp(float(target_ts), tz)
    target_date = target_dt.date()
    target_slot = (target_dt.hour, target_dt.minute)
    holiday_dates = _normalize_dates(holidays)
    shortened_dates = _normalize_dates(shortened_sessions)

    # Strict no-same-day / no-future-session leak: keep only b_date < target_date.
    # Every known full prior weekday session present in history_bars counts; missing target_slot => 0.0.
    full_prior_dates: set[date] = set()
    day_target_vol: dict[date, float] = {}
    skipped_dates: set[date] = set()

    for bar in history_bars or ():
        if not isinstance(bar, dict):
            continue
        ts = bar.get("time")
        vol = _finite_nonneg(bar.get("volume"))
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) or vol is None:
            continue
        dt = datetime.fromtimestamp(float(ts), tz)
        b_date = dt.date()
        if b_date >= target_date:
            continue
        if dt.weekday() >= 5 or b_date in holiday_dates or b_date in shortened_dates:
            skipped_dates.add(b_date)
            continue
        hm = dt.hour * 60 + dt.minute
        slot = (dt.hour, dt.minute)
        if regular_session_only and not (REGULAR_START_MINUTE <= hm <= REGULAR_END_MINUTE):
            continue
        full_prior_dates.add(b_date)
        if slot == target_slot:
            day_target_vol[b_date] = vol

    out["rvol_tod_skipped_sessions"] = len(skipped_dates)
    prior_dates = sorted(full_prior_dates, reverse=True)[:max_sessions]
    slot_vols = [day_target_vol.get(d, 0.0) for d in prior_dates]
    out["rvol_tod_sessions"] = len(slot_vols)

    if len(slot_vols) < min_sessions:
        out["rvol_tod"] = "MISSING"
        out["rvol_tod_median"] = "MISSING"
        out["rvol_tod_status"] = "INSUFFICIENT_SESSIONS"
        out["rvol_tod_median_status"] = "INSUFFICIENT_SESSIONS"
    else:
        mean_base = fmean(slot_vols)
        if mean_base > 0.0:
            out["rvol_tod"] = round(target_vol / mean_base, 3)
            out["rvol_tod_status"] = "OK"
        else:
            out["rvol_tod"] = "MISSING"
            out["rvol_tod_status"] = "ZERO_BASELINE"

        med_base = median(slot_vols)
        if med_base > 0.0:
            out["rvol_tod_median"] = round(target_vol / med_base, 3)
            out["rvol_tod_median_status"] = "OK"
        else:
            out["rvol_tod_median"] = "MISSING"
            out["rvol_tod_median_status"] = "ZERO_MEDIAN_BASELINE"

    if ratio_cap is not None and ratio_cap > 0:
        out["rvol_tod_capped"] = _cap_ratio(out["rvol_tod"], ratio_cap)
        out["rvol_tod_median_capped"] = _cap_ratio(out["rvol_tod_median"], ratio_cap)

    if accel_window > 0 and len(complete) >= accel_window + 1:
        trailing = [_finite_nonneg(b.get("volume")) for b in complete[-(accel_window + 1):-1]]
        if all(v is not None for v in trailing):
            trailing_mean = fmean(trailing)  # type: ignore[arg-type]
            if trailing_mean > 0.0:
                out["volume_acceleration"] = round(target_vol / trailing_mean, 3)

    return out


def load_adv20(
    store,
    instrument_key: str,
    *,
    before_date: date | str | None = None,
    window: int = 20,
    min_sessions: int = 10,
) -> tuple[float | None, float | None, int]:
    """Read-only ADV20 lookup from `candle_cache_bars` (`interval='1d'`, strictly `< before_date`).

    Returns `(adv20_shares, adv20_turnover_inr, n_sessions)`.
    """
    if not instrument_key or window <= 0:
        return None, None, 0
    before_iso = (
        before_date.isoformat()
        if isinstance(before_date, date)
        else (str(before_date)[:10] if before_date else None)
    )
    try:
        with store.connect() as conn:
            if before_iso:
                rows = conn.execute(
                    """
                    SELECT close, volume
                    FROM candle_cache_bars
                    WHERE instrument_key = ? AND interval = '1d' AND trade_date < ?
                    ORDER BY trade_date DESC
                    LIMIT ?
                    """,
                    (instrument_key, before_iso, int(window)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT close, volume
                    FROM candle_cache_bars
                    WHERE instrument_key = ? AND interval = '1d'
                    ORDER BY trade_date DESC
                    LIMIT ?
                    """,
                    (instrument_key, int(window)),
                ).fetchall()
    except sqlite3.OperationalError:
        return None, None, 0
    vols = []
    turnovers = []
    for close_v, vol_v in rows:
        vf = _finite_nonneg(vol_v)
        cf = _finite_nonneg(close_v)
        if vf is not None:
            vols.append(vf)
            if cf is not None:
                turnovers.append(cf * vf)
    n = len(vols)
    if n < min_sessions:
        return None, None, n
    adv_shares = fmean(vols)
    adv_turnover = fmean(turnovers) if len(turnovers) >= min_sessions else None
    return adv_shares, adv_turnover, n


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    return float(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo))


def estimate_intraday_cum_curve(
    symbol_day_bars: Mapping[str, Mapping[date | str, Sequence[dict]]],
    *,
    tz=IST,
    min_sessions_per_symbol: int = 5,
    holidays: Iterable[date | str] | None = None,
    shortened_sessions: Iterable[date | str] | None = None,
) -> dict[tuple[int, int], dict]:
    """Estimate an equal-symbol-weighted intraday cumulative-volume curve `C(slot)`.

    For each full regular session (`09:15..15:25`, missing bars treated as `0.0`),
    computes `cum_vol(slot) / total_session_vol`, averages per symbol first, and then
    summarizes dispersion across symbols (`median`, `mean`, `std`, `iqr`, `min`, `max`, `n_symbols`).
    """
    holiday_dates = _normalize_dates(holidays)
    shortened_dates = _normalize_dates(shortened_sessions)
    per_symbol_curves: dict[tuple[int, int], list[float]] = defaultdict(list)

    for _sym, days_map in symbol_day_bars.items():
        sym_slot_fracs: dict[tuple[int, int], list[float]] = defaultdict(list)
        usable_days = 0
        for d_key, bars in days_map.items():
            d_obj = d_key if isinstance(d_key, date) else date.fromisoformat(str(d_key)[:10])
            if d_obj.weekday() >= 5 or d_obj in holiday_dates or d_obj in shortened_dates:
                continue
            slot_vols: dict[tuple[int, int], float] = {}
            for bar in bars:
                ts = bar.get("time")
                vol = _finite_nonneg(bar.get("volume"))
                if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) or vol is None:
                    continue
                dt = datetime.fromtimestamp(float(ts), tz)
                hm = dt.hour * 60 + dt.minute
                if REGULAR_START_MINUTE <= hm <= REGULAR_END_MINUTE:
                    slot_vols[(dt.hour, dt.minute)] = vol
            total = sum(slot_vols.get(slot, 0.0) for slot in REGULAR_5M_SLOTS)
            if total <= 0.0:
                continue
            usable_days += 1
            running = 0.0
            for slot in REGULAR_5M_SLOTS:
                running += slot_vols.get(slot, 0.0)
                sym_slot_fracs[slot].append(running / total)
        if usable_days < min_sessions_per_symbol:
            continue
        for slot in REGULAR_5M_SLOTS:
            per_symbol_curves[slot].append(fmean(sym_slot_fracs[slot]))

    curve: dict[tuple[int, int], dict] = {}
    for slot in REGULAR_5M_SLOTS:
        vals = sorted(per_symbol_curves.get(slot, ()))
        if not vals:
            continue
        curve[slot] = {
            "median": round(median(vals), 5),
            "mean": round(fmean(vals), 5),
            "std": round(pstdev(vals), 5),
            "iqr": round(_percentile(vals, 0.75) - _percentile(vals, 0.25), 5),
            "min": round(vals[0], 5),
            "max": round(vals[-1], 5),
            "n_symbols": len(vals),
        }
    return curve


def compute_rvol_cum_tod(
    day_bars: Sequence[dict],
    adv20_shares: float | None,
    cum_curve: Mapping[tuple[int, int], Mapping | float],
    *,
    tz=IST,
    min_adv_shares: float = 50_000.0,
    ratio_cap: float | None = None,
) -> dict:
    """Compute `rvol_cum_tod = cum_vol_today / (ADV20 * C(slot))` with an ADV floor."""
    out: dict = {
        "rvol_cum_tod": "MISSING",
        "rvol_cum_tod_status": "INSUFFICIENT_BARS",
        "cum_vol_today": None,
        "expected_cum_vol": None,
        "curve_fraction": None,
    }
    if not day_bars:
        return out
    if adv20_shares is None or not math.isfinite(adv20_shares) or adv20_shares < min_adv_shares:
        out["rvol_cum_tod_status"] = "LOW_ADV"
        return out

    target = day_bars[-1]
    target_ts = target.get("time")
    if isinstance(target_ts, bool) or not isinstance(target_ts, (int, float)) or not math.isfinite(target_ts):
        out["rvol_cum_tod_status"] = "INVALID_TIMESTAMP"
        return out
    target_dt = datetime.fromtimestamp(float(target_ts), tz)
    target_date = target_dt.date()
    target_slot = (target_dt.hour, target_dt.minute)
    target_hm = target_dt.hour * 60 + target_dt.minute
    if not (REGULAR_START_MINUTE <= target_hm <= REGULAR_END_MINUTE):
        out["rvol_cum_tod_status"] = "OUTSIDE_SESSION"
        return out

    entry = cum_curve.get(target_slot)
    frac = float(entry["median"]) if isinstance(entry, Mapping) and "median" in entry else (
        float(entry) if isinstance(entry, (int, float)) else None
    )
    if frac is None or not math.isfinite(frac) or frac <= 0.0:
        out["rvol_cum_tod_status"] = "MISSING_CURVE"
        return out

    cum_vol = 0.0
    for bar in day_bars:
        ts = bar.get("time")
        vol = _finite_nonneg(bar.get("volume"))
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) or vol is None:
            continue
        dt = datetime.fromtimestamp(float(ts), tz)
        if dt.date() != target_date:
            continue
        hm = dt.hour * 60 + dt.minute
        if REGULAR_START_MINUTE <= hm <= target_hm:
            cum_vol += vol

    expected = float(adv20_shares) * frac
    if expected <= 0.0:
        out["rvol_cum_tod_status"] = "LOW_ADV"
        return out
    ratio = round(cum_vol / expected, 3)
    out.update({
        "rvol_cum_tod": ratio,
        "rvol_cum_tod_status": "OK",
        "cum_vol_today": round(cum_vol, 2),
        "expected_cum_vol": round(expected, 2),
        "curve_fraction": round(frac, 5),
    })
    if ratio_cap is not None and ratio_cap > 0:
        out["rvol_cum_tod_capped"] = _cap_ratio(ratio, ratio_cap)
    return out


def load_5m_slot_history(
    store,
    instrument_key: str,
    *,
    before_date: date | str | None = None,
    limit_days: int = 40,
) -> list[dict]:
    """Read-only lookup of historical 5m bars from `candle_cache_bars` (0 REST calls)."""
    if not instrument_key or limit_days <= 0:
        return []
    before_iso = (
        before_date.isoformat()
        if isinstance(before_date, date)
        else (str(before_date)[:10] if before_date else None)
    )
    try:
        with store.connect() as conn:
            if before_iso:
                rows = conn.execute(
                    """
                    SELECT time, trade_date, volume
                    FROM candle_cache_bars
                    WHERE instrument_key = ? AND interval = '5m' AND trade_date IN (
                        SELECT DISTINCT trade_date
                        FROM candle_cache_bars
                        WHERE instrument_key = ? AND interval = '5m' AND trade_date < ?
                        ORDER BY trade_date DESC
                        LIMIT ?
                    )
                    ORDER BY time ASC
                    """,
                    (instrument_key, instrument_key, before_iso, int(limit_days)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT time, trade_date, volume
                    FROM candle_cache_bars
                    WHERE instrument_key = ? AND interval = '5m' AND trade_date IN (
                        SELECT DISTINCT trade_date
                        FROM candle_cache_bars
                        WHERE instrument_key = ? AND interval = '5m'
                        ORDER BY trade_date DESC
                        LIMIT ?
                    )
                    ORDER BY time ASC
                    """,
                    (instrument_key, instrument_key, int(limit_days)),
                ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [{"time": row[0], "trade_date": row[1], "volume": row[2]} for row in rows]


def _raw_regime(count: int, advances: int, *, min_count: int = 30, decline_enter: float = 0.35, advance_enter: float = 0.65) -> str | None:
    if count < min_count:
        return None
    ratio = advances / count
    if ratio >= advance_enter:
        return "BROAD_ADVANCE"
    if ratio <= decline_enter:
        return "BROAD_DECLINE"
    return "MIXED"


def smooth_regime_series(
    observations: Iterable[tuple[float, int, int] | dict],
    *,
    window_seconds: int = 900,
    decline_enter: float = 0.35,
    decline_exit: float = 0.42,
    advance_enter: float = 0.65,
    advance_exit: float = 0.58,
    min_count: int = 30,
) -> list[dict]:
    """Apply a rolling time-window + hysteresis band to breadth observations.

    Each observation is `(ts_epoch, count, advances)` or a dict with those keys.
    Returns rows ordered by `ts` with `raw_ratio`, `raw_regime`, and `smoothed_regime`.
    """
    norm: list[tuple[float, int, int]] = []
    for item in observations or ():
        if isinstance(item, dict):
            ts = item.get("ts")
            cnt = item.get("count")
            adv = item.get("advances")
        else:
            ts, cnt, adv = item
        if ts is None or cnt is None or adv is None:
            continue
        norm.append((float(ts), max(0, int(cnt)), max(0, int(adv))))
    norm.sort(key=lambda row: row[0])

    win: deque[tuple[float, int, int]] = deque()
    sum_count = 0
    sum_adv = 0
    state: str | None = None
    results: list[dict] = []

    for ts, cnt, adv in norm:
        win.append((ts, cnt, adv))
        sum_count += cnt
        sum_adv += adv
        cutoff = ts - float(window_seconds)
        while win and win[0][0] < cutoff:
            _, old_cnt, old_adv = win.popleft()
            sum_count -= old_cnt
            sum_adv -= old_adv

        if sum_count < min_count:
            results.append({"ts": ts, "raw_ratio": None, "raw_regime": _raw_regime(cnt, adv, min_count=min_count),
                            "smoothed_regime": state})
            continue

        ratio = sum_adv / sum_count
        if state == "BROAD_DECLINE":
            if ratio >= advance_enter:
                state = "BROAD_ADVANCE"
            elif ratio >= decline_exit:
                state = "MIXED"
        elif state == "BROAD_ADVANCE":
            if ratio <= decline_enter:
                state = "BROAD_DECLINE"
            elif ratio <= advance_exit:
                state = "MIXED"
        else:
            if ratio <= decline_enter:
                state = "BROAD_DECLINE"
            elif ratio >= advance_enter:
                state = "BROAD_ADVANCE"
            else:
                state = "MIXED"

        results.append({
            "ts": ts,
            "raw_ratio": round(ratio, 4),
            "raw_regime": _raw_regime(cnt, adv, min_count=min_count),
            "smoothed_regime": state,
        })

    return results
