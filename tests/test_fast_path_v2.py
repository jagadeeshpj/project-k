import math
import time

from backend.fast_path import (
    IncrementalIndicators,
    InstrumentState,
    MonotonicTracer,
    PriorityCandidateQueue,
    VersionedEvidenceCache,
)
from backend.upstox import UpstoxMarket
from backend.upstox_wire import FeedResponse


def test_monotonic_tracer_percentiles():
    t = MonotonicTracer(maxlen=100)
    for i in range(1, 101):
        t.record_ns("decode", i * 1000)
    s = t.summary("decode")
    assert s["n"] == 100
    assert s["p50_us"] == 51.0
    assert s["p90_us"] == 91.0
    assert s["p95_us"] == 96.0
    assert s["p99_us"] == 100.0
    assert s["max_us"] == 100.0


def test_instrument_state_validation_dup_ooo_and_paise():
    st = InstrumentState("NSE_EQ|INE009A01021", "INFY", "NSE_EQ")
    now = time.time()
    assert st.update(-1.0, now, now) == "INVALID"
    assert st.update(math.nan, now, now) == "INVALID"
    assert st.update(100.25, now, now, prev_close=100.0, volume=500) == "UPDATED"
    assert st.ltp_paise == 10025
    assert abs(st.change_pct - 0.25) < 1e-6
    assert st.update(100.25, now, now + 0.1, prev_close=100.0, volume=500) == "DUPLICATE"
    assert st.duplicates == 1
    assert st.update(100.50, now - 1.0, now + 0.2, prev_close=100.0, volume=600) == "OUT_OF_ORDER"
    assert st.out_of_order == 1


def test_incremental_indicators_match_reference_behavior():
    ind = IncrementalIndicators()
    # 20 monotonically rising bars -> RSI should be 100.0, OBV positive, VWAP inside bar range
    for i in range(20):
        c = 100.0 + i
        ind.update_bar(c + 1.0, c - 1.0, c, 1000.0)
    assert ind.count == 20
    assert ind.ema_fast > ind.ema_slow > 100.0
    assert ind.rsi == 100.0
    assert ind.atr is not None and abs(ind.atr - 2.0) < 0.25
    assert ind.obv == 19000.0
    assert ind.vwap is not None and 100.0 <= ind.vwap <= 120.0
    assert ind.rvol is not None and abs(ind.rvol - 1.0) < 1e-6


def test_versioned_evidence_cache_expiry_and_selective_invalidation():
    cache = VersionedEvidenceCache()
    t0 = 1000.0
    k_live = ("INFY", "live_quote", "tick", "upstox", "v1", "s1", "c1")
    k_fund = ("INFY", "fundamentals", "1q", "bse", "v1", "s1", "c1")
    cache.put(k_live, {"ltp": 1500.0}, ttl_seconds=5.0, source="upstox", data_version="v1", now=t0)
    cache.put(k_fund, {"pe": 22.0}, ttl_seconds=3600.0, source="bse", data_version="v1", now=t0)
    assert cache.get(k_live, now=t0 + 2.0).value == {"ltp": 1500.0}
    assert cache.get(k_live, now=t0 + 6.0) is None  # expired
    assert cache.get(k_fund, now=t0 + 6.0).value == {"pe": 22.0}
    # Selective invalidation drops only live_quote, not fundamentals
    assert cache.invalidate_instrument("INFY", "live_quote") == 1
    assert cache.get(k_fund, now=t0 + 10.0) is not None
    assert cache.stats()["expired"] == 1


def test_priority_queue_deterministic_tie_break():
    pq = PriorityCandidateQueue(maxlen=10)
    pq.push("ZZZ", 90.0, 1000.0, {"s": "ZZZ"})
    pq.push("AAA", 90.0, 1005.0, {"s": "AAA"})  # newer timestamp wins over earlier
    pq.push("BBB", 95.0, 999.0, {"s": "BBB"})   # higher score wins over everything
    assert pq.pop()[0] == "BBB"
    assert pq.pop()[0] == "AAA"
    assert pq.pop()[0] == "ZZZ"
    assert pq.pop() is None


