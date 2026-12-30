"""Post-market trade funnel optimization helpers (isolated, deterministic, safety-preserving).

Covers the five optimization areas derived from the 2026-12-30 audit:
1. Opening queue (`09:15-10:00 IST`): composite admission scoring, stale-quote rejection,
   deduplication, provider-aware concurrency, and queue-depth capping.
2. Multi-strategy independent routing: evaluates intraday, swing, short_term (positional),
   long_term, and multibagger independently; intraday cutoffs apply ONLY to intraday;
   multibagger remains strictly research-only.
3. News specialist 5-class classification: distinguishes ROUTINE_FILING, ADVERSE_NEWS,
   POSITIVE_VERIFIED, UNVERIFIED_CLAIM, and SECTOR_LEVEL without manufacturing BUY votes.
4. Critical Review provenance & disagreement resolution: traces promoter/pledge changes
   to dated primary evidence and keeps material/unresolved conflicts strictly blocked.
5. Session configuration snapshots & drift detection: ensures new sessions reflect the
   current Strategy Book and audits immutable snapshots without auto-resuming entries.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
from math import ceil, isfinite
from time import time
from typing import Any

from backend.cash_equity_costs import horizon_cost_feasibility
from backend.lifecycle import paise
from backend.shortlist_types import HORIZONS

# Reuse engine's canonical positive categories constant locally to avoid circular imports.
POSITIVE_NEWS_CATEGORIES = frozenset({"contracts", "expansion", "acquisition", "earnings_surprise", "rating"})
_PROVIDER_CONCURRENCY_CAPS: dict[str, int] = {
    "gemini": 2,
    "groq": 1,
    "openrouter": 1,
    "ollama": 1,
    "compatible": 1,
}
_EXECUTABLE_HORIZONS = ("intraday", "swing", "short_term", "long_term")
_OPENING_START = (9, 15)
_OPENING_END = (10, 0)
_SNAPSHOT_VERSION = 1


def _finite_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and isfinite(val):
        return float(val)
    return None


def _stable_hash16(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return sha256(raw).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 1. Opening Queue (09:15-10:00 IST)
# ---------------------------------------------------------------------------

def is_opening_window(now_ist: datetime) -> bool:
    """True during the NSE opening burst window (09:15 <= HH:MM < 10:00 IST)."""
    hm = (now_ist.hour, now_ist.minute)
    return _OPENING_START <= hm < _OPENING_END


def _quote_age_seconds(row: dict[str, Any], now_ts: float) -> float | None:
    ts_raw = row.get("trade_time")
    if ts_raw is None:
        return None
    ts = _finite_float(ts_raw)
    if ts is None:
        return None
    # Handle millisecond timestamps defensively.
    if ts > 1e12:
        ts /= 1000.0
    return max(0.0, float(now_ts) - ts)


def score_candidate_admission(
    row: dict[str, Any],
    *,
    strategies: dict[str, Any] | None = None,
    hints: dict[str, str] | None = None,
    now_ts: float | None = None,
    now_ist: datetime | None = None,
    max_quote_age_s: int = 60,
) -> dict[str, Any]:
    """Compute a deterministic 0-100 admission score; reject stale quotes explicitly."""
    now_val = float(time() if now_ts is None else now_ts)
    symbol = str(row.get("symbol") or "").upper()
    age_s = _quote_age_seconds(row, now_val)
    if age_s is not None and age_s > max_quote_age_s:
        return {
            "symbol": symbol,
            "eligible": False,
            "drop_reason": "STALE_QUOTE",
            "admission_score": 0.0,
            "quote_age_s": round(age_s, 1),
            "components": {},
        }

    # Evidence quality (0-30): cached financials, completed 5m bars >= 6, shortlist hint
    ev_score = 0.0
    if row.get("has_cached_financials") is not False:
        ev_score += 12.0 if row.get("has_cached_financials") is True else 8.0
    bars = _finite_float(row.get("completed_bars"))
    if bars is not None:
        ev_score += 10.0 if bars >= 6 else max(0.0, bars / 6.0 * 10.0)
    else:
        ev_score += 6.0
    if hints and symbol in hints:
        ev_score += 8.0
    ev_score = min(30.0, ev_score)

    # Freshness (0-25): linear decay from 0s -> 25 to max_quote_age_s -> 0
    if age_s is None:
        fresh_score = 15.0 if row.get("source") == "LIVE" else 8.0
    else:
        fresh_score = max(0.0, 25.0 * (1.0 - age_s / max(1.0, float(max_quote_age_s))))

    # Liquidity (0-25): lower spread bps + higher turnover/volume
    liq_score = 0.0
    spread = _finite_float(row.get("spread"))
    if spread is not None and spread >= 0:
        spread_bps = spread * 10_000.0
        liq_score += max(0.0, 15.0 * (1.0 - min(spread_bps, 50.0) / 50.0))
    else:
        liq_score += 8.0
    turnover = _finite_float(row.get("turnover")) or _finite_float(row.get("turnover_rupees"))
    vol = _finite_float(row.get("volume"))
    if turnover is not None and turnover > 0:
        if turnover >= 50_000_000:
            liq_score += 10.0
        elif turnover >= 10_000_000:
            liq_score += 7.5
        elif turnover >= 1_000_000:
            liq_score += 5.0
        else:
            liq_score += 2.0
    elif vol is not None and vol > 0:
        liq_score += 8.0 if vol >= 200_000 else (5.0 if vol >= 50_000 else 2.5)
    else:
        liq_score += 4.0
    liq_score = min(25.0, liq_score)

    # Strategy suitability (0-20): score margin above lowest authorized executable min_score
    mscore = _finite_float(row.get("momentum_score")) or 0.0
    auth_mins = [
        float(getattr(cfg, "min_score", 70))
        for hz, cfg in (strategies or {}).items()
        if hz in _EXECUTABLE_HORIZONS and getattr(cfg, "authorized", False) and not getattr(cfg, "research_only", False)
    ]
    base_min = min(auth_mins) if auth_mins else 70.0
    margin = max(0.0, mscore - base_min)
    strat_score = min(20.0, 8.0 + margin * 0.6) if mscore >= base_min else max(0.0, mscore / max(1.0, base_min) * 8.0)

    total = round(ev_score + fresh_score + liq_score + strat_score, 2)
    return {
        "symbol": symbol,
        "eligible": True,
        "drop_reason": None,
        "admission_score": total,
        "quote_age_s": round(age_s, 1) if age_s is not None else None,
        "components": {
            "evidence_quality": round(ev_score, 2),
            "freshness": round(fresh_score, 2),
            "liquidity": round(liq_score, 2),
            "strategy_suitability": round(strat_score, 2),
        },
    }


def rank_opening_candidates(
    rows: list[dict[str, Any]],
    *,
    strategies: dict[str, Any] | None = None,
    hints: dict[str, str] | None = None,
    now_ts: float | None = None,
    now_ist: datetime | None = None,
    max_quote_age_s: int = 60,
    rotations: set[str] | dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deduplicate by symbol, drop stale quotes, and rank by admission quality."""
    rot_set = {str(k).upper() for k in (rotations or ())}
    best_by_sym: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    dropped: list[dict[str, Any]] = []

    for row in rows:
        scored = score_candidate_admission(
            row,
            strategies=strategies,
            hints=hints,
            now_ts=now_ts,
            now_ist=now_ist,
            max_quote_age_s=max_quote_age_s,
        )
        if not scored["eligible"]:
            dropped.append({"symbol": scored["symbol"], "reason": scored["drop_reason"], "quote_age_s": scored["quote_age_s"]})
            continue
        sym = scored["symbol"]
        prev = best_by_sym.get(sym)
        if prev is None or scored["admission_score"] > prev[1]["admission_score"]:
            best_by_sym[sym] = (row, scored)

    ranked_pairs = sorted(
        best_by_sym.values(),
        key=lambda pair: (
            pair[1]["symbol"] not in rot_set,
            -float(pair[1]["admission_score"]),
            -float(_finite_float(pair[0].get("momentum_score")) or 0.0),
            pair[1]["symbol"],
        ),
    )
    ranked = [
        {
            **row,
            "admission_score": scored["admission_score"],
            "admission_components": scored["components"],
            "quote_age_s": scored["quote_age_s"],
        }
        for row, scored in ranked_pairs
    ]
    return ranked, dropped


