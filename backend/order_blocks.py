"""Closed-candle-only Order Block detection and quality scoring engine.

Clean-room Python implementation for NEXUS PRO.
Guarantees zero look-ahead bias:
- Still-forming candles (`time + interval_seconds > now`) are excluded before detection.
- Trailing ATR/range uses strictly candles `[0..i-1]` prior to the origin candle.
- Mitigated/invalidated blocks are never reported as active.
- Oversized zones (`>= 2.5 * ATR`) are excluded with an explicit reason.
"""

from __future__ import annotations

from datetime import datetime
from math import isfinite
from time import time
from typing import Iterable

from backend.lifecycle import IST

LOOKBACK_EXTREME = 7
IMPULSE_WINDOW = 3
ATR_PERIOD = 14
MIN_IMPULSE_MULT = 1.8
MAX_ZONE_ATR = 2.5
MAX_ACTIVE_DISTANCE_PCT = 1.5


def _valid_bar(bar: dict) -> bool:
    if not isinstance(bar, dict):
        return False
    for k in ("time", "open", "high", "low", "close"):
        v = bar.get(k)
        if v is None or isinstance(v, bool):
            return False
        try:
            f = float(v)
        except (TypeError, ValueError):
            return False
        if not isfinite(f):
            return False
    return float(bar["high"]) >= float(bar["low"]) and float(bar["low"]) > 0


def filter_closed_bars(bars: Iterable[dict] | None, interval_seconds: int = 300, now: float | None = None) -> tuple[list[dict], bool]:
    """Return (closed_bars_sorted, ignored_forming_bar_bool)."""
    now = time() if now is None else float(now)
    step = max(1, int(interval_seconds))
    valid = [b for b in (bars or []) if _valid_bar(b)]
    valid.sort(key=lambda b: float(b["time"]))
    closed = [b for b in valid if float(b["time"]) + step <= now]
    return closed, len(closed) < len(valid)


def compute_atr_series(bars: list[dict], period: int = ATR_PERIOD) -> list[float]:
    """Trailing average candle range strictly from bars `[0..i-1]` (zero look-ahead)."""
    n = len(bars)
    out = [0.0] * n
    ranges = [max(0.0, float(b["high"]) - float(b["low"])) for b in bars]
    running = 0.0
    for i in range(n):
        if i == 0:
            out[i] = ranges[0]
        else:
            start = max(0, i - period)
            count = i - start
            out[i] = sum(ranges[start:i]) / count if count > 0 else ranges[i - 1]
        running += ranges[i]
    return out


def _ist_minutes(ts: float) -> int:
    dt = datetime.fromtimestamp(ts, IST)
    return dt.hour * 60 + dt.minute


def _session_timing_score(ts: float) -> tuple[float, str]:
    mins = _ist_minutes(ts)
    if 10 * 60 <= mins <= 14 * 60 + 30:
        return 10.0, "optimal (10:00–14:30 IST)"
    if 9 * 60 + 15 <= mins < 10 * 60:
        return 5.0, "opening volatility (09:15–10:00 IST)"
    if 14 * 60 + 30 < mins <= 15 * 60 + 30:
        return 0.0, "late session (>14:30 IST)"
    return 4.0, "daily/off-hours bar"


def _score_block(
    *,
    side: str,
    status: str,
    age_bars: int,
    impulse_strength: float,
    zone_width_atr: float,
    vwap_aligned: bool | None,
    formed_at: float,
) -> tuple[float, float, list[str]]:
    """Compute (freshness_score 0..100, quality_score 0..100, reasons).

    Penalizes exhausted oversized impulses (`>= 5.0 ATR`) rather than blindly rewarding them.
    """
    reasons = []
    # Freshness (0..100)
    if age_bars <= 3:
        freshness = 100.0
        reasons.append(f"fresh ({age_bars} bars)")
    elif age_bars <= 12:
        freshness = round(100.0 - (age_bars - 3) * 3.5, 1)
        reasons.append(f"recent ({age_bars} bars)")
    elif age_bars <= 30:
        freshness = round(max(30.0, 68.5 - (age_bars - 12) * 2.0), 1)
    else:
        freshness = round(max(10.0, 30.0 - (age_bars - 30) * 0.5), 1)
        reasons.append(f"aged ({age_bars} bars)")

    # Quality (0..100):
    # - Freshness weight: 30 pts
    q_fresh = (freshness / 100.0) * 30.0
    # - Impulse sweet spot: 20 pts (1.8..3.5 ideal; >=5.0 penalized!)
    if impulse_strength < 2.5:
        q_imp = 20.0
        reasons.append(f"controlled impulse ({impulse_strength:.1f}x)")
    elif impulse_strength < 3.5:
        q_imp = 16.0
    elif impulse_strength < 5.0:
        q_imp = 10.0
    elif impulse_strength < 8.0:
        q_imp = 3.0
        reasons.append(f"exhausted impulse penalized ({impulse_strength:.1f}x)")
    else:
        q_imp = 0.0
        reasons.append(f"extreme impulse penalized ({impulse_strength:.1f}x)")
    # - Zone width in ATR: 20 pts (0.5..1.5 ATR ideal)
    if 0.5 <= zone_width_atr <= 1.5:
        q_width = 20.0
        reasons.append(f"ideal width ({zone_width_atr:.2f} ATR)")
    elif zone_width_atr < 0.5:
        q_width = 12.0
    else:
        q_width = 6.0
        reasons.append(f"wide zone ({zone_width_atr:.2f} ATR)")
    # - VWAP alignment: 15 pts
    if vwap_aligned is True:
        q_vwap = 15.0
        reasons.append("VWAP aligned")
    elif vwap_aligned is False:
        q_vwap = 0.0
        reasons.append("opposes VWAP")
    else:
        q_vwap = 7.5
    # - Session timing: 10 pts
    q_time, t_note = _session_timing_score(formed_at)
    if q_time == 0.0:
        reasons.append(t_note)
    # - Retest confirmation bonus: 5 pts
    q_status = 5.0 if status == "IN_ZONE" else 4.0 if status == "RETESTED_HELD" else 2.0

    quality = round(min(100.0, q_fresh + q_imp + q_width + q_vwap + q_time + q_status), 1)
    return freshness, quality, reasons


