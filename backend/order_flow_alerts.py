"""Deterministic Smart Alerts for Order Flow & Order Block state transitions.

STRICT SAFETY: Alerts are informational only. They NEVER execute paper or live orders.
Includes duplicate suppression and configurable cooldowns via order_flow_store.
"""

from __future__ import annotations

from time import time

from backend.order_flow_store import save_alert

ALERT_TYPES = (
    "STRONG_BULLISH_FLOW",
    "STRONG_BEARISH_FLOW",
    "APPROACHING_BULLISH_OB",
    "APPROACHING_BEARISH_OB",
    "OB_RETEST",
    "OB_RETEST_HELD",
    "OB_INVALIDATION",
    "VWAP_RECLAIM",
    "VWAP_LOSS",
    "POC_RECLAIM",
    "POC_LOSS",
    "CVD_DIVERGENCE",
    "AGGRESSIVE_DOMINANCE",
    "ABNORMAL_OB_IMBALANCE",
    "LIQUIDITY_DETERIORATION",
)


def evaluate_alerts_for_symbol(
    current: dict,
    previous: dict | None = None,
    *,
    excluded_blocks: list[dict] | None = None,
    now: int | None = None,
) -> list[dict]:
    """Generate candidate smart alerts for one symbol (pure function; persistence handles cooldown)."""
    now_i = int(time() if now is None else now)
    symbol = current.get("symbol", "")
    exchange = current.get("exchange", "NSE")
    src = current.get("data_source", "UNAVAILABLE")
    age = current.get("data_age_seconds")
    ltp = current.get("ltp")
    vwap = current.get("vwap")
    poc = current.get("poc")
    buy_pct = current.get("buy_pct")
    cvd = current.get("cvd")
    imb = current.get("imbalance_pct")
    liq = current.get("liquidity_score")
    strength = float(current.get("flow_strength") or 0.0)
    agree = int(current.get("agree") or 0)
    direction = current.get("direction", "NEUTRAL")
    best_ob = current.get("best_ob")

    if not symbol or src == "UNAVAILABLE" or ltp is None:
        return []

    inds = {
        "flow_strength": strength,
        "confluence": current.get("confluence"),
        "buy_pct": buy_pct,
        "buy_pct_source": current.get("buy_pct_source"),
        "cvd": cvd,
        "imbalance_pct": imb,
        "vwap": vwap,
        "poc": poc,
        "liquidity_score": liq,
    }
    stop_ref = best_ob.get("reference_stop") if best_ob else None
    out: list[dict] = []

    def add(atype: str, side: str, priority: int, reason: str, inv: str, dedup_suffix: str = "", stop=None):
        out.append({
            "dedup_key": f"{symbol}:{atype}:{dedup_suffix}",
            "symbol": symbol,
            "exchange": exchange,
            "alert_type": atype,
            "side": side,
            "priority": priority,
            "ts": now_i,
            "price": ltp,
            "reason": reason,
            "data_source": src,
            "data_age_seconds": age,
            "indicators": inds,
            "stop_reference": stop if stop is not None else stop_ref,
            "invalidation_conditions": inv,
        })

    # 1 & 2. Strong Bullish / Bearish Flow
    if direction == "BULL" and agree >= 4 and strength >= 70:
        add("STRONG_BULLISH_FLOW", "BULL", 1,
            f"{current.get('confluence')} bullish confluence, Flow Strength {strength:.1f}/100",
            "Loss of VWAP/POC or confluence dropping below 3/5.")
    elif direction == "BEAR" and agree >= 4 and strength >= 70:
        add("STRONG_BEARISH_FLOW", "BEAR", 1,
            f"{current.get('confluence')} bearish confluence, Flow Strength {strength:.1f}/100",
            "Reclaim of VWAP/POC or confluence flipping bullish.")

    # 3, 4, 5, 6. Order Block proximity & retest alerts
    if best_ob and best_ob.get("active"):
        ob_side = best_ob.get("side")
        ob_status = best_ob.get("status")
        dist = float(best_ob.get("distance_pct") or 0.0)
        zone_str = f"{best_ob.get('zone_low'):.2f}-{best_ob.get('zone_high'):.2f}"
        inv_px = best_ob.get("invalidation_level")
        prio = 1 if best_ob.get("vwap_aligned") is not False else 2
        if ob_status == "IN_ZONE":
            add("OB_RETEST", ob_side, prio,
                f"Price entered {ob_side} OB {zone_str} (Q={best_ob.get('quality_score')})",
                f"Closed candle beyond invalidation {inv_px:.2f}.", zone_str)
        elif ob_status == "RETESTED_HELD" and dist <= 0.5:
            add("OB_RETEST_HELD", ob_side, prio,
                f"{ob_side} OB {zone_str} retest held ({dist:.2f}% away)",
                f"Closed candle beyond invalidation {inv_px:.2f}.", zone_str)
        elif dist <= 0.5:
            atype = "APPROACHING_BULLISH_OB" if ob_side == "BULL" else "APPROACHING_BEARISH_OB"
            add(atype, ob_side, prio,
                f"Approaching {ob_side} OB {zone_str} ({dist:.2f}% away)",
                f"Closed candle beyond invalidation {inv_px:.2f}.", zone_str)

    # 7. Order Block invalidation
    for blk in (excluded_blocks or []):
        if blk.get("status") == "MITIGATED" and blk.get("mitigated_at") and now_i - int(blk["mitigated_at"]) <= 900:
            add("OB_INVALIDATION", blk.get("side", "NEUTRAL"), 2,
                f"{blk.get('side')} OB {blk.get('zone_low'):.2f}-{blk.get('zone_high'):.2f} mitigated",
                "Zone invalidated — do not treat as active support/resistance.",
                f"{blk.get('formed_at')}", stop=blk.get("invalidation_level"))

    # 8, 9, 10, 11. VWAP & POC reclaims/losses (transition-based vs previous snapshot)
    if previous:
        prev_ltp = previous.get("ltp")
        prev_vwap = previous.get("vwap")
        prev_poc = previous.get("poc")
        if prev_ltp and prev_vwap and vwap:
            if prev_ltp <= prev_vwap and ltp > vwap:
                add("VWAP_RECLAIM", "BULL", 2, f"Reclaimed session VWAP {vwap:.2f} (LTP {ltp:.2f})",
                    f"Candle close back below VWAP {vwap:.2f}.", stop=round(vwap, 2))
            elif prev_ltp >= prev_vwap and ltp < vwap:
                add("VWAP_LOSS", "BEAR", 2, f"Lost session VWAP {vwap:.2f} (LTP {ltp:.2f})",
                    f"Candle close back above VWAP {vwap:.2f}.", stop=round(vwap, 2))
        if prev_ltp and prev_poc and poc:
            if prev_ltp <= prev_poc and ltp > poc:
                add("POC_RECLAIM", "BULL", 2, f"Reclaimed Volume Profile POC {poc:.2f} (LTP {ltp:.2f})",
                    f"Candle close back below POC {poc:.2f}.", stop=round(poc, 2))
            elif prev_ltp >= prev_poc and ltp < poc:
                add("POC_LOSS", "BEAR", 2, f"Lost Volume Profile POC {poc:.2f} (LTP {ltp:.2f})",
                    f"Candle close back above POC {poc:.2f}.", stop=round(poc, 2))

        # 12. CVD Divergence (price moves one way, CVD moves strongly the opposite way)
        if prev_ltp and previous.get("cvd") is not None and cvd is not None:
            dp = (ltp - prev_ltp) / prev_ltp * 100.0
            dcvd = cvd - float(previous["cvd"])
            if dp >= 0.25 and dcvd < -100:
                add("CVD_DIVERGENCE", "BEAR", 2,
                    f"Bearish CVD divergence: price +{dp:.2f}% while CVD {dcvd:,.0f} sh",
                    "Fresh aggressive buying pushing CVD back positive.")
            elif dp <= -0.25 and dcvd > 100:
                add("CVD_DIVERGENCE", "BULL", 2,
                    f"Bullish CVD divergence: price {dp:.2f}% while CVD +{dcvd:,.0f} sh",
                    "Renewed aggressive selling driving CVD negative.")

        # 15. Sudden liquidity deterioration
        prev_liq = previous.get("liquidity_score")
        if prev_liq is not None and liq is not None and float(prev_liq) >= 40 and float(liq) <= float(prev_liq) * 0.5:
            add("LIQUIDITY_DETERIORATION", "NEUTRAL", 1,
                f"Liquidity score dropped sharply ({float(prev_liq):.0f} -> {float(liq):.0f})",
                "Spread tightening and top-of-book depth restoration.")

    # 13. Aggressive buyer/seller dominance (trade-side only!)
    if buy_pct is not None and current.get("buy_pct_source") not in ("UNAVAILABLE", "INSUFFICIENT_SAMPLES", "RESTING_BOOK"):
        if buy_pct >= 68.0:
            add("AGGRESSIVE_DOMINANCE", "BULL", 2,
                f"Aggressive buyer dominance: {buy_pct:.1f}% ({current.get('buy_pct_source')})",
                "Trade-side Buy% fading back toward 50%.", "BUY")
        elif buy_pct <= 32.0:
            add("AGGRESSIVE_DOMINANCE", "BEAR", 2,
                f"Aggressive seller dominance: {buy_pct:.1f}% Buy ({current.get('buy_pct_source')})",
                "Trade-side Buy% recovering back toward 50%.", "SELL")

    # 14. Abnormal order-book imbalance (resting liquidity)
    if imb is not None and abs(imb) >= 60.0:
        side = "BULL" if imb > 0 else "BEAR"
        add("ABNORMAL_OB_IMBALANCE", side, 3,
            f"Abnormal resting book imbalance {imb:+.1f}% (note: resting liquidity can spoof/pull)",
            "Bid/ask cancellation or balance normalizing inside +/-30%.", side)

    return out


def persist_alerts(conn, candidates: list[dict], *, cooldown_seconds: int = 300, now: int | None = None) -> list[dict]:
    saved = []
    for cand in candidates:
        row = save_alert(conn, cand, cooldown_seconds=cooldown_seconds, now=now)
        if row is not None:
            saved.append(row)
    return saved
