"""Non-blocking raw-tap market-data recorder with tri-codec fallback (M1b).

Codec fallback order (D5):
  1. parquet    (when pyarrow is importable)
  2. jsonl_zst  (Python 3.14+ stdlib compression.zstd)
  3. jsonl_gz   (stdlib gzip, Python 3.11+)

Feed-path contract:
  enqueue_raw(raw_tuple) performs ONLY queue.put_nowait(raw_tuple) and integer
  counter increments. It NEVER serializes JSON, evaluates DQ rules, acquires
  blocking locks, sleeps, retries, touches SQLite, or performs disk I/O.
"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import logging
import os
import queue
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from backend.dq_gate import DQGate
from backend.hop_timing import HopTimer
from backend.market_schema import (
    SCHEMA_VERSION,
    MarketRecord,
    SchemaVersionError,
    from_json_line,
    raw_tuple_to_tick,
    record_from_dict,
    to_json_line,
)
from backend.market_schema.models import Tick

log = logging.getLogger("nexus.recorder")

_PART_EXTENSIONS = {
    "parquet": ".parquet",
    "jsonl_zst": ".jsonl.zst",
    "jsonl_gz": ".jsonl.gz",
}


def has_pyarrow() -> bool:
    return importlib.util.find_spec("pyarrow") is not None


def has_stdlib_zstd() -> bool:
    return importlib.util.find_spec("compression.zstd") is not None


def available_codecs() -> list[str]:
    out: list[str] = []
    if has_pyarrow():
        out.append("parquet")
    if has_stdlib_zstd():
        out.append("jsonl_zst")
    out.append("jsonl_gz")
    return out


def select_codec(requested: str = "auto") -> str:
    req = (requested or "auto").strip().lower()
    if req == "auto":
        return available_codecs()[0]
    if req == "parquet":
        if not has_pyarrow():
            raise RuntimeError("Requested recorder codec 'parquet' is unavailable (pyarrow not installed)")
        return "parquet"
    if req == "jsonl_zst":
        if not has_stdlib_zstd():
            raise RuntimeError("Requested recorder codec 'jsonl_zst' is unavailable (requires Python 3.14+ stdlib compression.zstd)")
        return "jsonl_zst"
    if req == "jsonl_gz":
        return "jsonl_gz"
    raise ValueError(f"Unsupported NEXUS_RECORDER_FORMAT={requested!r}; expected auto, parquet, jsonl_zst, or jsonl_gz")


def _utc_iso(ns: int | None = None) -> str:
    ts = (ns / 1_000_000_000.0) if ns is not None else time.time()
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def _utc_date_from_ns(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1_000_000_000.0, timezone.utc).strftime("%Y-%m-%d")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> tuple[str, int]:
    """Write bytes via <path>.tmp -> flush -> os.fsync -> os.replace. Returns (sha256, size)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    digest = hashlib.sha256(data).hexdigest()
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return digest, len(data)


def _compress_jsonl(records: list[Tick], codec: str) -> bytes:
    payload = ("\n".join(to_json_line(r) for r in records) + "\n").encode("utf-8")
    if codec == "jsonl_zst":
        from compression import zstd  # type: ignore[import-not-found]  # Python 3.14+ stdlib

        return zstd.compress(payload)
    if codec == "jsonl_gz":
        return gzip.compress(payload, compresslevel=6)
    raise ValueError(f"Unsupported JSONL codec: {codec}")


def _write_part_file(path: Path, records: list[Tick], codec: str) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if codec in {"jsonl_zst", "jsonl_gz"}:
        compressed = _compress_jsonl(records, codec)
        return _atomic_write_bytes(path, compressed)
    if codec == "parquet":
        import pyarrow as pa  # noqa: PLC0415
        import pyarrow.parquet as pq  # noqa: PLC0415
        from backend.market_schema.serialization import tick_arrow_schema  # noqa: PLC0415

        rows = {
            "record_type": ["tick"] * len(records),
            "schema_version": [r.schema_version for r in records],
            "source": [r.source for r in records],
            "venue": [r.venue for r in records],
            "symbol": [r.symbol for r in records],
            "instrument_key": [r.instrument_key for r in records],
            "seq": [r.seq for r in records],
            "exchange_ts_ns": [r.exchange_ts_ns for r in records],
            "recv_wall_ns": [r.recv_wall_ns for r in records],
            "recv_mono_ns": [r.recv_mono_ns for r in records],
            "ltp_paise": [r.ltp_paise for r in records],
            "prev_close_paise": [r.prev_close_paise for r in records],
            "volume": [r.volume for r in records],
            "bid_paise": [r.bid_paise for r in records],
            "bid_qty": [r.bid_qty for r in records],
            "ask_paise": [r.ask_paise for r in records],
            "ask_qty": [r.ask_qty for r in records],
            "depth_json": [
                json.dumps([[d.level, d.bid_paise, d.bid_qty, d.ask_paise, d.ask_qty] for d in r.depth], separators=(",", ":"))
                for r in records
            ],
            "dq_flags": [r.dq_flags for r in records],
            "raw_pre_flag": [r.raw_pre_flag for r in records],
        }
        table = pa.table(rows, schema=tick_arrow_schema())
        pq.write_table(table, tmp, compression="zstd")
        with tmp.open("rb+") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        digest = _sha256_file(tmp)
        size = tmp.stat().st_size
        os.replace(tmp, path)
        return digest, size
    raise ValueError(f"Unsupported codec: {codec}")