def test_upstox_accept_frame_records_monotonic_latency_and_caches_segment():
    m = UpstoxMarket()
    m.connection = "CONNECTED"
    msg = FeedResponse()
    msg.type = 1
    now_ms = int(time.time() * 1000)
    msg.current_ts = now_ms
    msg.market_info.segment_status["NSE_EQ"] = 1
    f = msg.feeds["NSE_EQ|INE009A01021"]
    f.full_feed.market.ltpc.ltp = 1500.0
    f.full_feed.market.ltpc.ltt = now_ms
    f.full_feed.market.ltpc.cp = 1480.0
    f.full_feed.market.volume = 12345
    raw = msg.SerializeToString()

    m.accept_frame(raw, {"NSE_EQ|INE009A01021": "INFY"})
    assert m.last_frame_ns > 0
    assert m._segment_cache["NSE_EQ|INE009A01021"] == "NSE_EQ"
    assert m.quotes["INFY"]["price"] == 1500.0
    assert m.quotes["INFY"]["segment"] == "NSE_EQ"
    # Replaying identical frame marks duplicate without advancing tick_count
    m.accept_frame(raw, {"NSE_EQ|INE009A01021": "INFY"})
    assert m.duplicates == 1 and m.tick_count == 1


def test_fast_path_engine_separates_tick_from_closed_bar_and_caches_evidence():
    from backend.fast_path import FastPathEngine

    m = UpstoxMarket()
    m.connection = "CONNECTED"
    fp = FastPathEngine()
    fp.attach(m)

    # Emit one live tick via real UpstoxMarket.accept_frame
    msg = FeedResponse()
    msg.type = 1
    now_ms = int(time.time() * 1000)
    msg.current_ts = now_ms
    msg.market_info.segment_status["NSE_EQ"] = 1
    f = msg.feeds["NSE_EQ|INE009A01021"]
    f.full_feed.market.ltpc.ltp = 1500.0
    f.full_feed.market.ltpc.ltt = now_ms
    f.full_feed.market.ltpc.cp = 1480.0
    f.full_feed.market.volume = 5000
    m.accept_frame(msg.SerializeToString(), {"NSE_EQ|INE009A01021": "INFY"})

    assert fp.tick_events == 1
    assert fp.bar_events == 0  # live tick NEVER updates closed-bar indicators
    assert "INFY" not in fp.indicators
    assert len(fp.candidates) == 1

    # Closed bar explicitly updates IncrementalIndicators
    fp.on_closed_bar("INFY", 1505.0, 1495.0, 1500.0, 10000.0)
    assert fp.bar_events == 1
    assert fp.indicators["INFY"].count == 1

    # Versioned evidence cache hits in O(1) on unchanged inputs
    calls = {"n": 0}
    def compute():
        calls["n"] += 1
        return {"score": 88}

    assert fp.get_or_compute_evidence("INFY", "momentum", "5m", "upstox", "v1", compute) == {"score": 88}
    assert fp.get_or_compute_evidence("INFY", "momentum", "5m", "upstox", "v1", compute) == {"score": 88}
    assert calls["n"] == 1
    fp.detach(m)


def test_bar_aggregator_emits_only_on_closed_bar():
    from backend.fast_path import FastPathEngine

    fp = FastPathEngine(bar_seconds=60)
    # Two ticks in minute 1 -> bar is still forming, bar_events stays 0
    fp.on_tick("INFY", {"instrument_key": "NSE_EQ|INE009A01021", "price": 100.0, "trade_time": 60.0, "received_at": 60.0, "volume": 100})
    fp.on_tick("INFY", {"instrument_key": "NSE_EQ|INE009A01021", "price": 102.0, "trade_time": 110.0, "received_at": 110.0, "volume": 250})
    assert fp.bar_events == 0
    # Tick in minute 2 -> minute 1 bar closes and triggers IncrementalIndicators
    fp.on_tick("INFY", {"instrument_key": "NSE_EQ|INE009A01021", "price": 101.0, "trade_time": 120.0, "received_at": 120.0, "volume": 300})
    assert fp.bar_events == 1
    assert fp.indicators["INFY"].count == 1
    assert fp.indicators["INFY"].last_close == 102.0


def test_position_protection_triggers_stop_trailing_spread_and_stale():
    from backend.fast_path import FastPathEngine, ProtectedPosition

    fp = FastPathEngine()
    fp.protection.register(ProtectedPosition(
        symbol="INFY", qty=10, entry_price=100.0, stop_loss=95.0, trailing_pct=5.0,
        max_loss_rupees=40.0, max_spread_pct=1.0, stale_seconds=10.0,
    ))
    # New high sets trailing stop at 110 * 0.95 = 104.5
    fp.on_tick("INFY", {"instrument_key": "NSE_EQ|INE009A01021", "price": 110.0, "trade_time": 200.0, "received_at": 200.0,
                        "depth": ((109.9, 10, 110.1, 10),)})
    assert not fp.protection_alerts
    # Drop to 94.0 with wide spread and stale trade_time triggers all 4 alerts
    fp.on_tick("INFY", {"instrument_key": "NSE_EQ|INE009A01021", "price": 94.0, "trade_time": 201.0, "received_at": 220.0,
                        "depth": ((93.0, 10, 96.0, 10),)})
    assert fp.protection_alerts
    alerts = set(fp.protection_alerts[-1][2])
    assert {"STOP_LOSS_HIT", "MAX_LOSS_BREACHED", "ABNORMAL_SPREAD", "STALE_FEED"} <= alerts


