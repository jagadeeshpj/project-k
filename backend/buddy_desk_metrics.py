"""Deterministic Institutional Prop-Desk Telemetry for NEXUS Buddy v2.

Safety invariants:
- Strictly READ-ONLY market data computation (never places orders, never calls paid LLMs).
- All math (ADX/+DI/-DI, ATR%, volatility percentile, RS vs Nifty 50, VWAP, Anchored VWAP,
  Opening Range 09:15-09:45 IST, time-of-day RVOL, PDH/PDL, exhaustion wicks, NSE charges,
  net R:R, and empirical/ATR EOD scenario ranges) is computed deterministically in Python.
- Gracefully handles recent IPOs (< 21 daily bars, e.g. PRISMOYO) via listing-date Anchored
  VWAP and ATR-volatility-proxy EOD ranges.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import math
import random
from typing import Any

from backend.cash_equity_costs import NSE_2026, equity_charges
from backend.indicators import wilder_atr
from backend.lifecycle import IST, paise
from backend.upstox import load_settings

log = logging.getLogger(__name__)

NIFTY_KEY = "NSE_INDEX|Nifty 50"
DEFAULT_AMOUNT_INR = 15_000.0
OR_START_MIN = 9 * 60 + 15  # 09:15 IST
OR_END_MIN = 9 * 60 + 45    # 09:45 IST


def _bar_dt_ist(ts: Any) -> datetime:
    val = float(ts)
    if val > 10_000_000_000:
        val /= 1000.0
    return datetime.fromtimestamp(val, tz=IST)


def _bar_day_ist(bar: dict[str, Any]) -> str:
    td = bar.get("trade_date")
    if isinstance(td, str) and len(td) == 10:
        return td
    return _bar_dt_ist(bar["time"]).strftime("%Y-%m-%d")


def _clean_bars(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_time: dict[int, dict[str, Any]] = {}
    for b in raw:
        try:
            ts = int(b["time"])
            if ts > 10_000_000_000:
                ts //= 1000
            o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
            v = max(0, int(b.get("volume") or 0))
            if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
                continue
            by_time[ts] = {
                "time": ts,
                "trade_date": _bar_day_ist({**b, "time": ts}),
                "open": o,
                "high": max(h, o, c),
                "low": min(l, o, c),
                "close": c,
                "volume": v,
            }
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return [by_time[k] for k in sorted(by_time)]


def _resolve_instrument_keys(store, market, symbol: str) -> list[str]:
    bare = symbol.rpartition(":")[2].upper()
    keys = [symbol, f"NSE_EQ|{bare}", f"BSE_EQ|{bare}"]
    if market is not None:
        try:
            entry = (getattr(market, "catalog", None) or {}).get(symbol) or (getattr(market, "catalog", None) or {}).get(bare)
            if isinstance(entry, dict) and entry.get("instrument_key") and entry["instrument_key"] not in keys:
                keys.insert(0, entry["instrument_key"])
        except Exception:
            pass
        try:
            cfg = load_settings(store).model_copy(update={"enabled": True})
            resolved = market.symbol_key(cfg, symbol)
            if resolved and resolved not in keys:
                keys.insert(0, resolved)
        except Exception:
            pass
    try:
        with store.connect() as conn:
            for (dk,) in conn.execute(
                "SELECT instrument_key FROM discovery_catalog WHERE symbol IN (?,?) AND instrument_key IS NOT NULL",
                (symbol, bare),
            ):
                if dk not in keys:
                    keys.append(dk)
    except Exception:
        pass
    return keys


def _load_interval_bars(store, keys: list[str], bare: str, interval: str, limit: int) -> list[dict[str, Any]]:
    placeholders = ",".join("?" for _ in keys)
    try:
        with store.connect() as conn:
            rows = conn.execute(
                f"""SELECT time, trade_date, open, high, low, close, volume
                    FROM candle_cache_bars
                    WHERE interval=? AND (instrument_key IN ({placeholders}) OR instrument_key LIKE ?)
                    ORDER BY time DESC LIMIT ?""",
                (interval, *keys, f"%|{bare}", limit),
            ).fetchall()
        raw = [
            {
                "time": r[0],
                "trade_date": r[1],
                "open": r[2],
                "high": r[3],
                "low": r[4],
                "close": r[5],
                "volume": r[6],
            }
            for r in reversed(rows)
        ]
        return _clean_bars(raw)
    except Exception as exc:
        log.debug("desk_metrics cache load failed %s %s: %r", bare, interval, exc)
        return []


def _load_nifty_daily(store, limit: int = 120) -> list[dict[str, Any]]:
    try:
        with store.connect() as conn:
            rows = conn.execute(
                """SELECT time, trade_date, open, high, low, close, volume
                   FROM candle_cache_bars
                   WHERE instrument_key=? AND interval='1d'
                   ORDER BY time DESC LIMIT ?""",
                (NIFTY_KEY, limit),
            ).fetchall()
        return _clean_bars(
            [
                {"time": r[0], "trade_date": r[1], "open": r[2], "high": r[3], "low": r[4], "close": r[5], "volume": r[6]}
                for r in reversed(rows)
            ]
        )
    except Exception:
        return []


def load_desk_bars(store, market, fixture_mode, symbol: str) -> dict[str, list[dict[str, Any]]]:
    """Load 5m, 1d, and Nifty 50 1d bars from cache with optional read-only Upstox refresh."""
    bare = symbol.rpartition(":")[2].upper()
    keys = _resolve_instrument_keys(store, market, symbol)
    bars_1d = _load_interval_bars(store, keys, bare, "1d", 260)
    bars_5m = _load_interval_bars(store, keys, bare, "5m", 1200)
    nifty_1d = _load_nifty_daily(store, 120)

    if not fixture_mode() and getattr(market, "connection", None) == "CONNECTED" and hasattr(market, "candles"):
        today = datetime.now(IST).date()
        try:
            cfg = load_settings(store).model_copy(update={"enabled": True})
            # Refresh recent 5m bars (up to 15 calendar days) for VWAP/ORH/RVOL when connected
            live_5m = market.candles(cfg, symbol, "5m", today - timedelta(days=15), today, store=store)
            if live_5m:
                bars_5m = _clean_bars([*bars_5m, *live_5m])[-1200:]
        except Exception as exc:
            log.debug("desk_metrics 5m refresh skipped for %s: %r", symbol, exc)
        if len(bars_1d) < 30 or (bars_1d and bars_1d[-1]["trade_date"] < today.strftime("%Y-%m-%d")):
            try:
                cfg = load_settings(store).model_copy(update={"enabled": True})
                live_1d = market.candles(cfg, symbol, "1d", today - timedelta(days=180), today, store=store)
                if live_1d:
                    bars_1d = _clean_bars([*bars_1d, *live_1d])[-260:]
            except Exception as exc:
                log.debug("desk_metrics 1d refresh skipped for %s: %r", symbol, exc)

    return {"bars_5m": bars_5m, "bars_1d": bars_1d, "nifty_1d": nifty_1d}


def _wilder_adx(bars: list[dict[str, Any]], period: int = 14) -> dict[str, float | None]:
    """Compute Wilder ADX(period), +DI, -DI. Returns None fields if fewer than 2*period bars."""
    n = len(bars)
    if n < period + 1:
        return {"adx": None, "plus_di": None, "minus_di": None, "di_spread": None}
    tr_list: list[float] = []
    plus_dm_list: list[float] = []
    minus_dm_list: list[float] = []
    for i in range(1, n):
        cur, prev = bars[i], bars[i - 1]
        tr = max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]), abs(cur["low"] - prev["close"]))
        up = cur["high"] - prev["high"]
        dn = prev["low"] - cur["low"]
        pdm = up if (up > dn and up > 0) else 0.0
        mdm = dn if (dn > up and dn > 0) else 0.0
        tr_list.append(tr)
        plus_dm_list.append(pdm)
        minus_dm_list.append(mdm)
    if len(tr_list) < period:
        return {"adx": None, "plus_di": None, "minus_di": None, "di_spread": None}

    sm_tr = sum(tr_list[:period])
    sm_pdm = sum(plus_dm_list[:period])
    sm_mdm = sum(minus_dm_list[:period])
    dx_vals: list[float] = []

    def _di_dx(tr_v: float, pdm_v: float, mdm_v: float) -> tuple[float, float, float]:
        if tr_v <= 0:
            return 0.0, 0.0, 0.0
        pdi = 100.0 * pdm_v / tr_v
        mdi = 100.0 * mdm_v / tr_v
        s = pdi + mdi
        dx = (100.0 * abs(pdi - mdi) / s) if s > 0 else 0.0
        return pdi, mdi, dx

    pdi, mdi, dx = _di_dx(sm_tr, sm_pdm, sm_mdm)
    dx_vals.append(dx)
    for i in range(period, len(tr_list)):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_pdm = sm_pdm - (sm_pdm / period) + plus_dm_list[i]
        sm_mdm = sm_mdm - (sm_mdm / period) + minus_dm_list[i]
        pdi, mdi, dx = _di_dx(sm_tr, sm_pdm, sm_mdm)
        dx_vals.append(dx)

    if len(dx_vals) >= period:
        adx = sum(dx_vals[:period]) / period
        for d in dx_vals[period:]:
            adx = ((adx * (period - 1)) + d) / period
        adx_out: float | None = round(adx, 2)
    else:
        adx_out = None
    return {
        "adx": adx_out,
        "plus_di": round(pdi, 2),
        "minus_di": round(mdi, 2),
        "di_spread": round(pdi - mdi, 2),
    }


def _atr_series(bars: list[dict[str, Any]], period: int = 14) -> tuple[float | None, float | None, float | None]:
    """Return (atr_14, atr_pct, vol_percentile_60d)."""
    if len(bars) < period + 1:
        # Short-history fallback (e.g. IPO): average true range % over available bars
        if len(bars) >= 2:
            trs = [
                max(bars[i]["high"] - bars[i]["low"], abs(bars[i]["high"] - bars[i - 1]["close"]), abs(bars[i]["low"] - bars[i - 1]["close"]))
                for i in range(1, len(bars))
            ]
            atr_approx = sum(trs) / len(trs)
            last_c = bars[-1]["close"]
            return round(atr_approx, 2), round(100.0 * atr_approx / last_c, 2), None
        if bars:
            rng = bars[-1]["high"] - bars[-1]["low"]
            last_c = bars[-1]["close"]
            return round(rng, 2), round(100.0 * rng / last_c, 2), None
        return None, None, None
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    closes = [b["close"] for b in bars]
    atr_now = wilder_atr(highs, lows, closes, period)
    if atr_now is None or closes[-1] <= 0:
        return None, None, None
    atr_pct = 100.0 * atr_now / closes[-1]
    # Build 60-day rolling ATR% distribution for volatility percentile
    lookback = bars[-(60 + period + 1):]
    pct_hist: list[float] = []
    if len(lookback) >= period + 10:
        lh = [b["high"] for b in lookback]
        ll = [b["low"] for b in lookback]
        lc = [b["close"] for b in lookback]
        for end_i in range(period + 1, len(lookback) + 1):
            a = wilder_atr(lh[:end_i], ll[:end_i], lc[:end_i], period)
            if a is not None and lc[end_i - 1] > 0:
                pct_hist.append(100.0 * a / lc[end_i - 1])
    vol_pct = None
    if len(pct_hist) >= 10:
        below = sum(1 for x in pct_hist if x <= atr_pct)
        vol_pct = round(100.0 * below / len(pct_hist), 1)
    return round(atr_now, 2), round(atr_pct, 2), vol_pct


def _excess_return(stock_bars: list[dict[str, Any]], nifty_bars: list[dict[str, Any]], days: int) -> float | None:
    if len(stock_bars) < days + 1 or not nifty_bars:
        return None
    nifty_by_day = {b["trade_date"]: b["close"] for b in nifty_bars}
    d_end = stock_bars[-1]["trade_date"]
    d_start = stock_bars[-1 - days]["trade_date"]
    s_ret = (stock_bars[-1]["close"] / stock_bars[-1 - days]["close"] - 1.0) * 100.0
    if d_end in nifty_by_day and d_start in nifty_by_day and nifty_by_day[d_start] > 0:
        n_ret = (nifty_by_day[d_end] / nifty_by_day[d_start] - 1.0) * 100.0
    elif len(nifty_bars) >= days + 1:
        n_ret = (nifty_bars[-1]["close"] / nifty_bars[-1 - days]["close"] - 1.0) * 100.0
    else:
        return None
    return round(s_ret - n_ret, 2)


def compute_regime(bars_1d: list[dict[str, Any]], bars_5m: list[dict[str, Any]], nifty_1d: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify market/stock regime via ADX, +DI/-DI, ATR%, volatility percentile, and RS vs Nifty 50."""
    ipo_short = len(bars_1d) < 21
    adx_d = _wilder_adx(bars_1d, 14)
    # Fallback to 5m ADX when daily history is too short (recent IPOs)
    adx_5m = _wilder_adx(bars_5m[-120:], 14) if bars_5m else {"adx": None, "plus_di": None, "minus_di": None, "di_spread": None}
    use_adx = adx_d if adx_d["adx"] is not None else adx_5m
    adx_tf = "1d" if adx_d["adx"] is not None else ("5m" if adx_5m["adx"] is not None else "unavailable")

    atr_1d, atr_pct_1d, vol_pct_60d = _atr_series(bars_1d, 14)
    atr_5m, atr_pct_5m, _ = _atr_series(bars_5m[-100:], 14) if bars_5m else (None, None, None)

    rs_1d = _excess_return(bars_1d, nifty_1d, 1)
    rs_5d = _excess_return(bars_1d, nifty_1d, 5)
    rs_ref = rs_5d if rs_5d is not None else rs_1d
    if rs_ref is None:
        rs_label = "UNAVAILABLE"
    elif rs_ref >= 1.0:
        rs_label = "OUTPERFORMING"
    elif rs_ref <= -1.0:
        rs_label = "LAGGING"
    else:
        rs_label = "INLINE"

    adx_val = use_adx["adx"]
    spread = use_adx["di_spread"] or 0.0
    high_vol = (vol_pct_60d is not None and vol_pct_60d >= 80.0) or (atr_pct_1d is not None and atr_pct_1d >= 6.0)

    if high_vol and (adx_val is None or adx_val < 25.0 or spread < 0):
        regime = "HIGH_VOL_STRESS"
    elif adx_val is not None and adx_val >= 25.0 and spread > 0:
        regime = "VOLATILE_BULL" if (atr_pct_1d or 0) >= 4.0 else "TRENDING_BULL"
    elif adx_val is not None and adx_val >= 25.0 and spread < 0:
        regime = "TRENDING_BEAR"
    elif adx_val is not None and adx_val < 20.0:
        regime = "QUIET_CHOP"
    elif high_vol:
        regime = "HIGH_VOL_STRESS"
    elif len(bars_1d) >= 2:
        regime = "VOLATILE_BULL" if (bars_1d[-1]["close"] > bars_1d[0]["close"] and (atr_pct_1d or 0) >= 4.0) else "QUIET_CHOP"
    else:
        regime = "QUIET_CHOP"

    chop_warning = None
    if regime == "QUIET_CHOP":
        chop_warning = "Low directional conviction (ADX < 20 / chop) — breakouts frequently fail; demand confirmation."
    elif regime == "HIGH_VOL_STRESS":
        chop_warning = "Elevated volatility stress — wide swings risk stop-outs; size down or wait for range compression."
    elif regime == "TRENDING_BEAR":
        chop_warning = "Bearish trend regime (-DI leads +DI) — counter-trend longs carry elevated trap risk."

    return {
        "adx_14": use_adx["adx"],
        "plus_di": use_adx["plus_di"],
        "minus_di": use_adx["minus_di"],
        "di_spread": use_adx["di_spread"],
        "adx_timeframe": adx_tf,
        "atr_14_daily": atr_1d,
        "atr_pct_daily": atr_pct_1d,
        "atr_14_5m": atr_5m,
        "atr_pct_5m": atr_pct_5m,
        "vol_percentile_60d": vol_pct_60d,
        "ipo_short_history": ipo_short,
        "daily_bars": len(bars_1d),
        "regime_label": regime,
        "chop_warning": chop_warning,
        "relative_strength_vs_nifty": {
            "rs_1d_pct": rs_1d,
            "rs_5d_pct": rs_5d,
            "rs_label": rs_label,
        },
    }