def iter_partition_records(partition_dir: str | Path, *, verify_sha256: bool = False) -> Iterator[MarketRecord]:
    """Unified replay iterator across parquet, jsonl_zst, and jsonl_gz partitions."""
    pdir = Path(partition_dir)
    manifest_path = pdir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest.json in {pdir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Unsupported manifest schema_version={manifest.get('schema_version')!r}; expected {SCHEMA_VERSION}"
        )
    fmt = manifest.get("format")
    for part in manifest.get("parts", []):
        part_path = pdir / part["file"]
        if not part_path.is_file():
            raise FileNotFoundError(f"Missing partition file: {part_path}")
        if verify_sha256:
            actual = _sha256_file(part_path)
            if actual != part.get("sha256"):
                raise ValueError(f"SHA-256 mismatch for {part_path.name}: expected {part.get('sha256')}, got {actual}")
        if fmt == "jsonl_zst":
            from compression import zstd  # type: ignore[import-not-found]  # Python 3.14+ stdlib

            raw = zstd.decompress(part_path.read_bytes())
            for line in raw.decode("utf-8").splitlines():
                if line:
                    yield from_json_line(line)
        elif fmt == "jsonl_gz":
            raw = gzip.decompress(part_path.read_bytes())
            for line in raw.decode("utf-8").splitlines():
                if line:
                    yield from_json_line(line)
        elif fmt == "parquet":
            import pyarrow.parquet as pq  # noqa: PLC0415

            table = pq.read_table(part_path)
            for row in table.to_pylist():
                depth_raw = json.loads(row.pop("depth_json") or "[]")
                row["depth"] = depth_raw
                yield record_from_dict(row)
        else:
            raise ValueError(f"Unsupported partition format: {fmt!r}")


