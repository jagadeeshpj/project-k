"""NEXUS PRO v3 — Hybrid AI Investment Intelligence Architecture.

Layers cleanly on top of backend/fast_path.py without modifying existing safety locks:
- Upstox remains strictly READ-ONLY; REAL_ORDERS_PERMITTED stays False.
- Zero autonomous order execution; every proposal requires manual confirmation + revalidation.
- Risk Guardian remains 100% deterministic and LLM-independent.
- Missing, stale, or contradictory mandatory evidence fails closed.
"""

from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
import math
from time import time
from typing import Literal


class AIExecutionMode(str, Enum):
    DETERMINISTIC = "DETERMINISTIC"
    HYBRID = "HYBRID"
    FULL_AI = "FULL_AI"


Horizon = Literal["SHORT_TERM", "SWING", "LONG_TERM"]
InferenceSource = Literal["fresh_ai", "cached_ai", "local_fast_ai", "deterministic_fallback"]


# Official Upstox V3 Standard Plan combined subscription limits
MAX_LTPC_SOLO = 5000
MAX_FULL_SOLO = 2000
MAX_LTPC_COMBINED = 2000
MAX_FULL_COMBINED = 1500
MAX_BULK_REST_KEYS = 500
MAX_REQ_PER_SEC = 50


@dataclass(slots=True)
class SubscriptionAllocation:
    ltpc: list[str] = field(default_factory=list)
    full: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)

    def utilization(self) -> dict:
        mixed = bool(self.ltpc and self.full)
        return {
            "mode": "combined" if mixed else "solo",
            "ltpc_used": len(self.ltpc),
            "ltpc_limit": MAX_LTPC_COMBINED if mixed else MAX_LTPC_SOLO,
            "full_used": len(self.full),
            "full_limit": MAX_FULL_COMBINED if mixed else MAX_FULL_SOLO,
            "dropped": len(self.dropped),
        }


class UpstoxCombinedLimitAllocator:
    """Allocates NSE/BSE instruments within Upstox V3 Standard combined limits."""

    def allocate(self, tier3_positions: list[str], tier2_candidates: list[str], tier1_broad: list[str]) -> SubscriptionAllocation:
        seen: set[str] = set()
        alloc = SubscriptionAllocation()

        def dedupe(items):
            out = []
            for k in items:
                if k and k not in seen:
                    seen.add(k)
                    out.append(k)
            return out

        t3 = dedupe(tier3_positions)
        t2 = dedupe(tier2_candidates)
        t1 = dedupe(tier1_broad)

        # Tier 3 (open positions / active proposals) always get priority in Full mode
        full_budget = MAX_FULL_COMBINED if t1 else MAX_FULL_SOLO
        for k in t3 + t2:
            if len(alloc.full) < full_budget:
                alloc.full.append(k)
            else:
                alloc.dropped.append(k)

        ltpc_budget = MAX_LTPC_COMBINED if alloc.full else MAX_LTPC_SOLO
        for k in t1:
            if len(alloc.ltpc) < ltpc_budget:
                alloc.ltpc.append(k)
            else:
                alloc.dropped.append(k)
        return alloc


class MaterialChangeGate:
    """Prevents burning LLM calls on unchanged ticks; triggers only on material state changes."""

    def __init__(self, *, price_pct_threshold: float = 1.0, rvol_threshold: float = 1.5, min_cooldown_s: float = 60.0):
        self.price_pct_threshold = price_pct_threshold
        self.rvol_threshold = rvol_threshold
        self.min_cooldown_s = min_cooldown_s
        self._last: dict[str, dict] = {}

    def should_research(self, symbol: str, *, price: float, rvol: float = 0.0,
                        news_hash: str = "", bar_regime: str = "",
                        position_risk: bool = False, evidence_expired: bool = False,
                        now: float | None = None) -> tuple[bool, str]:
        ts = time() if now is None else now
        if position_risk:
            self._record(symbol, price, news_hash, bar_regime, ts)
            return True, "position_risk_trigger"
        if evidence_expired:
            self._record(symbol, price, news_hash, bar_regime, ts)
            return True, "evidence_expired"
        prev = self._last.get(symbol)
        if prev is None:
            self._record(symbol, price, news_hash, bar_regime, ts)
            return True, "initial_research"
        if news_hash and news_hash != prev["news_hash"]:
            self._record(symbol, price, news_hash, bar_regime, ts)
            return True, "new_verified_news"
        if bar_regime and bar_regime != prev["bar_regime"]:
            self._record(symbol, price, news_hash, bar_regime, ts)
            return True, "regime_flip"
        if ts - prev["at"] < self.min_cooldown_s:
            return False, "cooldown"
        if prev["price"] > 0 and abs(price - prev["price"]) / prev["price"] * 100.0 >= self.price_pct_threshold:
            self._record(symbol, price, news_hash, bar_regime, ts)
            return True, "price_threshold_cross"
        if rvol >= self.rvol_threshold:
            self._record(symbol, price, news_hash, bar_regime, ts)
            return True, "rvol_spike"
        return False, "no_material_change"

    def _record(self, symbol: str, price: float, news_hash: str, bar_regime: str, ts: float) -> None:
        self._last[symbol] = {"price": price, "news_hash": news_hash, "bar_regime": bar_regime, "at": ts}