def test_deterministic_five_review_passes_all_or_fails_closed():
    from backend.fast_path import VersionedEvidenceCache, deterministic_five_review

    cache = VersionedEvidenceCache()
    # Missing news -> INCOMPLETE (fail closed!)
    inc = deterministic_five_review("INFY", {
        "market": {"data_state": "FRESH", "return_pct": 2.0, "relative_volume": 1.8, "volatility_pct": 2.1},
        "fundamental": {"data_state": "FRESH"},
    }, cache=cache, data_version="v1")
    assert inc["action"] == "INCOMPLETE" and "News" in inc["missing"]

    # All 5 fresh & valid -> BUY_ELIGIBLE with Critical Review checks populated
    ok = deterministic_five_review("INFY", {
        "market": {"data_state": "FRESH", "return_pct": 2.0, "relative_volume": 1.8, "volatility_pct": 2.1},
        "news": {"data_state": "FRESH", "has_verified_article": True, "material_adverse": False},
        "fundamental": {"data_state": "FRESH"},
    }, cache=cache, data_version="v2")
    assert ok["action"] == "BUY_ELIGIBLE"
    assert ok["reports"]["Critical Review"]["objections_checked"]
    assert ok["reports"]["Critical Review"]["unresolved_risks"] == []
    # Adverse news -> HOLD (not BUY_ELIGIBLE)
    adv = deterministic_five_review("INFY", {
        "market": {"data_state": "FRESH", "return_pct": 2.0, "relative_volume": 1.8, "volatility_pct": 2.1},
        "news": {"data_state": "FRESH", "has_verified_article": True, "material_adverse": True},
        "fundamental": {"data_state": "FRESH"},
    }, cache=cache, data_version="v3")
    assert adv["action"] == "HOLD" and adv["reports"]["News"]["decision"] == "REJECT"


def test_sync_protected_positions_and_llm_disabled_toggle(tmp_path):
    import asyncio
    from backend.core import Store
    from backend.engine import Engine, EngineConfig, ROLES, save_engine
    from backend.fast_path import FastPathEngine
    from backend.ai_providers import Providers

    store = Store(tmp_path / "sync.db")
    with store.connect() as conn:
        conn.execute("INSERT INTO positions(symbol, quantity, average_price, updated_at) VALUES(?,?,?,?)",
                     ("INFY", 5, 1000.0, "2026-12-22T09:00:00+00:00"))
        conn.execute("INSERT INTO managed_positions(symbol, stop, target) VALUES(?,?,?)",
                     ("INFY", 960.0, 1080.0))

    fp = FastPathEngine()
    assert fp.sync_protected_positions(store) == 1
    assert "INFY" in fp.protection.positions
    assert fp.protection.positions["INFY"].stop_loss == 960.0
    now = time.time()
    fp.on_tick("INFY", {"instrument_key": "NSE_EQ|INE009A01021", "price": 955.0, "trade_time": now, "received_at": now})
    assert fp.protection_alerts and "STOP_LOSS_HIT" in fp.protection_alerts[-1][2]

    # Closing position removes it from monitor
    with store.connect() as conn:
        conn.execute("UPDATE positions SET quantity=0 WHERE symbol='INFY'")
    assert fp.sync_protected_positions(store) == 0
    assert "INFY" not in fp.protection.positions

    # Engine.review() with llm_enabled=False never invokes provider
    save_engine(store, EngineConfig(llm_enabled=False))
    eng = Engine(None, Providers())
    ev_full = {"symbol": "INFY", "evidence": {
        "market": {"data_state": "FRESH", "return_pct": 2.1, "relative_volume": 1.6, "volatility_pct": 2.0},
        "news": {"data_state": "FRESH", "has_verified_article": True, "material_adverse": False},
        "fundamental": {"data_state": "FRESH"},
    }}
    async def run_all():
        for role in ROLES:
            parsed, _, err = await eng.review(store, role, "groq", ev_full, 5)
            assert not err and parsed is not None and parsed.decision == "APPROVE"
    asyncio.run(run_all())

    # Missing news still fails closed (INCOMPLETE) even with llm_enabled=False
    ev_no_news = {"symbol": "INFY", "evidence": {
        "market": {"data_state": "FRESH", "return_pct": 2.1, "relative_volume": 1.6, "volatility_pct": 2.0},
        "fundamental": {"data_state": "FRESH"},
    }}
    parsed, _, err = asyncio.run(eng.review(store, "News", "groq", ev_no_news, 5))
    assert parsed is None and err is not None



