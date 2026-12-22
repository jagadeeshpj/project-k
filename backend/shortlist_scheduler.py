"""Shortlist scheduler: priority + aging, AIMD lanes, read-budget token bucket, in-flight dedup."""
import asyncio
import time
from collections import deque
from statistics import median
from typing import Awaitable, Callable, Literal, TypeVar

from backend.shortlist_types import Priority
from backend.upstox import READ_LIMITS, MarketError

T = TypeVar("T")


class AimdLane:
    def __init__(self, name: str, *, maximum: int, target_ms: float | None, start: int = 1, backoff_max_s: float = 300,
                 clock=time.monotonic):
        self.name, self.maximum, self.target_ms, self.backoff_max_s, self.clock = name, maximum, target_ms, backoff_max_s, clock
        self._limit = max(1, min(start, maximum))
        self._ok = 0
        self._fails_at_one = 0
        self._latencies: deque = deque(maxlen=10)
        self._blocked_until = 0.0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def blocked_until(self) -> float:
        return self._blocked_until

    def on_success(self, latency_ms: float) -> None:
        if self.target_ms and latency_ms > 2 * self.target_ms:
            return self.on_failure("slow")
        self._fails_at_one = 0
        self._latencies.append(latency_ms)
        self._ok += 1
        if self._ok >= 10:
            if not self.target_ms or median(self._latencies) < self.target_ms:
                self._limit = min(self.maximum, self._limit + 1)
            self._ok = 0

    def on_failure(self, kind: Literal["rate_limit", "slow", "error", "pressure"]) -> None:
        self._ok = 0
        if self._limit > 1:
            self._limit //= 2
            self._limit = max(1, self._limit)
            return
        self._fails_at_one += 1
        if kind in ("rate_limit", "error", "slow"):
            self._blocked_until = self.clock() + min(self.backoff_max_s, 2 ** (self._fails_at_one - 1))

    def snapshot(self) -> dict:
        return {"name": self.name, "limit": self._limit, "maximum": self.maximum, "blocked_until": self._blocked_until}


class ReadBudget:
    """Sliding-window token bucket: share x the ordinary READ_LIMITS ceiling, plus a 429 pause."""

    def __init__(self, *, share: float = 0.5, limits=READ_LIMITS, clock=time.monotonic):
        self.share, self.limits, self.clock = share, limits, clock
        self._times: deque = deque()
        self._paused_until = 0.0

    def set_share(self, share: float) -> None:
        self.share = share

    def pause_until(self, monotonic_at: float) -> None:
        self._paused_until = max(self._paused_until, monotonic_at)

    def try_acquire(self) -> float:
        now = self.clock()
        if self._paused_until > now:
            return self._paused_until - now
        while self._times and self._times[0] <= now - self.limits[-1][0]:
            self._times.popleft()
        wait = 0.0
        for window, _maximum, ordinary in self.limits:
            cap = max(1, int(ordinary * self.share))
            recent = [t for t in self._times if t > now - window]
            if len(recent) >= cap:
                wait = max(wait, recent[-cap] + window - now)
        if wait > 0:
            return wait
        self._times.append(now)
        return 0

    def snapshot(self) -> dict:
        return {"share": self.share, "paused_for": max(0.0, self._paused_until - self.clock())}


def default_lanes() -> dict[str, AimdLane]:
    return {"upstox_read": AimdLane("upstox_read", maximum=4, target_ms=800),
            "ai_dispatch": AimdLane("ai_dispatch", maximum=2, target_ms=None),
            "cpu_db": AimdLane("cpu_db", maximum=2, target_ms=250)}