REQUIRED_CONSENSUS_ROLES = ("Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review")
_APPROVE_DECISIONS = frozenset({"APPROVE", "APPROVE_RECOMMENDATION", "BUY"})
_DISSENT_DECISIONS = frozenset({"HOLD", "REJECT", "CHALLENGE", "BLOCK_RECOMMENDATION"})


def _normalize_rationale(text: object) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join(text.strip().lower().split())


def _extract_decision(report: dict | None) -> str:
    if not isinstance(report, dict):
        return "INCOMPLETE"
    raw = report.get("decision")
    if raw is None or raw == "":
        raw = report.get("verdict")
    return str(raw).strip().upper() if raw is not None and str(raw).strip() else "INCOMPLETE"


def _extract_evidence(report: dict | None) -> tuple[str, ...]:
    if not isinstance(report, dict):
        return ()
    raw = report.get("evidence")
    if raw is None:
        raw = report.get("evidence_refs")
    if not raw:
        return ()
    return tuple(sorted({str(x).strip() for x in raw if x is not None and str(x).strip()}))


def _extract_input_hash(report: dict | None) -> str:
    if not isinstance(report, dict):
        return ""
    raw = report.get("input_hash")
    if raw is None or raw == "":
        raw = report.get("evidence_hash")
    return str(raw).strip() if raw is not None else ""


def _cluster_count(
    roles: list[str],
    reports: dict,
    *,
    collapse_single_evidence: bool = False,
) -> int:
    if not roles:
        return 0
    parent = {r: r for r in roles}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by_hash: dict[str, str] = {}
    by_rationale: dict[str, str] = {}
    by_single_ev: dict[tuple[str, ...], str] = {}
    single_ev_counts = Counter(
        ev for r in roles if len(ev := _extract_evidence(reports.get(r))) == 1
    )

    for r in roles:
        rep = reports.get(r)
        h = _extract_input_hash(rep)
        if h:
            if h in by_hash:
                union(r, by_hash[h])
            else:
                by_hash[h] = r
        rt = _normalize_rationale(rep.get("rationale") if isinstance(rep, dict) else None)
        if rt:
            if rt in by_rationale:
                union(r, by_rationale[rt])
            else:
                by_rationale[rt] = r
        if collapse_single_evidence:
            ev = _extract_evidence(rep)
            if len(ev) == 1 and single_ev_counts[ev] >= 3:
                if ev in by_single_ev:
                    union(r, by_single_ev[ev])
                else:
                    by_single_ev[ev] = r

    return len({find(r) for r in roles})


