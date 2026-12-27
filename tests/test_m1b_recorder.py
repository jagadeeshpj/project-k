"""M1b tests: non-blocking raw-tap seam, DQ gate R1-R9, tri-codec fallback, atomicity, and /api/system/recorder."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.dq_gate import DQGate
from backend.fast_path import FastPathEngine
from backend.hop_timing import HopTimer
from backend.market_schema import (
    DQ_R1_INVALID_PRICE,
    DQ_R2_INVALID_VOLUME,
    DQ_R3_OUT_OF_ORDER,
    DQ_R4_DUPLICATE,
    DQ_R5_STALE_FEED,
    DQ_R6_CROSSED_BOOK,
    DQ_R7_PRICE_JUMP,
    DQ_R8_BAD_TIMESTAMP,
    DQ_R9_MISSING_INSTRUMENT,
    SCHEMA_VERSION,
    Tick,
)
from backend.recorder import MarketRecorder, available_codecs, iter_partition_records, select_codec
from backend.upstox import UpstoxMarket
from backend.upstox_wire import FeedResponse


def _make_raw(
    key: str = "NSE_EQ|INE002A01018",
    symbol: str = "RELIANCE",
    seg: str = "NSE_EQ",
    ltp: float = 2980.0,
    cp: float = 2950.0,
    ltt_ms: int | None = None,
    volume: int | None = 1000,
    depth: tuple = ((2979.5, 100, 2980.5, 50),),
    wall_ns: int | None = None,
    mono_ns: int | None = None,
    pre_flag: str | None = None,
) -> tuple:
    now_ns = time.time_ns() if wall_ns is None else wall_ns
    ms = int(now_ns // 1_000_000) if ltt_ms is None else ltt_ms
    return (key, symbol, seg, ltp, cp, ms, volume, depth, now_ns, mono_ns or time.perf_counter_ns(), pre_flag)


def _encode_feed(entries: list[dict], current_ts_ms: int | None = None) -> bytes:
    msg = FeedResponse()
    msg.current_ts = current_ts_ms if current_ts_ms is not None else int(time.time() * 1000)
    for item in entries:
        feed = msg.feeds[item["key"]]
        if item.get("full", True):
            ltpc = feed.full_feed.market.ltpc
            ltpc.ltp = item["ltp"]
            ltpc.cp = item.get("cp", item["ltp"])
            ltpc.ltt = item["ltt_ms"]
            feed.full_feed.market.volume = item.get("volume", 1000)
            for bid_p, bid_q, ask_p, ask_q in item.get("depth", ()):
                lv = feed.full_feed.market.market_level.levels.add()
                lv.bid_p = bid_p
                lv.bid_q = bid_q
                lv.ask_p = ask_p
                lv.ask_q = ask_q
        else:
            ltpc = feed.ltpc
            ltpc.ltp = item["ltp"]
            ltpc.cp = item.get("cp", item["ltp"])
            ltpc.ltt = item["ltt_ms"]
    return msg.SerializeToString()


def test_raw_tap_captures_pre_filter_drops_without_affecting_quotes():
    market = UpstoxMarket()
    reverse = {"NSE_EQ|INE002A01018": "RELIANCE"}
    now_ms = int(time.time() * 1000)
    raw_seen = []
    live_seen = []
    market.tick_listeners.append(lambda sym, snap: live_seen.append((sym, snap["price"])))
    market.raw_tick_listeners.append(raw_seen.append)

    # 1. Valid tick
    market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": 2980.0, "ltt_ms": now_ms - 100}]), reverse)
    # 2. R1 invalid price (<=0)
    market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": -5.0, "ltt_ms": now_ms - 50}]), reverse)
    # 3. R8 future timestamp
    market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": 2981.0, "ltt_ms": now_ms + 60_000}]), reverse)
    # 4. R3 out of order
    market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": 2979.0, "ltt_ms": now_ms - 5_000}]), reverse)
    # 5. R4 duplicate
    market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": 2980.0, "ltt_ms": now_ms - 100}]), reverse)

    assert len(live_seen) == 1
    assert live_seen[0] == ("RELIANCE", 2980.0)
    pre_flags = [item[10] for item in raw_seen]
    assert pre_flags == [None, "R1_INVALID_PRICE", "R8_BAD_TIMESTAMP", "R3_OUT_OF_ORDER", "R4_DUPLICATE"]


def test_flag_off_equivalence_and_listener_fault_isolation():
    market = UpstoxMarket()
    fp = FastPathEngine()
    fp.attach(market)
    reverse = {"NSE_EQ|INE002A01018": "RELIANCE"}
    now_ms = int(time.time() * 1000)

    # Empty raw_tick_listeners
    assert market.raw_tick_listeners == []
    market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": 2980.0, "ltt_ms": now_ms}]), reverse)
    assert market.tick_count == 1
    assert fp.tick_events == 1

    # Crashing raw listener must NEVER break accept_frame or FastPathEngine
    def boom(_item):
        raise RuntimeError("simulated recorder crash")

    market.raw_tick_listeners.append(boom)
    market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": 2981.0, "ltt_ms": now_ms + 10}]), reverse)
    assert market.tick_count == 2
    assert fp.tick_events == 2
    assert market.quotes["RELIANCE"]["price"] == 2981.0


def test_dq_gate_evaluates_all_nine_rules():
    gate = DQGate(stale_after_ns=15_000_000_000, future_skew_ns=5_000_000_000, max_jump_pct=0.20)
    base_wall = 1_700_000_000_000_000_000

    def mk(**kw):
        defaults = dict(
            schema_version=SCHEMA_VERSION, source="upstox", venue="NSE", symbol="INFY",
            instrument_key="NSE_EQ|INE009A01021", seq=1,
            exchange_ts_ns=base_wall - 100_000_000, recv_wall_ns=base_wall, recv_mono_ns=1,
            ltp_paise=10000, volume=100, bid_paise=9995, ask_paise=10005,
        )
        defaults.update(kw)
        return Tick(**defaults)

    # Clean baseline
    t0 = gate.evaluate(mk(seq=1))
    assert t0.dq_flags == 0
    # R1
    assert gate.evaluate(mk(seq=2, ltp_paise=0)).dq_flags & DQ_R1_INVALID_PRICE
    # R2
    assert gate.evaluate(mk(seq=3, volume=-5)).dq_flags & DQ_R2_INVALID_VOLUME
    # R3
    assert gate.evaluate(mk(seq=4, exchange_ts_ns=base_wall - 500_000_000)).dq_flags & DQ_R3_OUT_OF_ORDER
    # R4 (exact duplicate of baseline)
    assert gate.evaluate(mk(seq=5)).dq_flags & DQ_R4_DUPLICATE
    # R5 stale
    assert gate.evaluate(mk(seq=6, exchange_ts_ns=base_wall - 30_000_000_000)).dq_flags & DQ_R5_STALE_FEED
    # R6 crossed book
    assert gate.evaluate(mk(seq=7, bid_paise=10010, ask_paise=10000)).dq_flags & DQ_R6_CROSSED_BOOK
    # R7 price jump (>20%)
    assert gate.evaluate(mk(seq=8, ltp_paise=13000, exchange_ts_ns=base_wall - 50_000_000)).dq_flags & DQ_R7_PRICE_JUMP
    # R8 future timestamp
    assert gate.evaluate(mk(seq=9, exchange_ts_ns=base_wall + 10_000_000_000)).dq_flags & DQ_R8_BAD_TIMESTAMP
    # R9 missing instrument
    assert gate.evaluate(mk(seq=10, venue="UNKNOWN", symbol="", instrument_key="")).dq_flags & DQ_R9_MISSING_INSTRUMENT

    counts = gate.counts()
    assert all(counts[f"R{i}"] >= 1 for i in range(1, 10))


@pytest.mark.parametrize("codec", [c for c in ("jsonl_zst", "jsonl_gz") if c in available_codecs()])
def test_recorder_roundtrip_parity_across_codecs(tmp_path, codec):
    rec = MarketRecorder(tmp_path / codec, format_name=codec, max_part_rows=5, flush_interval_s=0.1,
                         min_free_mb=0, dq_gate=DQGate(), hop_timer=HopTimer(sample_kind="SYNTHETIC"))
    rec.start()
    for i in range(12):
        rec.enqueue_raw(_make_raw(ltp=2980.0 + i * 0.05, ltt_ms=int(time.time() * 1000) + i))
    rec.stop()

    m = rec.metrics()
    assert m["written"] == 12
    assert m["dropped_queue_full"] == 0
    assert m["write_errors"] == 0
    assert m["integrity_errors"] == []

    pdirs = list((tmp_path / codec / "v1").rglob("manifest.json"))
    assert len(pdirs) == 1
    records = list(iter_partition_records(pdirs[0].parent, verify_sha256=True))
    assert len(records) == 12
    assert [r.seq for r in records] == list(range(1, 13))
    assert all(isinstance(r, Tick) and r.ltp_paise > 0 for r in records)


def test_queue_overflow_drops_without_blocking(tmp_path):
    rec = MarketRecorder(tmp_path / "overflow", format_name="jsonl_gz", queue_size=5, min_free_mb=0, flush_interval_s=10.0)
    # Do not start writer thread so queue stays full
    results = [rec.enqueue_raw(_make_raw(ltp=100.0 + i)) for i in range(25)]
    assert sum(results) == 5
    m = rec.metrics()
    assert m["enqueued"] == 5
    assert m["dropped_queue_full"] == 20
    assert m["drop_rate"] == pytest.approx(0.8, abs=1e-6)


def test_slow_disk_500ms_does_not_block_accept_frame_or_fast_path(tmp_path):
    def slow_write(_pdir, _recs):
        time.sleep(0.5)

    rec = MarketRecorder(tmp_path / "slow", format_name="jsonl_gz", queue_size=1024, max_part_rows=2,
                         flush_interval_s=0.05, min_free_mb=0, writer_hook=slow_write)
    rec.start()
    market = UpstoxMarket()
    fp = FastPathEngine()
    fp.attach(market)
    market.raw_tick_listeners.append(rec.enqueue_raw)
    reverse = {"NSE_EQ|INE002A01018": "RELIANCE"}
    now_ms = int(time.time() * 1000)

    # Trigger flush in background writer
    for i in range(3):
        market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": 2980.0 + i, "ltt_ms": now_ms + i}]), reverse)

    # Wait briefly so writer is definitely inside 500 ms sleep
    time.sleep(0.05)
    t0 = time.perf_counter_ns()
    market.accept_frame(_encode_feed([{"key": "NSE_EQ|INE002A01018", "ltp": 2990.0, "ltt_ms": now_ms + 100}]), reverse)
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    assert elapsed_ms < 5.0, f"accept_frame blocked by slow writer: {elapsed_ms:.3f} ms"
    assert fp.tick_events == 4
    rec.stop()
    assert rec.metrics()["written"] == 4


def test_crash_recovery_tmp_cleanup_and_manifest_tamper_detection(tmp_path):
    root = tmp_path / "recover"
    rec = MarketRecorder(root, format_name="jsonl_gz", max_part_rows=10, min_free_mb=0, flush_interval_s=0.1)
    rec.start()
    rec.enqueue_raw(_make_raw(ltp=1500.0))
    rec.stop()

    manifest_path = next((root / "v1").rglob("manifest.json"))
    pdir = manifest_path.parent
    orphan = pdir / "part-9999.jsonl.gz.tmp"
    orphan.write_bytes(b"partial-crash-data")

    # Startup removes orphan .tmp and validates intact parts
    rec2 = MarketRecorder(root, format_name="jsonl_gz", min_free_mb=0)
    res = rec2.recover_and_verify()
    assert not orphan.exists()
    assert res["removed_tmp"] == 1
    assert res["integrity_errors"] == []

    # Corrupt committed file -> detected by recover_and_verify & iter_partition_records(verify_sha256=True)
    part_file = next(pdir.glob("part-*.jsonl.gz"))
    part_file.write_bytes(b"corrupted!")
    res_bad = rec2.recover_and_verify()
    assert len(res_bad["integrity_errors"]) == 1
    with pytest.raises(ValueError, match="SHA-256"):
        list(iter_partition_records(pdir, verify_sha256=True))


def test_low_disk_cutoff_stops_writing_without_raising(tmp_path):
    rec = MarketRecorder(tmp_path / "lowdisk", format_name="jsonl_gz", max_part_rows=1, min_free_mb=512,
                         flush_interval_s=0.05, free_mb_fn=lambda _p: 100.0)
    rec.start()
    assert rec.enqueue_raw(_make_raw(ltp=500.0)) is True
    assert rec.enqueue_raw(_make_raw(ltp=501.0)) is True
    rec.stop()
    m = rec.metrics()
    assert m["low_disk_stopped"] is True
    assert m["written"] == 0
    assert m["write_errors"] == 0


def test_select_codec_invalid_raises():
    with pytest.raises(ValueError):
        select_codec("bogus_codec")


def test_recorder_endpoint_localhost_only_and_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_DATABASE_PATH", str(tmp_path / "api_test.db"))
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    import importlib
    import backend.app as app_mod

    importlib.reload(app_mod)
    with TestClient(app_mod.app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)) as client:
        r = client.get("/api/system/recorder")
        assert r.status_code == 200
        body = r.json()
        assert body["flags"]["NEXUS_RECORDER"] is False
        assert body["running"] is False
        text = json.dumps(body).lower()
        assert "api_key" not in text and "secret" not in text and "token" not in text

    with TestClient(app_mod.app, base_url="http://10.0.0.9:8001", client=("10.0.0.9", 50000)) as remote:
        r = remote.get("/api/system/recorder")
        assert r.status_code == 403
    with TestClient(app_mod.app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)) as xsite:
        r = xsite.get("/api/system/recorder", headers={"Origin": "http://evil.example"})
        assert r.status_code == 403