def detect_order_blocks(
    bars: Iterable[dict] | None,
    *,
    interval_seconds: int = 300,
    now: float | None = None,
    current_price: float | None = None,
    vwap: float | None = None,
    data_status: str = "HISTORICAL",
    max_blocks: int = 12,
    enforce_distance_cap: bool = True,
) -> dict:
    """Detect closed-candle-only Bullish and Bearish Order Blocks with zero look-ahead."""
    closed, ignored_forming = filter_closed_bars(bars, interval_seconds=interval_seconds, now=now)
    n = len(closed)
    if n < LOOKBACK_EXTREME + 3:
        return {
            "active": [],
            "excluded": [],
            "atr": None,
            "closed_bar_count": n,
            "ignored_forming_bar": ignored_forming,
            "data_status": data_status,
        }

    atr_series = compute_atr_series(closed, ATR_PERIOD)
    last_bar = closed[-1]
    last_close = float(last_bar["close"])
    ref_price = float(current_price) if (current_price is not None and isfinite(current_price) and current_price > 0) else last_close
    latest_atr = atr_series[-1] if atr_series[-1] > 0 else max(0.01, float(last_bar["high"]) - float(last_bar["low"]))

    active: list[dict] = []
    excluded: list[dict] = []

    for i in range(LOOKBACK_EXTREME, n - 1):
        origin = closed[i]
        o_open, o_high, o_low, o_close = float(origin["open"]), float(origin["high"]), float(origin["low"]), float(origin["close"])
        if o_close == o_open:
            continue
        trailing_avg = atr_series[i]
        if trailing_avg <= 0:
            continue

        prior = closed[i - LOOKBACK_EXTREME:i]
        prior_high = max(float(b["high"]) for b in prior)
        prior_low = min(float(b["low"]) for b in prior)
        imp_end = min(n, i + 1 + IMPULSE_WINDOW)
        impulse = closed[i + 1:imp_end]
        if not impulse:
            continue

        side = None
        confirmed_idx = None
        imp_strength = 0.0

        if o_close < o_open:
            # Candidate Bullish OB: down candle followed by upward break of prior 7-bar high
            for j, b in enumerate(impulse, start=i + 1):
                c = float(b["close"])
                if c > prior_high:
                    move = c - o_low
                    mult = move / trailing_avg
                    if mult >= MIN_IMPULSE_MULT:
                        side = "BULL"
                        confirmed_idx = j
                        imp_strength = mult
                        break
        else:
            # Candidate Bearish OB: up candle followed by downward break of prior 7-bar low
            for j, b in enumerate(impulse, start=i + 1):
                c = float(b["close"])
                if c < prior_low:
                    move = o_high - c
                    mult = move / trailing_avg
                    if mult >= MIN_IMPULSE_MULT:
                        side = "BEAR"
                        confirmed_idx = j
                        imp_strength = mult
                        break

        if side is None or confirmed_idx is None:
            continue

        zone_low = round(o_low, 2)
        zone_high = round(o_high, 2)
        zone_width = max(0.0, zone_high - zone_low)
        zone_width_atr = round(zone_width / trailing_avg, 2)
        invalidation = zone_low if side == "BULL" else zone_high
        formed_at = int(float(origin["time"]))
        confirmed_at = int(float(closed[confirmed_idx]["time"])) + int(interval_seconds)
        age_bars = (n - 1) - confirmed_idx

        # Walk strictly subsequent CLOSED bars after confirmation to determine lifecycle status
        touched = False
        mitigated = False
        mitigated_at = None
        for k in range(confirmed_idx + 1, n):
            kb = closed[k]
            kl, kh, kc = float(kb["low"]), float(kb["high"]), float(kb["close"])
            if side == "BULL":
                if kc < zone_low:
                    mitigated = True
                    mitigated_at = int(float(kb["time"]))
                    break
                if kl <= zone_high and kh >= zone_low:
                    touched = True
            else:
                if kc > zone_high:
                    mitigated = True
                    mitigated_at = int(float(kb["time"]))
                    break
                if kh >= zone_low and kl <= zone_high:
                    touched = True

        in_zone = zone_low <= ref_price <= zone_high
        if mitigated:
            status = "MITIGATED"
        elif in_zone:
            status = "IN_ZONE"
        elif touched:
            status = "RETESTED_HELD"
        else:
            status = "UNTESTED"

        if in_zone:
            dist_pct = 0.0
        elif ref_price > zone_high:
            dist_pct = round((ref_price - zone_high) / ref_price * 100.0, 3)
        else:
            dist_pct = round((zone_low - ref_price) / ref_price * 100.0, 3)

        vwap_aligned = None
        if vwap is not None and isfinite(vwap) and vwap > 0:
            vwap_aligned = (ref_price >= vwap) if side == "BULL" else (ref_price <= vwap)

        # Conservative reference stop: 0.5 * ATR beyond the far edge
        atr_ref = trailing_avg if trailing_avg > 0 else latest_atr
        if side == "BULL":
            ref_stop = round(zone_low - 0.5 * atr_ref, 2)
            entry_edge = zone_high
            risk = max(0.01, entry_edge - ref_stop)
            target_15 = round(entry_edge + 1.5 * risk, 2)
        else:
            ref_stop = round(zone_high + 0.5 * atr_ref, 2)
            entry_edge = zone_low
            risk = max(0.01, ref_stop - entry_edge)
            target_15 = round(entry_edge - 1.5 * risk, 2)

        freshness, quality, q_reasons = _score_block(
            side=side,
            status=status,
            age_bars=age_bars,
            impulse_strength=imp_strength,
            zone_width_atr=zone_width_atr,
            vwap_aligned=vwap_aligned,
            formed_at=formed_at,
        )

        exclusion_reason = None
        if mitigated:
            exclusion_reason = f"MITIGATED at {mitigated_at} (closed beyond invalidation {invalidation:.2f})"
        elif zone_width_atr >= MAX_ZONE_ATR:
            exclusion_reason = f"Oversized zone ({zone_width_atr:.2f} ATR >= {MAX_ZONE_ATR:.1f} ATR limit)"
        elif enforce_distance_cap and dist_pct > MAX_ACTIVE_DISTANCE_PCT:
            exclusion_reason = f"Too far from price ({dist_pct:.2f}% > {MAX_ACTIVE_DISTANCE_PCT:.1f}% cap)"

        block = {
            "id": f"{side}:{formed_at}:{zone_low:.2f}-{zone_high:.2f}",
            "side": side,
            "zone_low": zone_low,
            "zone_high": zone_high,
            "zone_width_atr": zone_width_atr,
            "formed_at": formed_at,
            "confirmed_at": confirmed_at,
            "age_bars": age_bars,
            "status": status,
            "active": exclusion_reason is None,
            "invalidation_level": invalidation,
            "distance_pct": dist_pct,
            "vwap_aligned": vwap_aligned,
            "impulse_strength": round(imp_strength, 2),
            "freshness_score": freshness,
            "quality_score": quality,
            "reference_entry": round(entry_edge, 2),
            "reference_stop": ref_stop,
            "target_1_5r": target_15,
            "rr_ratio": 1.5,
            "data_status": data_status,
            "rank_reason": ", ".join(q_reasons) or "standard closed-candle zone",
            "exclusion_reason": exclusion_reason,
            "mitigated_at": mitigated_at,
        }
        if exclusion_reason is None:
            active.append(block)
        else:
            excluded.append(block)

    status_rank = {"IN_ZONE": 3, "RETESTED_HELD": 2, "UNTESTED": 1}
    active.sort(key=lambda b: (status_rank.get(b["status"], 0), b["quality_score"], -b["distance_pct"]), reverse=True)
    excluded.sort(key=lambda b: b["formed_at"], reverse=True)

    return {
        "active": active[:max_blocks],
        "excluded": excluded[:max_blocks * 2],
        "atr": round(latest_atr, 4),
        "closed_bar_count": n,
        "ignored_forming_bar": ignored_forming,
        "data_status": data_status,
    }
