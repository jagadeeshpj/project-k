"""Cost-aware Order Flow + Order Block backtesting engine.

Strictly eliminates look-ahead bias:
- Signals evaluated only from closed bars `[0..i]`.
- Limit/market entries fill on bars strictly AFTER confirmation (`j > confirmed_idx`).
- Conservative fills: on the fill bar only the stop can trigger; on any later bar that
  touches both stop and target, the stop is counted first.
- Includes realistic Indian equity statutory charges (via backend.cash_equity_costs)
  plus configurable slippage per side.
- Splits results chronologically into In-Sample (60%) and Out-of-Sample (40%) and
  compares against a matched-side random-entry control.
"""

from __future__ import annotations

from datetime import datetime
from math import isfinite
import random
from typing import Literal

from backend.cash_equity_costs import equity_charges
from backend.lifecycle import IST, paise
from backend.order_blocks import ATR_PERIOD, IMPULSE_WINDOW, LOOKBACK_EXTREME, MAX_ZONE_ATR, MIN_IMPULSE_MULT, compute_atr_series

BacktestMode = Literal["ob_only", "flow_only", "combined"]
StopRule = Literal["atr50", "zone25"]


def _session_vwap_at(bars: list[dict], end_idx: int) -> float | None:
    day = datetime.fromtimestamp(float(bars[end_idx]["time"]), IST).date()
    pv = v = 0.0
    for k in range(end_idx, -1, -1):
        kd = datetime.fromtimestamp(float(bars[k]["time"]), IST).date()
        if kd != day:
            break
        vol = float(bars[k].get("volume") or 0)
        if vol <= 0:
            continue
        tp = (float(bars[k]["high"]) + float(bars[k]["low"]) + float(bars[k]["close"])) / 3.0
        pv += tp * vol
        v += vol
    return (pv / v) if v > 0 else None


def _bar_flow_confluence(bars: list[dict], idx: int, vwap: float | None) -> tuple[str, int, float]:
    """Conservative closed-bar flow proxy for historical backtesting (VWAP + bar close-location + delta trend)."""
    b = bars[idx]
    h, l, c, o = float(b["high"]), float(b["low"]), float(b["close"]), float(b["open"])
    rng = max(1e-6, h - l)
    clv = (c - l) / rng  # 0..1 close-location proxy
    start = max(0, idx - 5)
    deltas = []
    for k in range(start, idx + 1):
        bk = bars[k]
        kr = max(1e-6, float(bk["high"]) - float(bk["low"]))
        deltas.append(((float(bk["close"]) - float(bk["low"])) / kr - 0.5) * float(bk.get("volume") or 1))
    cvd_proxy = sum(deltas)

    bull = bear = 0
    if vwap is not None:
        if c > vwap * 1.0003:
            bull += 1
        elif c < vwap * 0.9997:
            bear += 1
    if clv > 0.55:
        bull += 1
    elif clv < 0.45:
        bear += 1
    if cvd_proxy > 0:
        bull += 1
    elif cvd_proxy < 0:
        bear += 1
    if c > o:
        bull += 1
    elif c < o:
        bear += 1
    # Momentum alignment vs 5-bar mean close
    mean_c = sum(float(bars[k]["close"]) for k in range(start, idx + 1)) / (idx - start + 1)
    if c > mean_c * 1.0005:
        bull += 1
    elif c < mean_c * 0.9995:
        bear += 1

    if bull > bear:
        return "BULL", bull, round(clv * 100.0, 1)
    if bear > bull:
        return "BEAR", bear, round(clv * 100.0, 1)
    return "NEUTRAL", 0, round(clv * 100.0, 1)


DEFAULT_NOTIONAL_RUPEES = 2500.0  # matches PAPER_BUY_CAP = 2500


