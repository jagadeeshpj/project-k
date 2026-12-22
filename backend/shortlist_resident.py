"""Resident shortlist generation (MR-61, performance packages 4 and 8).

Per-listing feature vectors stay in memory, refreshed chunk by chunk from shortlist_features. A rebuild ranks every
horizon in one pass over that memory (the same rank.score, no SQLite and no network) and publishes an immutable
Snapshot by swapping one reference: a reader sees the previous generation or the new one, never a half-built one.

The result is the exact top-N per horizon that the streaming Pool converges to: one listing per ISIN (NSE preferred,
a BSE listing stands in only when its NSE sibling scores None, MR-52) and ties broken by instrument_key (MR-51).
It is a read model only: promotions, hysteresis, Stage 3/4 dispatch and gates stay with the pipeline's Pool.
"""
import heapq
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from backend import shortlist_rank as rank
from backend.shortlist_types import HORIZONS, Candidate


@dataclass(frozen=True)
class Snapshot:
    generation: int
    built_at: float
    listings: int                              # feature vectors ranked
    horizons: Mapping[str, tuple[Candidate, ...]]  # best first, at most the pool quota per horizon
    scored: Mapping[str, int]                  # listings with a score per horizon (before one-per-ISIN)
    session_dates: Mapping[str, str | None] = MappingProxyType({})  # instrument_key -> bar session_date
    excluded: Mapping[str, Mapping[str, int]] = MappingProxyType({})
    stale_examples: Mapping[str, tuple[Mapping[str, object], ...]] = MappingProxyType({})
    reference: Mapping[str, str] = MappingProxyType({})


class ResidentShortlist:
    def __init__(self):
        self._rows: dict[str, tuple] = {}      # instrument_key -> (metrics, symbol, isin, fundamentals, session_date)
        self._lock = threading.Lock()          # guards _rows
        self._build = threading.Lock()         # one rebuild at a time, so generations only move forward
        self._generation = 0
        self._snapshot: Snapshot | None = None

    def update(self, rows: Iterable, listings: Mapping[str, dict], fundamentals: Mapping[str, dict | None]) -> None:
        """Replace the vectors of the listings in `rows` (FeatureRow); everything else is kept as it is."""
        fresh = {}
        for r in rows:
            u = listings.get(r.instrument_key) or {}
            fresh[r.instrument_key] = (
                r.metrics, u.get("symbol") or r.symbol, u.get("isin"),
                fundamentals.get(r.instrument_key), getattr(r, "session_date", None),
            )
        with self._lock:
            self._rows.update(fresh)

    def retain(self, keys) -> None:
        """Forget listings that left the universe."""
        with self._lock:
            for key in self._rows.keys() - set(keys):
                del self._rows[key]

    def current(self) -> Snapshot | None:
        return self._snapshot

    def rebuild(self, quotas, *, settings, now: float, quotes: Mapping[str, dict] | None = None, regime=None,
                reference: Mapping[str, str] | None = None) -> Snapshot:
        with self._build:
            with self._lock:
                items = list(self._rows.items())   # updates during the build go to the next generation
            score, quotes = rank.score, quotes or {}
            ref_map = dict(reference) if reference else {}
            if not ref_map:
                latest_all = max((entry[4] for _k, entry in items if entry[4]), default="")
                if latest_all:
                    ref_map = {"NSE": latest_all, "BSE": latest_all}
            fallback_ref = max(ref_map.values(), default="")
            horizons, scored, excluded, stale_examples = {}, {}, {}, {}
            for h in HORIZONS:
                n = quotas.get(h, {}).get("pool", 0)
                best, count = {}, 0
                exc = {"stale": 0, "no_bars": 0, "other": 0}
                stale_list = []
                if n:
                    for key, (metrics, symbol, isin, fund, sdate) in items:
                        venue = "NSE" if key.startswith("NSE_") else "BSE"
                        vref = ref_map.get(venue) or fallback_ref
                        has_bars = bool(sdate)
                        is_stale = bool(vref and (not sdate or sdate < vref))
                        pts, factors, reason = score(
                            h, metrics, quote=quotes.get(key) if h == "intraday" else None,
                            fundamentals=fund, regime=regime, settings=settings,
                            stale=is_stale and has_bars, session_date=sdate, reference_date=vref,
                        )
                        if pts is None:
                            if not has_bars:
                                exc["no_bars"] += 1
                            elif is_stale and quotes.get(key) is None:
                                exc["stale"] += 1
                                stale_list.append({
                                    "symbol": symbol,
                                    "exchange": venue,
                                    "instrument_key": key,
                                    "session_date": sdate,
                                    "reason": reason,
                                })
                            else:
                                exc["other"] += 1
                            continue
                        count += 1
                        ident, nse = isin or key, key.startswith("NSE_EQ|")
                        cur = best.get(ident)
                        if cur is None or (not nse, key) < (not cur[0], cur[1]):  # NSE first, then lowest key
                            best[ident] = (nse, key, pts, factors, reason, symbol, isin)
                top = heapq.nsmallest(n, best.values(), key=lambda t: (-t[2], t[1]))
                horizons[h] = tuple(Candidate(h, key, symbol, isin, pts, MappingProxyType(factors), reason)
                                    for _nse, key, pts, factors, reason, symbol, isin in top)
                scored[h] = count
                excluded[h] = MappingProxyType(exc)
                stale_examples[h] = tuple(
                    MappingProxyType(item) for item in sorted(stale_list, key=lambda x: (-(x["session_date"] is not None), x["instrument_key"]))[:5]
                )
            session_dates = MappingProxyType({key: entry[4] for key, entry in items})
            self._generation += 1
            snap = Snapshot(self._generation, now, len(items), MappingProxyType(horizons), MappingProxyType(scored),
                            session_dates, MappingProxyType(excluded), MappingProxyType(stale_examples),
                            MappingProxyType(ref_map))
            self._snapshot = snap                  # the swap: one reference assignment
            return snap
