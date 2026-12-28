"""Batch 1 tests: Upstox bulk quote batching, 60s scanner backoff cooldown, and recorder batching/manifest deferral."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from backend import market_intelligence
from backend.recorder import MarketRecorder, iter_partition_records
from backend.upstox import (
    FULL_QUOTES_PATH,
    QUOTE_BATCH_LIMIT,
    SCANNER_RATE_LIMIT_COOLDOWN_SECONDS,
    MarketError,
    MarketSettings,
    UpstoxMarket,
)


class _DummyTokenStore:
    def __init__(self, token: str = "dummy-token"):
        self._token = token
        self.path = SimpleNamespace(is_file=lambda: True)

    def load(self) -> str:
        return self._token


def _make_raw(i: int = 0) -> tuple:
    now_ns = time.time_ns()
    ms = int(now_ns // 1_000_000) + i
    return (
        "NSE_EQ|INE002A01018",
        "RELIANCE",
        "NSE_EQ",
        2980.0 + i * 0.05,
        2950.0,
        ms,
        1000 + i,
        ((2979.5, 100, 2980.5, 50),),
        now_ns,
        time.perf_counter_ns(),
        None,
    )


def test_bulk_quote_batching_sends_up_to_500_keys_per_call():
    assert QUOTE_BATCH_LIMIT == 500
    settings = MarketSettings(enabled=True, scan_batch_size=500)
    assert settings.scan_batch_size == 500

    # Prepare 500 symbols and verify market_intelligence.collect sends ONE bulk call for 500 keys
    calls: list[tuple[str, dict]] = []

    class _FakeMarket:
        def get(self, _settings, path, params=None, **kwargs):
            calls.append((path, dict(params or {})))
            keys = (params or {}).get("instrument_key", "").split(",")
            return {
                k: {
                    "instrument_token": k,
                    "last_price": 100.0,
                    "ohlc": {"open": 99.0, "high": 101.0, "low": 98.5, "close": 100.0},
                    "volume": 10000,
                }
                for k in keys
                if k
            }

    batch = {
        f"SYM{i}": {"instrument_key": f"NSE_EQ|INE{i:09d}", "autonomous_eligible": True}
        for i in range(500)
    }
    market_intelligence.collect(_FakeMarket(), settings, batch)
    assert len(calls) == 1
    path, params = calls[0]
    assert path == FULL_QUOTES_PATH
    sent_keys = params["instrument_key"].split(",")
    assert len(sent_keys) == 500


def test_http_429_triggers_60s_scanner_cooldown_while_priority_stays_allowed():
    assert SCANNER_RATE_LIMIT_COOLDOWN_SECONDS == 60
    calls = []

    def _fetch(url, params=None, token=None):
        calls.append(url)
        if len(calls) == 1:
            raise MarketError("Upstox rate limit reached", 429)
        return json.dumps({"status": "success", "data": {"NSE_EQ|INE002A01018": {"last_price": 2980.0}}}).encode()

    market = UpstoxMarket(token_store=_DummyTokenStore(), fetch=_fetch)
    settings = MarketSettings(enabled=True)

    before = time.time()
    with pytest.raises(MarketError) as exc_info:
        market.get(settings, FULL_QUOTES_PATH, {"instrument_key": "NSE_EQ|INE002A01018"})
    assert exc_info.value.status == 429

    # Scanner cooldown is at least 60 seconds
    assert market.scan_backoff_until >= before + 59.0
    st = market.status(settings)
    assert st["scan_backoff_seconds"] >= 59

    # Ordinary scanner quote is blocked during cooldown
    with pytest.raises(MarketError) as blocked:
        market.reserve_read(priority=False)
    assert blocked.value.status == 429

    # Held-position REST fallback (priority=True) stays allowed
    market.reserve_read(priority=True)
    data = market.get(
        settings,
        FULL_QUOTES_PATH,
        {"instrument_key": "NSE_EQ|INE002A01018"},
        priority=True,
    )
    assert "NSE_EQ|INE002A01018" in data


def test_udapi10005_triggers_60s_scanner_cooldown_while_priority_stays_allowed():
    calls = []

    def _fetch(url, params=None, token=None):
        calls.append(url)
        if len(calls) == 1:
            return json.dumps(
                {"status": "error", "errors": [{"errorCode": "UDAPI10005", "message": "Too many requests"}]}
            ).encode()
        return json.dumps({"status": "success", "data": {"NSE_EQ|INE002A01018": {"last_price": 2981.0}}}).encode()

    market = UpstoxMarket(token_store=_DummyTokenStore(), fetch=_fetch)
    settings = MarketSettings(enabled=True)

    before = time.time()
    with pytest.raises(MarketError) as exc_info:
        market.get(settings, FULL_QUOTES_PATH, {"instrument_key": "NSE_EQ|INE002A01018"})
    assert exc_info.value.status == 429
    assert "UDAPI10005" in str(exc_info.value)
    assert market.scan_backoff_until >= before + 59.0

    # Ordinary scanner quote blocked
    with pytest.raises(MarketError) as blocked:
        market.get(settings, FULL_QUOTES_PATH, {"instrument_key": "NSE_EQ|INE002A01018"}, priority=False)
    assert blocked.value.status == 429

    # Priority REST fallback remains allowed
    data = market.get(
        settings,
        FULL_QUOTES_PATH,
        {"instrument_key": "NSE_EQ|INE002A01018"},
        priority=True,
    )
    assert data["NSE_EQ|INE002A01018"]["last_price"] == 2981.0


def test_recorder_defaults():
    rec = MarketRecorder(root_dir="unused_test_root", format_name="jsonl_gz", min_free_mb=0)
    assert rec.flush_interval_s == 30.0
    assert rec.flush_max_rows == 5000
    assert rec.manifest_flush_interval_s == 300.0


def test_multiple_ticks_inside_one_window_produce_single_part_file(tmp_path):
    rec = MarketRecorder(tmp_path / "single_part", format_name="jsonl_gz", min_free_mb=0)
    rec.start()
    for i in range(25):
        assert rec.enqueue_raw(_make_raw(i)) is True
    rec.stop()

    manifest_path = next((tmp_path / "single_part" / "v1").rglob("manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(manifest["parts"]) == 1
    assert manifest["total_rows"] == 25
    records = list(iter_partition_records(manifest_path.parent, verify_sha256=True))
    assert len(records) == 25


def test_flush_max_rows_triggers_immediate_flush_and_defers_manifest(tmp_path):
    rec = MarketRecorder(
        tmp_path / "max_rows",
        format_name="jsonl_gz",
        flush_interval_s=30.0,
        flush_max_rows=5,
        manifest_flush_interval_s=300.0,
        min_free_mb=0,
    )
    rec.start()
    for i in range(5):
        assert rec.enqueue_raw(_make_raw(i)) is True

    # Wait briefly for writer thread to process the 5-row threshold flush
    deadline = time.time() + 2.0
    while time.time() < deadline and rec.metrics()["partitions_written"] < 1:
        time.sleep(0.02)

    m = rec.metrics()
    assert m["partitions_written"] == 1
    assert m["written"] == 5
    assert m["dirty_manifests"] == 1

    # manifest.json is deferred (not yet written on disk inside 300s interval)
    manifests_before_stop = list((tmp_path / "max_rows" / "v1").rglob("manifest.json"))
    assert manifests_before_stop == []

    # Part file IS already written on disk
    parts = list((tmp_path / "max_rows" / "v1").rglob("part-*.jsonl.gz"))
    assert len(parts) == 1

    # stop() flushes dirty manifest cleanly
    rec.stop()
    manifests_after_stop = list((tmp_path / "max_rows" / "v1").rglob("manifest.json"))
    assert len(manifests_after_stop) == 1
    manifest = json.loads(manifests_after_stop[0].read_text(encoding="utf-8"))
    assert manifest["total_rows"] == 5
    assert len(manifest["parts"]) == 1
    records = list(iter_partition_records(manifests_after_stop[0].parent, verify_sha256=True))
    assert len(records) == 5
