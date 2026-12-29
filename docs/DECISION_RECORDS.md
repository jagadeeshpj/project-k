# NEXUS PRO — Architecture Decision Records (v3.2)

This file records binding engineering and policy decisions governing `perf/baseline` → `feat/m1-schema-recorder` and subsequent milestones.

---

## D1 — Total Cost Boundary (`$0.00`)
- **Date**: 2026-12-27
- **Status**: `ACCEPTED`
- **Decision**: The `$0.00` cost ceiling applies to **both** AI inference **and** additional market-data/API subscriptions. Use existing Upstox entitlements only. No paid Kite Connect subscription, no paid market-data feed, and no paid AI inference unless the owner explicitly approves a written budget exception.
- **Consequences**: All M1a/M1b components use stdlib/existing dependencies and existing Upstox read-only feeds only.

## D2 — Primary Trading Objective (Intraday 5m / 15m First)
- **Date**: 2026-12-27
- **Status**: `ACCEPTED`
- **Decision**: Prioritize **intraday 5-minute and 15-minute** strategies first.
  - Scalping: gated research/shadow mode only; requires measured latency and execution-quality validation before promotion.
  - Swing: shadow mode.
  - Long-term: shadow mode.
  - **Gate**: All strategies must demonstrate positive out-of-sample net expectancy **after realistic costs** before paper authorization.
- **Consequences**: M1b prioritizes lossless capture of ticks, L1–L5 quotes, and closed-bar inputs to enable clean replay and expectancy measurement for 5m/15m intraday first.

## D3 — Zerodha Kite Connect Disabled / Optional
- **Date**: 2026-12-27
- **Status**: `ACCEPTED` (follows from `D1`)
- **Decision**: Kite Connect remains disabled and out of scope unless separately authorized with an explicit budget exception to `D1`.
- **Consequences**: No Kite credentials, SDKs, or adapter code are added in M1.

## D4 — Architecture v3.2 Finalization & Autonomous M1 Execution
- **Date**: 2026-12-27
- **Status**: `APPROVED (Autonomous Authorization)`
- **Decision**: Owner authorized finalizing Architecture v3.2 ([ARCHITECTURE_V3_2.md](ARCHITECTURE_V3_2.md)) against actual repo state (`73bc0ae`) and implementing M1a (schema freeze) and M1b (non-blocking raw-tap recorder, DQ gate `R1`–`R9`, codec fallback, hop timing) end-to-end on branch `feat/m1-schema-recorder`, without stopping for intermediate approvals, without touching `main`, without restarting port `8001`, and without modifying live `data/nexus.db`.
- **Consequences**: All M1b runtime flags default `OFF` so live behaviour stays unchanged until explicit operator enablement.

## D5 — Tri-Codec Partition Storage Fallback
- **Date**: 2026-12-27
- **Status**: `ACCEPTED`
- **Decision**: Because local `pip install pyarrow` stalled `>180s` (network/AV) while Python `3.14.0` provides stdlib `compression.zstd` and the codebase syntax floor is Python `3.11+` (`compression.zstd` is 3.14+-only), M1b uses a **tri-codec fallback chain** with identical canonical records, manifests, atomic writes, SHA-256 verification, and replay iterator:
  1. `parquet` (when `pyarrow` is installed),
  2. `jsonl_zst` (Python `3.14+` stdlib `compression.zstd`),
  3. `jsonl_gz` (stdlib `gzip`, Python `3.11+`).
- **Consequences**: Zero new external dependencies required for M1b. Both compressed JSONL formats are tested in unit tests and synthetic soak benchmarks; `parquet` activates automatically if `pyarrow` is later installed offline.