def provider_aware_concurrency(
    store: Any,
    rate_buckets: Any = None,
    *,
    base_max: int = 2,
    hard_cap: int = 4,
    now: int | None = None,
) -> int:
    """Compute safe parallel specialist-review concurrency from live free provider capacity."""
    fallback = max(1, min(int(base_max), int(hard_cap)))
    if store is None:
        return fallback
    try:
        from backend.learning.provider_discovery import discover_free_learning_providers

        with store.connect() as conn:
            disc = discover_free_learning_providers(conn, rate_buckets=rate_buckets, now=now)
        eligible = disc.get("eligible") or []
        if not eligible:
            return fallback
        providers_seen = {str(p.get("provider") or "").lower() for p in eligible if p.get("provider")}
        if not providers_seen:
            return fallback
        total_slots = sum(_PROVIDER_CONCURRENCY_CAPS.get(prov, 1) for prov in providers_seen)
        return max(1, min(int(hard_cap), total_slots))
    except Exception:
        return fallback


def opening_admission_cap(
    base_capacity: int,
    *,
    queued_open: int,
    concurrency: int,
    is_opening: bool,
) -> int:
    """Bound new admissions during 09:15-10:00 IST so the queue stays drainable inside 120s."""
    cap = max(0, int(base_capacity))
    if not is_opening:
        return cap
    max_depth = max(1, int(concurrency) * 2)
    return max(0, min(cap, max_depth - max(0, int(queued_open))))


