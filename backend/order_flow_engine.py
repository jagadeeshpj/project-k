"""Deterministic Order Flow, Tape Aggression, and Volume-at-Price engine.

Clean-room Python implementation designed for NEXUS PRO.
Strictly read-only analytical calculations: never places orders, never fabricates
missing values, and never derives trade-side aggressive Buy% from resting order-book
quantities (which would double-count order-book imbalance).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from math import floor, isfinite
import threading
from time import time
from typing import Iterable

from backend.lifecycle import IST

MIN_TAPE_SAMPLES = 20
DEFAULT_VALUE_AREA_SHARE = 0.70


def _finite(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if isfinite(f) else None


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * max(0.0, min(1.0, p))
    lo = int(floor(k))
    hi = min(len(s) - 1, lo + 1)
    frac = k - lo
    return s[lo] + (s[hi] - s[lo]) * frac


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def _auto_tick_size(price: float) -> float:
    if price <= 0:
        return 0.05
    if price < 100:
        return 0.05
    if price < 500:
        return 0.25
    if price < 2000:
        return 0.50
    if price < 5000:
        return 1.00
    return 2.50


@dataclass(frozen=True)
class NeutralBands:
    """Configurable neutral zones for the five directional order-flow checks."""

    vwap_pct: float = 0.03       # +/- 0.03% around VWAP
    poc_pct: float = 0.03        # +/- 0.03% around POC
    buy_pct_delta: float = 1.0   # 49%..51% neutral around 50%
    cvd_min_abs: float = 1.0     # |cvd| <= 1 share neutral
    imbalance_pct: float = 3.0   # +/- 3% resting book skew neutral

    def to_dict(self) -> dict:
        return asdict(self)


class _SymbolTapeState:
    __slots__ = (
        "session_day", "prev_ltp", "prev_volume", "prev_bid", "prev_ask",
        "prev_dir", "sample_count", "quote_classified", "tick_classified",
        "buy_vol", "sell_vol", "unknown_vol", "cvd", "pv_sum", "vol_sum",
        "tick_size", "bins", "last_ts",
    )

    def __init__(self, session_day: str, tick_size: float):
        self.session_day = session_day
        self.prev_ltp: float | None = None
        self.prev_volume: int | None = None
        self.prev_bid: float | None = None
        self.prev_ask: float | None = None
        self.prev_dir: int = 0
        self.sample_count: int = 0
        self.quote_classified: int = 0
        self.tick_classified: int = 0
        self.buy_vol: float = 0.0
        self.sell_vol: float = 0.0
        self.unknown_vol: float = 0.0
        self.cvd: float = 0.0
        self.pv_sum: float = 0.0
        self.vol_sum: float = 0.0
        self.tick_size: float = tick_size
        self.bins: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        self.last_ts: float | None = None


class AggressorTape:
    """Thread-safe live trade-side aggressor classifier fed from market ticks.

    Classifies each positive volume increment against the *prevailing* bid/ask quote
    before updating the stored quote (quote rule). If no valid two-sided quote is
    available, falls back to the tick rule (compare LTP to prior LTP). Remaining
    ambiguous trades are recorded as UNKNOWN — never derived from resting book totals.
    """

    def __init__(self, *, min_samples: int = MIN_TAPE_SAMPLES):
        self._lock = threading.RLock()
        self._min_samples = max(1, int(min_samples))
        self._states: dict[str, _SymbolTapeState] = {}

    def reset(self, symbol: str | None = None) -> None:
        with self._lock:
            if symbol is None:
                self._states.clear()
            else:
                self._states.pop(symbol, None)

    def on_tick(self, symbol: str, tick: dict) -> None:
        if not symbol or not isinstance(tick, dict):
            return
        ltp = _finite(tick.get("price"))
        if ltp is None or ltp <= 0:
            return
        ts = _finite(tick.get("trade_time")) or _finite(tick.get("received_at")) or time()
        day = datetime.fromtimestamp(ts, IST).date().isoformat()
        vol_raw = _finite(tick.get("volume"))
        volume = int(vol_raw) if vol_raw is not None and vol_raw >= 0 else None

        depth = tick.get("depth") or ()
        bid = ask = None
        if depth and isinstance(depth[0], (tuple, list)) and len(depth[0]) >= 4:
            b0, _, a0, _ = depth[0][:4]
            b0f, a0f = _finite(b0), _finite(a0)
            bid = b0f if b0f and b0f > 0 else None
            ask = a0f if a0f and a0f > 0 else None

        with self._lock:
            st = self._states.get(symbol)
            if st is None or st.session_day != day:
                st = _SymbolTapeState(day, _auto_tick_size(ltp))
                self._states[symbol] = st

            if volume is not None and st.prev_volume is not None:
                delta_vol = volume - st.prev_volume
                if delta_vol > 0:
                    side = 0  # +1 buy, -1 sell, 0 unknown
                    used_quote = False
                    if st.prev_bid is not None and st.prev_ask is not None and st.prev_ask >= st.prev_bid:
                        mid = 0.5 * (st.prev_bid + st.prev_ask)
                        if ltp >= st.prev_ask:
                            side = 1
                            used_quote = True
                        elif ltp <= st.prev_bid:
                            side = -1
                            used_quote = True
                        elif ltp > mid:
                            side = 1
                            used_quote = True
                        elif ltp < mid:
                            side = -1
                            used_quote = True
                    if side == 0 and st.prev_ltp is not None:
                        if ltp > st.prev_ltp:
                            side = 1
                        elif ltp < st.prev_ltp:
                            side = -1
                        elif st.prev_dir != 0:
                            side = st.prev_dir

                    st.sample_count += 1
                    st.pv_sum += ltp * delta_vol
                    st.vol_sum += delta_vol
                    bkey = int(round(ltp / st.tick_size))
                    bucket = st.bins[bkey]
                    if side > 0:
                        st.buy_vol += delta_vol
                        st.cvd += delta_vol
                        st.prev_dir = 1
                        bucket[0] += delta_vol
                        if used_quote:
                            st.quote_classified += 1
                        else:
                            st.tick_classified += 1
                    elif side < 0:
                        st.sell_vol += delta_vol
                        st.cvd -= delta_vol
                        st.prev_dir = -1
                        bucket[1] += delta_vol
                        if used_quote:
                            st.quote_classified += 1
                        else:
                            st.tick_classified += 1
                    else:
                        st.unknown_vol += delta_vol
                        bucket[2] += delta_vol
            elif volume is not None and st.prev_volume is None and st.vol_sum == 0:
                # Seed reference without fabricating a directional delta for unseen prior trades
                pass

            st.prev_ltp = ltp
            if volume is not None:
                st.prev_volume = volume
            if bid is not None:
                st.prev_bid = bid
            if ask is not None:
                st.prev_ask = ask
            st.last_ts = ts

    def snapshot(self, symbol: str, *, min_samples: int | None = None) -> dict:
        threshold = self._min_samples if min_samples is None else max(1, int(min_samples))
        with self._lock:
            st = self._states.get(symbol)
            if st is None:
                return {
                    "symbol": symbol,
                    "session_day": None,
                    "sample_count": 0,
                    "buy_volume": 0.0,
                    "sell_volume": 0.0,
                    "unknown_volume": 0.0,
                    "classified_volume": 0.0,
                    "total_volume": 0.0,
                    "coverage_pct": 0.0,
                    "buy_pct": None,
                    "buy_pct_source": "UNAVAILABLE",
                    "cvd": None,
                    "vwap": None,
                    "confidence": 0.0,
                    "last_ts": None,
                    "vap_bins": [],
                }
            classified = st.buy_vol + st.sell_vol
            total = classified + st.unknown_vol
            coverage = round(100.0 * classified / total, 1) if total > 0 else 0.0
            if st.sample_count >= threshold and classified > 0:
                buy_pct = round(100.0 * st.buy_vol / classified, 2)
                src = "TAPE_QUOTE_RULE" if st.quote_classified >= st.tick_classified else "TAPE_TICK_RULE"
            elif st.sample_count > 0:
                buy_pct = None
                src = "INSUFFICIENT_SAMPLES"
            else:
                buy_pct = None
                src = "UNAVAILABLE"
            vwap = round(st.pv_sum / st.vol_sum, 4) if st.vol_sum > 0 else None
            sample_conf = _clamp(st.sample_count / max(threshold * 2, 1))
            cov_conf = _clamp(coverage / 100.0)
            confidence = round(sample_conf * (0.5 + 0.5 * cov_conf), 2) if st.sample_count > 0 else 0.0
            vap_bins = [
                {
                    "price": round(k * st.tick_size, 2),
                    "buy_volume": round(v[0], 2),
                    "sell_volume": round(v[1], 2),
                    "unknown_volume": round(v[2], 2),
                    "volume": round(v[0] + v[1] + v[2], 2),
                }
                for k, v in sorted(st.bins.items())
            ]
            return {
                "symbol": symbol,
                "session_day": st.session_day,
                "sample_count": st.sample_count,
                "buy_volume": round(st.buy_vol, 2),
                "sell_volume": round(st.sell_vol, 2),
                "unknown_volume": round(st.unknown_vol, 2),
                "classified_volume": round(classified, 2),
                "total_volume": round(total, 2),
                "coverage_pct": coverage,
                "buy_pct": buy_pct,
                "buy_pct_source": src,
                "cvd": round(st.cvd, 2) if st.sample_count > 0 else None,
                "vwap": vwap,
                "confidence": confidence,
                "last_ts": st.last_ts,
                "vap_bins": vap_bins,
            }


def _compute_value_area(bins: list[dict], share: float = DEFAULT_VALUE_AREA_SHARE) -> tuple[float | None, float | None, float | None]:
    if not bins:
        return None, None, None
    total = sum(b["volume"] for b in bins)
    if total <= 0:
        return None, None, None
    poc_idx = max(range(len(bins)), key=lambda i: bins[i]["volume"])
    poc = bins[poc_idx]["price"]
    target = total * share
    acc = bins[poc_idx]["volume"]
    lo = hi = poc_idx
    while acc < target and (lo > 0 or hi < len(bins) - 1):
        up_vol = bins[hi + 1]["volume"] if hi + 1 < len(bins) else -1.0
        dn_vol = bins[lo - 1]["volume"] if lo - 1 >= 0 else -1.0
        if up_vol >= dn_vol and hi + 1 < len(bins):
            hi += 1
            acc += up_vol
        elif lo - 1 >= 0:
            lo -= 1
            acc += dn_vol
        else:
            break
    return poc, bins[hi]["price"], bins[lo]["price"]


def build_volume_profile(
    bars: Iterable[dict] | None,
    *,
    tape_snapshot: dict | None = None,
    tick_size: float | None = None,
    max_bins: int = 36,
    value_area_share: float = DEFAULT_VALUE_AREA_SHARE,
) -> dict:
    """Build Volume-at-Price profile (POC, VAH, VAL, Session VWAP, buy/sell/unknown volume).

    Prefers live AggressorTape bins when sufficient samples exist (`LIVE_TAPE`);
    otherwise computes a deterministic candle-derived profile explicitly tagged
    `CANDLE_PROFILE` (never masquerading as live tape flow).
    """
    bar_list = [
        b for b in (bars or [])
        if isinstance(b, dict)
        and _finite(b.get("high")) is not None
        and _finite(b.get("low")) is not None
        and _finite(b.get("close")) is not None
        and (_finite(b.get("volume")) or 0) > 0
    ]

    # Session VWAP from candles when available
    pv_sum = 0.0
    v_sum = 0.0
    for b in bar_list:
        h, l, c = float(b["high"]), float(b["low"]), float(b["close"])
        v = float(b["volume"])
        if h > 0 and l > 0 and c > 0 and v > 0:
            tp = (h + l + c) / 3.0
            pv_sum += tp * v
            v_sum += v
    candle_vwap = round(pv_sum / v_sum, 4) if v_sum > 0 else None

    if tape_snapshot and tape_snapshot.get("vap_bins") and tape_snapshot.get("sample_count", 0) >= MIN_TAPE_SAMPLES:
        raw_bins = tape_snapshot["vap_bins"]
        bins = _rebin(raw_bins, max_bins=max_bins)
        poc, vah, val = _compute_value_area(bins, share=value_area_share)
        buy_v = float(tape_snapshot.get("buy_volume") or 0.0)
        sell_v = float(tape_snapshot.get("sell_volume") or 0.0)
        unk_v = float(tape_snapshot.get("unknown_volume") or 0.0)
        tot_v = buy_v + sell_v + unk_v
        return {
            "source": "LIVE_TAPE",
            "poc": poc,
            "vah": vah,
            "val": val,
            "vwap": tape_snapshot.get("vwap") or candle_vwap,
            "value_area_pct": round(value_area_share * 100, 1),
            "total_volume": round(tot_v, 2),
            "buy_volume": round(buy_v, 2),
            "sell_volume": round(sell_v, 2),
            "unknown_volume": round(unk_v, 2),
            "classified_volume": round(buy_v + sell_v, 2),
            "coverage_pct": round(100.0 * (buy_v + sell_v) / tot_v, 1) if tot_v > 0 else 0.0,
            "bins": bins,
        }

    if not bar_list:
        return {
            "source": "UNAVAILABLE",
            "poc": None,
            "vah": None,
            "val": None,
            "vwap": None,
            "value_area_pct": round(value_area_share * 100, 1),
            "total_volume": 0.0,
            "buy_volume": 0.0,
            "sell_volume": 0.0,
            "unknown_volume": 0.0,
            "classified_volume": 0.0,
            "coverage_pct": 0.0,
            "bins": [],
        }

    lo_all = min(float(b["low"]) for b in bar_list)
    hi_all = max(float(b["high"]) for b in bar_list)
    if tick_size and tick_size > 0:
        step = tick_size
        n_bins = max(1, min(max_bins, int(round((hi_all - lo_all) / step)) + 1))
        if hi_all > lo_all:
            step = (hi_all - lo_all) / max(1, n_bins - 1)
    else:
        n_bins = max(1, min(max_bins, 24))
        step = (hi_all - lo_all) / n_bins if hi_all > lo_all else _auto_tick_size(lo_all)

    acc: list[list[float]] = [[0.0, 0.0, 0.0] for _ in range(n_bins)]
    buy_tot = sell_tot = unk_tot = 0.0
    for b in bar_list:
        o = _finite(b.get("open"))
        h, l, c = float(b["high"]), float(b["low"]), float(b["close"])
        v = float(b["volume"])
        rng = h - l
        # Conservative close-location split (bar proxy, explicitly tagged CANDLE_PROFILE)
        if rng > 0:
            buy_frac = _clamp((c - l) / rng)
            bv = v * buy_frac
            sv = v * (1.0 - buy_frac)
            uv = 0.0
        elif o is not None and c > o:
            bv, sv, uv = v, 0.0, 0.0
        elif o is not None and c < o:
            bv, sv, uv = 0.0, v, 0.0
        else:
            bv, sv, uv = 0.0, 0.0, v
        buy_tot += bv
        sell_tot += sv
        unk_tot += uv

        if hi_all <= lo_all or step <= 0:
            idx_lo = idx_hi = 0
        else:
            idx_lo = max(0, min(n_bins - 1, int((l - lo_all) / step)))
            idx_hi = max(0, min(n_bins - 1, int((h - lo_all) / step)))
        span = idx_hi - idx_lo + 1
        for i in range(idx_lo, idx_hi + 1):
            acc[i][0] += bv / span
            acc[i][1] += sv / span
            acc[i][2] += uv / span

    bins = []
    for i, (bv, sv, uv) in enumerate(acc):
        tot = bv + sv + uv
        if tot <= 0:
            continue
        px = round(lo_all + (i + 0.5) * step, 2) if hi_all > lo_all else round(lo_all, 2)
        bins.append({
            "price": px,
            "buy_volume": round(bv, 2),
            "sell_volume": round(sv, 2),
            "unknown_volume": round(uv, 2),
            "volume": round(tot, 2),
        })
    poc, vah, val = _compute_value_area(bins, share=value_area_share)
    tot_all = buy_tot + sell_tot + unk_tot
    return {
        "source": "CANDLE_PROFILE",
        "poc": poc,
        "vah": vah,
        "val": val,
        "vwap": candle_vwap,
        "value_area_pct": round(value_area_share * 100, 1),
        "total_volume": round(tot_all, 2),
        "buy_volume": round(buy_tot, 2),
        "sell_volume": round(sell_tot, 2),
        "unknown_volume": round(unk_tot, 2),
        "classified_volume": round(buy_tot + sell_tot, 2),
        "coverage_pct": round(100.0 * (buy_tot + sell_tot) / tot_all, 1) if tot_all > 0 else 0.0,
        "bins": bins,
    }


def _rebin(bins: list[dict], *, max_bins: int = 36) -> list[dict]:
    if len(bins) <= max_bins:
        return bins
    lo = min(b["price"] for b in bins)
    hi = max(b["price"] for b in bins)
    if hi <= lo:
        return bins[:1]
    step = (hi - lo) / max_bins
    acc: list[list[float]] = [[0.0, 0.0, 0.0] for _ in range(max_bins)]
    for b in bins:
        idx = max(0, min(max_bins - 1, int((b["price"] - lo) / step)))
        acc[idx][0] += float(b["buy_volume"])
        acc[idx][1] += float(b["sell_volume"])
        acc[idx][2] += float(b["unknown_volume"])
    out = []
    for i, (bv, sv, uv) in enumerate(acc):
        tot = bv + sv + uv
        if tot <= 0:
            continue
        out.append({
            "price": round(lo + (i + 0.5) * step, 2),
            "buy_volume": round(bv, 2),
            "sell_volume": round(sv, 2),
            "unknown_volume": round(uv, 2),
            "volume": round(tot, 2),
        })
    return out


def compute_order_book_imbalance(
    depth: Iterable | None,
    *,
    tbq: float | int | None = None,
    tsq: float | int | None = None,
    ltp: float | None = None,
) -> dict:
    """Compute resting order-book imbalance and liquidity score.

    NEVER used to populate trade-side aggressive Buy% — `book_buy_pct_display_only`
    is exposed solely for display transparency.
    """
    bid_sum = 0.0
    ask_sum = 0.0
    bid_top = ask_top = None
    levels = list(depth or ())
    for lvl in levels[:5]:
        if isinstance(lvl, (tuple, list)) and len(lvl) >= 4:
            bp, bq, ap, aq = _finite(lvl[0]), _finite(lvl[1]), _finite(lvl[2]), _finite(lvl[3])
        elif isinstance(lvl, dict):
            bp, bq = _finite(lvl.get("bid_price")), _finite(lvl.get("bid_qty"))
            ap, aq = _finite(lvl.get("ask_price")), _finite(lvl.get("ask_qty"))
        else:
            continue
        if bq and bq > 0:
            bid_sum += bq
            if bid_top is None and bp and bp > 0:
                bid_top = bp
        if aq and aq > 0:
            ask_sum += aq
            if ask_top is None and ap and ap > 0:
                ask_top = ap

    tbq_f, tsq_f = _finite(tbq), _finite(tsq)
    if tbq_f is not None and tsq_f is not None and (tbq_f > 0 or tsq_f > 0):
        b_tot, s_tot = max(0.0, tbq_f), max(0.0, tsq_f)
        src = "TOTAL_BOOK_QTY"
    elif bid_sum > 0 or ask_sum > 0:
        b_tot, s_tot = bid_sum, ask_sum
        src = "DEPTH_TOP5"
    else:
        return {
            "imbalance_pct": None,
            "tbq": 0.0,
            "tsq": 0.0,
            "book_buy_pct_display_only": None,
            "spread_bps": None,
            "liquidity_score": 0.0,
            "source": "UNAVAILABLE",
        }

    denom = b_tot + s_tot
    imb_pct = round(((b_tot - s_tot) / denom) * 100.0, 2) if denom > 0 else None
    book_buy_pct = round((b_tot / denom) * 100.0, 2) if denom > 0 else None
    spread_bps = None
    if bid_top and ask_top and ask_top >= bid_top:
        spread_bps = round(2.0 * (ask_top - bid_top) / (ask_top + bid_top) * 10_000.0, 1)

    # Liquidity score (0..100): combines depth value/quantity and tight spread
    depth_ref = denom * (ltp if ltp and ltp > 0 else 100.0)
    qty_score = _clamp(depth_ref / 5_000_000.0) * 60.0  # Rs 50 lakh visible book = full qty pts
    spread_score = (1.0 - _clamp((spread_bps or 0.0) / 50.0)) * 40.0 if spread_bps is not None else 20.0
    liq_score = round(qty_score + spread_score, 1)

    return {
        "imbalance_pct": imb_pct,
        "tbq": round(b_tot, 2),
        "tsq": round(s_tot, 2),
        "book_buy_pct_display_only": book_buy_pct,
        "spread_bps": spread_bps,
        "liquidity_score": liq_score,
        "source": src,
    }


def _make_check(name: str, inp: dict, value: float | None, direction: str, reason: str, source: str, threshold: str) -> dict:
    return {
        "name": name,
        "input": inp,
        "value": value,
        "direction": direction,
        "reason": reason,
        "source": source,
        "threshold": threshold,
    }


def evaluate_five_checks(
    *,
    ltp: float | None,
    vwap: float | None,
    poc: float | None,
    buy_pct: float | None,
    buy_pct_source: str = "UNAVAILABLE",
    cvd: float | None,
    imbalance_pct: float | None,
    bands: NeutralBands | None = None,
    vwap_source: str = "UNAVAILABLE",
    poc_source: str = "UNAVAILABLE",
    cvd_source: str = "UNAVAILABLE",
    imb_source: str = "UNAVAILABLE",
) -> dict:
    """Evaluate the 5 independent directional order-flow checks.

    Missing or invalid values are strictly marked UNKNOWN (never silently bearish).
    """
    b = bands or NeutralBands()
    ltp_f, vwap_f, poc_f = _finite(ltp), _finite(vwap), _finite(poc)
    bp_f, cvd_f, imb_f = _finite(buy_pct), _finite(cvd), _finite(imbalance_pct)

    checks = []

    # 1. LTP vs VWAP
    if ltp_f is None or ltp_f <= 0 or vwap_f is None or vwap_f <= 0:
        checks.append(_make_check("vwap", {"ltp": ltp_f, "vwap": vwap_f}, None, "UNKNOWN",
                                  "LTP or VWAP unavailable", vwap_source, f"+/-{b.vwap_pct}%"))
    else:
        pct = round((ltp_f - vwap_f) / vwap_f * 100.0, 3)
        d = "BULL" if pct > b.vwap_pct else "BEAR" if pct < -b.vwap_pct else "NEUTRAL"
        checks.append(_make_check("vwap", {"ltp": ltp_f, "vwap": vwap_f}, pct, d,
                                  f"LTP {pct:+.3f}% vs VWAP", vwap_source, f"+/-{b.vwap_pct}%"))

    # 2. LTP vs POC
    if ltp_f is None or ltp_f <= 0 or poc_f is None or poc_f <= 0:
        checks.append(_make_check("poc", {"ltp": ltp_f, "poc": poc_f}, None, "UNKNOWN",
                                  "LTP or POC unavailable", poc_source, f"+/-{b.poc_pct}%"))
    else:
        pct = round((ltp_f - poc_f) / poc_f * 100.0, 3)
        d = "BULL" if pct > b.poc_pct else "BEAR" if pct < -b.poc_pct else "NEUTRAL"
        checks.append(_make_check("poc", {"ltp": ltp_f, "poc": poc_f}, pct, d,
                                  f"LTP {pct:+.3f}% vs POC", poc_source, f"+/-{b.poc_pct}%"))

    # 3. Trade-side aggressive Buy% vs 50% (never resting book!)
    if bp_f is None or buy_pct_source in ("RESTING_BOOK", "BOOK"):
        why = "Resting book cannot be used for aggressive Buy%" if buy_pct_source in ("RESTING_BOOK", "BOOK") else "Trade-side Buy% unavailable"
        checks.append(_make_check("buy_pct", {"buy_pct": None}, None, "UNKNOWN",
                                  why, buy_pct_source, f"50+/-{b.buy_pct_delta}%"))
    else:
        edge = round(bp_f - 50.0, 2)
        d = "BULL" if edge > b.buy_pct_delta else "BEAR" if edge < -b.buy_pct_delta else "NEUTRAL"
        checks.append(_make_check("buy_pct", {"buy_pct": bp_f}, edge, d,
                                  f"Aggressive Buy% {bp_f:.1f}% ({edge:+.1f}% vs 50%)", buy_pct_source, f"50+/-{b.buy_pct_delta}%"))

    # 4. Cumulative Volume Delta (CVD)
    if cvd_f is None:
        checks.append(_make_check("cvd", {"cvd": None}, None, "UNKNOWN",
                                  "CVD unavailable", cvd_source, f"|cvd|>{b.cvd_min_abs}"))
    else:
        d = "BULL" if cvd_f > b.cvd_min_abs else "BEAR" if cvd_f < -b.cvd_min_abs else "NEUTRAL"
        checks.append(_make_check("cvd", {"cvd": round(cvd_f, 2)}, round(cvd_f, 2), d,
                                  f"CVD {cvd_f:+,.0f} sh", cvd_source, f"|cvd|>{b.cvd_min_abs}"))

    # 5. Resting Order-Book Imbalance
    if imb_f is None:
        checks.append(_make_check("imbalance", {"imbalance_pct": None}, None, "UNKNOWN",
                                  "Order-book imbalance unavailable", imb_source, f"+/-{b.imbalance_pct}%"))
    else:
        d = "BULL" if imb_f > b.imbalance_pct else "BEAR" if imb_f < -b.imbalance_pct else "NEUTRAL"
        checks.append(_make_check("imbalance", {"imbalance_pct": round(imb_f, 2)}, round(imb_f, 2), d,
                                  f"Book imbalance {imb_f:+.1f}%", imb_source, f"+/-{b.imbalance_pct}%"))

    bull = sum(1 for c in checks if c["direction"] == "BULL")
    bear = sum(1 for c in checks if c["direction"] == "BEAR")
    neutral = sum(1 for c in checks if c["direction"] == "NEUTRAL")
    unknown = sum(1 for c in checks if c["direction"] == "UNKNOWN")
    avail = len(checks) - unknown

    if bull > bear:
        direction, agree = "BULL", bull
    elif bear > bull:
        direction, agree = "BEAR", bear
    else:
        direction, agree = "NEUTRAL", 0

    return {
        "checks": checks,
        "bull_count": bull,
        "bear_count": bear,
        "neutral_count": neutral,
        "unknown_count": unknown,
        "available_checks": avail,
        "direction": direction,
        "agree": agree,
        "confluence": f"{agree}/{avail}" if avail > 0 else "0/0",
        "neutral_bands": b.to_dict(),
    }


def rupee_flow_crore(cvd: float | None, ltp: float | None) -> float | None:
    if cvd is None or ltp is None or ltp <= 0:
        return None
    return round((cvd * ltp) / 1e7, 4)


def score_universe_flow(items: list[dict]) -> dict:
    """Compute cross-sectional P90-normalized Flow Strength Score (0–100) for a universe.

    Formula:
      confluence_pts   (0–40): (agree / available_checks) * 40
      buy_dom_pts      (0–20): clamp(((buy_pct - 50) * dir) / max(5, P90(|buy_pct - 50|)), 0, 1) * 20
      cvd_pts          (0–15): clamp((rupee_flow_cr * dir) / max(1.0, P90(|rupee_flow_cr|)), 0, 1) * 15
      imbalance_pts    (0–10): clamp((imb_pct * dir) / max(10, P90(|imb_pct|)), 0, 1) * 10
      vwap_pts         (0–15): clamp((vwap_norm * dir) / vwap_p90, 0, 1) * 15
    Missing inputs contribute 0 pts (fail-closed; never artificially boosted).
    """
    buy_edges = [abs(x["buy_pct"] - 50.0) for x in items if _finite(x.get("buy_pct")) is not None]
    rf_vals = [abs(x["rupee_flow_cr"]) for x in items if _finite(x.get("rupee_flow_cr")) is not None]
    imb_vals = [abs(x["imbalance_pct"]) for x in items if _finite(x.get("imbalance_pct")) is not None]
    vwap_atrs = []
    vwap_pcts = []
    for x in items:
        vp = _finite(x.get("vwap_pct"))
        ap = _finite(x.get("atr_pct"))
        if vp is not None:
            vwap_pcts.append(abs(vp))
            if ap is not None and ap > 0:
                vwap_atrs.append(abs(vp / ap))

    p90_buy = max(5.0, _percentile(buy_edges, 0.90))
    p90_rf = max(1.0, _percentile(rf_vals, 0.90))
    p90_imb = max(10.0, _percentile(imb_vals, 0.90))
    p90_vwap_atr = max(0.5, _percentile(vwap_atrs, 0.90))
    p90_vwap_pct = max(0.25, _percentile(vwap_pcts, 0.90))

    bullish, bearish, neutral = [], [], []
    for raw in items:
        item = dict(raw)
        direction = item.get("direction", "NEUTRAL")
        dir_sign = 1 if direction == "BULL" else -1 if direction == "BEAR" else 0
        avail = int(item.get("available_checks") or 0)
        agree = int(item.get("agree") or 0)

        conf_pts = round((agree / avail) * 40.0, 2) if avail > 0 and dir_sign != 0 else 0.0
        bp = _finite(item.get("buy_pct"))
        buy_pts = round(_clamp(((bp - 50.0) * dir_sign) / p90_buy) * 20.0, 2) if bp is not None and dir_sign != 0 else 0.0
        rf = _finite(item.get("rupee_flow_cr"))
        cvd_pts = round(_clamp((rf * dir_sign) / p90_rf) * 15.0, 2) if rf is not None and dir_sign != 0 else 0.0
        imb = _finite(item.get("imbalance_pct"))
        imb_pts = round(_clamp((imb * dir_sign) / p90_imb) * 10.0, 2) if imb is not None and dir_sign != 0 else 0.0
        vp = _finite(item.get("vwap_pct"))
        ap = _finite(item.get("atr_pct"))
        if vp is not None and dir_sign != 0:
            if ap is not None and ap > 0:
                vwap_pts = round(_clamp(((vp / ap) * dir_sign) / p90_vwap_atr) * 15.0, 2)
            else:
                vwap_pts = round(_clamp((vp * dir_sign) / p90_vwap_pct) * 15.0, 2)
        else:
            vwap_pts = 0.0

        total = round(conf_pts + buy_pts + cvd_pts + imb_pts + vwap_pts, 1)
        item["flow_strength"] = total
        item["flow_breakdown"] = {
            "confluence_pts": conf_pts,
            "buy_dominance_pts": buy_pts,
            "cvd_pts": cvd_pts,
            "imbalance_pts": imb_pts,
            "vwap_pts": vwap_pts,
        }
        if direction == "BULL":
            bullish.append(item)
        elif direction == "BEAR":
            bearish.append(item)
        else:
            neutral.append(item)

    key_fn = lambda x: (x.get("agree", 0), x.get("flow_strength", 0.0), abs(x.get("rupee_flow_cr") or 0.0), abs(x.get("change_pct") or 0.0))
    bullish.sort(key=key_fn, reverse=True)
    bearish.sort(key=key_fn, reverse=True)
    neutral.sort(key=lambda x: abs(x.get("change_pct") or 0.0), reverse=True)

    return {
        "bullish": bullish,
        "bearish": bearish,
        "neutral": neutral,
        "norms": {
            "p90_buy_edge": round(p90_buy, 2),
            "p90_rupee_flow_cr": round(p90_rf, 3),
            "p90_imbalance_pct": round(p90_imb, 2),
            "p90_vwap_atr": round(p90_vwap_atr, 3),
            "p90_vwap_pct": round(p90_vwap_pct, 3),
        },
    }
