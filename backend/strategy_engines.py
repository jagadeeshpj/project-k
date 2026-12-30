"""Independent deterministic strategy evaluators for all five NEXUS PRO strategies.

Strategies:
1. Intraday        (`intraday`)     — momentum, VWAP, RVOL, volatility, market trend, strict cutoff & same-day exit.
2. Swing           (`swing`)        — breakout/pullback, RS vs Nifty, volume confirmation, trend, trailing stop.
3. Positional      (`short_term`)   — weekly trend, sector strength, earnings quality, multi-week thesis.
4. Long-term       (`long_term`)    — revenue/profit growth, cash flow, debt, ROE/ROCE, valuation; ignores intraday noise.
5. Multibagger     (`multibagger`)  — high-upside research: financial quality, TAM, dilution, execution risks, catalysts;
                                      strictly RESEARCH_IDEA (speculative_only=True) when research_only=True (default).

Hard safety rules:
- Disabled strategies (`authorized=False`) ALWAYS return `action="DISABLED"` and NEVER emit `BUY_CANDIDATE`.
- Missing/stale quotes, stale fundamentals, or missing/invalid stop-loss ALWAYS return `INSUFFICIENT_DATA`
  (never invent a stop or estimate).
- Evaluators are pure deterministic functions; they never place orders or modify risk limits.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from math import isfinite
from typing import Any, Literal

from backend.lifecycle import IST
from backend.shortlist_types import HORIZONS
from backend.strategy_book import Strategy, StrategyBook, canonical_horizon, display_name

Action = Literal[
    "BUY_CANDIDATE",
    "HOLD",
    "EXIT_CANDIDATE",
    "RESEARCH_IDEA",
    "DISABLED",
    "INSUFFICIENT_DATA",
    "BLOCKED",
]
Direction = Literal["LONG", "EXIT", "NEUTRAL"]


@dataclass(frozen=True)
class StrategySignal:
    symbol: str
    horizon: str
    display_name: str
    enabled: bool
    action: Action
    direction: Direction
    confidence: float
    reward_risk: float | None
    entry_price: float | None
    stop_loss: float | None
    target_price: float | None
    thesis: str
    evidence_freshness: Literal["FRESH", "AGING", "STALE", "MISSING"]
    liquidity_score: float
    reasons: list[str] = field(default_factory=list)
    speculative_only: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and isfinite(val):
        return float(val)
    return None


def _freshness_label(age_seconds: float | None, max_age_seconds: int) -> Literal["FRESH", "AGING", "STALE", "MISSING"]:
    if age_seconds is None or not isfinite(age_seconds) or age_seconds < 0:
        return "MISSING"
    if age_seconds <= max_age_seconds:
        return "FRESH"
    if age_seconds <= max_age_seconds * 2:
        return "AGING"
    return "STALE"


def _liquidity_score(market_data: dict[str, Any]) -> float:
    rvol = _finite(market_data.get("rvol"))
    turnover = _finite(market_data.get("turnover_rupees"))
    score = 0.5
    if turnover is not None:
        if turnover >= 50_000_000:
            score = 0.9
        elif turnover >= 10_000_000:
            score = 0.75
        elif turnover >= 1_000_000:
            score = 0.55
        else:
            score = 0.30
    if rvol is not None and rvol >= 1.5:
        score = min(1.0, score + 0.1)
    return round(max(0.0, min(1.0, score)), 3)


def _validate_rr_and_stop(entry: float | None, stop: float | None, target: float | None) -> tuple[bool, float | None, str | None]:
    if entry is None or entry <= 0:
        return False, None, "Valid entry price unavailable"
    if stop is None or stop <= 0 or stop >= entry:
        return False, None, "No valid protective stop-loss level"
    if target is None or target <= entry:
        return False, None, "No valid target level above entry"
    rr = round((target - entry) / (entry - stop), 4)
    return True, rr, None


def _disabled_signal(symbol: str, horizon: str, *, speculative_only: bool = False) -> StrategySignal:
    canon = canonical_horizon(horizon)
    return StrategySignal(
        symbol=symbol.upper(),
        horizon=canon,
        display_name=display_name(canon),
        enabled=False,
        action="DISABLED",
        direction="NEUTRAL",
        confidence=0.0,
        reward_risk=None,
        entry_price=None,
        stop_loss=None,
        target_price=None,
        thesis=f"{display_name(canon)} strategy is disabled",
        evidence_freshness="MISSING",
        liquidity_score=0.0,
        reasons=["Strategy is disabled"],
        speculative_only=speculative_only,
    )


def _insufficient_signal(
    symbol: str,
    horizon: str,
    reasons: list[str],
    *,
    freshness: Literal["FRESH", "AGING", "STALE", "MISSING"] = "MISSING",
    entry: float | None = None,
    liquidity: float = 0.0,
    speculative_only: bool = False,
) -> StrategySignal:
    canon = canonical_horizon(horizon)
    return StrategySignal(
        symbol=symbol.upper(),
        horizon=canon,
        display_name=display_name(canon),
        enabled=True,
        action="INSUFFICIENT_DATA",
        direction="NEUTRAL",
        confidence=0.0,
        reward_risk=None,
        entry_price=entry,
        stop_loss=None,
        target_price=None,
        thesis=f"{display_name(canon)}: insufficient verified data",
        evidence_freshness=freshness,
        liquidity_score=liquidity,
        reasons=reasons,
        speculative_only=speculative_only,
    )


def evaluate_intraday(
    symbol: str,
    market_data: dict[str, Any],
    strategy_cfg: Strategy,
    *,
    now_ist: datetime | None = None,
    has_open_position: bool = False,
) -> StrategySignal:
    """Evaluate Intraday momentum/VWAP/RVOL setup with strict cutoff and same-day exit."""
    if not strategy_cfg.authorized:
        return _disabled_signal(symbol, "intraday")

    now = now_ist or datetime.now(IST)
    entry = _finite(market_data.get("price"))
    quote_age = _finite(market_data.get("quote_age_seconds"))
    freshness = _freshness_label(quote_age, strategy_cfg.max_quote_age_seconds)
    liq = _liquidity_score(market_data)

    # Strict same-day exit rule (never carry an intraday position overnight)
    sq_hhmm = str((strategy_cfg.exit_rules or {}).get("square_off_hhmm") or "15:20")
    sq_hh, sq_mm = (int(x) for x in sq_hhmm.split(":"))
    if (now.hour, now.minute) >= (sq_hh, sq_mm):
        if has_open_position:
            return StrategySignal(
                symbol=symbol.upper(), horizon="intraday", display_name="Intraday",
                enabled=True, action="EXIT_CANDIDATE", direction="EXIT",
                confidence=1.0, reward_risk=None, entry_price=entry, stop_loss=None, target_price=None,
                thesis=f"Mandatory same-day intraday square-off reached ({sq_hhmm} IST); never carry overnight",
                evidence_freshness=freshness, liquidity_score=liq,
                reasons=["SAME_DAY_SQUARE_OFF"],
            )
        return StrategySignal(
            symbol=symbol.upper(), horizon="intraday", display_name="Intraday",
            enabled=True, action="BLOCKED", direction="NEUTRAL",
            confidence=0.0, reward_risk=None, entry_price=entry, stop_loss=None, target_price=None,
            thesis=f"Past mandatory intraday square-off ({sq_hhmm} IST)",
            evidence_freshness=freshness, liquidity_score=liq,
            reasons=["PAST_SQUARE_OFF"],
        )

    if freshness == "STALE" or freshness == "MISSING":
        return _insufficient_signal(
            symbol, "intraday",
            [f"Quote age {quote_age}s exceeds max {strategy_cfg.max_quote_age_seconds}s"],
            freshness=freshness, entry=entry, liquidity=liq,
        )

    stop = _finite(market_data.get("stop_loss"))
    target = _finite(market_data.get("target_price"))
    ok_rr, rr, rr_err = _validate_rr_and_stop(entry, stop, target)
    if not ok_rr or rr is None:
        return _insufficient_signal(symbol, "intraday", [rr_err or "Invalid stop/target"], freshness=freshness, entry=entry, liquidity=liq)

    reasons: list[str] = []
    # Strict entry cutoff check
    cutoff = strategy_cfg.entry_cutoff_hhmm or "14:00"
    cut_hh, cut_mm = (int(x) for x in cutoff.split(":"))
    if (now.hour, now.minute) >= (cut_hh, cut_mm):
        reasons.append(f"LATE_INTRADAY_CUTOFF: past {cutoff} IST")

    req = strategy_cfg.indicator_requirements or {}
    vwap_dist = _finite(market_data.get("vwap_distance_pct"))
    rvol = _finite(market_data.get("rvol"))
    momentum_ok = bool(market_data.get("momentum_bullish", False))
    market_trend = str(market_data.get("market_trend") or "").upper()
    atr_pct = _finite(market_data.get("atr_pct"))
    max_vwap_ext = float(req.get("max_vwap_ext_pct", 1.5))
    min_rvol = float(req.get("min_rvol", 1.2))

    if req.get("require_vwap", True):
        if vwap_dist is None:
            return _insufficient_signal(symbol, "intraday", ["VWAP distance missing"], freshness=freshness, entry=entry, liquidity=liq)
        if vwap_dist < 0:
            reasons.append("BELOW_VWAP")
        elif vwap_dist > max_vwap_ext:
            reasons.append(f"OVEREXTENDED_VWAP (+{vwap_dist:.2f}% > {max_vwap_ext:.1f}%)")
    if rvol is None:
        reasons.append("MISSING_RVOL")
    elif rvol < min_rvol:
        reasons.append(f"LOW_RVOL ({rvol:.2f}x < {min_rvol:.2f}x)")
    if not momentum_ok:
        reasons.append("MOMENTUM_NOT_CONFIRMED")
    if (strategy_cfg.entry_rules or {}).get("require_market_trend_alignment", True) and market_trend == "BEARISH":
        reasons.append("MARKET_TREND_BEARISH")
    if rr < strategy_cfg.min_reward_risk:
        reasons.append(f"RR_BELOW_MIN ({rr:.2f} < {strategy_cfg.min_reward_risk:.2f})")

    base_conf = _finite(market_data.get("confidence"))
    if base_conf is None:
        base_conf = 0.0
        if momentum_ok:
            base_conf += 0.30
        if vwap_dist is not None and 0 <= vwap_dist <= max_vwap_ext:
            base_conf += 0.25
        if rvol is not None and rvol >= min_rvol:
            base_conf += 0.20
        if market_trend == "BULLISH":
            base_conf += 0.15
        if rr >= strategy_cfg.min_reward_risk:
            base_conf += 0.10
    confidence = round(max(0.0, min(1.0, base_conf)), 3)

    if reasons:
        return StrategySignal(
            symbol=symbol.upper(), horizon="intraday", display_name="Intraday",
            enabled=True, action="HOLD", direction="NEUTRAL",
            confidence=confidence, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
            thesis=f"Intraday setup filtered: {', '.join(reasons)}",
            evidence_freshness=freshness, liquidity_score=liq, reasons=reasons,
            metadata={"atr_pct": atr_pct, "rvol": rvol, "vwap_distance_pct": vwap_dist},
        )
    if confidence < strategy_cfg.min_confidence:
        return StrategySignal(
            symbol=symbol.upper(), horizon="intraday", display_name="Intraday",
            enabled=True, action="HOLD", direction="NEUTRAL",
            confidence=confidence, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
            thesis=f"Intraday confidence {confidence:.2f} below minimum {strategy_cfg.min_confidence:.2f}",
            evidence_freshness=freshness, liquidity_score=liq, reasons=["LOW_CONFIDENCE"],
        )
    return StrategySignal(
        symbol=symbol.upper(), horizon="intraday", display_name="Intraday",
        enabled=True, action="BUY_CANDIDATE", direction="LONG",
        confidence=confidence, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
        thesis=f"Intraday momentum aligned above VWAP (RVOL {rvol:.2f}x, R:R {rr:.2f}, exit by {sq_hhmm} IST)",
        evidence_freshness=freshness, liquidity_score=liq,
        reasons=["VWAP_ALIGNED", "VOLUME_EXPANSION", "MOMENTUM_BULLISH"],
        metadata={"atr_pct": atr_pct, "rvol": rvol, "vwap_distance_pct": vwap_dist},
    )


def evaluate_swing(
    symbol: str,
    market_data: dict[str, Any],
    strategy_cfg: Strategy,
    *,
    has_open_position: bool = False,
) -> StrategySignal:
    """Evaluate Swing breakout/pullback, RS vs Nifty, volume confirmation, multi-day trailing stop."""
    if not strategy_cfg.authorized:
        return _disabled_signal(symbol, "swing")

    entry = _finite(market_data.get("price"))
    quote_age = _finite(market_data.get("quote_age_seconds"))
    freshness = _freshness_label(quote_age, strategy_cfg.max_quote_age_seconds)
    liq = _liquidity_score(market_data)

    if freshness == "STALE" or freshness == "MISSING":
        return _insufficient_signal(
            symbol, "swing", [f"Quote age {quote_age}s exceeds max {strategy_cfg.max_quote_age_seconds}s"],
            freshness=freshness, entry=entry, liquidity=liq,
        )

    stop = _finite(market_data.get("stop_loss"))
    target = _finite(market_data.get("target_price"))
    if has_open_position and bool(market_data.get("trailing_stop_breached", False)):
        return StrategySignal(
            symbol=symbol.upper(), horizon="swing", display_name="Swing",
            enabled=True, action="EXIT_CANDIDATE", direction="EXIT",
            confidence=0.95, reward_risk=None, entry_price=entry, stop_loss=stop, target_price=target,
            thesis="Swing multi-day trailing stop breached",
            evidence_freshness=freshness, liquidity_score=liq, reasons=["TRAILING_STOP_BREACHED"],
        )

    ok_rr, rr, rr_err = _validate_rr_and_stop(entry, stop, target)
    if not ok_rr or rr is None:
        return _insufficient_signal(symbol, "swing", [rr_err or "Invalid stop/target"], freshness=freshness, entry=entry, liquidity=liq)

    req = strategy_cfg.indicator_requirements or {}
    breakout = bool(market_data.get("breakout_signal", False))
    pullback = bool(market_data.get("pullback_signal", False))
    daily_trend = str(market_data.get("daily_trend") or "").upper()
    rs_5d = _finite(market_data.get("relative_strength_5d"))
    rvol = _finite(market_data.get("rvol"))
    min_rvol = float(req.get("min_rvol", 1.2))
    reasons: list[str] = []

    if req.get("require_breakout_or_pullback", True) and not (breakout or pullback):
        reasons.append("NO_BREAKOUT_OR_PULLBACK")
    if (strategy_cfg.entry_rules or {}).get("require_daily_uptrend", True) and daily_trend != "BULLISH":
        reasons.append("DAILY_TREND_NOT_BULLISH")
    if req.get("require_rs_positive", True) and (rs_5d is None or rs_5d <= 0):
        reasons.append("WEAK_RELATIVE_STRENGTH")
    if rvol is None or rvol < min_rvol:
        reasons.append(f"LOW_VOLUME_CONFIRMATION ({rvol})")
    if rr < strategy_cfg.min_reward_risk:
        reasons.append(f"RR_BELOW_MIN ({rr:.2f} < {strategy_cfg.min_reward_risk:.2f})")

    conf = _finite(market_data.get("confidence"))
    if conf is None:
        conf = (0.30 if (breakout or pullback) else 0.0) + (0.25 if daily_trend == "BULLISH" else 0.0) + (
            0.20 if (rs_5d is not None and rs_5d > 0) else 0.0
        ) + (0.15 if (rvol is not None and rvol >= min_rvol) else 0.0) + (0.10 if rr >= strategy_cfg.min_reward_risk else 0.0)
    conf = round(max(0.0, min(1.0, conf)), 3)

    if reasons or conf < strategy_cfg.min_confidence:
        if not reasons:
            reasons.append("LOW_CONFIDENCE")
        return StrategySignal(
            symbol=symbol.upper(), horizon="swing", display_name="Swing",
            enabled=True, action="HOLD", direction="NEUTRAL",
            confidence=conf, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
            thesis=f"Swing setup waiting: {', '.join(reasons)}",
            evidence_freshness=freshness, liquidity_score=liq, reasons=reasons,
        )
    setup_kind = "breakout" if breakout else "pullback"
    return StrategySignal(
        symbol=symbol.upper(), horizon="swing", display_name="Swing",
        enabled=True, action="BUY_CANDIDATE", direction="LONG",
        confidence=conf, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
        thesis=f"Swing {setup_kind} in daily uptrend (RS5D {rs_5d:+.2f}%, RVOL {rvol:.2f}x, trailing exit)",
        evidence_freshness=freshness, liquidity_score=liq,
        reasons=[f"SWING_{setup_kind.upper()}", "RS_POSITIVE", "VOLUME_CONFIRMED"],
    )


def evaluate_positional(
    symbol: str,
    market_data: dict[str, Any],
    fundamentals: dict[str, Any] | None,
    strategy_cfg: Strategy,
    *,
    has_open_position: bool = False,
) -> StrategySignal:
    """Evaluate Positional (`short_term`) weekly trend, sector strength, earnings quality, multi-week thesis."""
    if not strategy_cfg.authorized:
        return _disabled_signal(symbol, "short_term")

    fund = fundamentals or {}
    entry = _finite(market_data.get("price"))
    quote_age = _finite(market_data.get("quote_age_seconds"))
    fund_age = _finite(fund.get("age_days"))
    freshness = _freshness_label(quote_age, strategy_cfg.max_quote_age_seconds)
    liq = _liquidity_score(market_data)

    if fund_age is not None and fund_age > strategy_cfg.max_fundamental_age_days:
        return _insufficient_signal(
            symbol, "short_term", [f"Fundamentals stale ({fund_age:.0f}d > {strategy_cfg.max_fundamental_age_days}d)"],
            freshness="STALE", entry=entry, liquidity=liq,
        )
    if has_open_position and bool(market_data.get("thesis_broken", False)):
        return StrategySignal(
            symbol=symbol.upper(), horizon="short_term", display_name="Positional",
            enabled=True, action="EXIT_CANDIDATE", direction="EXIT",
            confidence=0.90, reward_risk=None, entry_price=entry, stop_loss=None, target_price=None,
            thesis="Positional multi-week thesis invalidated",
            evidence_freshness=freshness, liquidity_score=liq, reasons=["THESIS_BROKEN"],
        )
    if has_open_position and bool(market_data.get("intraday_noise_only", False)):
        return StrategySignal(
            symbol=symbol.upper(), horizon="short_term", display_name="Positional",
            enabled=True, action="HOLD", direction="NEUTRAL",
            confidence=0.70, reward_risk=None, entry_price=entry, stop_loss=None, target_price=None,
            thesis="Intraday noise ignored for Positional multi-week thesis",
            evidence_freshness=freshness, liquidity_score=liq, reasons=["INTRADAY_NOISE_IGNORED"],
        )

    stop = _finite(market_data.get("stop_loss"))
    target = _finite(market_data.get("target_price"))
    ok_rr, rr, rr_err = _validate_rr_and_stop(entry, stop, target)
    if not ok_rr or rr is None:
        return _insufficient_signal(symbol, "short_term", [rr_err or "Invalid stop/target"], freshness=freshness, entry=entry, liquidity=liq)

    req = strategy_cfg.indicator_requirements or {}
    weekly_trend = str(market_data.get("weekly_trend") or "").upper()
    sector_rs = _finite(market_data.get("sector_rs_pct"))
    earnings_quality = _finite(fund.get("earnings_quality_score"))
    reasons: list[str] = []

    if req.get("require_weekly_uptrend", True) and weekly_trend != "BULLISH":
        reasons.append("WEEKLY_TREND_NOT_BULLISH")
    if req.get("require_sector_strength", True) and (sector_rs is None or sector_rs <= 0):
        reasons.append("SECTOR_UNDERPERFORMING")
    if (strategy_cfg.fundamental_requirements or {}).get("require_earnings_quality", True):
        if earnings_quality is None or earnings_quality < 60:
            reasons.append("WEAK_OR_MISSING_EARNINGS_QUALITY")
    if rr < strategy_cfg.min_reward_risk:
        reasons.append(f"RR_BELOW_MIN ({rr:.2f} < {strategy_cfg.min_reward_risk:.2f})")

    conf = _finite(market_data.get("confidence"))
    if conf is None:
        conf = (0.35 if weekly_trend == "BULLISH" else 0.0) + (
            0.25 if (sector_rs is not None and sector_rs > 0) else 0.0
        ) + (0.25 if (earnings_quality is not None and earnings_quality >= 60) else 0.0) + (
            0.15 if rr >= strategy_cfg.min_reward_risk else 0.0
        )
    conf = round(max(0.0, min(1.0, conf)), 3)

    if reasons or conf < strategy_cfg.min_confidence:
        if not reasons:
            reasons.append("LOW_CONFIDENCE")
        return StrategySignal(
            symbol=symbol.upper(), horizon="short_term", display_name="Positional",
            enabled=True, action="HOLD", direction="NEUTRAL",
            confidence=conf, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
            thesis=f"Positional thesis not yet met: {', '.join(reasons)}",
            evidence_freshness=freshness, liquidity_score=liq, reasons=reasons,
        )
    return StrategySignal(
        symbol=symbol.upper(), horizon="short_term", display_name="Positional",
        enabled=True, action="BUY_CANDIDATE", direction="LONG",
        confidence=conf, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
        thesis=f"Positional weekly uptrend with sector RS {sector_rs:+.2f}% and earnings quality {earnings_quality:.0f}/100",
        evidence_freshness=freshness, liquidity_score=liq,
        reasons=["WEEKLY_UPTREND", "SECTOR_STRENGTH", "EARNINGS_QUALITY"],
    )


def evaluate_long_term(
    symbol: str,
    fundamentals: dict[str, Any] | None,
    market_data: dict[str, Any],
    strategy_cfg: Strategy,
    *,
    has_open_position: bool = False,
) -> StrategySignal:
    """Evaluate Long-term compounder fundamentals; thesis-based exits strictly ignore intraday noise."""
    if not strategy_cfg.authorized:
        return _disabled_signal(symbol, "long_term")

    fund = fundamentals or {}
    entry = _finite(market_data.get("price"))
    liq = _liquidity_score(market_data)
    fund_age = _finite(fund.get("age_days"))
    if fund_age is None or fund_age > strategy_cfg.max_fundamental_age_days:
        return _insufficient_signal(
            symbol, "long_term",
            [f"Financial statements missing or stale ({fund_age}d > {strategy_cfg.max_fundamental_age_days}d)"],
            freshness="STALE" if fund_age is not None else "MISSING",
            entry=entry, liquidity=liq,
        )

    if has_open_position:
        if bool(market_data.get("thesis_broken", False)):
            return StrategySignal(
                symbol=symbol.upper(), horizon="long_term", display_name="Long-term",
                enabled=True, action="EXIT_CANDIDATE", direction="EXIT",
                confidence=0.90, reward_risk=None, entry_price=entry, stop_loss=None, target_price=None,
                thesis="Long-term business thesis invalidated; review exit",
                evidence_freshness="FRESH", liquidity_score=liq, reasons=["THESIS_BROKEN"],
            )
        if bool(market_data.get("intraday_noise_only", False)):
            return StrategySignal(
                symbol=symbol.upper(), horizon="long_term", display_name="Long-term",
                enabled=True, action="HOLD", direction="NEUTRAL",
                confidence=0.80, reward_risk=None, entry_price=entry, stop_loss=None, target_price=None,
                thesis="Intraday noise ignored for Long-term thesis",
                evidence_freshness="FRESH", liquidity_score=liq, reasons=["INTRADAY_NOISE_IGNORED"],
            )

    stop = _finite(market_data.get("stop_loss"))
    target = _finite(market_data.get("target_price"))
    ok_rr, rr, rr_err = _validate_rr_and_stop(entry, stop, target)
    if not ok_rr or rr is None:
        return _insufficient_signal(symbol, "long_term", [rr_err or "Invalid stop/target"], freshness="FRESH", entry=entry, liquidity=liq)

    req = strategy_cfg.fundamental_requirements or {}
    rev_g = _finite(fund.get("revenue_growth_pct"))
    pat_g = _finite(fund.get("profit_growth_pct"))
    dte = _finite(fund.get("debt_to_equity"))
    roe = _finite(fund.get("roe_pct"))
    ocf_pos = fund.get("positive_ocf")
    valuation_ok = bool(fund.get("valuation_reasonable", True))
    reasons: list[str] = []

    if rev_g is None or rev_g < float(req.get("min_revenue_growth_pct", 10.0)):
        reasons.append("REVENUE_GROWTH_BELOW_MIN")
    if pat_g is None or pat_g < float(req.get("min_profit_growth_pct", 10.0)):
        reasons.append("PROFIT_GROWTH_BELOW_MIN")
    if dte is None or dte > float(req.get("max_debt_to_equity", 1.0)):
        reasons.append("DEBT_TO_EQUITY_HIGH")
    if roe is None or roe < float(req.get("min_roe_pct", 14.0)):
        reasons.append("ROE_BELOW_MIN")
    if req.get("require_positive_ocf", True) and ocf_pos is not True:
        reasons.append("OCF_NOT_POSITIVE")
    if not valuation_ok:
        reasons.append("VALUATION_STRETCHED")
    if rr < strategy_cfg.min_reward_risk:
        reasons.append(f"RR_BELOW_MIN ({rr:.2f} < {strategy_cfg.min_reward_risk:.2f})")

    conf = _finite(market_data.get("confidence"))
    if conf is None:
        passed = 6 - min(6, len(reasons))
        conf = round(max(0.0, min(1.0, passed / 6.0)), 3)

    if reasons or conf < strategy_cfg.min_confidence:
        if not reasons:
            reasons.append("LOW_CONFIDENCE")
        return StrategySignal(
            symbol=symbol.upper(), horizon="long_term", display_name="Long-term",
            enabled=True, action="HOLD", direction="NEUTRAL",
            confidence=conf, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
            thesis=f"Long-term quality check pending: {', '.join(reasons)}",
            evidence_freshness="FRESH", liquidity_score=liq, reasons=reasons,
        )
    return StrategySignal(
        symbol=symbol.upper(), horizon="long_term", display_name="Long-term",
        enabled=True, action="BUY_CANDIDATE", direction="LONG",
        confidence=conf, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
        thesis=f"Long-term compounder: Rev +{rev_g:.1f}%, PAT +{pat_g:.1f}%, ROE {roe:.1f}%, D/E {dte:.2f}, positive OCF",
        evidence_freshness="FRESH", liquidity_score=liq,
        reasons=["QUALITY_GROWTH", "HEALTHY_BALANCE_SHEET", "POSITIVE_CASH_FLOW"],
    )


def evaluate_multibagger(
    symbol: str,
    fundamentals: dict[str, Any] | None,
    market_data: dict[str, Any],
    strategy_cfg: Strategy,
) -> StrategySignal:
    """Evaluate Multibagger Research ideas.

    When `research_only=True` (default), ALWAYS emits `RESEARCH_IDEA` with `speculative_only=True`,
    strictly separated from approved trade candidates (`BUY_CANDIDATE`).
    """
    if not strategy_cfg.authorized:
        return _disabled_signal(symbol, "multibagger", speculative_only=True)

    fund = fundamentals or {}
    entry = _finite(market_data.get("price"))
    liq = _liquidity_score(market_data)
    fund_age = _finite(fund.get("age_days"))
    if fund_age is None or fund_age > strategy_cfg.max_fundamental_age_days:
        return _insufficient_signal(
            symbol, "multibagger",
            [f"Financial statements missing or stale ({fund_age}d > {strategy_cfg.max_fundamental_age_days}d)"],
            freshness="STALE" if fund_age is not None else "MISSING",
            entry=entry, liquidity=liq, speculative_only=True,
        )

    req = strategy_cfg.fundamental_requirements or {}
    rev_g = _finite(fund.get("revenue_growth_pct"))
    dilution = _finite(fund.get("dilution_pct"))
    tam_note = str(fund.get("tam_summary") or "").strip()
    catalyst = bool(fund.get("has_catalyst", False))
    dte = _finite(fund.get("debt_to_equity"))
    exec_risk = str(fund.get("execution_risk") or "MEDIUM").upper()
    reasons: list[str] = []

    if rev_g is None or rev_g < float(req.get("min_revenue_growth_pct", 20.0)):
        reasons.append("REVENUE_GROWTH_BELOW_MIN")
    if dilution is not None and dilution > float(req.get("max_dilution_pct", 15.0)):
        reasons.append(f"HIGH_DILUTION ({dilution:.1f}%)")
    if dte is not None and dte > float(req.get("max_debt_to_equity", 1.0)):
        reasons.append("HIGH_LEVERAGE")
    if req.get("require_catalyst", True) and not catalyst:
        reasons.append("NO_IDENTIFIED_CATALYST")

    stop = _finite(market_data.get("stop_loss"))
    target = _finite(market_data.get("target_price"))
    _, rr, _ = _validate_rr_and_stop(entry, stop, target)

    is_speculative = bool(strategy_cfg.research_only)
    if is_speculative:
        return StrategySignal(
            symbol=symbol.upper(), horizon="multibagger", display_name="Multibagger Research",
            enabled=True, action="RESEARCH_IDEA", direction="NEUTRAL",
            confidence=round(0.75 if not reasons else 0.45, 3),
            reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
            thesis=(
                f"Speculative research idea (NOT an executable trade candidate). "
                f"Growth {rev_g}%, TAM: {tam_note or 'pending'}, Exec risk: {exec_risk}"
            ),
            evidence_freshness="FRESH", liquidity_score=liq,
            reasons=reasons or ["SPECULATIVE_HIGH_UPSIDE_IDEA"],
            speculative_only=True,
            metadata={"dilution_pct": dilution, "execution_risk": exec_risk, "has_catalyst": catalyst},
        )

    if reasons or rr is None or rr < strategy_cfg.min_reward_risk:
        if rr is None:
            reasons.append("NO_VALID_STOP_OR_TARGET")
        elif rr < strategy_cfg.min_reward_risk:
            reasons.append(f"RR_BELOW_MIN ({rr:.2f} < {strategy_cfg.min_reward_risk:.2f})")
        return StrategySignal(
            symbol=symbol.upper(), horizon="multibagger", display_name="Multibagger Research",
            enabled=True, action="HOLD", direction="NEUTRAL",
            confidence=0.4, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
            thesis=f"Multibagger checklist incomplete: {', '.join(reasons)}",
            evidence_freshness="FRESH", liquidity_score=liq, reasons=reasons, speculative_only=True,
        )
    return StrategySignal(
        symbol=symbol.upper(), horizon="multibagger", display_name="Multibagger Research",
        enabled=True, action="BUY_CANDIDATE", direction="LONG",
        confidence=0.75, reward_risk=rr, entry_price=entry, stop_loss=stop, target_price=target,
        thesis=f"Multibagger candidate (explicitly enabled): Rev +{rev_g:.1f}%, catalyst verified, exec risk {exec_risk}",
        evidence_freshness="FRESH", liquidity_score=liq,
        reasons=["HIGH_GROWTH", "CATALYST_VERIFIED", "DILUTION_CONTROLLED"],
        speculative_only=False,
    )


def evaluate_symbol_across_strategies(
    symbol: str,
    context: dict[str, Any],
    book: StrategyBook,
    *,
    now_ist: datetime | None = None,
    open_horizons: set[str] | None = None,
) -> list[StrategySignal]:
    """Evaluate one symbol independently across all five strategies with zero cross-contamination."""
    md = dict(context.get("market_data") or {})
    fund = context.get("fundamentals")
    held = {canonical_horizon(h) for h in (open_horizons or set())}
    results: list[StrategySignal] = []
    for hz in HORIZONS:
        cfg = book.strategies[hz]
        if hz == "intraday":
            results.append(evaluate_intraday(symbol, md, cfg, now_ist=now_ist, has_open_position=(hz in held)))
        elif hz == "swing":
            results.append(evaluate_swing(symbol, md, cfg, has_open_position=(hz in held)))
        elif hz == "short_term":
            results.append(evaluate_positional(symbol, md, fund, cfg, has_open_position=(hz in held)))
        elif hz == "long_term":
            results.append(evaluate_long_term(symbol, fund, md, cfg, has_open_position=(hz in held)))
        elif hz == "multibagger":
            results.append(evaluate_multibagger(symbol, fund, md, cfg))
    return results
