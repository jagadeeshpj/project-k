"""Monotonic hop-timing histograms and asyncio event-loop lag monitor (M1b).

Reuses backend.perf_log for non-blocking scalar stage logging without adding I/O on hot paths.
Every snapshot tags its provenance explicitly as LIVE, REPLAY, or SYNTHETIC.
"""
from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import deque
from typing import Literal

from backend import perf_log

SampleKind = Literal["LIVE", "REPLAY", "SYNTHETIC"]


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(pct / 100.0 * len(sorted_vals)) - 1))
    return round(sorted_vals[idx], 4)


class HopTimer:
    """Bounded thread-safe monotonic latency histograms keyed by hop name."""

    def __init__(self, *, window: int = 4096, sample_kind: SampleKind = "LIVE", forward_perf_log: bool = False) -> None:
        self.window = max(64, int(window))
        self.sample_kind: SampleKind = sample_kind
        self.forward_perf_log = bool(forward_perf_log)
        self._lock = threading.Lock()
        self._hops: dict[str, deque[float]] = {}
        self._totals: dict[str, int] = {}

    def record_ns(self, hop: str, elapsed_ns: int) -> None:
        ms = max(0.0, float(elapsed_ns) / 1_000_000.0)
        self.record_ms(hop, ms)

    def record_ms(self, hop: str, elapsed_ms: float) -> None:
        val = max(0.0, float(elapsed_ms))
        with self._lock:
            buf = self._hops.get(hop)
            if buf is None:
                buf = deque(maxlen=self.window)
                self._hops[hop] = buf
            buf.append(val)
            self._totals[hop] = self._totals.get(hop, 0) + 1
        if self.forward_perf_log:
            try:
                perf_log.record("stage", f"hop.{hop}", val)
            except Exception:  # noqa: BLE001
                pass

    def snapshot(self) -> dict:
        with self._lock:
            items = {name: (list(buf), self._totals.get(name, len(buf))) for name, buf in self._hops.items()}
        summary: dict[str, dict] = {}
        for name, (vals, total) in items.items():
            s = sorted(vals)
            summary[name] = {
                "count": total,
                "window_samples": len(s),
                "p50_ms": _percentile(s, 50),
                "p95_ms": _percentile(s, 95),
                "p99_ms": _percentile(s, 99),
                "max_ms": round(s[-1], 4) if s else 0.0,
            }
        return {
            "sample_kind": self.sample_kind,
            "hops": summary,
        }


class EventLoopLagMonitor:
    """Measures asyncio event-loop scheduling lag via monotonic sleep overshoot."""

    def __init__(self, hop_timer: HopTimer, *, interval_s: float = 0.05, hop_name: str = "event_loop_lag") -> None:
        self.hop_timer = hop_timer
        self.interval_s = max(0.01, float(interval_s))
        self.hop_name = hop_name

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            t0 = time.perf_counter()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.interval_s)
                break
            except TimeoutError:
                pass
            overshoot_ms = max(0.0, (time.perf_counter() - t0 - self.interval_s) * 1000.0)
            self.hop_timer.record_ms(self.hop_name, overshoot_ms)