# ---------------------------------------------------------------------------
# 2. Multi-Strategy Independent Routing
# ---------------------------------------------------------------------------

def route_candidate_strategies(
    row: dict[str, Any],
    strategies: dict[str, Any],
    *,
    now_ist: datetime | None = None,
    config: Any = None,
    live_session: bool = False,
    open_positions: set[str] | dict[str, Any] | None = None,
    cash_paise: int = 0,
    indicators: dict[str, Any] | None = None,
    slippage_bps: int = 5,
    impact_bps: int = 5,
) -> dict[str, Any]:
    """Evaluate every strategy independently; intraday cutoffs apply ONLY to intraday."""
    symbol = str(row.get("symbol") or "").upper()
    held_set = {str(s).upper() for s in (open_positions or ())}
    mscore = _finite_float(row.get("momentum_score")) or 0.0
    price = _finite_float(row.get("price"))
    raw_spread = _finite_float(row.get("spread"))
    spread_bps = max(0, min(200, int(round(raw_spread * 10_000)))) if raw_spread is not None else 0
    hinted = str(row.get("strategy") or "").strip().lower() or None
    if hinted not in HORIZONS:
        hinted = None

    ind = indicators if isinstance(indicators, dict) else (row.get("indicators") if isinstance(row.get("indicators"), dict) else None)
    eff_slippage = int(getattr(config, "paper_slippage_bps", slippage_bps) if config is not None else slippage_bps)
    eff_impact = int(getattr(config, "paper_impact_bps", impact_bps) if config is not None else impact_bps)
    anti_chase_on = bool(getattr(config, "intraday_anti_chase_enabled", True)) if config is not None else True
    max_vwap_ext = float(getattr(config, "max_intraday_vwap_extension_pct", 1.5)) if config is not None else 1.5
    max_day_move = float(getattr(config, "max_intraday_day_move_pct", 7.0)) if config is not None else 7.0
    default_cutoff = str(getattr(config, "intraday_entry_cutoff_hhmm", "14:00")) if config is not None else "14:00"

    per_strategy: dict[str, dict[str, Any]] = {}
    research_only_horizons: list[str] = []
    eligible_exec: list[tuple[str, float, float, dict[str, Any] | None]] = []

    for hz in HORIZONS:
        plan = strategies.get(hz)
        if plan is None:
            per_strategy[hz] = {"eligible": False, "executable": False, "reason": "STRATEGY_MISSING"}
            continue
        is_research_only = bool(getattr(plan, "research_only", False) or hz == "multibagger")
        if is_research_only:
            research_only_horizons.append(hz)
            per_strategy[hz] = {
                "eligible": bool(mscore >= float(getattr(plan, "min_score", 75))),
                "executable": False,
                "research_only": True,
                "reason": "RESEARCH_ONLY",
            }
            continue
        if not bool(getattr(plan, "authorized", False)):
            per_strategy[hz] = {"eligible": False, "executable": False, "reason": "NOT_AUTHORIZED"}
            continue
        if symbol in held_set:
            per_strategy[hz] = {"eligible": False, "executable": False, "reason": "ALREADY_HELD"}
            continue

        min_score = float(getattr(plan, "min_score", 70))
        if row.get("market_regime") == "BROAD_DECLINE" and hz == "intraday":
            min_score = max(min_score, 85.0)
        if mscore < min_score:
            per_strategy[hz] = {
                "eligible": False,
                "executable": False,
                "reason": "SCORE_BELOW_MIN",
                "score": mscore,
                "min_score": min_score,
            }
            continue

        # Intraday cutoff & VWAP/day-move anti-chase apply STRICTLY to intraday ONLY.
        if hz == "intraday" and anti_chase_on:
            cutoff_hhmm = str(getattr(plan, "entry_cutoff_hhmm", None) or default_cutoff)
            if live_session and now_ist is not None:
                hh, mm = (int(p) for p in cutoff_hhmm.split(":"))
                if (now_ist.hour, now_ist.minute) >= (hh, mm):
                    per_strategy[hz] = {
                        "eligible": False,
                        "executable": False,
                        "reason": "LATE_INTRADAY_CUTOFF",
                        "cutoff": cutoff_hhmm,
                    }
                    continue
            if isinstance(ind, dict):
                vd = _finite_float(ind.get("vwap_distance_pct"))
                if vd is not None and vd > max_vwap_ext:
                    per_strategy[hz] = {
                        "eligible": False,
                        "executable": False,
                        "reason": "OVEREXTENDED_VWAP",
                        "vwap_distance_pct": vd,
                    }
                    continue
                dm = _finite_float(ind.get("day_move_from_open_pct"))
                if dm is not None and dm > max_day_move:
                    per_strategy[hz] = {
                        "eligible": False,
                        "executable": False,
                        "reason": "PARABOLIC_EXHAUSTION",
                        "day_move_from_open_pct": dm,
                    }
                    continue

        # Strategy-specific cost-feasibility evaluation
        cap_rupees = getattr(plan, "capital_rupees", None)
        plan_cap_paise = int(cap_rupees) * 100 if cap_rupees is not None else max(0, int(cash_paise))
        cost_feas = None
        if price is not None and price > 0 and plan_cap_paise > 0:
            try:
                cost_feas = horizon_cost_feasibility(
                    hz,
                    paise(price),
                    plan_cap_paise,
                    spread_bps,
                    stop_pct=float(getattr(plan, "stop_pct", 2.0)),
                    target_pct=float(getattr(plan, "target_pct", 4.5)),
                    min_reward_risk=float(getattr(plan, "min_reward_risk", 1.5)),
                    slippage_bps=eff_slippage,
                    impact_bps=eff_impact,
                )
            except (ValueError, KeyError, TypeError):
                cost_feas = None

        if cost_feas is not None and not cost_feas.get("feasible", False):
            per_strategy[hz] = {
                "eligible": False,
                "executable": False,
                "reason": "COST_INFEASIBLE",
                "net_reward_risk": round(float(cost_feas.get("net_reward_risk") or 0.0), 4),
                "min_reward_risk": float(getattr(plan, "min_reward_risk", 1.5)),
            }
            continue

        net_rr = float(cost_feas.get("net_reward_risk") or getattr(plan, "min_reward_risk", 1.5)) if cost_feas else float(getattr(plan, "min_reward_risk", 1.5))
        score_margin = mscore - min_score
        per_strategy[hz] = {
            "eligible": True,
            "executable": True,
            "reason": "ELIGIBLE",
            "net_reward_risk": round(net_rr, 4),
            "score_margin": round(score_margin, 2),
            "stop_pct": float(getattr(plan, "stop_pct", 0.0)),
            "target_pct": float(getattr(plan, "target_pct", 0.0)),
            "max_trade_risk_rupees": float(getattr(plan, "max_trade_risk_rupees", 0.0)),
            "exit_policy": "same_day_square_off" if hz == "intraday" else "multi_day_trailing_stop",
        }
        eligible_exec.append((hz, net_rr, score_margin, cost_feas))

    if not eligible_exec:
        reasons = [per_strategy[h]["reason"] for h in _EXECUTABLE_HORIZONS if h in per_strategy]
        top_reason = per_strategy.get(hinted, {}).get("reason") if hinted in per_strategy else (reasons[0] if reasons else "NO_ELIGIBLE_STRATEGY")
        return {
            "symbol": symbol,
            "selected_horizon": None,
            "executable": False,
            "research_only_horizons": research_only_horizons,
            "per_strategy": per_strategy,
            "cost_feasibility": None,
            "rejection_reason": top_reason,
        }

    # Respect explicit eligible executable hint; otherwise pick highest (net R:R, score_margin).
    chosen = next((item for item in eligible_exec if hinted and item[0] == hinted), None)
    if chosen is None:
        eligible_exec.sort(key=lambda item: (-item[1], -item[2], item[0]))
        chosen = eligible_exec[0]
    sel_hz, _, _, sel_cost = chosen
    return {
        "symbol": symbol,
        "selected_horizon": sel_hz,
        "executable": True,
        "research_only_horizons": research_only_horizons,
        "per_strategy": per_strategy,
        "cost_feasibility": sel_cost,
        "rejection_reason": None,
    }