def classify_consensus(reports: dict) -> dict:
    """Deterministically classify multi-agent consensus and prevent false agreement.

    States:
    - INDEPENDENT_AGREEMENT
    - SHARED_SOURCE_AGREEMENT
    - CORRELATED_REASONING
    - GENUINE_DISAGREEMENT
    - INSUFFICIENT_EVIDENCE
    """
    reports = reports or {}
    decisions = {r: _extract_decision(reports.get(r)) for r in REQUIRED_CONSENSUS_ROLES}
    missing = [r for r in REQUIRED_CONSENSUS_ROLES if r not in reports or not isinstance(reports.get(r), dict) or decisions[r] == "INCOMPLETE"]
    present = [r for r in REQUIRED_CONSENSUS_ROLES if r not in missing]

    cited_sets = [_extract_evidence(reports.get(r)) for r in present]
    non_empty_cited = [cs for cs in cited_sets if cs]
    unique_evidence_scopes = len(set(non_empty_cited))

    input_hashes = [_extract_input_hash(reports.get(r)) for r in present]
    non_empty_hashes = [h for h in input_hashes if h]
    unique_input_hashes = len(set(non_empty_hashes))

    rationales = [_normalize_rationale(reports[r].get("rationale")) for r in present]
    non_empty_rationales = [rt for rt in rationales if rt]
    unique_rationales = len(set(non_empty_rationales))

    approving = [r for r in present if decisions[r] in _APPROVE_DECISIONS]
    dissenting = [r for r in present if decisions[r] in _DISSENT_DECISIONS]

    max_hash_dup = max(Counter(non_empty_hashes).values(), default=0)
    max_rat_dup = max(Counter(non_empty_rationales).values(), default=0)
    single_ev_counts = Counter(cs for cs in non_empty_cited if len(cs) == 1)
    shared_source = any(count >= 3 for count in single_ev_counts.values())

    all_approve = len(approving) == len(REQUIRED_CONSENSUS_ROLES)
    all_same_decision = len(present) == len(REQUIRED_CONSENSUS_ROLES) and len(set(decisions[r] for r in present)) == 1

    if missing:
        classification = "INSUFFICIENT_EVIDENCE"
        confirmations = _cluster_count(approving, reports)
        reason = f"Missing or incomplete specialist reviews: {', '.join(missing)}"
    elif approving and dissenting:
        classification = "GENUINE_DISAGREEMENT"
        confirmations = _cluster_count(approving, reports)
        reason = (
            f"Approving ({', '.join(approving)}) and dissenting ({', '.join(dissenting)}) "
            "specialist decisions both present"
        )
    elif max_hash_dup >= 3 or max_rat_dup >= 3:
        classification = "CORRELATED_REASONING"
        target_roles = approving if approving else present
        confirmations = _cluster_count(target_roles, reports, collapse_single_evidence=True)
        causes = []
        if max_hash_dup >= 3:
            causes.append(f"{max_hash_dup} roles share identical input_hash")
        if max_rat_dup >= 3:
            causes.append(f"{max_rat_dup} roles share identical normalized rationale")
        reason = "Correlated reasoning detected: " + "; ".join(causes)
    elif shared_source:
        classification = "SHARED_SOURCE_AGREEMENT"
        target_roles = approving if approving else present
        confirmations = _cluster_count(target_roles, reports, collapse_single_evidence=True)
        shared_keys = [cs[0] for cs, count in single_ev_counts.items() if count >= 3]
        reason = f">=3 roles rely on the exact same single evidence key: {', '.join(shared_keys)}"
    elif all_approve or all_same_decision:
        classification = "INDEPENDENT_AGREEMENT"
        target_roles = approving if approving else present
        confirmations = _cluster_count(target_roles, reports)
        reason = "All 5 required specialists agree without correlated hashes, rationales, or single-source overlap"
    else:
        classification = "GENUINE_DISAGREEMENT"
        confirmations = 0
        reason = "Mixed non-approving specialist decisions without unanimous consensus"

    return {
        "classification": classification,
        "independent_confirmations": max(0, min(len(REQUIRED_CONSENSUS_ROLES), int(confirmations))),
        "unique_evidence_scopes": unique_evidence_scopes,
        "unique_input_hashes": unique_input_hashes,
        "unique_rationales": unique_rationales,
        "reason": reason,
    }