def _round_trip_cost_pct(
    price: float,
    *,
    day,
    product: str,
    slippage_bps: float,
    notional_rupees: float = DEFAULT_NOTIONAL_RUPEES,
) -> float:
    qty = max(1, int(notional_rupees // price)) if price > 0 else 1
    notional_paise = max(100, paise(price * qty))  # actual whole-share notional
    buy_c = equity_charges(notional_paise, day=day, product=product, side="BUY", exchange="NSE").total
    sell_c = equity_charges(notional_paise, day=day, product=product, side="SELL", exchange="NSE", dp_due=(product == "delivery")).total
    stat_pct = 100.0 * (buy_c + sell_c) / notional_paise
    slip_pct = 2.0 * (slippage_bps / 100.0)  # bps -> % for entry + exit
    return stat_pct + slip_pct


def _simulate_trade(
    bars: list[dict],
    entry_idx: int,
    side: str,
    entry_price: float,
    stop_price: float,
    target_price: float,
    *,
    day,
    product: str,
    slippage_bps: float,
    notional_rupees: float = DEFAULT_NOTIONAL_RUPEES,
    max_hold_bars: int = 40,
) -> dict | None:
    risk = abs(entry_price - stop_price)
    if risk <= 0 or entry_price <= 0:
        return None
    end_idx = min(len(bars) - 1, entry_idx + max_hold_bars)
    exit_price = float(bars[end_idx]["close"])
    hit = "TIME_EXIT"
    mfe = 0.0
    mae = 0.0

    for j in range(entry_idx, end_idx + 1):
        bh, bl = float(bars[j]["high"]), float(bars[j]["low"])
        if side == "BULL":
            mfe = max(mfe, (bh - entry_price) / entry_price * 100.0)
            mae = max(mae, (entry_price - bl) / entry_price * 100.0)
            stop_hit = bl <= stop_price
            tgt_hit = bh >= target_price
        else:
            mfe = max(mfe, (entry_price - bl) / entry_price * 100.0)
            mae = max(mae, (bh - entry_price) / entry_price * 100.0)
            stop_hit = bh >= stop_price
            tgt_hit = bl <= target_price

        if j == entry_idx:
            # Conservative fill bar rule: only stop can trigger on fill bar
            if stop_hit:
                exit_price = stop_price
                hit = "STOP"
                break
        elif stop_hit and tgt_hit:
            # Conservative dual-hit bar rule: stop counted first
            exit_price = stop_price
            hit = "STOP"
            break
        elif stop_hit:
            exit_price = stop_price
            hit = "STOP"
            break
        elif tgt_hit:
            exit_price = target_price
            hit = "TARGET"
            break

    gross_pct = ((exit_price - entry_price) / entry_price * 100.0) if side == "BULL" else ((entry_price - exit_price) / entry_price * 100.0)
    gross_r = ((exit_price - entry_price) / risk) if side == "BULL" else ((entry_price - exit_price) / risk)
    cost_pct = _round_trip_cost_pct(
        entry_price,
        day=day,
        product=product,
        slippage_bps=slippage_bps,
        notional_rupees=notional_rupees,
    )
    net_pct = gross_pct - cost_pct
    cost_r = cost_pct / (risk / entry_price * 100.0)
    net_r = gross_r - cost_r

    return {
        "entry_time": int(float(bars[entry_idx]["time"])),
        "day": day.isoformat(),
        "side": side,
        "entry_price": round(entry_price, 2),
        "stop_price": round(stop_price, 2),
        "target_price": round(target_price, 2),
        "exit_price": round(exit_price, 2),
        "first_hit": hit,
        "gross_pct": round(gross_pct, 4),
        "cost_pct": round(cost_pct, 4),
        "net_pct": round(net_pct, 4),
        "gross_r": round(gross_r, 3),
        "net_r": round(net_r, 3),
        "mfe_pct": round(mfe, 4),
        "mae_pct": round(mae, 4),
    }


def _summarize(trades: list[dict]) -> dict:
    n = len(trades)
    if n == 0:
        return {
            "sample_count": 0, "win_rate_pct": None, "avg_r": None, "expectancy_r": None,
            "expectancy_net_pct": None, "gross_expectancy_pct": None, "total_cost_pct": None,
            "profit_factor": None, "max_drawdown_pct": None, "avg_mfe_pct": None,
            "avg_mae_pct": None, "stop_first_count": 0, "target_first_count": 0,
            "time_exit_count": 0, "date_from": None, "date_to": None,
        }
    wins = [t for t in trades if t["net_pct"] > 0]
    losses = [t for t in trades if t["net_pct"] <= 0]
    gross_win = sum(t["net_pct"] for t in wins)
    gross_loss = abs(sum(t["net_pct"] for t in losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.9 if gross_win > 0 else 0.0)

    cum = peak = dd = 0.0
    for t in trades:
        cum += t["net_pct"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)

    return {
        "sample_count": n,
        "win_rate_pct": round(100.0 * len(wins) / n, 1),
        "avg_r": round(sum(t["net_r"] for t in trades) / n, 3),
        "expectancy_r": round(sum(t["net_r"] for t in trades) / n, 3),
        "expectancy_net_pct": round(sum(t["net_pct"] for t in trades) / n, 4),
        "gross_expectancy_pct": round(sum(t["gross_pct"] for t in trades) / n, 4),
        "total_cost_pct": round(sum(t["cost_pct"] for t in trades) / n, 4),
        "profit_factor": pf,
        "max_drawdown_pct": round(dd, 3),
        "avg_mfe_pct": round(sum(t["mfe_pct"] for t in trades) / n, 3),
        "avg_mae_pct": round(sum(t["mae_pct"] for t in trades) / n, 3),
        "stop_first_count": sum(1 for t in trades if t["first_hit"] == "STOP"),
        "target_first_count": sum(1 for t in trades if t["first_hit"] == "TARGET"),
        "time_exit_count": sum(1 for t in trades if t["first_hit"] == "TIME_EXIT"),
        "date_from": trades[0]["day"],
        "date_to": trades[-1]["day"],
    }


def run_order_flow_backtest(
    bars_by_symbol: dict[str, list[dict]],
    *,
    mode: BacktestMode = "combined",
    min_confluence: int = 4,
    timeframe: str = "5m",
    max_block_age_bars: int = 20,
    vwap_filter: Literal["aligned", "opposing", "all"] = "all",
    session_window: Literal["10:00-14:30", "all"] = "all",
    stop_rule: StopRule = "atr50",
    target_r: float = 1.5,
    slippage_bps: float = 5.0,
    product: Literal["intraday", "delivery"] = "intraday",
    notional_rupees: float = DEFAULT_NOTIONAL_RUPEES,
    seed: int = 42,
) -> dict:
    """Run deterministic cost-aware backtest with chronological IS/OOS split & random control."""
    rng = random.Random(seed)
    trades: list[dict] = []
    controls: list[dict] = []

    for sym, raw_bars in sorted(bars_by_symbol.items()):
        bars = [
            b for b in raw_bars
            if isinstance(b, dict) and all(b.get(k) is not None and isfinite(float(b[k])) for k in ("time", "open", "high", "low", "close"))
        ]
        bars.sort(key=lambda b: float(b["time"]))
        n = len(bars)
        if n < LOOKBACK_EXTREME + 8:
            continue
        atr_series = compute_atr_series(bars, ATR_PERIOD)
        cooldown_until = -1

        for i in range(LOOKBACK_EXTREME, n - 3):
            if i < cooldown_until:
                continue
            dt = datetime.fromtimestamp(float(bars[i]["time"]), IST)
            mins = dt.hour * 60 + dt.minute
            if session_window == "10:00-14:30" and not (10 * 60 <= mins <= 14 * 60 + 30):
                continue

            vwap = _session_vwap_at(bars, i)
            atr = atr_series[i]
            if atr <= 0:
                continue

            if mode == "flow_only":
                side, agree, _ = _bar_flow_confluence(bars, i, vwap)
                if side == "NEUTRAL" or agree < min_confluence:
                    continue
                close_px = float(bars[i]["close"])
                if vwap is not None and vwap_filter == "aligned":
                    if (side == "BULL" and close_px < vwap) or (side == "BEAR" and close_px > vwap):
                        continue
                elif vwap is not None and vwap_filter == "opposing":
                    if (side == "BULL" and close_px >= vwap) or (side == "BEAR" and close_px <= vwap):
                        continue
                entry_idx = i + 1
                entry_px = float(bars[entry_idx]["open"])
                risk_dist = max(entry_px * 0.002, 0.75 * atr)
                stop_px = entry_px - risk_dist if side == "BULL" else entry_px + risk_dist
                tgt_px = entry_px + target_r * risk_dist if side == "BULL" else entry_px - target_r * risk_dist
                tr = _simulate_trade(bars, entry_idx, side, entry_px, stop_px, tgt_px,
                                     day=dt.date(), product=product, slippage_bps=slippage_bps,
                                     notional_rupees=notional_rupees)
                if tr:
                    tr["symbol"] = sym
                    trades.append(tr)
                    cooldown_until = entry_idx + 5
                    # Matched random-entry control later in dataset
                    c_idx = rng.randint(entry_idx, min(n - 2, entry_idx + 10))
                    c_ep = float(bars[c_idx]["open"])
                    c_sp = c_ep - risk_dist if side == "BULL" else c_ep + risk_dist
                    c_tp = c_ep + target_r * risk_dist if side == "BULL" else c_ep - target_r * risk_dist
                    ct = _simulate_trade(bars, c_idx, side, c_ep, c_sp, c_tp,
                                         day=dt.date(), product=product, slippage_bps=slippage_bps,
                                         notional_rupees=notional_rupees)
                    if ct:
                        controls.append(ct)
                continue

            # ob_only or combined: detect closed-candle order block ending at origin `i`
            origin = bars[i]
            oo, oh, ol, oc = float(origin["open"]), float(origin["high"]), float(origin["low"]), float(origin["close"])
            if oc == oo or (oh - ol) / atr >= MAX_ZONE_ATR:
                continue
            prior = bars[i - LOOKBACK_EXTREME:i]
            ph = max(float(b["high"]) for b in prior)
            pl = min(float(b["low"]) for b in prior)
            imp_end = min(n - 1, i + 1 + IMPULSE_WINDOW)
            side = None
            confirmed_idx = None
            if oc < oo:
                for j in range(i + 1, imp_end):
                    if float(bars[j]["close"]) > ph and (float(bars[j]["close"]) - ol) / atr >= MIN_IMPULSE_MULT:
                        side, confirmed_idx = "BULL", j
                        break
            else:
                for j in range(i + 1, imp_end):
                    if float(bars[j]["close"]) < pl and (oh - float(bars[j]["close"])) / atr >= MIN_IMPULSE_MULT:
                        side, confirmed_idx = "BEAR", j
                        break
            if side is None or confirmed_idx is None:
                continue

            if mode == "combined":
                f_side, f_agree, _ = _bar_flow_confluence(bars, confirmed_idx, _session_vwap_at(bars, confirmed_idx))
                if f_side != side or f_agree < min_confluence:
                    continue

            c_vwap = _session_vwap_at(bars, confirmed_idx)
            c_px = float(bars[confirmed_idx]["close"])
            if c_vwap is not None and vwap_filter == "aligned":
                if (side == "BULL" and c_px < c_vwap) or (side == "BEAR" and c_px > c_vwap):
                    continue
            elif c_vwap is not None and vwap_filter == "opposing":
                if (side == "BULL" and c_px >= c_vwap) or (side == "BEAR" and c_px <= c_vwap):
                    continue

            # Wait strictly AFTER confirmation for first retest of zone edge
            fill_idx = None
            zone_w = max(0.01, oh - ol)
            for k in range(confirmed_idx + 1, min(n - 1, confirmed_idx + 1 + max_block_age_bars)):
                if side == "BULL" and float(bars[k]["low"]) <= oh:
                    fill_idx = k
                    break
                if side == "BEAR" and float(bars[k]["high"]) >= ol:
                    fill_idx = k
                    break
            if fill_idx is None:
                continue

            entry_px = oh if side == "BULL" else ol
            pad = 0.5 * atr if stop_rule == "atr50" else 0.25 * zone_w
            stop_px = ol - pad if side == "BULL" else oh + pad
            risk_dist = abs(entry_px - stop_px)
            if risk_dist <= 0:
                continue
            tgt_px = entry_px + target_r * risk_dist if side == "BULL" else entry_px - target_r * risk_dist
            f_dt = datetime.fromtimestamp(float(bars[fill_idx]["time"]), IST)
            tr = _simulate_trade(bars, fill_idx, side, entry_px, stop_px, tgt_px,
                                 day=f_dt.date(), product=product, slippage_bps=slippage_bps,
                                 notional_rupees=notional_rupees)
            if tr:
                tr["symbol"] = sym
                trades.append(tr)
                cooldown_until = fill_idx + 2
                c_idx = rng.randint(fill_idx, min(n - 2, fill_idx + 8))
                c_ep = float(bars[c_idx]["open"])
                c_sp = c_ep - risk_dist if side == "BULL" else c_ep + risk_dist
                c_tp = c_ep + target_r * risk_dist if side == "BULL" else c_ep - target_r * risk_dist
                ct = _simulate_trade(bars, c_idx, side, c_ep, c_sp, c_tp,
                                     day=f_dt.date(), product=product, slippage_bps=slippage_bps,
                                     notional_rupees=notional_rupees)
                if ct:
                    controls.append(ct)

    trades.sort(key=lambda t: t["entry_time"])
    split = int(len(trades) * 0.6)
    in_sample = trades[:split]
    out_of_sample = trades[split:]

    overall_s = _summarize(trades)
    is_s = _summarize(in_sample)
    oos_s = _summarize(out_of_sample)
    ctrl_s = _summarize(controls)

    # Honest edge verdict: never declare profitable unless OOS net expectancy > 0, sample >= 30, and beats control!
    if overall_s["sample_count"] < 30 or oos_s["sample_count"] < 10:
        verdict = "INSUFFICIENT_EVIDENCE"
    elif (oos_s["expectancy_net_pct"] or -999) > 0 and (overall_s["avg_r"] or -999) > (ctrl_s["avg_r"] or 0):
        verdict = "POSITIVE_OOS_CANDIDATE"
    elif (overall_s["avg_r"] or -999) > (ctrl_s["avg_r"] or 0):
        verdict = "BEATS_CONTROL_BELOW_COSTS"
    else:
        verdict = "NO_EDGE_AFTER_COSTS"

    return {
        "mode": mode,
        "timeframe": timeframe,
        "params": {
            "mode": mode,
            "min_confluence": min_confluence,
            "timeframe": timeframe,
            "max_block_age_bars": max_block_age_bars,
            "vwap_filter": vwap_filter,
            "session_window": session_window,
            "stop_rule": stop_rule,
            "target_r": target_r,
            "slippage_bps": slippage_bps,
            "product": product,
            "cost_notional_rupees": float(notional_rupees),
        },
        "overall": overall_s,
        "in_sample": is_s,
        "out_of_sample": oos_s,
        "random_control": ctrl_s,
        "edge_verdict": verdict,
        "sample_count": overall_s["sample_count"],
        "disclaimer": (
            "Research simulation only — NOT a live trading result. "
            "Historical flow modes use closed-bar proxies (vwap + close-location + delta), not tick tape. "
            "Costs include statutory Indian equity charges plus slippage."
        ),
    }