# ---------------------------------------------------------------------------
# 3. News Specialist 5-Class Classification
# ---------------------------------------------------------------------------

def classify_news_evidence(refs: dict[str, Any], symbol: str | None = None) -> dict[str, Any]:
    """Classify supplied news/filing items into 5 deterministic categories.

    Classes: ADVERSE_NEWS, UNVERIFIED_CLAIM, POSITIVE_VERIFIED, ROUTINE_FILING, SECTOR_LEVEL.
    Never manufactures BUY votes; strictly flags adverse news and unverified claims.
    """
    from backend.news_classify import categories, risk_topic, stance

    news = (refs or {}).get("news") or {}
    items = (news.get("headlines") or {}).get("items") or []
    articles = [a for a in (news.get("articles") or []) if isinstance(a, dict)]
    sym_u = str(symbol or "").upper().replace("NSE:", "").replace("BSE:", "").strip()

    counts = {
        "ADVERSE_NEWS": 0,
        "UNVERIFIED_CLAIM": 0,
        "POSITIVE_VERIFIED": 0,
        "ROUTINE_FILING": 0,
        "SECTOR_LEVEL": 0,
    }
    classified: list[dict[str, Any]] = []
    positive_unverified = False

    def _classify_one(
        *,
        title: str,
        verified: bool,
        item_cls: str | None,
        item_stance: str | None,
        item_cat: str | None,
        tags: list[str],
        important: bool,
        source_kind: str,
    ) -> str:
        nonlocal positive_unverified
        title_l = title.casefold()
        cats = [item_cat] if item_cat else list(categories(title))
        cat_set = {str(c).lower() for c in cats if c} | {str(t).lower() for t in tags if t}
        st = (item_stance or stance(title)[0] or "neutral").lower()
        rt = risk_topic(title) if title else None
        is_downgrade = "rating" in cat_set and "downgrade" in title_l

        if (
            st == "negative"
            or rt is not None
            or "governance" in cat_set
            or "legal" in cat_set
            or important
            or is_downgrade
        ):
            return "ADVERSE_NEWS"
        if item_cls in ("rumour", "unverified_allegation"):
            if st == "positive":
                positive_unverified = True
            return "UNVERIFIED_CLAIM"
        if st == "positive":
            if verified and bool(cat_set & POSITIVE_NEWS_CATEGORIES):
                return "POSITIVE_VERIFIED"
            positive_unverified = True
            return "UNVERIFIED_CLAIM"
        if verified or source_kind == "filing":
            return "ROUTINE_FILING"
        if cat_set & {"sector", "macro"}:
            return "SECTOR_LEVEL"
        if sym_u and title and sym_u.casefold() not in title_l:
            return "SECTOR_LEVEL"
        return "ROUTINE_FILING"

    for h in items:
        if not isinstance(h, dict):
            continue
        title = str(h.get("title") or "")
        verified = h.get("verified") is True or str(h.get("item_class") or "") in ("exchange_filing", "regulatory", "company_disclosure")
        tags = list(h.get("tags") or []) if isinstance(h.get("tags"), list) else []
        cls = _classify_one(
            title=title,
            verified=verified,
            item_cls=str(h.get("item_class") or "") or None,
            item_stance=str(h.get("stance") or "") or None,
            item_cat=str(h.get("category") or "") or None,
            tags=tags,
            important=bool(h.get("important")),
            source_kind="filing" if verified else "headline",
        )
        counts[cls] += 1
        classified.append({"class": cls, "verified": verified, "story_id": h.get("story_id"), "category": h.get("category")})

    for a in articles:
        title = str(a.get("title") or a.get("headline") or "")
        kind = str(a.get("kind") or "headline").strip().lower()
        verified = kind == "filing" or a.get("verified") is True
        tags = list(a.get("tags") or []) if isinstance(a.get("tags"), list) else []
        cls = _classify_one(
            title=title,
            verified=verified,
            item_cls="exchange_filing" if kind == "filing" else None,
            item_stance=str(a.get("stance") or "") or None,
            item_cat=None,
            tags=tags,
            important=bool(a.get("important")),
            source_kind=kind,
        )
        counts[cls] += 1
        classified.append({"class": cls, "verified": verified, "kind": kind})

    total = sum(counts.values())
    has_adverse = counts["ADVERSE_NEWS"] > 0
    has_unverified = counts["UNVERIFIED_CLAIM"] > 0 or positive_unverified
    has_pos_verified = counts["POSITIVE_VERIFIED"] > 0
    routine_or_sector_only = (
        total > 0
        and not has_adverse
        and not has_unverified
        and not has_pos_verified
        and (counts["ROUTINE_FILING"] + counts["SECTOR_LEVEL"]) == total
    )
    return {
        "total": total,
        "counts": counts,
        "has_adverse": has_adverse,
        "has_unverified_claim": has_unverified,
        "has_positive_verified": has_pos_verified,
        "routine_or_sector_only": routine_or_sector_only,
        "items": classified,
    }


