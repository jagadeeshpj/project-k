"""Per-horizon scoring (DS section 8) and the streaming opportunity pool (DS 7.2, 7.4).

Metric units follow Task 3: returns, *_pct, drawdown and volatility are percent; rel_volume is a ratio;
turnover is rupees. Each horizon reads only its own features, and there is never a combined score.
"""
import heapq
import json
from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite, log10, tanh
from typing import Literal

from backend.market_intelligence import quote_rejection
from backend.shortlist_types import HORIZONS, Candidate

SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_pool(
 horizon TEXT, instrument_key TEXT, symbol TEXT, isin TEXT, score REAL, factors TEXT,
 stage INT DEFAULT 2, entered_at INT, updated_at INT, PRIMARY KEY(horizon, instrument_key));
CREATE INDEX IF NOT EXISTS shortlist_pool_score ON shortlist_pool(horizon, score DESC);
"""
STAGES = {"pool": 2, "detail": 3, "ai": 4}
_QUOTE_KEYS = ("spread", "turnover", "lower_circuit", "upper_circuit", "price", "change_pct")
FUNDAMENTALS_MAX_AGE_DAYS = 135
HISTORY_BUCKETS = ("<63", "63-125", "126-251", ">=252")
_FUNDAMENTAL_HORIZONS = frozenset(("long_term", "multibagger"))
_QUOTE_REJECTION_CODES = {
    "Two-sided order book unavailable": "ORDER_BOOK_UNAVAILABLE",
    "Bid-ask spread exceeds 0.5%": "SPREAD_EXCEEDS_LIMIT",
    "Recorded turnover below ₹500,000": "TURNOVER_BELOW_5L",
    "Circuit limits unavailable": "CIRCUIT_LIMITS_UNAVAILABLE",
    "Price near an exchange circuit limit": "NEAR_CIRCUIT_LIMIT",
    "Previous close unavailable": "PREVIOUS_CLOSE_MISSING",
}


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v)


def _t(x, scale, weight):
    return 0.0 if x is None else weight * tanh(x / scale)


def _liq(turnover):
    return 0.0 if not turnover or turnover <= 0 else 8 * tanh(max(0, log10(turnover) - 5.5) * 7 / 18)


def _history_bucket(metrics: dict, bars: int | None = None) -> str:
    n = bars if _is_number(bars) else metrics.get("bars")
    if _is_number(n):
        if n >= 252:
            return ">=252"
        if n >= 126:
            return "126-251"
        if n >= 63:
            return "63-125"
        return "<63"
    if metrics.get("return_252") is not None:
        return ">=252"
    if metrics.get("return_126") is not None:
        return "126-251"
    if metrics.get("return_63") is not None:
        return "63-125"
    return "<63"


def _fundamentals_status(fundamentals) -> str:
    if not fundamentals:
        return "missing"
    age = fundamentals.get("reported_age_days")
    if _is_number(age) and age > FUNDAMENTALS_MAX_AGE_DAYS:
        return "stale"
    return "fresh"


def _data_completeness(horizon: str, history_bucket: str, fundamentals_status: str,
                       fundamentals, factor_coverage: float) -> float:
    """Separate 0.0..1.0 completeness score (history depth, fundamentals freshness/availability, factor coverage)."""
    hist_score = {">=252": 1.0, "126-251": 0.75, "63-125": 0.5, "<63": 0.25}.get(history_bucket, 0.25)
    fc = max(0.0, min(1.0, float(factor_coverage)))
    if horizon in _FUNDAMENTAL_HORIZONS:
        if fundamentals_status == "missing":
            fund_score = 0.0
        elif fundamentals_status == "stale":
            fund_score = 0.25
        else:
            periods = (fundamentals or {}).get("periods") if isinstance(fundamentals, dict) else None
            if horizon == "multibagger":
                fund_score = 1.0 if (_is_number(periods) and periods >= 3) else min(1.0, max(0.0, float(periods or 0)) / 3.0)
            else:
                fund_score = 1.0
        val = 0.3 * hist_score + 0.3 * fund_score + 0.4 * fc
    else:
        val = 0.4 * hist_score + 0.6 * fc
    return round(max(0.0, min(1.0, val)), 4)


def _quote_rejection_code(why: str) -> str:
    if why in _QUOTE_REJECTION_CODES:
        return _QUOTE_REJECTION_CODES[why]
    if "older than" in why.lower() or "stale" in why.lower():
        return "STALE_QUOTE"
    return "QUOTE_REJECTED"


def _fail(reason: str, rejection_code: str, data_completeness: float):
    return None, {"rejection_code": rejection_code, "data_completeness": data_completeness}, reason


def _evaluate(horizon, metrics, *, quote=None, fundamentals=None, regime=None, settings,
              stale: bool = False, session_date: str | None = None, reference_date: str | None = None,
              bars: int | None = None) -> dict:
    if horizon not in HORIZONS:
        raise ValueError(f"unknown horizon {horizon!r}")
    m = metrics or {}
    hbucket = _history_bucket(m, bars=bars)
    fstatus = _fundamentals_status(fundamentals)

    def reject(reason: str, code: str) -> dict:
        dc = _data_completeness(horizon, hbucket, fstatus, fundamentals, 0.0)
        pts, factors, why = _fail(reason, code, dc)
        return {
            "score": pts,
            "factors": factors,
            "reason": why,
            "rejection_code": code,
            "data_completeness": dc,
            "history_bucket": hbucket,
            "fundamentals_status": fstatus,
        }

    if stale and quote is None:
        return reject(f"Stale daily history ({session_date or 'unknown'} < {reference_date or 'latest'})",
                      "STALE_DAILY_HISTORY")
    turnover = m.get("median_turnover_21")
    f = {}
    extras = {}
    weighted = []
    reason = None
    if horizon == "intraday":
        if m.get("close") is None or m.get("prior_close") in (None, 0) or turnover is None:
            return reject("Daily history unavailable", "DAILY_HISTORY_MISSING")
        if quote is not None:
            q = {**dict.fromkeys(_QUOTE_KEYS), **quote}
            if (why := quote_rejection(q)):
                return reject(why, _quote_rejection_code(why))
            chg, gap, rv, turnover = q["change_pct"], quote.get("gap_pct"), quote.get("rel_volume", m.get("rel_volume")), q["turnover"]
            extras["spread"] = -q["spread"] * 2000
        else:  # no live quote: last session stands in, flagged as an estimate
            if turnover < 500_000:
                return reject("Turnover below 5 lakh", "TURNOVER_BELOW_5L")
            chg, gap, rv = (m["close"] / m["prior_close"] - 1) * 100, None, m.get("rel_volume")
            extras["estimate"] = 1
            reason = "PRE-OPEN ESTIMATE"
        weighted = [
            ("momentum", chg, 25, _t(chg, 3, 25)),
            ("gap", gap, 8, _t(gap, 2, 8)),
            ("rel_volume", rv, 12, _t(None if rv is None else rv - 1, 1.5, 12)),
            ("liquidity", turnover if turnover and turnover > 0 else None, 8, _liq(turnover)),
            ("atr", m.get("atr14_pct"), 5, _t(None if m.get("atr14_pct") is None else m["atr14_pct"] - 1.5, 2, 5)),
        ]
        extras["regime"] = -6 if regime == "BROAD_DECLINE" else 6 if regime == "BROAD_ADVANCE" else 0
    elif horizon == "swing":
        if m.get("return_21") is None or turnover is None:
            return reject("21-session history unavailable", "HISTORY_LT_21")
        if turnover < 500_000:
            return reject("Turnover below 5 lakh", "TURNOVER_BELOW_5L")
        rsi = m.get("rsi_14")
        weighted = [
            ("momentum", m["return_21"], 22, _t(m["return_21"], 8, 22)),
            ("rsi", rsi, 6, _t(None if rsi is None else 50 - abs(rsi - 58), 15, 6) if rsi is not None else 0.0),
            ("sma20", m.get("sma20_dist_pct"), 8, _t(m.get("sma20_dist_pct"), 5, 8)),
            ("breakout", m.get("high_20_breakout"), 6, 6.0 if m.get("high_20_breakout") else 0.0),
            ("rel_volume", m.get("rel_volume"), 8, _t(None if m.get("rel_volume") is None else m["rel_volume"] - 1, 1.5, 8)),
            ("volatility", m.get("vol_21"), 4, -_t(m.get("vol_21"), 4, 4)),
            ("liquidity", turnover if turnover and turnover > 0 else None, 8, _liq(turnover)),
        ]
    elif horizon == "short_term":
        if m.get("return_63") is None or turnover is None:
            return reject("63-session history unavailable", "HISTORY_LT_63")
        if turnover < 1_000_000:
            return reject("Turnover below 10 lakh", "TURNOVER_BELOW_10L")
        d = m.get("dist_52w_high_pct")
        c = m.get("vol_10_50_ratio")
        weighted = [
            ("momentum", m["return_63"], 20, _t(m["return_63"], 15, 20)),
            ("slope", m.get("sma50_slope_pct"), 8, _t(m.get("sma50_slope_pct"), 3, 8)),
            ("near_high", d, 8, -_t(None if d is None else abs(d), 20, 8)),
            ("rel_strength", m.get("rs_63"), 12, _t(m.get("rs_63"), 10, 12)),
            ("contraction", c, 5, _t(None if c is None else 1 - c, 0.5, 5)),
            ("liquidity", turnover if turnover and turnover > 0 else None, 8, _liq(turnover)),
        ]
    elif horizon == "long_term":
        if not fundamentals:
            return reject("Fundamentals unavailable", "FUNDAMENTALS_MISSING")
        if fstatus == "stale":
            return reject(
                f"Fundamentals stale ({int(fundamentals['reported_age_days'])}d > {FUNDAMENTALS_MAX_AGE_DAYS}d)",
                "FUNDAMENTALS_STALE",
            )
        ret = m.get("return_252") if m.get("return_252") is not None else m.get("return_126")
        if ret is None:
            return reject("126-session history unavailable", "HISTORY_LT_126")
        dd, v = m.get("max_drawdown_252"), m.get("vol_21")
        weighted = [
            ("momentum", ret, 14, _t(ret, 30, 14)),
            ("drawdown", dd, 8, -_t(None if dd is None else abs(dd), 30, 8)),
            ("volatility", v, 4, -_t(v, 4, 4)),
            ("liquidity", turnover if turnover and turnover > 0 else None, 8, _liq(turnover)),
            ("roe", fundamentals.get("roe"), 8, _t(fundamentals.get("roe"), 15, 8)),
            ("leverage", fundamentals.get("debt_equity"), 6, -_t(fundamentals.get("debt_equity"), 1, 6)),
            ("growth", fundamentals.get("revenue_growth"), 8, _t(fundamentals.get("revenue_growth"), 15, 8)),
        ]
    elif horizon == "multibagger":
        lo, hi = settings.multibagger_turnover
        price = m.get("close")
        if turnover is None or price is None or not lo <= turnover <= hi or price >= settings.multibagger_max_price:
            return reject("outside multibagger band", "OUTSIDE_MULTIBAGGER_BAND")
        if m.get("return_252") is None:
            return reject("252-session history unavailable", "HISTORY_LT_252")
        if not fundamentals:
            return reject("Fundamentals with 3 reported periods unavailable", "FUNDAMENTALS_MISSING")
        if (fundamentals.get("periods") or 0) < 3:
            return reject("Fundamentals with 3 reported periods unavailable", "FUNDAMENTALS_INSUFFICIENT_PERIODS")
        if fstatus == "stale":
            return reject(
                f"Fundamentals stale ({int(fundamentals['reported_age_days'])}d > {FUNDAMENTALS_MAX_AGE_DAYS}d)",
                "FUNDAMENTALS_STALE",
            )
        weighted = [
            ("rel_strength", m.get("rs_63"), 12, _t(m.get("rs_63"), 10, 12)),
            ("momentum", m["return_252"], 8, _t(m["return_252"], 60, 8)),
            ("earnings", fundamentals.get("earnings_growth"), 14, _t(fundamentals.get("earnings_growth"), 25, 14)),
            ("leverage", fundamentals.get("debt_equity"), 6, -_t(fundamentals.get("debt_equity"), 1, 6)),
            ("ownership", fundamentals.get("ownership_signal"), 5, _t(fundamentals.get("ownership_signal"), 1, 5)),
            ("liquidity", turnover if turnover and turnover > 0 else None, 8, _liq(turnover)),
        ]
    total_weight = sum(w for _k, _raw, w, _v in weighted)
    avail_weight = sum(w for _k, raw, w, _v in weighted if raw is not None)
    sum_avail = sum(v for _k, raw, _w, v in weighted if raw is not None)
    for k, raw, _w, v in weighted:
        f[k] = v if raw is not None else None
    factor_coverage = round(avail_weight / total_weight, 4) if total_weight > 0 else 0.0
    data_completeness = _data_completeness(horizon, hbucket, fstatus, fundamentals, factor_coverage)
    f.update(extras)
    f["factor_coverage"] = factor_coverage
    f["data_completeness"] = data_completeness
    # Do not inflate available factors above total_weight: absent optional factors (e.g. pre-open gap,
    # <252-bar near_high) contribute 0.0 neutral so strong candidates are not clipped to 100.0.
    pts = max(0.0, min(100.0, 50 + sum_avail + sum(extras.values())))
    return {
        "score": pts,
        "factors": f,
        "reason": reason,
        "rejection_code": None,
        "data_completeness": data_completeness,
        "history_bucket": hbucket,
        "fundamentals_status": fstatus,
    }


def evaluate_horizon_diagnostics(horizon, metrics, *, quote=None, fundamentals=None, regime=None, settings,
                                 stale: bool = False, session_date: str | None = None,
                                 reference_date: str | None = None, bars: int | None = None) -> dict:
    """Return structured evaluation diagnostics including score, factors, reason, rejection_code,
    data_completeness, history_bucket, and fundamentals_status."""
    return _evaluate(horizon, metrics, quote=quote, fundamentals=fundamentals, regime=regime, settings=settings,
                     stale=stale, session_date=session_date, reference_date=reference_date, bars=bars)


def score(horizon, metrics, *, quote=None, fundamentals=None, regime=None, settings,
          stale: bool = False, session_date: str | None = None, reference_date: str | None = None):
    """Return (score 0-100 or None, factors, reason). Missing or stale required input -> (None, {}, reason)."""
    diag = _evaluate(horizon, metrics, quote=quote, fundamentals=fundamentals, regime=regime, settings=settings,
                     stale=stale, session_date=session_date, reference_date=reference_date)
    if diag["score"] is None:
        return None, {}, diag["reason"]
    return diag["score"], diag["factors"], diag["reason"]


@dataclass(frozen=True)
class Promotion:
    horizon: str
    instrument_key: str
    symbol: str
    stage: Literal["detail", "ai"]
    score: float
    rank: int


def _identity(c):
    return c.isin or c.instrument_key


def _order(c):
    """MR-51: best score first, ties by instrument_key, so the result never depends on offer order."""
    return -c.score, c.instrument_key


def primary_listing(candidates: Iterable[Candidate]) -> list[Candidate]:
    """One listing per ISIN, preferring NSE_EQ; order of first appearance is kept."""
    best = {}
    for c in candidates:
        cur = best.get(_identity(c))
        if cur is None or (c.instrument_key.startswith("NSE_EQ|") and not cur.instrument_key.startswith("NSE_EQ|")):
            best[_identity(c)] = c
    return list(best.values())


class Pool:
    def __init__(self, quotas, *, prior_cutoffs=None, hysteresis=2.0, warmup=500):
        self.quotas, self.hyst, self.warmup = quotas, hysteresis, warmup
        self.prior = prior_cutoffs or {}
        self.items = {h: {} for h in HORIZONS}   # identity -> Candidate
        self.members = {h: {"detail": set(), "ai": set()} for h in HORIZONS}
        self.offers = dict.fromkeys(HORIZONS, 0)
        self._nse = {h: set() for h in HORIZONS}  # identities whose NSE listing scored this cycle
        self._demoted = []
        self._cut_cache = {h: {} for h in HORIZONS}
        self._worst = dict.fromkeys(HORIZONS)  # (order_tuple, ident) of weakest item in items[h]

    def _invalidate(self, h):
        self._cut_cache[h].clear()
        self._worst[h] = None

    def _ensure_worst(self, h):
        w = self._worst[h]
        if w is None and self.items[h]:
            items = self.items[h]
            ident = max(items, key=lambda i: _order(items[i]))
            w = (_order(items[ident]), ident)
            self._worst[h] = w
        return w

    def _scores(self, h):
        return [c.score for c in self.items[h].values()]

    def cutoff(self, horizon, stage, exclude=None):
        if exclude is None:
            cached = self._cut_cache[horizon].get(stage)
            if cached is not None or stage in self._cut_cache[horizon]:
                return cached
        n = self.quotas.get(horizon, {}).get(stage, 0)
        scores = [c.score for i, c in self.items[horizon].items() if i != exclude]  # entry is judged against the others
        cur = heapq.nlargest(n, scores)[-1] if n and len(scores) >= n else None
        prior = self.prior.get(horizon, {}).get(stage)
        val = cur if cur is not None else prior
        if exclude is None:
            self._cut_cache[horizon][stage] = val
        return val

    def cutoffs(self):
        return {h: {s: self.cutoff(h, s) for s in ("pool", "detail", "ai")} for h in HORIZONS}

    def ranked(self, horizon):
        return sorted(self.items[horizon].values(), key=_order)

    def demotions(self):
        """Drain (horizon, instrument_key) pairs that fell out of a stage since the last call."""
        out, self._demoted = self._demoted, []
        return out

    def _drop(self, h, ident):
        c = self.items[h].pop(ident)
        self._invalidate(h)
        for stage, s in self.members[h].items():
            if ident in s:
                s.discard(ident)
                self._demoted.append((h, c.instrument_key))

    def offer(self, candidate):
        h, ident = candidate.horizon, _identity(candidate)
        if h not in self.items:
            raise ValueError(f"unknown horizon {h!r}")
        self.offers[h] += 1
        items = self.items[h]
        old = items.get(ident)
        nse = candidate.instrument_key.startswith("NSE_EQ|")
        if candidate.score is None:
            if nse:
                self._nse[h].discard(ident)
            if old and old.instrument_key == candidate.instrument_key:  # MR-52: never the sibling listing
                self._drop(h, ident)
            return []
        if not nse and (ident in self._nse[h] or (old and old.instrument_key != candidate.instrument_key)):
            return []  # the NSE listing represents this ISIN, even after the cap evicted it
        cap = self.quotas.get(h, {}).get("pool", 0)
        if old is None and cap > 0 and len(items) >= cap:
            worst = self._ensure_worst(h)
            if worst is not None and (-candidate.score, candidate.instrument_key) >= worst[0]:
                if nse:
                    self._nse[h].add(ident)
                return []  # O(1) reject: weaker than current worst item in full pool
        if nse:
            self._nse[h].add(ident)
        items[ident] = candidate
        self._invalidate(h)
        if len(items) > cap:
            worst = max(items, key=lambda i: _order(items[i]))
            self._drop(h, worst)
            if worst == ident:
                return []
        promotions = []
        for stage in ("detail", "ai"):
            cut, members = self.cutoff(h, stage), self.members[h][stage]
            if ident in members:
                if cut is not None and candidate.score < cut - self.hyst:
                    members.discard(ident)
                    self._demoted.append((h, candidate.instrument_key))
                continue
            if not self.quotas.get(h, {}).get(stage):
                continue
            if cut is None and (self.prior.get(h, {}).get(stage) is not None or self.offers[h] < self.warmup):
                continue  # cold start: wait for warm-up unless a prior cutoff exists
            if self.offers[h] < self.warmup and self.prior.get(h, {}).get(stage) is None:
                continue
            entry = self.cutoff(h, stage, exclude=ident)
            entry_threshold = min(100.0, entry + self.hyst) if entry is not None else None
            if entry_threshold is None or candidate.score >= entry_threshold:
                if stage == "ai" and ident not in self.members[h]["detail"]:
                    continue
                members.add(ident)
                rnk = 1 + sum(_order(c) < _order(candidate) for c in items.values())  # only when promoting
                promotions.append(Promotion(h, candidate.instrument_key, candidate.symbol, stage, candidate.score, rnk))
                if len(members) > self.quotas[h][stage]:  # full stage: the weakest member makes room (never over quota)
                    worst = max(members, key=lambda i: _order(items[i]))
                    members.discard(worst)
                    if stage == "detail":
                        self.members[h]["ai"].discard(worst)
                    self._demoted.append((h, items[worst].instrument_key))
                    promotions = [x for x in promotions if x.instrument_key != items[worst].instrument_key or x.stage != stage]
        return promotions

    def fill_open_stages(self, horizon: str) -> list[Promotion]:
        """Promote top-ranked items into under-filled detail/ai slots after warmup completes."""
        if self.offers.get(horizon, 0) < self.warmup:
            return []
        ranked = self.ranked(horizon)
        promotions: list[Promotion] = []
        for stage in ("detail", "ai"):
            quota = self.quotas.get(horizon, {}).get(stage, 0)
            members = self.members[horizon][stage]
            if not quota or len(members) >= quota:
                continue
            for rnk, cand in enumerate(ranked, start=1):
                if len(members) >= quota:
                    break
                ident = _identity(cand)
                if ident in members:
                    continue
                if stage == "ai" and ident not in self.members[horizon]["detail"]:
                    continue
                members.add(ident)
                promotions.append(Promotion(horizon, cand.instrument_key, cand.symbol, stage, cand.score, rnk))
        return promotions


def persist_pool(conn, pool, *, now):
    rows = []
    for h in HORIZONS:
        for ident, c in pool.items[h].items():
            stage = STAGES["ai"] if ident in pool.members[h]["ai"] else STAGES["detail"] if ident in pool.members[h]["detail"] else STAGES["pool"]
            rows.append((h, c.instrument_key, c.symbol, c.isin, c.score, json.dumps(c.factors), stage, now, now))
    from backend.shortlist_store import tx
    with tx(conn):
        conn.execute("DELETE FROM shortlist_pool")
        for i in range(0, len(rows), 250):
            conn.executemany("INSERT INTO shortlist_pool(horizon,instrument_key,symbol,isin,score,factors,stage,entered_at,updated_at)"
                             " VALUES(?,?,?,?,?,?,?,?,?)", rows[i:i + 250])
    return len(rows)


def load_pool(conn, quotas, *, prior_cutoffs=None):
    pool = Pool(quotas, prior_cutoffs=prior_cutoffs)
    for h, key, sym, isin, sc, factors, stage in conn.execute(
            "SELECT horizon,instrument_key,symbol,isin,score,factors,stage FROM shortlist_pool WHERE horizon IN (%s)" % ",".join("?" * len(HORIZONS)), HORIZONS):
        c = Candidate(h, key, sym, isin, sc, json.loads(factors or "{}"), None)
        pool.items[h][_identity(c)] = c
        for name in ("detail", "ai"):
            if stage >= STAGES[name]:
                pool.members[h][name].add(_identity(c))
    pool.offers = dict.fromkeys(HORIZONS, pool.warmup)  # a restored pool is already warm
    return pool