def synthesize_hybrid(symbol: str, reports: dict, *,
                      inference_source: InferenceSource = "deterministic_fallback",
                      provider: str | None = None, model: str | None = None,
                      evidence_age_s: float = 0.0, ttl_s: float = 300.0,
                      now: float | None = None) -> dict:
    """Main Brain synthesis with disagreement + correlated-evidence detection (never blind averaging)."""
    ts = time() if now is None else now
    required_roles = REQUIRED_CONSENSUS_ROLES
    missing = [r for r in required_roles if r not in reports or reports[r].get("decision") == "INCOMPLETE"]
    decisions = {r: reports[r]["decision"] for r in required_roles if r in reports}
    dissent = {r: d for r, d in decisions.items() if d in {"HOLD", "REJECT", "CHALLENGE", "BLOCK_RECOMMENDATION"}}

    consensus = classify_consensus(reports)
    classification = consensus["classification"]
    # Correlated-evidence / correlated-reasoning check
    correlated = classification in {"CORRELATED_REASONING", "SHARED_SOURCE_AGREEMENT"}

    cr = reports.get("Critical Review") or {}
    cr_blocked = cr.get("decision") in {"REJECT", "BLOCK_RECOMMENDATION"} or bool(cr.get("unresolved_risks"))

    if missing:
        action = "INSUFFICIENT_DATA"
    elif cr_blocked or "REJECT" in decisions.values():
        action = "BLOCKED"
    elif all(d in {"APPROVE", "APPROVE_RECOMMENDATION"} for d in decisions.values()) and cr.get("objections_checked"):
        action = "BUY_CANDIDATE" if classification == "INDEPENDENT_AGREEMENT" else "WATCH"
    elif any(d == "HOLD" for d in decisions.values()):
        action = "WATCH" if not cr.get("unresolved_risks") else "HOLD"
    else:
        action = "HOLD"

    return {
        "symbol": symbol,
        "action": action,
        "missing": missing,
        "dissent": dissent,
        "disagreement_detected": bool(dissent and any(d in {"APPROVE", "APPROVE_RECOMMENDATION"} for d in decisions.values())),
        "correlated_evidence_warning": correlated,
        "consensus_classification": classification,
        "independent_confirmations": consensus["independent_confirmations"],
        "inference_source": inference_source,
        "provider": provider,
        "model": model,
        "evidence_age_s": round(evidence_age_s, 2),
        "expires_at": ts + ttl_s,
    }


def evaluate_sell_thesis(symbol: str, *, horizon: Horizon, entry_price: float, current_price: float,
                         stop_loss: float, thesis_intact: bool, material_adverse_news: bool = False,
                         intraday_noise_only: bool = False, stale_data: bool = False) -> dict:
    """Horizon-aware SELL/protection assessment (never exits long-term thesis on intraday noise)."""
    if stale_data or current_price <= 0 or entry_price <= 0:
        return {"symbol": symbol, "horizon": horizon, "action": "INSUFFICIENT_DATA", "reason": "Stale or invalid price"}
    if current_price <= stop_loss:
        return {"symbol": symbol, "horizon": horizon, "action": "URGENT_REVIEW", "reason": "Stop-loss breached"}
    if material_adverse_news:
        return {"symbol": symbol, "horizon": horizon, "action": "EXIT_CANDIDATE", "reason": "Material adverse event"}
    if not thesis_intact:
        return {"symbol": symbol, "horizon": horizon, "action": "TRIM" if horizon == "LONG_TERM" else "EXIT_CANDIDATE",
                "reason": "Original BUY thesis invalidated"}
    if intraday_noise_only and horizon in {"SWING", "LONG_TERM"}:
        return {"symbol": symbol, "horizon": horizon, "action": "HOLD", "reason": f"Intraday noise ignored for {horizon} thesis"}
    pnl_pct = (current_price - entry_price) / entry_price * 100.0
    if pnl_pct >= 10.0 and horizon == "SHORT_TERM":
        return {"symbol": symbol, "horizon": horizon, "action": "PROTECT", "reason": "Lock in intraday gains via trailing stop"}
    return {"symbol": symbol, "horizon": horizon, "action": "HOLD", "reason": "Thesis intact"}


def rank_capital_allocation(candidates: list[dict], *, available_cash: float,
                            max_sector_pct: float = 30.0, current_sector_exposure: dict | None = None) -> list[dict]:
    """Ranks BUY_CANDIDATE opportunities by risk-adjusted score after realistic Indian cost estimate."""
    exp = current_sector_exposure or {}
    # Conservative NSE equity delivery round-trip statutory/brokerage/slippage drag (~0.25%)
    round_trip_cost_pct = 0.25
    ranked = []
    for c in candidates:
        rr = float(c.get("reward_risk") or 0.0)
        entry = float(c.get("entry_price") or 0.0)
        qty = int(c.get("qty") or 0)
        cost = entry * qty
        sector = str(c.get("sector") or "UNKNOWN")
        if available_cash <= 0 or cost <= 0 or cost > available_cash:
            continue
        sec_after = (float(exp.get(sector, 0.0)) + cost) / max(1.0, available_cash + sum(exp.values())) * 100.0
        if sec_after > max_sector_pct:
            continue
        net_score = round(float(c.get("base_score") or 0.0) * min(2.0, max(0.5, rr)) - round_trip_cost_pct * 10.0, 2)
        ranked.append({**c, "net_allocation_score": net_score, "estimated_cost_pct": round_trip_cost_pct,
                       "sector_exposure_after_pct": round(sec_after, 1)})
    return sorted(ranked, key=lambda x: (-x["net_allocation_score"], x["symbol"]))


