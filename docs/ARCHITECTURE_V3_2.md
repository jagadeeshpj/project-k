# NEXUS PRO — Architecture Specification v3.2 (FINALIZED)

- **Status**: `FINALIZED` (authorized autonomously on 2026-12-27 on branch `feat/m1-schema-recorder`, branched from `perf/baseline` @ `73bc0ae`).
- **Supersedes**: `C:\Users\PJ\Downloads\NEXUS_PRO_Design_Specs_v3.2_DRAFT.md` and `C:\Users\PJ\nexus-audit\fit-check\NEXUS_PRO_Design_Specs_v3.2_REVISED_DRAFT.md`.
- **Companion Decision Log**: [DECISION_RECORDS.md](DECISION_RECORDS.md) (`D1`–`D5`).
- **Baseline Codebase**: `perf/baseline` @ `73bc0ae` (includes `fix/audit-findings` @ `af2abcf`, verified `1,655/1,655` pytest passing and `0` introduced Playwright failures).
- **Missing Reference Disclosure**: `NEXUS_PRO_Target_Architecture.md` (v3.1) was **`NOT FOUND`** in `C:\Users\PJ\Downloads\` or `docs/`. This document reconciles v3.2 against the actual repository (`docs/ARCHITECTURE.md` + code at `73bc0ae`) and all recorded owner decisions (`D1`–`D5`). Any v3.1 constraint not present in those sources is explicitly flagged under `V7` below.

---

## 1. Non-Negotiable Safety & Cost Invariants

These constraints govern M1a, M1b, and every subsequent milestone:

1. **Read-Only Broker**: Upstox remains strictly HTTP `GET`-only + V3 market-data WebSocket. `REAL_ORDERS_PERMITTED=False`, `live_execution_enabled=False`, and `RealTradingLocked` remain immutable.
2. **Paper Trading Only**: Manual confirmation stays mandatory for paper orders. Autonomous paper execution retains existing strategy authorization, five-specialist approval (`Momentum`, `News`, `Fundamental Research`, `Quantitative`, `Critical Review`), `Main Brain` synthesis, Investor Gate, deterministic `Risk Guardian`, Emergency Stop, integer-paise ledger, idempotency, reservations, audit hash chain, and reconciliation.
3. **Total Cost Ceiling (`D1`)**: `$0.00` covers **both** AI inference and additional market-data/API subscriptions. Only existing Upstox entitlements are used. Zerodha Kite Connect stays disabled/optional (`D3`).
4. **Hot-Path Protection**: Market-data recording, DQ rule evaluation, compression, disk I/O, and hop-timing serialization must **never** block `UpstoxMarket.accept_frame()`, `FastPathEngine.on_tick()`, or `PositionProtectionMonitor`.
5. **Fail-Closed Flags**: All new M1b runtime capabilities (`NEXUS_RECORDER`, `NEXUS_DQ_GATE`, `NEXUS_HOP_TIMING`) default to `OFF` (`false`). With flags off, runtime behaviour matches `perf/baseline` @ `73bc0ae`.

---

## 2. Reconciliation Against Repository (`73bc0ae`) & `docs/ARCHITECTURE.md`

| Component | v3.2 Design Intent | Actual Repo State at `73bc0ae` | Finalized v3.2 Resolution |
|---|---|---|---|
| **Fast Path & Protection** | Keep tick path and protective monitoring decoupled from slow I/O/LLMs | `FastPathEngine` + `PositionProtectionMonitor` + `BarAggregator` run in-memory (`backend/fast_path.py`); `/api/opportunities` uses SWR caching (`backend/market_board.py`) | Unchanged in M1. M1b attaches passively via `raw_tick_listeners` and measures hops without adding locks or I/O. |
| **Raw-Tap Seam vs. DQ R1–R9** | Capture every incoming tick and flag `R1`–`R9` | `UpstoxMarket.accept_frame()` (`backend/upstox.py:869-945`) silently drops `R1`, `R8`, `R3`, and `R4` candidates *before* `tick_listeners` | Add default-empty `raw_tick_listeners` in `accept_frame()`. Collect raw tuples before drop branches; invoke listeners outside `self.lock`. Callback performs **only** `queue.put_nowait()`. |
| **Storage Codec (`D5`)** | Compressed columnar partitions (`parquet` + `zstd`) | PyPI hosts `pyarrow 27.0.0` (`cp314-win_amd64`), but local `pip install` stalled `>180s`. Runtime is Python `3.14.0` (stdlib `compression.zstd` present). Codebase syntax floor is Python `3.11+` (`X \| Y`, `datetime.UTC`). | **Tri-codec fallback**: `parquet` (if `pyarrow` installed) → `jsonl_zst` (Python `3.14+` stdlib `compression.zstd`) → `jsonl_gz` (stdlib `gzip`, Python `3.11+`). Same schema, manifest, atomic writes, and unified replay iterator. |
| **Schema Freeze (M1a)** | Canonical typed structs + integer paise + UTC ns + effective-dated instruments | `406` `instrument_key` references across `38` files; `discovery_catalog` has duplicate symbols (`BSE`: `5,325/5,322`; `NSE`: `3,648/3,644`); ledger tables key by `symbol` with `BSE:` prefix | Ship pure zero-side-effect `backend/market_schema/` (`SCHEMA_VERSION = 1`) + additive SQLite **Schema v18** (`market_instruments`, `corporate_actions`). Existing ledger/catalog tables stay untouched until M2/M4a. |
| **Historical Data Calibration** | Derive staleness/divergence thresholds from existing ticks | `market_observations` holds `70,511` batch snapshots (`depth_present=0`, `bid_ask_present=65,985`, `duplicate_tuples=16,033` / `22.7%`, `out_of_order_trade_time=1`, `interval p50=1,216 s`) | Mark staleness tiers (`5s` / `15s` / `60s`) as `HYPOTHESIS` until `10+` trading days of M1b live recordings exist. |
| **Ledger Single-Writer Thread** | Dedicated single-writer SQLite thread | `72` `BEGIN IMMEDIATE` sites run on Starlette's threadpool (`synchronous=FULL`, `busy_timeout=5000 ms`, `0` lock-contention rows in DB copy) | Deferred to **M4a**. M1b writes zero rows to SQLite on the tick path. |
| **Order Lineage Columns** | Direct lineage columns on `orders` | `orders` links indirectly via `execution_intents` + `research_decisions` | Deferred to **M4a** additive migration. |
| **OMS Fill Model** | Trade-through limit / bid-walk stop fills | `paper_execution.py` uses current verified quote/limit/depth logic | Unchanged in M1; gated behind **M4a**. |
| **Perf Logging Reuse** | Non-blocking stage latency logging | `backend/perf_log.py` already provides stdlib `queue.Queue(maxsize=5000)` + background writer thread | `backend/hop_timing.py` maintains monotonic hop histograms + `EventLoopLagMonitor` and optionally forwards scalar timings to `perf_log.record("stage", ...)`. |

---

## 3. Non-Blocking Raw-Tap Contract (M1b)

```text
Upstox V3 WebSocket Frame
  └─ UpstoxMarket.accept_frame()
       ├─ [inside self.lock] update self.quotes / detect pre-filter drop reason (R1/R3/R4/R8)
       │                     append raw tuple to local list (ONLY if raw_tick_listeners non-empty)
       ├─ [outside self.lock] call tick_listeners (existing fast path — unchanged)
       └─ [outside self.lock] call raw_tick_listeners(tuple) in try/except Exception: pass
                                └─ MarketRecorder.enqueue_raw(tuple)
                                     └─ ONLY: queue.put_nowait(tuple)
                                          └─ on queue.Full: increment drop counter (NO block/sleep/retry)