# ---------------------------------------------------------------------------
# 4. Critical Review Provenance & Disagreement Resolution
# ---------------------------------------------------------------------------

def resolve_evidence_disagreements(
    evidence: dict[str, Any],
    votes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Trace red flags & specialist vote splits to primary evidence provenance.

    Never clears confirmed material red flags (e.g. comparable promoter stake drops),
    primary-source intelligence conflicts, adverse news, or unverified claims.
    """
    ev_refs = (evidence or {}).get("evidence") or {}
    ia = (evidence or {}).get("investor_analysis") or {}
    raw_flags = list(ia.get("red_flags") or ev_refs.get("red_flags") or [])

    material_flags: list[dict[str, Any]] = []
    data_artifacts: list[dict[str, Any]] = []

    for flag in raw_flags:
        if not isinstance(flag, dict):
            continue
        code = str(flag.get("code") or "")
        prov = flag.get("provenance") if isinstance(flag.get("provenance"), dict) else {}
        sev = str(flag.get("severity") or "").upper()
        confirmed = bool(flag.get("confirmed"))
        if confirmed or sev == "CRITICAL":
            material_flags.append({
                "id": flag.get("id"),
                "code": code,
                "severity": sev or "CRITICAL",
                "as_of": flag.get("as_of"),
                "provenance": prov,
                "resolution": "UNRESOLVED_MATERIAL",
            })
        elif code in ("PROMOTER_STAKE_DOWN", "PLEDGE_UP") and prov.get("comparable") is False:
            data_artifacts.append({
                "id": flag.get("id"),
                "code": code,
                "as_of": flag.get("as_of"),
                "provenance": prov,
                "resolution": "DATA_ARTIFACT_TRACE",
            })

    pub_conflicts = [
        {
            "id": item.get("id"),
            "category": item.get("category"),
            "published_at": item.get("published_at"),
            "resolution": "UNRESOLVED_MATERIAL",
        }
        for item in (ev_refs.get("public_intelligence") or [])
        if isinstance(item, dict) and item.get("conflict")
    ]

    news_cls = classify_news_evidence(ev_refs, symbol=(evidence or {}).get("symbol"))
    vote_map = {str(k): str(v).upper() for k, v in (votes or {}).items()}
    core_reject = any(vote_map.get(r) == "REJECT" for r in ("Momentum", "Fundamental Research", "Quantitative", "Critical Review"))
    news_only_hold = (
        bool(vote_map)
        and vote_map.get("News") == "HOLD"
        and not core_reject
        and all(vote_map.get(r) in (None, "APPROVE", "HOLD") for r in ("Momentum", "Fundamental Research", "Quantitative", "Critical Review"))
    )

    if material_flags or pub_conflicts or news_cls["has_adverse"] or news_cls["has_unverified_claim"] or core_reject:
        reasons = []
        if material_flags:
            reasons.append(f"{len(material_flags)} confirmed material red flag(s)")
        if pub_conflicts:
            reasons.append(f"{len(pub_conflicts)} conflicting primary intelligence item(s)")
        if news_cls["has_adverse"]:
            reasons.append("adverse news present")
        if news_cls["has_unverified_claim"]:
            reasons.append("unverified claim present")
        if core_reject:
            reasons.append("core specialist REJECT")
        return {
            "status": "UNRESOLVED_MATERIAL",
            "unresolved_material": True,
            "summary": "; ".join(reasons),
            "material_flags": material_flags,
            "data_artifacts": data_artifacts,
            "primary_conflicts": pub_conflicts,
            "news_classification": news_cls["counts"],
        }

    if news_only_hold and news_cls["routine_or_sector_only"]:
        return {
            "status": "RESOLVED_BY_PRIMARY_EVIDENCE",
            "unresolved_material": False,
            "summary": "News HOLD reflects routine filing or non-adverse sector coverage with zero material red flags or primary conflicts.",
            "material_flags": [],
            "data_artifacts": data_artifacts,
            "primary_conflicts": [],
            "news_classification": news_cls["counts"],
        }

    return {
        "status": "UNRESOLVED_MATERIAL" if vote_map and len(set(vote_map.values())) > 1 else "NO_DISAGREEMENT",
        "unresolved_material": bool(vote_map and len(set(vote_map.values())) > 1),
        "summary": "No material conflicts traced." if not (vote_map and len(set(vote_map.values())) > 1) else "Specialist split without routine/sector-only provenance clearance.",
        "material_flags": [],
        "data_artifacts": data_artifacts,
        "primary_conflicts": [],
        "news_classification": news_cls["counts"],
    }


# ---------------------------------------------------------------------------
# 5. Session Configuration Snapshot & Drift Detection
# ---------------------------------------------------------------------------

def _book_summary(book: Any) -> tuple[dict[str, dict[str, Any]], list[str], int]:
    strat_map: dict[str, dict[str, Any]] = {}
    auth_horizons: list[str] = []
    max_risks: list[int] = []
    for hz in HORIZONS:
        s = book.strategies.get(hz)
        if s is None:
            continue
        is_ro = bool(getattr(s, "research_only", False) or hz == "multibagger")
        is_auth = bool(getattr(s, "authorized", False)) and not is_ro
        risk_val = int(round(float(getattr(s, "max_trade_risk_rupees", 0))))
        if is_auth:
            auth_horizons.append(hz)
            if risk_val > 0:
                max_risks.append(risk_val)
        strat_map[hz] = {
            "authorized": bool(getattr(s, "authorized", False)),
            "research_only": is_ro,
            "capital_rupees": getattr(s, "capital_rupees", None),
            "max_trade_risk_rupees": risk_val,
            "min_score": float(getattr(s, "min_score", 0)),
            "min_reward_risk": float(getattr(s, "min_reward_risk", 0)),
            "stop_pct": float(getattr(s, "stop_pct", 0)),
            "target_pct": float(getattr(s, "target_pct", 0)),
        }
    book_max_risk = max(1, min(250, max(max_risks, default=250)))
    return strat_map, auth_horizons, book_max_risk


def effective_session_defaults(conn: Any) -> dict[str, Any]:
    """Return session defaults aligned with the current Strategy Book (fixing stale risk ceilings)."""
    from backend import strategy_book
    from backend.lifecycle import SessionSettings

    row = conn.execute("SELECT value FROM settings WHERE key='session_defaults'").fetchone()
    base = SessionSettings.model_validate_json(row[0]) if row and row[0] else SessionSettings()
    data = base.model_dump(mode="json")

    book = strategy_book.load(conn)
    _, auth_horizons, book_max_risk = _book_summary(book)
    stale_fields: list[str] = []
    if int(data.get("max_position_risk_rupees") or 0) != book_max_risk:
        stale_fields.append(f"max_position_risk_rupees:{data.get('max_position_risk_rupees')}->{book_max_risk}")
        data["max_position_risk_rupees"] = book_max_risk
    data["strategy_book_authorized_horizons"] = auth_horizons
    data["stale_defaults_reconciled"] = stale_fields
    return data


def build_session_config_snapshot(conn: Any, config: Any) -> dict[str, Any]:
    """Build an immutable, hashed configuration snapshot tying a session to the Strategy Book."""
    from backend import strategy_book

    book = strategy_book.load(conn)
    strat_map, auth_horizons, book_max_risk = _book_summary(book)
    settings_dump = config.model_dump(mode="json") if hasattr(config, "model_dump") else dict(config)
    hash_body = {
        "version": _SNAPSHOT_VERSION,
        "session_settings": settings_dump,
        "strategy_book": strat_map,
        "authorized_horizons": auth_horizons,
        "book_max_risk_rupees": book_max_risk,
    }
    return {
        **hash_body,
        "captured_at": int(time()),
        "snapshot_hash": _stable_hash16(hash_body),
    }


def detect_session_config_drift(conn: Any, session_row: dict[str, Any] | None) -> dict[str, Any]:
    """Compare an active/recent session's settings & snapshot against the live Strategy Book."""
    from backend import strategy_book

    if not session_row:
        return {"stale": False, "has_snapshot": False, "snapshot_hash": None, "current_hash": None, "drift_items": []}
    book = strategy_book.load(conn)
    strat_map, auth_horizons, book_max_risk = _book_summary(book)
    try:
        opening = json.loads(session_row.get("opening") or "{}")
    except (TypeError, ValueError):
        opening = {}
    try:
        sess_settings = json.loads(session_row.get("settings") or "{}")
    except (TypeError, ValueError):
        sess_settings = {}

    snap = opening.get("config_snapshot") if isinstance(opening, dict) else None
    drift_items: list[str] = []
    current_hash = _stable_hash16({
        "strategy_book": strat_map,
        "authorized_horizons": auth_horizons,
        "book_max_risk_rupees": book_max_risk,
    })

    if isinstance(snap, dict) and snap.get("snapshot_hash"):
        if snap.get("authorized_horizons") != auth_horizons:
            drift_items.append(f"authorized_horizons:{snap.get('authorized_horizons')}->{auth_horizons}")
        snap_book = snap.get("strategy_book") or {}
        for hz, cur_cfg in strat_map.items():
            if snap_book.get(hz) != cur_cfg:
                drift_items.append(f"strategy_book.{hz}")
        sess_risk = int(sess_settings.get("max_position_risk_rupees") or 0)
        if sess_risk and sess_risk != book_max_risk:
            drift_items.append(f"max_position_risk_rupees:{sess_risk}->{book_max_risk}")
        return {
            "stale": bool(drift_items),
            "has_snapshot": True,
            "snapshot_hash": snap.get("snapshot_hash"),
            "current_hash": current_hash,
            "drift_items": drift_items,
        }

    # Legacy session without config_snapshot (e.g. a74423b7 created before snapshot versioning)
    drift_items.append("missing_config_snapshot")
    sess_risk = int(sess_settings.get("max_position_risk_rupees") or 0)
    if sess_risk and sess_risk != book_max_risk:
        drift_items.append(f"max_position_risk_rupees:{sess_risk}->{book_max_risk}")
    return {
        "stale": True,
        "has_snapshot": False,
        "snapshot_hash": None,
        "current_hash": current_hash,
        "drift_items": drift_items,
    }


def ceil_spread_bps(spread: Any) -> int:
    val = _finite_float(spread)
    if val is None or val <= 0:
        return 0
    return max(0, min(200, int(ceil(val * 10_000))))
