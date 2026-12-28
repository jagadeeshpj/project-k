"""Additive quantitative features: time-of-day RVOL, volume acceleration, and regime smoothing.

Read-only, zero REST calls, and never mutates existing scoring weights or gates.
"""

from __future__ import annotations

from collections import deque
from datetime import date, datetime, timedelta
import json
import math
import sqlite3
from statistics import fmean
from typing import Iterable, Sequence

from backend.lifecycle import IST

REGULAR_START_MINUTE = 9 * 60 + 15  # 09:15 IST
REGULAR_END_MINUTE = 15 * 60 + 25   # 15:25 IST (last regular 5m bar of 75-bar session)
DEFAULT_MIN_BARS_PER_SESSION = 60   # skips shortened/Muhurat/truncated sessions


def _finite_nonneg(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) and f >= 0.0 else None


def _normalize_holidays(holidays: Iterable[date | str] | None) -> set[date]:
    out: set[date] = set()
    for item in holidays or ():
        if isinstance(item, date) and not isinstance(item, datetime):
            out.add(item)
        elif isinstance(item, str):
            try:
                out.add(date.fromisoformat(item[:10]))
            except ValueError:
                continue
    return out


def load_closed_holidays(store, years: Iterable[int], exchange: str = "NSE") -> set[date]:
    """Read-only lookup of closed exchange holidays from cached Upstox calendars."""
    ex = str(exchange or "NSE").upper()
    if ex not in {"NSE", "BSE"}:
        ex = "NSE"
    closed_days: set[date] = set()
    unique_years = sorted({int(y) for y in years if isinstance(y, int)})
    if not unique_years:
        return closed_days
    try:
        with store.connect() as conn:
            for year in unique_years:
                try:
                    row = conn.execute(
                        "SELECT body FROM research_cache WHERE key=?",
                        (f"upstox-cash-calendar:{year}",),
                    ).fetchone()
                except sqlite3.OperationalError:
                    return set()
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
                    open_ex = {
                        rec.get("exchange")
                        for rec in (item.get("open_exchanges") or ())
                        if isinstance(rec, dict)
                    }
                    if ex in closed_ex and ex not in open_ex:
                        closed_days.add(day)
    except sqlite3.OperationalError:
        return set()
    return closed_days


def compute_volume_features(
    complete: Sequence[dict],
    history_bars: Iterable[dict] = (),
    *,
    tz=IST,
    max_sessions: int = 20,
    min_sessions: int = 10,
    accel_window: int = 6,
    holidays: Iterable[date | str] | None = None,
    min_bars_per_session: int = DEFAULT_MIN_BARS_PER_SESSION,
    regular_session_only: bool = True,
) -> dict:
    """Compute additive `rvol_tod` and `volume_acceleration` from completed 5m bars.

    - `rvol_tod`: last completed bar volume divided by the mean volume of the
      exact same local 5-minute `(hour, minute)` clock slot across the previous
      `max_sessions` usable full trading sessions strictly earlier than the
      target bar's date. Weekends, closed exchange holidays, post-close bars,
      and shortened/incomplete sessions (< `min_bars_per_session` regular bars)
      are skipped. Returns `"MISSING"` when fewer than `min_sessions` usable
      prior sessions exist or the baseline is zero.
    - `volume_acceleration`: last completed bar volume divided by the mean of
      the trailing `accel_window` completed bars strictly before it. Returns
      `None` when fewer than `accel_window + 1` completed bars exist or the
      trailing mean is zero.
    """
    out = {
        "rvol_tod": "MISSING",
        "rvol_tod_sessions": 0,
        "rvol_tod_skipped_sessions": 0,
        "rvol_tod_status": "INSUFFICIENT_BARS",
        "volume_acceleration": None,
    }
    if not complete:
        return out

    target = complete[-1]
    target_ts = target.get("time")
    target_vol = _finite_nonneg(target.get("volume"))
    if isinstance(target_ts, bool) or not isinstance(target_ts, (int, float)) or not math.isfinite(target_ts):
        out["rvol_tod_status"] = "INVALID_TIMESTAMP"
        return out
    if target_vol is None:
        out["rvol_tod_status"] = "INVALID_VOLUME"
        return out

    target_dt = datetime.fromtimestamp(float(target_ts), tz)
    target_date = target_dt.date()
    target_slot = (target_dt.hour, target_dt.minute)
    holiday_dates = _normalize_holidays(holidays)

    # Strict no-same-day / no-future-session leak: keep only b_date < target_date.
    # Also track distinct regular-session 5m slots per prior date to skip shortened sessions.
    day_regular_slots: dict[date, set[tuple[int, int]]] = {}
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
        if dt.weekday() >= 5 or b_date in holiday_dates:
            skipped_dates.add(b_date)
            continue
        hm = dt.hour * 60 + dt.minute
        slot = (dt.hour, dt.minute)
        if regular_session_only and not (REGULAR_START_MINUTE <= hm <= REGULAR_END_MINUTE):
            continue
        day_regular_slots.setdefault(b_date, set()).add(slot)
        if slot == target_slot:
            day_target_vol[b_date] = vol

    usable_dates: list[date] = []
    for b_date in sorted(day_target_vol.keys(), reverse=True):
        if min_bars_per_session > 0 and len(day_regular_slots.get(b_date, ())) < min_bars_per_session:
            skipped_dates.add(b_date)
            continue
        usable_dates.append(b_date)

    # Also count any prior weekday/non-holiday session present in history_bars that failed min_bars_per_session
    if min_bars_per_session > 0:
        for b_date, slots in day_regular_slots.items():
            if len(slots) < min_bars_per_session:
                skipped_dates.add(b_date)

    out["rvol_tod_skipped_sessions"] = len(skipped_dates)
    prior_dates = usable_dates[:max_sessions]
    slot_vols = [day_target_vol[d] for d in prior_dates]
    out["rvol_tod_sessions"] = len(slot_vols)
    if len(slot_vols) < min_sessions:
        out["rvol_tod"] = "MISSING"
        out["rvol_tod_status"] = "INSUFFICIENT_SESSIONS"
    else:
        baseline = fmean(slot_vols)
        if baseline > 0.0:
            out["rvol_tod"] = round(target_vol / baseline, 3)
            out["rvol_tod_status"] = "OK"
        else:
            out["rvol_tod"] = "MISSING"
            out["rvol_tod_status"] = "ZERO_BASELINE"

    if accel_window > 0 and len(complete) >= accel_window + 1:
        trailing = [_finite_nonneg(b.get("volume")) for b in complete[-(accel_window + 1):-1]]
        if all(v is not None for v in trailing):
            trailing_mean = fmean(trailing)  # type: ignore[arg-type]
            if trailing_mean > 0.0:
                out["volume_acceleration"] = round(target_vol / trailing_mean, 3)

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

        raw_reg = _raw_regime(sum_count, sum_adv, min_count=min_count,
                              decline_enter=decline_enter, advance_enter=advance_enter)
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