Dedicated Recorder Daemon Thread ("nexus-recorder")
  └─ queue.get(timeout=flush_interval)
       ├─ Convert raw tuple -> canonical Tick (backend.market_schema.upstox_convert)
       ├─ Assign monotonic per-source seq
       ├─ Run DQ Gate R1–R9 (backend.dq_gate) -> bitmask dq_flags + counts
       ├─ Check low-disk cutoff (shutil.disk_usage >= NEXUS_RECORDER_MIN_FREE_MB)
       ├─ Buffer & rotate partition (max rows or max age or UTC day change)
       └─ Atomic commit: write <part>.tmp -> flush -> os.fsync() -> SHA-256 -> os.replace() -> manifest.json
```

### Strict Feed-Callback Rules
1. **Forbidden inside `raw_tick_listeners`**: JSON serialization, disk I/O, SQLite access, compression, DQ rule evaluation, logging per tick, sleeping, retrying, or acquiring blocking locks.
2. **Permitted**: `queue.put_nowait(raw_tuple)` and incrementing an integer counter on `queue.Full`.
3. **Fault Isolation**: Every listener invocation is wrapped in `try/except Exception`. Recorder crashes, disk-full conditions, or slow `fsync()` calls can never raise into `accept_frame()` or delay `tick_listeners` / `PositionProtectionMonitor`.
4. **Flag-Off Guarantee**: When `self.raw_tick_listeners` is empty, `accept_frame()` performs a single boolean check and skips tuple collection entirely.

---

## 4. Tri-Codec Storage, Atomicity & Replay Contract (`D5`)

### Codec Selection (`NEXUS_RECORDER_FORMAT`)
1. `auto` (default): `parquet` (if `pyarrow` is importable) → `jsonl_zst` (if stdlib `compression.zstd` is importable, Python `3.14+`) → `jsonl_gz` (stdlib `gzip`, Python `3.11+`).
2. Explicit override: `parquet`, `jsonl_zst`, or `jsonl_gz` (raises clearly if explicitly requested backend is unavailable).

### Partition Layout & Canonical Record
```text
<recorder_root>/v1/date=YYYY-MM-DD/venue=<VENUE>/source=<SOURCE>/
  part-0001.<parquet|jsonl.zst|jsonl.gz>
  manifest.json
