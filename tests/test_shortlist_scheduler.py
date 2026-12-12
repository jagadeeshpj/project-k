import asyncio

from backend.shortlist_scheduler import AimdLane, ReadBudget, ShortlistScheduler, default_lanes
from backend.shortlist_types import Priority
from backend.upstox import MarketError


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def sched(clock=None, **kw):
    clock = clock or Clock()
    lanes = {"x": AimdLane("x", maximum=4, target_ms=100, start=4, clock=clock)}
    return ShortlistScheduler(lanes=lanes, budget=ReadBudget(clock=clock), clock=clock, **kw), clock


async def drain(s, futs):
    stop = asyncio.Event()
    task = asyncio.create_task(s.run(stop))
    res = await asyncio.wait_for(asyncio.gather(*futs, return_exceptions=True), 2)
    stop.set()
    await asyncio.wait_for(task, 2)
    return res


def test_dedup_same_key_one_execution():
    async def go():
        s, _ = sched()
        calls = []

        async def fn():
            calls.append(1)
            return 7
        a = s.submit("k", Priority.P3_PROMOTION, "x", fn)
        b = s.submit("k", Priority.P3_PROMOTION, "x", fn)
        assert a is b
        assert await drain(s, [a]) == [7] and len(calls) == 1
    asyncio.run(go())


def test_priority_order():
    async def go():
        s, _ = sched()
        s.lanes["x"] = AimdLane("x", maximum=1, target_ms=100, clock=s.clock)
        order = []

        def mk(n):
            async def fn():
                order.append(n)
            return fn
        futs = [s.submit(n, p, "x", mk(n)) for n, p in (("p5", Priority.P5_BACKFILL), ("p3", Priority.P3_PROMOTION), ("p0", Priority.P0_POSITIONS))]
        await drain(s, futs)
        assert order == ["p0", "p3", "p5"]
    asyncio.run(go())


def test_aging_promotes_after_120s():
    async def go():
        s, clock = sched()
        async def fn():
            return 1
        s.submit("old", Priority.P5_BACKFILL, "x", fn)
        clock.t += 240
        s.submit("new", Priority.P3_PROMOTION, "x", fn)
        p = {r["key"]: r for r in s.pending()}
        assert p["old"]["effective_priority"] == 3 and p["old"]["waited_s"] == 240
        assert p["new"]["effective_priority"] == 3
        assert [r["key"] for r in s.pending()][0] == "old"  # same class, older first
    asyncio.run(go())


def test_aimd_increase_and_halve():
    clock = Clock()
    lane = AimdLane("u", maximum=4, target_ms=800, clock=clock)
    assert lane.limit == 1
    for _ in range(10):
        lane.on_success(100)
    assert lane.limit == 2
    for _ in range(30):
        lane.on_success(100)
    assert lane.limit == 4
    lane.on_failure("rate_limit")
    assert lane.limit == 2
    lane.on_failure("error")
    assert lane.limit == 1 and lane.blocked_until == 0
    seen = []
    for _ in range(12):
        lane.on_failure("error")
        seen.append(lane.blocked_until - clock.t)
    assert seen[1] > seen[0] and max(seen) == 300


def test_pressure_halves():
    lane = AimdLane("u", maximum=4, target_ms=800, start=4, clock=Clock())
    lane.on_failure("pressure")
    assert lane.limit == 2


def test_budget_share_per_window():
    clock = Clock()
    b = ReadBudget(share=0.5, clock=clock)
    assert [b.try_acquire() for _ in range(20)] == [0] * 20
    assert b.try_acquire() > 0


def test_session_share_and_429_pause():
    clock = Clock()
    b = ReadBudget(share=0.5, clock=clock)
    b.set_share(0.25)
    assert [b.try_acquire() for _ in range(10)] == [0] * 10
    assert b.try_acquire() > 0
    clock.t += 5
    b.pause_until(clock.t + 30)
    assert b.try_acquire() >= 29


def test_market_error_429_feeds_lane_and_budget():
    async def go():
        s, clock = sched()
        async def fn():
            raise MarketError("limited", 429, 12)
        f = s.submit("k", Priority.P3_PROMOTION, "x", fn, uses_read=True)
        res = await drain(s, [f])
        assert isinstance(res[0], MarketError)
        assert s.lanes["x"].limit == 2
        assert s.budget.try_acquire() >= 11
    asyncio.run(go())


def test_cancel_queued_only():
    async def go():
        s, _ = sched()
        async def fn():
            return 1
        f = s.submit("k", Priority.P3_PROMOTION, "x", fn)
        assert s.cancel("k", "test") is True and f.cancelled()
        assert s.cancel("k", "again") is False and s.pending() == []
        assert set(default_lanes()) == {"upstox_read", "ai_dispatch", "cpu_db"}
    asyncio.run(go())
