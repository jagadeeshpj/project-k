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
            self.atr = tr if self.atr is None else (self.atr * (self.atr_period - 1) + tr) / self.atr_period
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

    def __init__(self, max_entries: int = 2048) -> None:
        self.max_entries = max(1, int(max_entries))
        self._entries: dict[tuple, CacheEntry] = {}
        self.hits = 0
        self.misses = 0
        self.expired = 0

    def put(self, key: tuple, value: object, *, ttl_seconds: float,
            source: str, data_version: str, validation_status: str = "VALID",
            now: float | None = None) -> None:
        ts = time() if now is None else now
        expired_keys = [k for k, entry in self._entries.items() if ts >= entry.expires_at]
        for k in expired_keys:
            del self._entries[k]
        if key in self._entries:
            del self._entries[key]
        self._entries[key] = CacheEntry(
            value=value, source=source, retrieved_at=ts,
            expires_at=ts + max(0.0, ttl_seconds),
            data_version=data_version, validation_status=validation_status,
        )
        while len(self._entries) > self.max_entries:
            del self._entries[next(iter(self._entries))]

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


class BarAggregator:
    """Strictly separates forming candles from closed bars (emits only on bucket rollover)."""

    __slots__ = ("interval_seconds", "_open_bars")

    def __init__(self, interval_seconds: int = 60) -> None:
        self.interval_seconds = max(1, int(interval_seconds))
        self._open_bars: dict[str, list] = {}  # symbol -> [bucket, open, high, low, close, start_vol, last_vol]

    def update_tick(self, symbol: str, price: float, trade_time: float, volume: float | None = None) -> tuple | None:
        """Update forming bar; returns closed (high, low, close, bar_vol) ONLY when a new bucket starts."""
        if not (math.isfinite(price) and price > 0 and trade_time > 0):
            return None
        bucket = int(trade_time // self.interval_seconds)
        vol = float(volume) if isinstance(volume, (int, float)) and volume >= 0 else 0.0
        cur = self._open_bars.get(symbol)
        if cur is None:
            self._open_bars[symbol] = [bucket, price, price, price, price, vol, vol]
            return None
        if bucket < cur[0]:
            return None
        if bucket == cur[0]:
            if price > cur[2]:
                cur[2] = price
            if price < cur[3]:
                cur[3] = price
            cur[4] = price
            if vol > cur[6]:
                cur[6] = vol
            return None
        # Bucket rolled over -> previous bar is now CLOSED
        closed = (cur[2], cur[3], cur[4], max(0.0, cur[6] - cur[5]))
        self._open_bars[symbol] = [bucket, price, price, price, price, cur[6], max(cur[6], vol)]
        return closed


@dataclass(slots=True)
class ProtectedPosition:
    symbol: str
    qty: int
    entry_price: float
    stop_loss: float
    target: float | None = None
    trailing_pct: float | None = None
    high_water: float = 0.0
    max_loss_rupees: float | None = None
    max_spread_pct: float = 1.5
    stale_seconds: float = 15.0


class PositionProtectionMonitor:
    """High-priority advisory protection monitor driven directly by live ticks (0 ms research wait).

    Never places or executes orders; emits deterministic protection alerts preserving manual confirmation.
    """

    def __init__(self) -> None:
        self.positions: dict[str, ProtectedPosition] = {}

    def register(self, pos: ProtectedPosition) -> None:
        if pos.high_water <= 0:
            pos.high_water = pos.entry_price
        self.positions[pos.symbol] = pos

    def remove(self, symbol: str) -> None:
        self.positions.pop(symbol, None)

    def check_tick(self, symbol: str, price: float, trade_time: float, *,
                   now: float | None = None, bid: float | None = None, ask: float | None = None) -> list[str]:
        pos = self.positions.get(symbol)
        if pos is None:
            return []
        ts = time() if now is None else now
        alerts = []
        if trade_time <= 0 or ts - trade_time > pos.stale_seconds:
            alerts.append("STALE_FEED")
        if price > pos.high_water:
            pos.high_water = price
        effective_stop = pos.stop_loss
        if pos.trailing_pct is not None and pos.trailing_pct > 0:
            trail = pos.high_water * (1.0 - pos.trailing_pct / 100.0)
            if trail > effective_stop:
                effective_stop = trail
        if price <= effective_stop:
            alerts.append("STOP_LOSS_HIT")
        if pos.target is not None and price >= pos.target:
            alerts.append("TARGET_HIT")
        if pos.max_loss_rupees is not None and (pos.entry_price - price) * pos.qty >= pos.max_loss_rupees:
            alerts.append("MAX_LOSS_BREACHED")
        if bid and ask and bid > 0 and ask >= bid:
            spread_pct = (ask - bid) / bid * 100.0
            if spread_pct > pos.max_spread_pct:
                alerts.append("ABNORMAL_SPREAD")
        return alerts


def deterministic_five_review(symbol: str, evidence: dict, cache: VersionedEvidenceCache | None = None,
                              *, data_version: str = "v1") -> dict:
    """Zero-LLM deterministic 5-module evaluator (Momentum, News, Fundamental Research, Quantitative, Critical Review).

    Supports both the real nested Engine.evidence() layout and flat test dicts.
    Fails closed (INCOMPLETE / HOLD) on missing or stale evidence. Never bypasses Risk Guardian or consensus.
    """
    adverse_tags = {"governance", "legal", "adverse", "negative"}
    adverse_words = (
        "downgrade", "penalty", "fraud", "lawsuit", "litigation", "default",
        "resigns", "resignation", "show cause", "sebi order", "whistleblower",
        "forensic audit", "auditor qualif", "pledge invoc",
    )

    def _block_state(rk: str, block: object) -> str | None:
        if not block or not isinstance(block, dict):
            return "MISSING"
        if rk == "fundamental":
            earnings = block.get("earnings")
            if isinstance(earnings, dict) and earnings.get("data_state") is not None:
                return str(earnings.get("data_state")).upper()
        state = block.get("data_state")
        return str(state).upper() if state is not None else None

    def _is_adverse_article(article: object) -> bool:
        if not isinstance(article, dict):
            return False
        if article.get("material_adverse"):
            return True
        tags = {str(t).lower() for t in (article.get("tags") or []) if isinstance(t, str)}
        if adverse_tags & tags:
            return True
        title_cf = str(article.get("title") or article.get("headline") or "").casefold()
        if "rating" in tags and "downgrade" in title_cf:
            return True
        if article.get("important") and any(w in title_cf for w in adverse_words):
            return True
        return False

    def _has_adverse_red_flag() -> bool:
        flags = evidence.get("red_flags")
        if not isinstance(flags, list):
            return False
        for flag in flags:
            if not isinstance(flag, dict):
                continue
            if (
                flag.get("evidence_key") == "news"
                or str(flag.get("code") or "").upper() in {"GOVERNANCE", "LEGAL"}
                or str(flag.get("severity") or "").upper() == "CRITICAL"
            ):
                return True
        return False

    required = {
        "Momentum": "market",
        "News": "news",
        "Fundamental Research": "fundamental",
        "Quantitative": "market",
        "Critical Review": "market",
    }
    reports = {}
    missing = []
    for role, req_key in required.items():
        def _eval(r=role, rk=req_key):
            block = evidence.get(rk)
            state = _block_state(rk, block)
            if not block or not isinstance(block, dict) or state == "MISSING" or (r != "Fundamental Research" and state == "STALE"):
                return {"agent": r, "decision": "INCOMPLETE", "reason": f"Missing or stale {rk} evidence", "objections_checked": [], "unresolved_risks": [f"missing_{rk}"]}
            if r == "Momentum":
                ind = block.get("indicators") if isinstance(block.get("indicators"), dict) else {}
                ret_raw = ind.get("return_pct") if ind.get("return_pct") is not None else block.get("return_pct")
                rvol_raw = ind.get("relative_volume") if ind.get("relative_volume") is not None else block.get("relative_volume")
                ret = float(ret_raw or 0.0)
                rvol = float(rvol_raw or 0.0)
                dec = "APPROVE" if ret > 0 and rvol >= 1.2 else "HOLD"
                return {"agent": r, "decision": dec, "reason": f"ret={ret}, rvol={rvol}"}
            if r == "News":
                articles = block.get("articles") if isinstance(block.get("articles"), list) else []
                material_adverse = bool(block.get("material_adverse")) or any(_is_adverse_article(a) for a in articles) or _has_adverse_red_flag()
                if material_adverse:
                    return {"agent": r, "decision": "REJECT", "reason": "Material adverse news"}
                has_verified = bool(block.get("has_verified_article")) or any(
                    isinstance(a, dict) and (bool(a.get("verified")) or a.get("kind") == "filing")
                    for a in articles
                )
                if has_verified:
                    return {"agent": r, "decision": "APPROVE", "reason": "Verified positive/clear news"}
                return {"agent": r, "decision": "INCOMPLETE", "reason": "No verified instrument articles"}
            if r == "Fundamental Research":
                if state == "FRESH":
                    return {"agent": r, "decision": "APPROVE", "reason": "Fresh fundamentals verified"}
                if state == "STALE":
                    return {"agent": r, "decision": "HOLD", "reason": "Fundamentals stale"}
                return {"agent": r, "decision": "HOLD", "reason": "Fundamentals incomplete"}
            if r == "Quantitative":
                ind = block.get("indicators") if isinstance(block.get("indicators"), dict) else {}
                vol_raw = ind.get("bar_volatility_pct") if ind.get("bar_volatility_pct") is not None else block.get("volatility_pct")
                vol = float(vol_raw or 0.0)
                dec = "APPROVE" if 0.0 < vol <= 6.0 else "HOLD"
                return {"agent": r, "decision": dec, "reason": f"vol={vol}"}
            # Critical Review: stricter-only structured checks
            checked = ["freshness_check", "evidence_completeness_check"]
            unresolved = [
                k for k in ("market", "news", "fundamental")
                if not evidence.get(k)
                or not isinstance(evidence.get(k), dict)
                or _block_state(k, evidence.get(k)) in {"MISSING", "STALE"}
            ]
            dec = "APPROVE" if not unresolved else "HOLD"
            return {"agent": r, "decision": dec, "reason": "Deterministic risk check", "objections_checked": checked, "unresolved_risks": unresolved}

        if cache is not None:
            ck = (symbol, f"det_{role}", "fast", "deterministic", data_version, "v1", "default")
            hit = cache.get(ck)
            if hit is not None:
                rep = hit.value
            else:
                rep = _eval()
                cache.put(ck, rep, ttl_seconds=10.0, source="deterministic", data_version=data_version)
        else:
            rep = _eval()
        reports[role] = rep
        if rep["decision"] == "INCOMPLETE":
            missing.append(role)

    approved = (
        len(reports) == 5
        and not missing
        and all(rep["decision"] == "APPROVE" for rep in reports.values())
        and bool(reports["Critical Review"].get("objections_checked"))
        and not reports["Critical Review"].get("unresolved_risks")
    )
    action = "BUY_ELIGIBLE" if approved else ("INCOMPLETE" if missing else "HOLD")
    return {"symbol": symbol, "action": action, "reports": reports, "missing": missing}


class FastPathEngine:
    """Zero-blocking orchestrator wired to UpstoxMarket.tick_listeners.

    Strictly separates:
    - on_tick(symbol, snap): updates InstrumentState + pushes changed candidates to PriorityCandidateQueue
      and invalidates ONLY live_quote cache entries. Only invokes on_closed_bar() when BarAggregator rolls over.
    - on_closed_bar(symbol, high, low, close, volume): updates IncrementalIndicators in O(1)
      and invalidates bar_indicators cache entries. Never treats an incomplete candle as closed.
    """

    def __init__(self, *, queue_maxlen: int = 500, tracer_maxlen: int = 2048, bar_seconds: int = 60) -> None:
        self.states: dict[str, InstrumentState] = {}
        self.indicators: dict[str, IncrementalIndicators] = {}
        self.cache = VersionedEvidenceCache()
        self.candidates = PriorityCandidateQueue(maxlen=queue_maxlen)
        self.tracer = MonotonicTracer(maxlen=tracer_maxlen)
        self.bars = BarAggregator(interval_seconds=bar_seconds)
        self.protection = PositionProtectionMonitor()
        self.protection_alerts: deque = deque(maxlen=256)
        self._protection_callbacks: list = []
        self.tick_events = 0
        self.bar_events = 0

    def on_protection_trigger(self, cb) -> None:
        if cb not in self._protection_callbacks:
            self._protection_callbacks.append(cb)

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
            closed = self.bars.update_tick(symbol, price, trade_time, snap.get("volume"))
            if closed is not None:
                self.on_closed_bar(symbol, *closed)
            if symbol in self.protection.positions:
                depth = snap.get("depth") or ()
                bid = depth[0][0] if depth else None
                ask = depth[0][2] if depth else None
                tp = self.tracer.start()
                alerts = self.protection.check_tick(symbol, price, trade_time, now=received_at, bid=bid, ask=ask)
                self.tracer.stop("protection", tp)
                if alerts:
                    self.protection_alerts.append((received_at, symbol, alerts))
                    for cb in list(self._protection_callbacks):
                        try:
                            cb(symbol, alerts)
                        except Exception:
                            pass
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

    def sync_protected_positions(self, store) -> int:
        """Read-only sync of open paper positions + managed stops/targets into PositionProtectionMonitor."""
        with store.connect() as conn:
            pos_rows = conn.execute("SELECT symbol, quantity, average_price FROM positions WHERE quantity > 0").fetchall()
            managed = {
                r[0]: (float(r[1]), float(r[2]))
                for r in conn.execute("SELECT symbol, stop, target FROM managed_positions")
            }
        active_syms = set()
        for sym, qty, avg_price in pos_rows:
            active_syms.add(sym)
            entry = float(avg_price)
            stop, target = managed.get(sym, (round(entry * 0.98, 2), None))
            self.protection.register(ProtectedPosition(
                symbol=sym, qty=int(qty), entry_price=entry, stop_loss=stop, target=target,
            ))
        for sym in list(self.protection.positions):
            if sym not in active_syms:
                self.protection.remove(sym)
        return len(active_syms)

    def screen_universe(self, *, limit: int = 50, min_price: float = 0.0,
                        max_stale_s: float = 15.0, now: float | None = None,
                        exchange: str = "BOTH") -> dict:
        """Pure in-memory single-pass universe screen (zero SQLite I/O) returning top candidates."""
        t0 = self.tracer.start()
        ref = time() if now is None else now
        ex = (exchange or "BOTH").strip().upper()
        ex_prefix = f"{ex}_" if ex in ("NSE", "BSE") else None
        scanned = 0
        stale = 0
        eligible = 0
        scored: list[tuple[float, str, dict]] = []
        indicators = self.indicators
        for key, st in self.states.items():
            if ex_prefix is not None and not (st.segment or key).startswith(ex_prefix):
                continue
            scanned += 1
            price = st.price
            if price <= 0.0 or price <= min_price:
                continue
            age = ref - st.received_at if st.received_at > 0 else 1e9
            if age > max_stale_s:
                stale += 1
                continue
            eligible += 1
            chg = st.change_pct or 0.0
            score = chg * 2.5
            ind = indicators.get(st.symbol)
            if ind is not None:
                if ind.count > 0:
                    score += 12.0 if ind.ema_fast > ind.ema_slow else -4.0
                if ind.rsi is not None:
                    if 50.0 <= ind.rsi <= 72.0:
                        score += 10.0
                    elif ind.rsi > 78.0:
                        score -= 6.0
                if ind.rvol is not None and ind.rvol > 1.0:
                    score += min(20.0, (ind.rvol - 1.0) * 10.0)
            spread_bps = None
            depth = st.depth
            if depth and len(depth[0]) >= 3 and depth[0][0] > 0 and depth[0][2] >= depth[0][0]:
                spread_bps = ((depth[0][2] - depth[0][0]) / price) * 10_000.0
                score -= min(10.0, spread_bps * 0.1)
            row = {
                "instrument_key": key,
                "symbol": st.symbol,
                "segment": st.segment,
                "price": price,
                "change_pct": round(chg, 3),
                "spread_bps": round(spread_bps, 2) if spread_bps is not None else None,
                "age_s": round(max(0.0, age), 3),
                "fast_score": round(score, 3),
            }
            scored.append((score, st.symbol, row))
        top_n = heapq.nlargest(max(1, int(limit)), scored, key=lambda item: item[0])
        top_rows = [item[2] for item in top_n]
        for s_val, _sym, r in top_n:
            self.candidates.push(r["instrument_key"], s_val, ref, {"symbol": r["symbol"], "price": r["price"], "fast_score": r["fast_score"]})
        elapsed_ns = self.tracer.stop("universe_screen", t0)
        return {
            "exchange": ex if ex in ("NSE", "BSE") else "BOTH",
            "scanned": scanned,
            "eligible": eligible,
            "stale": stale,
            "elapsed_ms": round(elapsed_ns / 1_000_000.0, 3),
            "candidates": top_rows,
        }

    def snapshot(self) -> dict:
        return {
            "instruments": len(self.states),
            "indicator_series": len(self.indicators),
            "queue_depth": len(self.candidates),
            "tick_events": self.tick_events,
            "bar_events": self.bar_events,
            "protected_positions": len(self.protection.positions),
            "protection_alerts": [
                {"at": at, "symbol": sym, "alerts": list(al)}
                for at, sym, al in list(self.protection_alerts)[-20:]
            ],
            "cache": self.cache.stats(),
            "latency": self.tracer.snapshot(),
        }