class ShortlistScheduler:
    def __init__(self, *, lanes: dict[str, AimdLane], budget: ReadBudget, clock=time.monotonic, aging_s: float = 120):
        self.lanes, self.budget, self.clock, self.aging_s = lanes, budget, clock, aging_s
        self._queued: dict[str, dict] = {}   # ponytail: linear scan per pop; fine for queues in the low thousands, heap if not
        self._inflight: dict[str, asyncio.Future] = {}
        self._running: dict[str, int] = {n: 0 for n in lanes}
        self._seq = 0
        self._wake = asyncio.Event()

    def _eff(self, item) -> int:
        return max(0, int(item["priority"]) - int((self.clock() - item["at"]) // self.aging_s))

    def submit(self, key: str, priority: Priority, lane: str, fn: Callable[[], Awaitable[T]], *, uses_read: bool = False) -> asyncio.Future:
        if key in self._inflight:
            return self._inflight[key]
        fut = asyncio.get_running_loop().create_future()
        self._seq += 1
        self._inflight[key] = fut
        self._queued[key] = {"key": key, "priority": priority, "lane": lane, "fn": fn, "uses_read": uses_read,
                             "fut": fut, "at": self.clock(), "seq": self._seq}
        self._wake.set()
        return fut

    def cancel(self, key: str, reason: str) -> bool:
        item = self._queued.pop(key, None)
        if not item:
            return False
        self._inflight.pop(key, None)
        item["fut"].cancel(reason)
        return True

    def pending(self) -> list[dict]:
        now = self.clock()
        rows = sorted(self._queued.values(), key=lambda i: (self._eff(i), i["seq"]))
        return [{"key": i["key"], "priority": int(i["priority"]), "effective_priority": self._eff(i), "lane": i["lane"],
                 "waited_s": now - i["at"]} for i in rows]

    def apply_pressure(self, background_reduction: list[str]) -> None:
        if background_reduction:
            for lane in self.lanes.values():
                lane.on_failure("pressure")

    def snapshot(self) -> dict:
        return {"lanes": [l.snapshot() for l in self.lanes.values()], "budget": self.budget.snapshot(),
                "queued": len(self._queued), "running": dict(self._running)}

    def _next(self):
        """Best runnable item, or (None, seconds to wait)."""
        now = self.clock()
        wait = 5.0
        for item in sorted(self._queued.values(), key=lambda i: (self._eff(i), i["seq"])):
            lane = self.lanes[item["lane"]]
            if lane.blocked_until > now:
                wait = min(wait, lane.blocked_until - now)
                continue
            if self._running[item["lane"]] >= lane.limit:
                continue
            if item["uses_read"]:
                w = self.budget.try_acquire()
                if w:
                    wait = min(wait, w)
                    continue
            return item, 0
        return None, wait

    async def _exec(self, item) -> None:
        lane, start = self.lanes[item["lane"]], self.clock()
        try:
            result = await item["fn"]()
        except MarketError as e:
            if e.status == 429:
                lane.on_failure("rate_limit")
                self.budget.pause_until(self.clock() + float(e.retry_after or 1))
            elif e.status in (401, 403):
                pass  # terminal auth error: credential rejection, not congestion
            else:
                lane.on_failure("error")
            if not item["fut"].done():
                item["fut"].set_exception(e)
        except Exception as e:  # noqa: BLE001 - delivered to the submitter
            lane.on_failure("error")
            if not item["fut"].done():
                item["fut"].set_exception(e)
        else:
            lane.on_success((self.clock() - start) * 1000)
            if not item["fut"].done():
                item["fut"].set_result(result)
        finally:
            self._running[item["lane"]] -= 1
            self._inflight.pop(item["key"], None)
            self._wake.set()

    async def run(self, shutdown: asyncio.Event) -> None:
        tasks: set = set()
        while not shutdown.is_set():
            item, wait = self._next()
            if item:
                del self._queued[item["key"]]
                self._running[item["lane"]] += 1
                t = asyncio.create_task(self._exec(item))
                tasks.add(t)
                t.add_done_callback(tasks.discard)
                continue
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), min(wait, 0.05) if wait else 0.05)
            except asyncio.TimeoutError:
                pass
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
