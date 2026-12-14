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


class ResidentShortlist:
    def __init__(self):
        self._rows: dict[str, tuple] = {}      # instrument_key -> (metrics, symbol, isin, fundamentals)
        self._lock = threading.Lock()          # guards _rows
        self._build = threading.Lock()         # one rebuild at a time, so generations only move forward
        self._generation = 0
        self._snapshot: Snapshot | None = None

    def update(self, rows: Iterable, listings: Mapping[str, dict], fundamentals: Mapping[str, dict | None]) -> None:
        """Replace the vectors of the listings in `rows` (FeatureRow); everything else is kept as it is."""
        fresh = {}
        for r in rows:
            u = listings.get(r.instrument_key) or {}
            fresh[r.instrument_key] = (r.metrics, u.get("symbol") or r.symbol, u.get("isin"), fundamentals.get(r.instrument_key))
        with self._lock:
            self._rows.update(fresh)

    def retain(self, keys) -> None:
        """Forget listings that left the universe."""
        with self._lock:
            for key in self._rows.keys() - set(keys):
                del self._rows[key]

    def current(self) -> Snapshot | None:
        return self._snapshot

    def rebuild(self, quotas, *, settings, now: float, quotes: Mapping[str, dict] | None = None, regime=None) -> Snapshot:
        with self._build:
            with self._lock:
                items = list(self._rows.items())   # updates during the build go to the next generation
            score, quotes = rank.score, quotes or {}
            horizons, scored = {}, {}
            for h in HORIZONS:
                n = quotas.get(h, {}).get("pool", 0)
                best, count = {}, 0
                if n:
                    for key, (metrics, symbol, isin, fund) in items:
                        pts, factors, reason = score(h, metrics, quote=quotes.get(key) if h == "intraday" else None,
                                                     fundamentals=fund, regime=regime, settings=settings)
                        if pts is None:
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
            self._generation += 1
            snap = Snapshot(self._generation, now, len(items), MappingProxyType(horizons), MappingProxyType(scored))
            self._snapshot = snap                  # the swap: one reference assignment
            return snap
