"""Zero-blocking fast-path primitives for NEXUS PRO.

Provides:
- MonotonicTracer: perf_counter_ns() ring-buffer latency tracker (p50/p90/p95/p99/max).
- InstrumentState: O(1) slotted in-memory market state per instrument_key.
- IncrementalIndicators: O(1) rolling EMA(9/21), RSI(14), ATR(14), VWAP, OBV, RVOL.
- VersionedEvidenceCache: selectively invalidated, expiry-enforced evidence cache.
- PriorityCandidateQueue: bounded deterministic priority queue (never alphabetical tie-break).

Strictly read-only/in-memory: zero network calls, zero LLM calls, zero disk I/O,
and no real-broker execution hooks.
"""

from collections import deque
from dataclasses import dataclass, field
import heapq
import math
from time import perf_counter_ns, time


class MonotonicTracer:
    """Bounded per-stage monotonic latency recorder using time.perf_counter_ns()."""

    __slots__ = ("_maxlen", "_stages")

    def __init__(self, maxlen: int = 2048):
        self._maxlen = max(16, int(maxlen))
        self._stages: dict[str, deque[int]] = {}

    def record_ns(self, stage: str, elapsed_ns: int) -> None:
        buf = self._stages.get(stage)
        if buf is None:
            buf = deque(maxlen=self._maxlen)
            self._stages[stage] = buf
        buf.append(elapsed_ns if elapsed_ns >= 0 else 0)

    def start(self) -> int:
        return perf_counter_ns()

    def stop(self, stage: str, started_ns: int) -> int:
        elapsed = perf_counter_ns() - started_ns
        self.record_ns(stage, elapsed)
        return elapsed

    def summary(self, stage: str) -> dict:
        buf = self._stages.get(stage)
        if not buf:
            return {"n": 0, "p50_us": None, "p90_us": None, "p95_us": None, "p99_us": None, "max_us": None}
        vals = sorted(buf)
        n = len(vals)
        return {
            "n": n,
            "p50_us": round(vals[n // 2] / 1000.0, 2),
            "p90_us": round(vals[min(n - 1, int(n * 0.90))] / 1000.0, 2),
            "p95_us": round(vals[min(n - 1, int(n * 0.95))] / 1000.0, 2),
            "p99_us": round(vals[min(n - 1, int(n * 0.99))] / 1000.0, 2),
            "max_us": round(vals[-1] / 1000.0, 2),
        }

    def snapshot(self) -> dict[str, dict]:
        return {stage: self.summary(stage) for stage in sorted(self._stages)}


@dataclass(slots=True)
class InstrumentState:
    """O(1) slotted live market state for a single instrument_key."""

    instrument_key: str
    symbol: str
    segment: str
    price: float = 0.0
    ltp_paise: int = 0
    prev_close: float = 0.0
    change_pct: float | None = None
    volume: int | None = None
    trade_time: float = 0.0
    received_at: float = 0.0
    provider_at: float | None = None
    depth: tuple = ()
    ticks: int = 0
    duplicates: int = 0
    out_of_order: int = 0

    def update(self, price: float, trade_time: float, received_at: float,
               provider_at: float | None = None, prev_close: float = 0.0,
               volume: int | None = None, depth: tuple = ()) -> str:
        """Apply a tick in O(1). Returns 'UPDATED' | 'DUPLICATE' | 'OUT_OF_ORDER' | 'INVALID'."""
        if not math.isfinite(price) or price <= 0 or not (0.0 < trade_time <= received_at + 5.0):
            return "INVALID"
        if self.ticks > 0 and (
            trade_time < self.trade_time
            or (trade_time == self.trade_time and provider_at is not None
                and self.provider_at is not None and provider_at < self.provider_at)
        ):
            self.out_of_order += 1
            return "OUT_OF_ORDER"
        change = (price / prev_close - 1.0) * 100.0 if math.isfinite(prev_close) and prev_close > 0 else None
        if self.ticks > 0 and (
            trade_time == self.trade_time and price == self.price
            and volume == self.volume and depth == self.depth
        ):
            self.duplicates += 1
            self.received_at = received_at
            if provider_at is not None:
                self.provider_at = provider_at
            return "DUPLICATE"
        self.price = price
        self.ltp_paise = int(round(price * 100.0))
        self.prev_close = prev_close
        self.change_pct = change
        self.volume = volume
        self.trade_time = trade_time
        self.received_at = received_at
        self.provider_at = provider_at
        self.depth = depth
        self.ticks += 1
        return "UPDATED"


@dataclass(slots=True)
class IncrementalIndicators:
    """O(1) event-driven rolling indicators per symbol (no DataFrame, no full-history loop)."""

    ema_fast_period: int = 9
    ema_slow_period: int = 21
    rsi_period: int = 14
    atr_period: int = 14
    vol_window: int = 20

    count: int = 0
    last_close: float = 0.0
    ema_fast: float = 0.0
    ema_slow: float = 0.0
    avg_gain: float = 0.0
    avg_loss: float = 0.0
    rsi: float | None = None
    atr: float | None = None
    cum_pv: float = 0.0
    cum_vol: float = 0.0
    vwap: float | None = None
    obv: float = 0.0
    _vol_sum: float = 0.0
    _vols: deque = field(default_factory=lambda: deque(maxlen=20))
    rvol: float | None = None

    def update_bar(self, high: float, low: float, close: float, volume: float) -> None:
        """Update all indicators in O(1) using a completed bar."""
        if not (math.isfinite(close) and close > 0 and math.isfinite(high) and math.isfinite(low) and volume >= 0):
            return
        k_fast = 2.0 / (self.ema_fast_period + 1.0)
        k_slow = 2.0 / (self.ema_slow_period + 1.0)
        if self.count == 0:
            self.ema_fast = close
            self.ema_slow = close
            self.last_close = close
            self.atr = max(0.0, high - low)
        else:
            self.ema_fast = close * k_fast + self.ema_fast * (1.0 - k_fast)
            self.ema_slow = close * k_slow + self.ema_slow * (1.0 - k_slow)
            delta = close - self.last_close
            gain = delta if delta > 0 else 0.0
            loss = -delta if delta < 0 else 0.0
            if self.count <= self.rsi_period:
                self.avg_gain = (self.avg_gain * (self.count - 1) + gain) / self.count
                self.avg_loss = (self.avg_loss * (self.count - 1) + loss) / self.count
            else:
                self.avg_gain = (self.avg_gain * (self.rsi_period - 1) + gain) / self.rsi_period
                self.avg_loss = (self.avg_loss * (self.rsi_period - 1) + loss) / self.rsi_period
            if self.count >= self.rsi_period:
                if self.avg_loss == 0.0:
                    self.rsi = 100.0 if self.avg_gain > 0 else 50.0
                else:
                    rs = self.avg_gain / self.avg_loss
                    self.rsi = 100.0 - (100.0 / (1.0 + rs))
            tr = max(high - low, abs(high - self.last_close), abs(low - self.last_close))
            self.atr = ((self.atr or tr) * (self.atr_period - 1) + tr) / self.atr_period
            if close > self.last_close:
                self.obv += volume
            elif close < self.last_close:
                self.obv -= volume
            self.last_close = close
        typical = (high + low + close) / 3.0
        self.cum_pv += typical * volume
        self.cum_vol += volume
        if self.cum_vol > 0:
            self.vwap = self.cum_pv / self.cum_vol
        if len(self._vols) == self.vol_window:
            self._vol_sum -= self._vols[0]
        self._vols.append(volume)
        self._vol_sum += volume
        avg_vol = self._vol_sum / len(self._vols) if self._vols else 0.0
        self.rvol = (volume / avg_vol) if avg_vol > 0 else None
        self.count += 1


@dataclass(slots=True)
class CacheEntry:
    value: object
    source: str
    retrieved_at: float
    expires_at: float
    data_version: str
    validation_status: str


class VersionedEvidenceCache:
    """In-memory versioned cache with selective invalidation and strict expiry."""

    def __init__(self) -> None:
        self._entries: dict[tuple, CacheEntry] = {}
        self.hits = 0
        self.misses = 0
        self.expired = 0

    def put(self, key: tuple, value: object, *, ttl_seconds: float,
            source: str, data_version: str, validation_status: str = "VALID",
            now: float | None = None) -> None:
        ts = time() if now is None else now
        self._entries[key] = CacheEntry(
            value=value, source=source, retrieved_at=ts,
            expires_at=ts + max(0.0, ttl_seconds),
            data_version=data_version, validation_status=validation_status,
        )

    def get(self, key: tuple, *, now: float | None = None) -> CacheEntry | None:
        entry = self._entries.get(key)
        if entry is None:
            self.misses += 1
            return None
        ts = time() if now is None else now
        if ts >= entry.expires_at or entry.validation_status != "VALID":
            self.expired += 1
            self.misses += 1
            return None
        self.hits += 1
        return entry

    def invalidate_instrument(self, instrument: str, evidence_type: str | None = None) -> int:
        to_drop = [
            k for k in self._entries
            if k and k[0] == instrument and (evidence_type is None or (len(k) > 1 and k[1] == evidence_type))
        ]
        for k in to_drop:
            del self._entries[k]
        return len(to_drop)

    def stats(self) -> dict:
        total = self.hits + self.misses
        return {
            "entries": len(self._entries),
            "hits": self.hits,
            "misses": self.misses,
            "expired": self.expired,
            "hit_rate_pct": round(self.hits / total * 100.0, 1) if total else 0.0,
        }


class PriorityCandidateQueue:
    """Bounded deterministic priority queue (higher score, newer timestamp, lower seq — never alphabetical)."""

    def __init__(self, maxlen: int = 500) -> None:
        self._maxlen = max(1, int(maxlen))
        self._heap: list[tuple[float, float, int, str, dict]] = []
        self._seq = 0
        self._latest: dict[str, int] = {}

    def push(self, instrument_key: str, priority: float, event_ts: float, payload: dict) -> None:
        self._seq += 1
        self._latest[instrument_key] = self._seq
        heapq.heappush(self._heap, (-float(priority), -float(event_ts), self._seq, instrument_key, payload))
        if len(self._heap) > self._maxlen * 2:
            self._compact()

    def pop(self) -> tuple[str, float, dict] | None:
        while self._heap:
            neg_p, _neg_ts, seq, key, payload = heapq.heappop(self._heap)
            if self._latest.get(key) == seq:
                del self._latest[key]
                return key, -neg_p, payload
        return None

    def _compact(self) -> None:
        alive = [item for item in self._heap if self._latest.get(item[3]) == item[2]]
        heapq.heapify(alive)
        if len(alive) > self._maxlen:
            alive = heapq.nsmallest(self._maxlen, alive)
            heapq.heapify(alive)
            self._latest = {item[3]: item[2] for item in alive}
        self._heap = alive

    def __len__(self) -> int:
        return len(self._latest)


class FastPathEngine:
    """Zero-blocking orchestrator wired to UpstoxMarket.tick_listeners.

    Strictly separates:
    - on_tick(symbol, snap): updates InstrumentState + pushes changed candidates to PriorityCandidateQueue
      and invalidates ONLY live_quote cache entries. Never updates closed-bar indicators.
    - on_closed_bar(symbol, high, low, close, volume): updates IncrementalIndicators in O(1)
      and invalidates bar_indicators cache entries. Never treats an incomplete candle as closed.
    """

    def __init__(self, *, queue_maxlen: int = 500, tracer_maxlen: int = 2048) -> None:
        self.states: dict[str, InstrumentState] = {}
        self.indicators: dict[str, IncrementalIndicators] = {}
        self.cache = VersionedEvidenceCache()
        self.candidates = PriorityCandidateQueue(maxlen=queue_maxlen)
        self.tracer = MonotonicTracer(maxlen=tracer_maxlen)
        self.tick_events = 0
        self.bar_events = 0

    def attach(self, market) -> None:
        if self.on_tick not in market.tick_listeners:
            market.tick_listeners.append(self.on_tick)

    def detach(self, market) -> None:
        if self.on_tick in market.tick_listeners:
            market.tick_listeners.remove(self.on_tick)

    def on_tick(self, symbol: str, snap: dict) -> str:
        t0 = self.tracer.start()
        key = snap.get("instrument_key") or symbol
        seg = snap.get("segment") or key.partition("|")[0]
        st = self.states.get(key)
        if st is None:
            st = InstrumentState(instrument_key=key, symbol=symbol, segment=seg)
            self.states[key] = st
        price = float(snap.get("price") or 0.0)
        trade_time = float(snap.get("trade_time") or 0.0)
        received_at = float(snap.get("received_at") or time())
        chg = snap.get("change_pct")
        prev_close = price / (1.0 + chg / 100.0) if isinstance(chg, (int, float)) and chg > -99.9 else 0.0
        status = st.update(
            price=price, trade_time=trade_time, received_at=received_at,
            provider_at=snap.get("provider_at"), prev_close=prev_close,
            volume=snap.get("volume"), depth=snap.get("depth") or (),
        )
        self.tracer.stop("state_update", t0)
        if status == "UPDATED":
            self.tick_events += 1
            self.cache.invalidate_instrument(symbol, "live_quote")
            t1 = self.tracer.start()
            priority = abs(st.change_pct or 0.0)
            self.candidates.push(key, priority, trade_time, {"symbol": symbol, "price": price, "paise": st.ltp_paise})
            self.tracer.stop("pq_push", t1)
        return status

    def on_closed_bar(self, symbol: str, high: float, low: float, close: float, volume: float) -> IncrementalIndicators:
        t0 = self.tracer.start()
        ind = self.indicators.get(symbol)
        if ind is None:
            ind = IncrementalIndicators()
            self.indicators[symbol] = ind
        ind.update_bar(high, low, close, volume)
        self.bar_events += 1
        self.cache.invalidate_instrument(symbol, "bar_indicators")
        self.tracer.stop("indicators", t0)
        return ind

    def get_or_compute_evidence(self, symbol: str, evidence_type: str, timeframe: str,
                                source: str, data_version: str, compute_fn,
                                *, strategy_version: str = "v1", config_hash: str = "default",
                                ttl_seconds: float = 60.0) -> object:
        key = (symbol, evidence_type, timeframe, source, data_version, strategy_version, config_hash)
        t0 = self.tracer.start()
        hit = self.cache.get(key)
        self.tracer.stop("cache_get", t0)
        if hit is not None:
            return hit.value
        val = compute_fn()
        self.cache.put(key, val, ttl_seconds=ttl_seconds, source=source, data_version=data_version)
        return val

    def snapshot(self) -> dict:
        return {
            "instruments": len(self.states),
            "indicator_series": len(self.indicators),
            "queue_depth": len(self.candidates),
            "tick_events": self.tick_events,
            "bar_events": self.bar_events,
            "cache": self.cache.stats(),
            "latency": self.tracer.snapshot(),
        }