class MarketRecorder:
    """Bounded raw-tap queue + dedicated background writer thread."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        format_name: str = "auto",
        queue_size: int = 16384,
        max_part_rows: int = 50000,
        flush_interval_s: float = 30.0,
        flush_max_rows: int = 5000,
        manifest_flush_interval_s: float = 300.0,
        min_free_mb: int = 512,
        dq_gate: DQGate | None = None,
        hop_timer: HopTimer | None = None,
        source: str = "upstox",
        writer_hook: Callable[[Path, list[Tick]], None] | None = None,
        free_mb_fn: Callable[[Path], float] | None = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.codec = select_codec(format_name)
        self.queue_size = max(1, int(queue_size))
        self.max_part_rows = max(1, int(max_part_rows))
        self.flush_interval_s = max(0.05, float(flush_interval_s))
        self.flush_max_rows = max(1, int(flush_max_rows))
        self.manifest_flush_interval_s = max(0.05, float(manifest_flush_interval_s))
        self.min_free_mb = max(0, int(min_free_mb))
        self.dq_gate = dq_gate
        self.hop_timer = hop_timer
        self.source = source
        self._writer_hook = writer_hook
        self._free_mb_fn = free_mb_fn

        self._q: queue.Queue[tuple[Any, ...] | None] = queue.Queue(maxsize=self.queue_size)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False

        # Feed-thread counters (single integer increment, lock-free on CPython)
        self._enqueued = 0
        self._dropped_queue_full = 0

        # Writer-thread state & counters
        self._stats_lock = threading.Lock()
        self._seq = 0
        self._written = 0
        self._write_errors = 0
        self._partitions_written = 0
        self._peak_queue_depth = 0
        self._low_disk_stopped = False
        self._last_free_mb: float | None = None
        self._last_flush_at: str | None = None
        self._integrity_errors: list[dict[str, str]] = []
        self._recovered_tmp_files = 0
        self._buffers: dict[tuple[str, str, str], list[Tick]] = {}
        self._part_counters: dict[tuple[str, str, str], int] = {}
        self._manifests: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._dirty_manifests: set[tuple[str, str, str]] = set()
        self._last_manifest_flush_mono: float = time.monotonic()
        self._dropped_since_flush = 0
        self._last_seen_dropped = 0

    def enqueue_raw(self, raw_tuple: tuple[Any, ...]) -> bool:
        """Feed-path entrypoint. ONLY calls put_nowait() — never blocks, sleeps, or retries."""
        try:
            self._q.put_nowait(raw_tuple)
            self._enqueued += 1
            return True
        except queue.Full:
            self._dropped_queue_full += 1
            return False

    def start(self) -> None:
        if self._running:
            return
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        self._running = True
        self._thread = threading.Thread(target=self._run, name="nexus-recorder", daemon=True)
        self._thread.start()
        threading.Thread(
            target=self.recover_and_verify,
            name="nexus-recorder-verify",
            daemon=True,
        ).start()

    def stop(self, *, timeout_s: float = 10.0) -> None:
        if not self._running:
            return
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
        self._thread = None
        self._running = False

    def _free_mb(self) -> float:
        if self._free_mb_fn is not None:
            return float(self._free_mb_fn(self.root_dir))
        usage = shutil.disk_usage(self.root_dir)
        return usage.free / (1024.0 * 1024.0)

    def recover_and_verify(self) -> dict[str, Any]:
        """Remove orphaned .tmp files and verify existing manifest.json SHA-256 checksums."""
        removed_tmp = 0
        errors: list[dict[str, str]] = []
        v1_dir = self.root_dir / "v1"
        if v1_dir.is_dir():
            for tmp_file in v1_dir.rglob("*.tmp"):
                try:
                    tmp_file.unlink()
                    removed_tmp += 1
                except OSError as exc:
                    errors.append({"file": str(tmp_file), "error": f"tmp_cleanup_failed: {type(exc).__name__}"})
            for manifest_path in v1_dir.rglob("manifest.json"):
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    errors.append({"file": str(manifest_path), "error": f"manifest_unreadable: {type(exc).__name__}"})
                    continue
                if manifest.get("schema_version") != SCHEMA_VERSION:
                    errors.append({"file": str(manifest_path), "error": f"schema_version_mismatch: {manifest.get('schema_version')}"})
                    continue
                for part in manifest.get("parts", []):
                    part_path = manifest_path.parent / part.get("file", "")
                    if not part_path.is_file():
                        errors.append({"file": str(part_path), "error": "missing_part_file"})
                        continue
                    try:
                        actual_size = part_path.stat().st_size
                        if "bytes" in part and actual_size != int(part["bytes"]):
                            errors.append({"file": str(part_path), "error": "size_mismatch"})
                            continue
                        actual_sha = _sha256_file(part_path)
                        if actual_sha != part.get("sha256"):
                            errors.append({"file": str(part_path), "error": "sha256_mismatch"})
                    except OSError as exc:
                        errors.append({"file": str(part_path), "error": f"read_error: {type(exc).__name__}"})
        with self._stats_lock:
            self._recovered_tmp_files += removed_tmp
            self._integrity_errors = errors
        return {"removed_tmp": removed_tmp, "integrity_errors": list(errors)}

    def _partition_dir(self, date_str: str, venue: str, source: str) -> Path:
        return self.root_dir / "v1" / f"date={date_str}" / f"venue={venue}" / f"source={source}"

    def _next_part_index(self, key: tuple[str, str, str], pdir: Path) -> int:
        idx = self._part_counters.get(key)
        if idx is None:
            manifest_path = pdir / "manifest.json"
            existing = 0
            if manifest_path.is_file():
                try:
                    data = json.loads(manifest_path.read_text(encoding="utf-8"))
                    existing = len(data.get("parts", []))
                except (OSError, ValueError):
                    existing = 0
            idx = existing
        idx += 1
        self._part_counters[key] = idx
        return idx

    def _flush_partition(self, key: tuple[str, str, str], records: list[Tick]) -> None:
        if not records:
            return
        date_str, venue, source = key
        free_mb = self._free_mb()
        with self._stats_lock:
            self._last_free_mb = round(free_mb, 2)
        if self.min_free_mb > 0 and free_mb < self.min_free_mb:
            with self._stats_lock:
                if not self._low_disk_stopped:
                    log.warning("Recorder stopped: free disk %.1f MB < minimum %d MB", free_mb, self.min_free_mb)
                self._low_disk_stopped = True
            return

        pdir = self._partition_dir(date_str, venue, source)
        if self._writer_hook is not None:
            self._writer_hook(pdir, records)

        t0 = time.perf_counter_ns()
        ext = _PART_EXTENSIONS[self.codec]
        part_idx = self._next_part_index(key, pdir)
        part_name = f"part-{part_idx:04d}{ext}"
        part_path = pdir / part_name
        digest, size = _write_part_file(part_path, records, self.codec)

        ex_ts = [r.exchange_ts_ns for r in records if r.exchange_ts_ns is not None and r.exchange_ts_ns > 0]
        recv_mono = [r.recv_mono_ns for r in records]
        dq_counts = {f"R{i}": 0 for i in range(1, 10)}
        for r in records:
            mask = r.dq_flags
            if mask:
                for i in range(9):
                    if mask & (1 << i):
                        dq_counts[f"R{i + 1}"] += 1

        dropped_now = self._dropped_queue_full
        dropped_delta = max(0, dropped_now - self._last_seen_dropped)
        self._last_seen_dropped = dropped_now

        part_meta = {
            "file": part_name,
            "rows": len(records),
            "dropped_queue_full": dropped_delta,
            "min_exchange_ts_ns": min(ex_ts) if ex_ts else 0,
            "max_exchange_ts_ns": max(ex_ts) if ex_ts else 0,
            "min_recv_mono_ns": min(recv_mono),
            "max_recv_mono_ns": max(recv_mono),
            "min_seq": records[0].seq,
            "max_seq": records[-1].seq,
            "dq_flag_counts": dq_counts,
            "bytes": size,
            "sha256": digest,
        }

        manifest = self._manifests.get(key)
        if manifest is None:
            manifest_path = pdir / "manifest.json"
            if manifest_path.is_file():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    manifest = None
        if not manifest or manifest.get("format") != self.codec:
            manifest = {
                "schema_version": SCHEMA_VERSION,
                "format": self.codec,
                "date": date_str,
                "venue": venue,
                "source": source,
                "parts": [],
                "total_rows": 0,
                "total_dropped_queue_full": 0,
                "last_verified_at": _utc_iso(),
            }
        manifest["parts"].append(part_meta)
        manifest["total_rows"] = int(manifest.get("total_rows", 0)) + len(records)
        manifest["total_dropped_queue_full"] = int(manifest.get("total_dropped_queue_full", 0)) + dropped_delta
        manifest["last_verified_at"] = _utc_iso()
        self._manifests[key] = manifest
        self._dirty_manifests.add(key)

        if (time.monotonic() - self._last_manifest_flush_mono) >= self.manifest_flush_interval_s:
            self.flush_manifests()

        elapsed_ns = time.perf_counter_ns() - t0
        if self.hop_timer is not None:
            self.hop_timer.record_ns("recorder_flush", elapsed_ns)
        with self._stats_lock:
            self._written += len(records)
            self._partitions_written += 1
            self._last_flush_at = _utc_iso()

    def flush_manifests(self) -> int:
        """Atomically persist and fsync all dirty cached partition manifests."""
        keys = list(self._dirty_manifests)
        flushed = 0
        for key in keys:
            manifest = self._manifests.get(key)
            if manifest is None:
                self._dirty_manifests.discard(key)
                continue
            date_str, venue, source = key
            manifest_path = self._partition_dir(date_str, venue, source) / "manifest.json"
            manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
            _atomic_write_bytes(manifest_path, manifest_bytes)
            self._dirty_manifests.discard(key)
            flushed += 1
        if keys:
            self._last_manifest_flush_mono = time.monotonic()
        return flushed

    def _flush_all(self) -> None:
        items = list(self._buffers.items())
        self._buffers.clear()
        for key, records in items:
            try:
                self._flush_partition(key, records)
            except Exception as exc:  # noqa: BLE001
                with self._stats_lock:
                    self._write_errors += 1
                log.warning("Recorder flush error (%s)", type(exc).__name__)

    def _handle_raw(self, raw: tuple[Any, ...]) -> None:
        with self._stats_lock:
            if self._low_disk_stopped:
                return
            self._seq += 1
            seq = self._seq
        tick = raw_tuple_to_tick(raw, seq=seq, source=self.source)
        if self.dq_gate is not None:
            tick = self.dq_gate.evaluate(tick)
        if self.hop_timer is not None:
            self.hop_timer.record_ns("queue_to_recorder", max(0, time.perf_counter_ns() - tick.recv_mono_ns))
        date_str = _utc_date_from_ns(tick.recv_wall_ns)
        key = (date_str, tick.venue, tick.source)
        buf = self._buffers.setdefault(key, [])
        buf.append(tick)
        if len(buf) >= min(self.max_part_rows, self.flush_max_rows):
            del self._buffers[key]
            try:
                self._flush_partition(key, buf)
            except Exception as exc:  # noqa: BLE001
                with self._stats_lock:
                    self._write_errors += 1
                log.warning("Recorder flush error (%s)", type(exc).__name__)

    def _run(self) -> None:
        last_flush = time.monotonic()
        while True:
            qsize = self._q.qsize()
            if qsize > self._peak_queue_depth:
                with self._stats_lock:
                    if qsize > self._peak_queue_depth:
                        self._peak_queue_depth = qsize
            try:
                item = self._q.get(timeout=min(0.1, self.flush_interval_s))
            except queue.Empty:
                if self._stop.is_set():
                    break
                now_mono = time.monotonic()
                if (now_mono - last_flush) >= self.flush_interval_s and self._buffers:
                    self._flush_all()
                    last_flush = now_mono
                if self._dirty_manifests and (now_mono - self._last_manifest_flush_mono) >= self.manifest_flush_interval_s:
                    try:
                        self.flush_manifests()
                    except Exception as exc:  # noqa: BLE001
                        with self._stats_lock:
                            self._write_errors += 1
                        log.warning("Recorder manifest flush error (%s)", type(exc).__name__)
                continue
            if item is None:
                # Drain any already-queued items before final flush
                while True:
                    try:
                        nxt = self._q.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is not None:
                        try:
                            self._handle_raw(nxt)
                        except Exception:  # noqa: BLE001
                            with self._stats_lock:
                                self._write_errors += 1
                break
            try:
                self._handle_raw(item)
            except Exception:  # noqa: BLE001
                with self._stats_lock:
                    self._write_errors += 1
            now_mono = time.monotonic()
            if (now_mono - last_flush) >= self.flush_interval_s and self._buffers:
                self._flush_all()
                last_flush = now_mono
            if self._dirty_manifests and (now_mono - self._last_manifest_flush_mono) >= self.manifest_flush_interval_s:
                try:
                    self.flush_manifests()
                except Exception as exc:  # noqa: BLE001
                    with self._stats_lock:
                        self._write_errors += 1
                    log.warning("Recorder manifest flush error (%s)", type(exc).__name__)
        self._flush_all()
        try:
            self.flush_manifests()
        except Exception as exc:  # noqa: BLE001
            with self._stats_lock:
                self._write_errors += 1
            log.warning("Recorder manifest flush error (%s)", type(exc).__name__)

    def metrics(self) -> dict[str, Any]:
        enqueued = self._enqueued
        dropped = self._dropped_queue_full
        total_attempts = enqueued + dropped
        with self._stats_lock:
            return {
                "running": self._running,
                "codec": self.codec,
                "available_codecs": available_codecs(),
                "queue_depth": self._q.qsize(),
                "queue_capacity": self.queue_size,
                "peak_queue_depth": self._peak_queue_depth,
                "enqueued": enqueued,
                "written": self._written,
                "dropped_queue_full": dropped,
                "drop_rate": round(dropped / total_attempts, 6) if total_attempts else 0.0,
                "write_errors": self._write_errors,
                "partitions_written": self._partitions_written,
                "low_disk_stopped": self._low_disk_stopped,
                "min_free_mb": self.min_free_mb,
                "free_mb": self._last_free_mb,
                "recovered_tmp_files": self._recovered_tmp_files,
                "integrity_errors": list(self._integrity_errors),
                "last_flush_at": self._last_flush_at,
                "flush_interval_s": self.flush_interval_s,
                "flush_max_rows": self.flush_max_rows,
                "manifest_flush_interval_s": self.manifest_flush_interval_s,
                "dirty_manifests": len(self._dirty_manifests),
                "dq_gate": self.dq_gate.stats() if self.dq_gate is not None else None,
                "hop_timing": self.hop_timer.snapshot() if self.hop_timer is not None else None,
            }