```
- All prices are `int` **paise** (`1 INR = 100 paise`). Floats are rounded via `Decimal` (`ROUND_HALF_UP`) only at the ingestion boundary (`upstox_convert.py`), never via binary float multiplication alone.
- All timestamps are `int` **nanoseconds** (`exchange_ts_ns`, `recv_wall_ns` in UTC epoch ns; `recv_mono_ns` from `time.monotonic_ns()`).
- JSONL lines are UTF-8, LF-terminated, sorted keys, compact separators `(`,`, `:`)`, carrying `record_type` (`tick`, `depth`, `bar`) and `schema_version`.

### Atomic Write & Crash Recovery
1. Write compressed payload to `<part>.tmp`, flush Python buffer, `os.fsync(fd)`, compute SHA-256 while writing (or before closing).
2. Atomically rename `<part>.tmp` → `<part>` via `os.replace()`.
3. Update `manifest.json` via `manifest.json.tmp` → `fsync` → `os.replace()`.
4. On recorder startup: scan existing partitions, remove/quarantine orphaned `*.tmp` files (never touching committed parts), and validate existing `manifest.json` entries (file existence, size, SHA-256, `schema_version`). Corrupted parts are recorded in `integrity_errors` and surfaced via `GET /api/system/recorder`.

### Unified Replay Iterator
`iter_partition_records(partition_dir, verify_sha256=False)` reads `manifest.json`, validates `schema_version`, dispatches transparently on `format` (`parquet`, `jsonl_zst`, `jsonl_gz`), and yields identical canonical `Tick` / `DepthLevel` / `Bar` dataclass instances.

---

## 5. DQ Gate Rules (`R1`–`R9`, Recorder Thread Only)

Bitmask flags defined in `backend/market_schema/models.py`:

| Bit | Code | Rule | Evaluated Where |
|---|---|---|---|
| `1 << 0` | `R1_INVALID_PRICE` | Non-finite or `<= 0` LTP / price | Pre-filter tag + recorder verification |
| `1 << 1` | `R2_INVALID_VOLUME` | Negative cumulative volume or trade size | Recorder |
| `1 << 2` | `R3_OUT_OF_ORDER` | `exchange_ts_ns` regressed relative to previous valid tick for same instrument | Pre-filter tag + recorder |
| `1 << 3` | `R4_DUPLICATE` | Exact duplicate tuple `(exchange_ts_ns, ltp_paise, volume, bid, ask)` | Pre-filter tag + recorder |
| `1 << 4` | `R5_STALE_FEED` | `recv_wall_ns - exchange_ts_ns` exceeds configured staleness threshold (`HYPOTHESIS` default `15s`) | Recorder |
| `1 << 5` | `R6_CROSSED_BOOK` | Best bid `> best ask` (`bid_paise > ask_paise`, both `> 0`) | Recorder |
| `1 << 6` | `R7_PRICE_JUMP` | Absolute move vs previous valid LTP exceeds configured jump threshold (default `20%`) | Recorder |
| `1 << 7` | `R8_BAD_TIMESTAMP` | Non-positive timestamp or future timestamp exceeding clock-skew tolerance (`> 5s`) | Pre-filter tag + recorder |
| `1 << 8` | `R9_MISSING_INSTRUMENT` | Missing/empty venue, symbol, or instrument key | Recorder |

DQ evaluation **flags** anomalies in the recorded dataset without modifying live trading quotes or dropping records silently from the archive.

---

## 6. Operational Metrics & Failure Handling

- **`GET /api/system/recorder`** (read-only, localhost-guarded via `request.client.host` loopback check; returns `403` off-localhost; zero secrets):
  - Flags enabled (`recorder`, `dq_gate`, `hop_timing`), active codec, queue depth / capacity / peak depth, `enqueued`, `written`, `dropped_queue_full`, `drop_rate`, `dq_flag_counts`, `low_disk_stopped`, `free_mb`, `integrity_errors`, `last_flush_at`, `partitions_written`, and `hop_timing` (`p50/p95/p99/max` + `sample_kind` label `LIVE`/`REPLAY`/`SYNTHETIC`).
- **Low-disk protection**: Before rotating/writing, check `shutil.disk_usage(root).free`. If below `NEXUS_RECORDER_MIN_FREE_MB` (default `512` MB), stop writing new data, set `low_disk_stopped=True`, record a concise warning event, keep dropping silently in-memory without affecting `accept_frame()` or trading protection.
- **Unwritable/slow disk**: Writer thread catches `OSError`, increments `write_errors`, backs off internally without ever blocking the feed queue or feed thread.

---

## 7. Performance Targets (SLOs — To Be Measured, Not Assumed)

| Metric | Target | Label Required |
|---|---|---|
| Raw-tap feed callback (`enqueue_raw`) | `p99 < 50 µs`, even under 500 ms simulated slow disk | `SYNTHETIC` / `LIVE` |
| Queue overflow behaviour | Zero blocking, zero sleep, exact drop count increment | `SYNTHETIC` |
| `FastPathEngine` + `PositionProtectionMonitor` impact | `< 1 ms` during 500 ms writer stall | `SYNTHETIC` |
| Event-loop lag overhead (recorder ON vs OFF) | No sustained stall beyond Windows timer baseline (`8.0 ms`) | `SYNTHETIC` / `LIVE` |
| Compressed storage footprint | Measure bytes/tick for `jsonl_zst` and `jsonl_gz` | `SYNTHETIC` / `LIVE` |

---

## 8. Environment-Verified `VERIFY` Register (`V1`–`V8`)

| ID | Item | Status as of 2026-12-27 | Evidence / Next Verification |
|---|---|---|---|
| **V1** | Live WS message rate/sec & burst peak | `OPEN (needs live market)` | Will measure after controlled M1b live enablement (`10+` trading days) |
| **V2** | Compressed bytes/day (`jsonl_zst`, `jsonl_gz`, `parquet`) | `PARTIAL (soak in M1b)` | `SYNTHETIC` soak measures bytes/tick for `jsonl_zst` & `jsonl_gz`; `LIVE` bytes/day needs market hours |
| **V3** | Live L1–L5 depth availability across Tier-1 symbols | `OPEN (needs live market)` | DB copy has `depth_present=0` (batch snapshots only); verify with live WS |
| **V4** | Exchange timestamp resolution & clock skew | `MEASURED (env)` / `OPEN (live)` | Windows timer resolution `8.0 ms` (`min=15.625`, `max=0.5` ms). Live skew needs WS capture (`R8`). |
| **V5** | Defender AV overhead on `.tmp` + `fsync` + rename | `MEASURED (baseline)` | Defender `RealTimeProtectionEnabled: true`; 4 KB `os.fsync()` on `data/`: `min=0.584 ms`, `p50=0.914 ms`, `p95=1.39 ms`, `p99=2.061 ms` (`N=100`). Re-measure batched writes in M1b soak. |
| **V6** | Historical point-in-time fundamentals under `$0` Upstox tier | `OPEN` | Read-only entitlement check scheduled before M4b long-term shadow work |
| **V7** | Reconcile missing `NEXUS_PRO_Target_Architecture.md` (v3.1) | `UNVERIFIABLE LOCALLY` | File `NOT FOUND` in `C:\Users\PJ\Downloads\` and `docs/`. Reconcile if owner supplies it later. |
| **V8** | `pyarrow 27.0.0` local wheel install on Python `3.14.0` | `DEFERRED (non-blocking)` | PyPI hosts `cp314-win_amd64` wheel; local `pip install` hung `>180s`. M1b uses stdlib `jsonl_zst`/`jsonl_gz` (`D5`). |
