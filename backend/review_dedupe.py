"""Item 6: Evidence-hash deduplication gate with material-change bypass and skip counters."""

from __future__ import annotations

from collections import defaultdict
from time import time


class ReviewDedupeGate:
    """Skip unchanged evidence hashes within TTL; re-review only on material change or new verified filing/news."""

    def __init__(self, *, ttl_seconds: int = 300, max_entries: int = 2000):
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.max_entries = max(10, int(max_entries))
        self._seen: dict[str, tuple[str, int]] = {}
        self.skip_counts: dict[str, int] = defaultdict(int)

    def should_review(
        self,
        symbol: str,
        evidence_hash: str,
        *,
        material_change: bool = False,
        new_verified_filing: bool = False,
        now: int | None = None,
        record: bool = True,
    ) -> tuple[bool, str | None]:
        ts = int(time() if now is None else now)
        sym = symbol.strip().upper()
        if material_change or new_verified_filing:
            if record:
                self._remember(sym, evidence_hash, ts)
            return True, None
        prev = self._seen.get(sym)
        if prev is not None:
            prev_hash, prev_ts = prev
            if prev_hash == evidence_hash and 0 <= ts - prev_ts < self.ttl_seconds:
                self.skip_counts["UNCHANGED_EVIDENCE_TTL"] += 1
                return False, "UNCHANGED_EVIDENCE_TTL"
        if record:
            self._remember(sym, evidence_hash, ts)
        return True, None

    def record_reviewed(
        self,
        symbol: str,
        evidence_hash: str,
        *,
        now: int | None = None,
    ) -> None:
        ts = int(time() if now is None else now)
        self._remember(symbol.strip().upper(), evidence_hash, ts)

    def _remember(self, sym: str, evidence_hash: str, ts: int) -> None:
        if sym in self._seen:
            del self._seen[sym]
        elif len(self._seen) >= self.max_entries:
            oldest = next(iter(self._seen))
            del self._seen[oldest]
        self._seen[sym] = (evidence_hash, ts)

    def stats(self) -> dict:
        return {"tracked_symbols": len(self._seen), "skip_counts": dict(self.skip_counts)}