def rank_multi_strategy_opportunities(
    opportunities: list[dict],
    *,
    available_cash_paise: int,
    portfolio_equity_paise: int,
    existing_positions: list[dict] | None = None,
    max_sector_pct: float = 30.0,
    max_portfolio_exposure_pct: float = 60.0,
) -> list[dict]:
    """Delegate cross-symbol, multi-strategy ranking to central strategy_arbitration."""
    from backend.strategy_arbitration import rank_competing_opportunities

    return rank_competing_opportunities(
        opportunities,
        available_cash_paise=available_cash_paise,
        portfolio_equity_paise=portfolio_equity_paise,
        existing_positions=existing_positions,
        max_sector_pct=max_sector_pct,
        max_portfolio_exposure_pct=max_portfolio_exposure_pct,
    )


def revalidate_manual_proposal(proposal: dict, *, live_price: float, quote_age_s: float,
                               available_cash: float, emergency_stop: bool,
                               max_quote_age_s: float = 15.0, now: float | None = None) -> tuple[bool, list[str]]:
    """Confirmation-time deterministic revalidation for every manual paper order."""
    ts = time() if now is None else now
    reasons = []
    if emergency_stop:
        reasons.append("Emergency Stop is active")
    if ts > float(proposal.get("expires_at") or 0.0):
        reasons.append("Proposal has expired")
    if quote_age_s > max_quote_age_s or live_price <= 0 or not math.isfinite(live_price):
        reasons.append("Live quote is stale or invalid")
    qty = int(proposal.get("qty") or 0)
    if qty <= 0 or (proposal.get("side") == "BUY" and live_price * qty > available_cash):
        reasons.append("Insufficient available paper cash")
    return (len(reasons) == 0), reasons


class OutcomeAttributionLedger:
    """Tracks recommendation -> fill -> exit with MFE/MAE, win rate, profit factor, and walk-forward guard."""

    def __init__(self) -> None:
        self.trades: list[dict] = []

    def record(self, *, symbol: str, strategy: Horizon, entry_ts: float, exit_ts: float,
               entry_price: float, exit_price: float, qty: int, cost_rupees: float,
               mfe_pct: float = 0.0, mae_pct: float = 0.0) -> None:
        if exit_ts < entry_ts:
            raise ValueError("Look-ahead violation: exit_ts precedes entry_ts")
        gross = (exit_price - entry_price) * qty
        net = gross - cost_rupees
        self.trades.append({
            "symbol": symbol, "strategy": strategy, "entry_ts": entry_ts, "exit_ts": exit_ts,
            "net_pnl": round(net, 2), "mfe_pct": round(mfe_pct, 2), "mae_pct": round(mae_pct, 2),
        })

    def summary(self) -> dict:
        n = len(self.trades)
        if n == 0:
            return {"n": 0, "win_rate_pct": 0.0, "profit_factor": 0.0, "net_pnl": 0.0, "max_drawdown": 0.0}
        wins = [t["net_pnl"] for t in self.trades if t["net_pnl"] > 0]
        losses = [abs(t["net_pnl"]) for t in self.trades if t["net_pnl"] < 0]
        equity = peak = max_dd = 0.0
        for t in sorted(self.trades, key=lambda x: x["exit_ts"]):
            equity += t["net_pnl"]
            if equity > peak:
                peak = equity
            if peak - equity > max_dd:
                max_dd = peak - equity
        return {
            "n": n,
            "win_rate_pct": round(len(wins) / n * 100.0, 1),
            "profit_factor": round(sum(wins) / sum(losses), 2) if losses else (float("inf") if wins else 0.0),
            "net_pnl": round(sum(t["net_pnl"] for t in self.trades), 2),
            "max_drawdown": round(max_dd, 2),
        }

    def walk_forward_split(self, train_ratio: float = 0.7) -> tuple[list[dict], list[dict]]:
        ordered = sorted(self.trades, key=lambda x: x["entry_ts"])
        cut = int(len(ordered) * max(0.1, min(0.9, train_ratio)))
        return ordered[:cut], ordered[cut:]