def _session_vwap(bars: list[dict[str, Any]]) -> float | None:
    num = 0.0
    den = 0.0
    for b in bars:
        tp = (b["high"] + b["low"] + b["close"]) / 3.0
        vol = b["volume"]
        if vol > 0:
            num += tp * vol
            den += vol
    return round(num / den, 2) if den > 0 else None


def _group_5m_by_day(bars_5m: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    days: dict[str, list[dict[str, Any]]] = {}
    for b in bars_5m:
        days.setdefault(b["trade_date"], []).append(b)
    return days


def compute_levels(
    bars_1d: list[dict[str, Any]],
    bars_5m: list[dict[str, Any]],
    spot_price: float | None,
    atr_1d: float | None,
) -> dict[str, Any]:
    """Compute intraday VWAP, Anchored VWAP (20D or listing-date IPO), ORH/ORL, RVOL, PDH/PDL, and exhaustion flag."""
    days_5m = _group_5m_by_day(bars_5m)
    sorted_days = sorted(days_5m)
    latest_5m_day = sorted_days[-1] if sorted_days else None
    session_bars = days_5m.get(latest_5m_day, []) if latest_5m_day else []

    ref_price = spot_price if (spot_price and spot_price > 0) else (
        session_bars[-1]["close"] if session_bars else (bars_1d[-1]["close"] if bars_1d else None)
    )

    # Intraday VWAP
    vwap = _session_vwap(session_bars) if session_bars else None
    vwap_dist_pct = round((ref_price - vwap) / vwap * 100.0, 2) if (vwap and ref_price) else None
    vwap_dist_atr = round((ref_price - vwap) / atr_1d, 2) if (vwap and ref_price and atr_1d and atr_1d > 0) else None
    if vwap is None or ref_price is None:
        vwap_state = "unavailable"
    elif vwap_dist_atr is not None and vwap_dist_atr >= 1.5:
        vwap_state = "extended_above"
    elif vwap_dist_pct is not None and vwap_dist_pct >= 3.5:
        vwap_state = "extended_above"
    elif ref_price >= vwap:
        vwap_state = "above_vwap"
    else:
        vwap_state = "below_vwap"

    # Anchored VWAP: 20-day rolling OR listing-date for recent IPOs (< 21 daily bars)
    if bars_1d:
        if len(bars_1d) < 21:
            anchor_bars = bars_1d
            anchor_type = "listing_date_ipo"
            anchor_date = bars_1d[0]["trade_date"]
        else:
            anchor_bars = bars_1d[-20:]
            anchor_type = "rolling_20d"
            anchor_date = anchor_bars[0]["trade_date"]
        anchored_vwap = _session_vwap(anchor_bars)
    else:
        anchor_type = "unavailable"
        anchor_date = None
        anchored_vwap = None

    # Opening Range (first 30 mins: 09:15 - 09:45 IST)
    or_bars = []
    for b in session_bars:
        dt = _bar_dt_ist(b["time"])
        mins = dt.hour * 60 + dt.minute
        if OR_START_MIN <= mins < OR_END_MIN:
            or_bars.append(b)
    if or_bars:
        orh = round(max(b["high"] for b in or_bars), 2)
        orl = round(min(b["low"] for b in or_bars), 2)
        or_range_pct = round((orh - orl) / orl * 100.0, 2) if orl > 0 else None
        if ref_price is None:
            or_state = "unavailable"
        elif ref_price > orh:
            or_state = "breakout_above_orh"
        elif ref_price < orl:
            or_state = "breakdown_below_orl"
        else:
            or_state = "inside_range"
    else:
        orh = orl = or_range_pct = None
        or_state = "unavailable"

    # Time-of-day Relative Volume (RVOL)
    rvol = None
    rvol_state = "unavailable"
    rvol_baseline_days = 0
    if session_bars and len(sorted_days) >= 2:
        last_dt = _bar_dt_ist(session_bars[-1]["time"])
        cutoff_min = last_dt.hour * 60 + last_dt.minute
        cur_cum_vol = sum(b["volume"] for b in session_bars)
        hist_vols: list[int] = []
        for d in sorted_days[:-1][-10:]:
            dv = sum(
                b["volume"]
                for b in days_5m[d]
                if (_bar_dt_ist(b["time"]).hour * 60 + _bar_dt_ist(b["time"]).minute) <= cutoff_min
            )
            if dv > 0:
                hist_vols.append(dv)
        rvol_baseline_days = len(hist_vols)
        if hist_vols and cur_cum_vol > 0:
            avg_v = sum(hist_vols) / len(hist_vols)
            if avg_v > 0:
                rvol = round(cur_cum_vol / avg_v, 2)
                if rvol >= 1.5:
                    rvol_state = "institutional_participation"
                elif rvol < 0.7:
                    rvol_state = "thin_drift"
                else:
                    rvol_state = "normal"

    # Fallback daily RVOL when 5m baseline is unavailable
    if rvol is None and len(bars_1d) >= 3:
        cur_v = bars_1d[-1]["volume"]
        prev_vs = [b["volume"] for b in bars_1d[-21:-1] if b["volume"] > 0]
        if prev_vs and cur_v > 0:
            avg_v = sum(prev_vs) / len(prev_vs)
            rvol = round(cur_v / avg_v, 2)
            rvol_baseline_days = len(prev_vs)
            if rvol >= 1.5:
                rvol_state = "institutional_participation"
            elif rvol < 0.7:
                rvol_state = "thin_drift"
            else:
                rvol_state = "normal"

    # Key structure levels: PDH/PDL, 20D/Post-IPO high/low
    if len(bars_1d) >= 2:
        prev_d = bars_1d[-2]
        pdh = round(prev_d["high"], 2)
        pdl = round(prev_d["low"], 2)
    elif len(sorted_days) >= 2:
        prev_5m = days_5m[sorted_days[-2]]
        pdh = round(max(b["high"] for b in prev_5m), 2)
        pdl = round(min(b["low"] for b in prev_5m), 2)
    else:
        pdh = pdl = None

    struct_bars = bars_1d[-20:] if len(bars_1d) >= 20 else bars_1d
    period_high = round(max(b["high"] for b in struct_bars), 2) if struct_bars else None
    period_low = round(min(b["low"] for b in struct_bars), 2) if struct_bars else None
    period_label = "20d" if len(bars_1d) >= 20 else "post_ipo"

    # Nearest support/resistance relative to ref_price
    support_cands = [x for x in (vwap, orl, pdl, anchored_vwap, period_low) if x is not None and ref_price and x < ref_price]
    resist_cands = [x for x in (vwap, orh, pdh, anchored_vwap, period_high) if x is not None and ref_price and x > ref_price]
    nearest_support = round(max(support_cands), 2) if support_cands else period_low
    nearest_resistance = round(min(resist_cands), 2) if resist_cands else period_high

    # Exhaustion / fakeout wick detection on latest daily bar (or latest 5m bar)
    exhaustion_wick_flag = False
    exhaustion_note = None
    check_bar = bars_1d[-1] if bars_1d else (session_bars[-1] if session_bars else None)
    if check_bar:
        rng = check_bar["high"] - check_bar["low"]
        if rng > 0:
            upper_wick = check_bar["high"] - max(check_bar["open"], check_bar["close"])
            if upper_wick / rng >= 0.55:
                exhaustion_wick_flag = True
                exhaustion_note = f"Upper rejection wick ({round(100.0 * upper_wick / rng)}% of bar range) signals selling pressure near highs."

    return {
        "session_date_5m": latest_5m_day,
        "vwap": vwap,
        "vwap_dist_pct": vwap_dist_pct,
        "vwap_dist_atr": vwap_dist_atr,
        "vwap_state": vwap_state,
        "anchored_vwap": anchored_vwap,
        "anchored_vwap_type": anchor_type,
        "anchored_vwap_date": anchor_date,
        "orh": orh,
        "orl": orl,
        "or_range_pct": or_range_pct,
        "or_state": or_state,
        "rvol": rvol,
        "rvol_state": rvol_state,
        "rvol_baseline_days": rvol_baseline_days,
        "pdh": pdh,
        "pdl": pdl,
        "period_label": period_label,
        "period_high": period_high,
        "period_low": period_low,
        "nearest_support": nearest_support,
        "nearest_resistance": nearest_resistance,
        "exhaustion_wick_flag": exhaustion_wick_flag,
        "exhaustion_note": exhaustion_note,
    }


def compute_desk_trade_plan(
    symbol: str,
    spot_price: float | None,
    regime: dict[str, Any],
    levels: dict[str, Any],
    bars_1d: list[dict[str, Any]],
    *,
    amount_inr: float = DEFAULT_AMOUNT_INR,
    seed: int = 42,
) -> dict[str, Any]:
    """Deterministic asymmetric trigger-based trade plan and net-of-NSE-cost EOD expectancy math."""
    amt = float(amount_inr if amount_inr and amount_inr > 0 else DEFAULT_AMOUNT_INR)
    if spot_price is None or spot_price <= 0:
        return {
            "status": "unavailable",
            "symbol": symbol,
            "amount_inr": round(amt, 2),
            "reason": "Spot price unavailable for desk trade plan.",
        }

    atr_1d = regime.get("atr_14_daily")
    atr_pct = regime.get("atr_pct_daily") or 2.5
    vwap = levels.get("vwap")
    orh = levels.get("orh")
    orl = levels.get("orl")
    pdh = levels.get("pdh")
    vwap_state = levels.get("vwap_state")

    # Never suggest a blind market chase — anchor trigger entry to VWAP reclaim or ORH break
    if vwap_state == "below_vwap" and vwap and vwap > spot_price:
        trigger_entry = round(vwap * 1.001, 2)
        trigger_rule = f"Reclaim & 5m close above VWAP (₹{vwap:,.2f})"
    elif orh and orh > spot_price and levels.get("or_state") == "inside_range":
        trigger_entry = round(orh * 1.001, 2)
        trigger_rule = f"Break & hold above 30m ORH (₹{orh:,.2f}) on volume"
    elif vwap_state == "extended_above" and vwap:
        trigger_entry = round(vwap * 1.002, 2)
        trigger_rule = f"Pullback hold near VWAP (₹{vwap:,.2f}) — do not chase extended high"
    else:
        trigger_entry = round(spot_price, 2)
        trigger_rule = f"Hold above ₹{vwap:,.2f} VWAP on 5m close" if vwap else f"Hold above ₹{spot_price * 0.995:,.2f} with RVOL confirmation"

    # Hard stop: structure (ORL/VWAP) or 1.2x ATR, bounded to [1.0%, 3.5%] risk width
    atr_stop_dist = max(trigger_entry * 0.01, min(trigger_entry * 0.035, (atr_1d * 0.8 if atr_1d else trigger_entry * 0.02)))
    struct_stop = None
    if orl and orl < trigger_entry and (trigger_entry - orl) / trigger_entry <= 0.035:
        struct_stop = orl * 0.998
    elif vwap and vwap < trigger_entry and (trigger_entry - vwap) / trigger_entry <= 0.03:
        struct_stop = vwap * 0.995
    raw_stop = struct_stop if struct_stop else (trigger_entry - atr_stop_dist)
    # Enforce sane risk floor (>= 1.0%) and cap (<= 3.5%)
    if (trigger_entry - raw_stop) / trigger_entry < 0.01:
        raw_stop = trigger_entry * 0.99
    if (trigger_entry - raw_stop) / trigger_entry > 0.035:
        raw_stop = trigger_entry * 0.965
    hard_stop = round(raw_stop, 2)
    risk_per_share = trigger_entry - hard_stop

    target_1 = round(trigger_entry + 2.0 * risk_per_share, 2)
    t2_cand = trigger_entry + 3.0 * risk_per_share
    target_2 = round(max(t2_cand, pdh) if (pdh and pdh > target_1 * 1.01) else t2_cand, 2)

    qty = int(amt // trigger_entry)
    if qty < 1:
        return {
            "status": "insufficient_amount",
            "symbol": symbol,
            "amount_inr": round(amt, 2),
            "trigger_entry": trigger_entry,
            "reason": f"₹{amt:,.0f} is below 1 share at trigger ₹{trigger_entry:,.2f}.",
        }

    invested_inr = round(qty * trigger_entry, 2)
    buy_fee_i = equity_charges(paise(qty * trigger_entry), day=NSE_2026, product="intraday", side="BUY", exchange="NSE").total
    sell_stop_i = equity_charges(paise(qty * hard_stop), day=NSE_2026, product="intraday", side="SELL", exchange="NSE").total
    sell_t1_i = equity_charges(paise(qty * target_1), day=NSE_2026, product="intraday", side="SELL", exchange="NSE").total
    sell_t2_i = equity_charges(paise(qty * target_2), day=NSE_2026, product="intraday", side="SELL", exchange="NSE").total
    intraday_cost_inr = round((buy_fee_i + sell_t1_i) / 100.0, 2)

    buy_fee_d = equity_charges(paise(qty * trigger_entry), day=NSE_2026, product="delivery", side="BUY", exchange="NSE").total
    sell_fee_d = equity_charges(paise(qty * target_1), day=NSE_2026, product="delivery", side="SELL", exchange="NSE", dp_due=True).total
    delivery_cost_inr = round((buy_fee_d + sell_fee_d) / 100.0, 2)

    max_risk_inr = round(qty * risk_per_share + (buy_fee_i + sell_stop_i) / 100.0, 2)
    net_t1_inr = round(qty * (target_1 - trigger_entry) - (buy_fee_i + sell_t1_i) / 100.0, 2)
    net_t2_inr = round(qty * (target_2 - trigger_entry) - (buy_fee_i + sell_t2_i) / 100.0, 2)
    net_rr_t1 = round(net_t1_inr / max_risk_inr, 2) if max_risk_inr > 0 else 0.0
    net_rr_t2 = round(net_t2_inr / max_risk_inr, 2) if max_risk_inr > 0 else 0.0

    # EOD realistic range (p10 / p50 / p90 net ₹ after intraday NSE charges)
    closes = [b["close"] for b in bars_1d if b["close"] > 0]
    rets = [(closes[i] / closes[i - 1]) - 1.0 for i in range(1, len(closes))]
    cost_now = intraday_cost_inr
    invested_spot = qty * spot_price
    if len(rets) >= 20:
        rng = random.Random(seed)
        samples = sorted(invested_spot * rng.choice(rets) - cost_now for _ in range(400))
        p10 = samples[int(0.10 * 399)]
        p50 = samples[int(0.50 * 399)]
        p90 = samples[int(0.90 * 399)]
        eod_method = "empirical_bootstrap_1d"
        eod_note = f"Based on {len(rets)} historical daily returns net of ₹{cost_now:.2f} intraday NSE charges."
    else:
        # Recent IPO / short-history fallback: symmetric 1D volatility proxy scaled from ATR%
        sigma = max(0.01, min(0.12, (atr_pct / 100.0) * 0.75))
        p10 = invested_spot * (-1.2816 * sigma) - cost_now
        p50 = -cost_now
        p90 = invested_spot * (1.2816 * sigma) - cost_now
        eod_method = "atr_volatility_proxy_ipo"
        eod_note = (
            f"Recent IPO / short history ({len(closes)} daily bars): ATR-volatility-proxy 1D range "
            f"(±{round(1.2816 * sigma * 100.0, 2)}% around flat) net of ₹{cost_now:.2f} intraday NSE charges."
        )

    eod_range = {
        "method": eod_method,
        "history_bars": len(closes),
        "cost_inr": cost_now,
        "p10_inr": round(p10, 2),
        "p50_inr": round(p50, 2),
        "p90_inr": round(p90, 2),
        "p10_pct": round(100.0 * p10 / invested_spot, 2),
        "p50_pct": round(100.0 * p50 / invested_spot, 2),
        "p90_pct": round(100.0 * p90 / invested_spot, 2),
        "note": eod_note,
    }

    invalidation_rule = f"5m close below ₹{hard_stop:,.2f} (-{round(100.0 * risk_per_share / trigger_entry, 2)}%) or loss of VWAP with expanding sell volume."

    return {
        "status": "ok",
        "symbol": symbol,
        "amount_inr": round(amt, 2),
        "quantity": qty,
        "invested_inr": invested_inr,
        "trigger_entry": trigger_entry,
        "trigger_rule": trigger_rule,
        "hard_stop": hard_stop,
        "target_1": target_1,
        "target_2": target_2,
        "invalidation_rule": invalidation_rule,
        "intraday_round_trip_cost_inr": intraday_cost_inr,
        "delivery_round_trip_cost_inr": delivery_cost_inr,
        "max_risk_inr": max_risk_inr,
        "net_t1_inr": net_t1_inr,
        "net_t2_inr": net_t2_inr,
        "net_rr_t1": net_rr_t1,
        "net_rr_t2": net_rr_t2,
        "eod_range": eod_range,
        "disclaimer": "Probabilistic desk research estimate after NSE charges — never guaranteed returns.",
    }


def build_desk_telemetry(
    store,
    market,
    fixture_mode,
    symbol: str,
    spot_price: float | None,
    *,
    amount_inr: float = DEFAULT_AMOUNT_INR,
) -> dict[str, Any]:
    """Assemble full deterministic Institutional Prop-Desk telemetry for a symbol."""
    data = load_desk_bars(store, market, fixture_mode, symbol)
    bars_1d = data["bars_1d"]
    bars_5m = data["bars_5m"]
    nifty_1d = data["nifty_1d"]
    ref_spot = spot_price if (spot_price and spot_price > 0) else (
        bars_5m[-1]["close"] if bars_5m else (bars_1d[-1]["close"] if bars_1d else None)
    )
    regime = compute_regime(bars_1d, bars_5m, nifty_1d)
    levels = compute_levels(bars_1d, bars_5m, ref_spot, regime.get("atr_14_daily"))
    trade_plan = compute_desk_trade_plan(symbol, ref_spot, regime, levels, bars_1d, amount_inr=amount_inr)
    return {
        "symbol": symbol,
        "spot_price": round(ref_spot, 2) if ref_spot else None,
        "regime": regime,
        "levels": levels,
        "trade_plan": trade_plan,
        "bars_count": {"1d": len(bars_1d), "5m": len(bars_5m), "nifty_1d": len(nifty_1d)},
    }
