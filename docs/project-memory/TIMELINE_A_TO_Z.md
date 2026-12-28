# Project-K (NEXUS PRO) — A-to-Z Timeline

> Chronological consolidation of main session `923c84d7-ab29-45e9-af4b-547e70c5e6c8` (`#185`) and Slices 1–7 (`#186`, `#189`, `#194`, `#181`, `#195`, `#182`, `#184`). All timestamps are **IST**. All secrets/keys are redacted as `[REDACTED]`.

---

## Phase 1 — Early Foundations, Stage 1/2 P0 Fixes & Exchange Switch (`2026-12-07` – `2026-12-14`)

### `2026-12-07` (Slice 1: `1f38f760`)
- **Stage 1 Read-Only Audit (14:58–15:20):** Audited requirements, API guide, test report, and master spec.
- **Stage 2 P0 Fixes (Tasks 1, 2, 4, 6, 8, 9):**
  - Created SQLite backup `nexus-20261207T093613-b852a32a.sqlite` and pre-Stage-2 backend snapshot without touching running ports `8001`/`8034`.
  - Isolated illiquid quotes (`ILLIQUID_NO_RECENT_TRADE`) from fresh/executable admission.
  - Added CPU/RAM-bounded Upstox pipelining (`scan_parallel_batches`, `tier_one_size`, `resource_bounds()`).
  - Introduced `nexus-store.js`, sidebar scroll, and initial E2E tests.
- **UI Reset Feedback:** Owner rejected cluttered 21-link sidebar, unfinished 6-workspace consolidation, oversized dropdowns, and scattered AI config.

### `2026-12-12`
- Snapshot commit `8d25b6d` on `upload/latest-20261212` (Dec 11 release import).

### `2026-12-14` (Slice 1: `e3aa965a`, `e460439f`)
- Merged office laptop branch `wt-sl-int` (`40abcd0`, amended to drop extra screenshots).
- Diagnosed slow 8k+ stock scan (~230/10m): cold Upstox history rate limit (`2,000 req/30m`) and `after_market` window (16:00–20:00) disabling Stage 4.
- Implemented fast paths and exchange scoping:
  - `64deb60`: local `candle_cache` + bulk-quote speedup
  - `327ba96`: `ResidentShortlist` warmup before gap recovery
  - `f43e2c5`: enabled Stage 4 in `after_market`
  - `ea97e56`: global `NSE`/`BSE`/`BOTH` switch in topbar and API routes
  - `81dbe87`: Settings (Upstox) tab default
  - `711c095`: filter `/api/research/sessions` by exchange
  - `a80ae94`: prioritize selected exchange in `queued_batch` (later tagged `pre-redesign`)

---

## Phase 2 — Perf Stabilization, Order Flow & Five-Workspace Redesign (`2026-12-21` – `2026-12-22`)

### `2026-12-21` (Main session `923c84d7`, 23 user turns; Slice 1: `63944ac3`, `d8b0aff4`)
- **Passes 1–3 (13:01–14:03):** Eliminated per-symbol SQLite connection storm, added indexes, fixed stuck `RUNNING` cycle and Upstox 401 retry storm; launched `:8001`.
- **Passes 4–5 (14:09–14:34):** Restored historical data/UDiFF bhavcopy validation, holiday overrides, ranking transparency. Diagnosed Upstox daily OAuth expiry (`UDAPI100050`, HTTP 401).
- **Passes 6–7 (15:09–16:05):** Paper execution engine, partial fills, reservations, reconciliation, Guardian UI; Pass 7 `READY WITH LIMITATIONS` (post-market close).
- **Order Flow Integration (16:17–16:48):** Microstructure/pro-trader features; tagged `pre-order-flow-integration`; added Order Flow / Order Block / Volume Profile (inspired by `tredye-noti`).
- **Five-Workspace Redesign (16:56–20:35):**
  - Read-only Phase 1 audit saved to `C:\Users\PJ\nexus-audit\`.
  - Branched `redesign/five-workspaces` from `a80ae94` (`pre-redesign`).
  - Built HOME+header, Compact Monitor, DISCOVER, AI RESEARCH, PORTFOLIO, ACTIVITY; fixed Settings `TAB_HASH`; stabilized Playwright (`1397/1397` pytest, `31/31` E2E).
  - Pushed `bf87073` (`feat(ui): complete five-workspace redesign and stabilization`).
  - Fresh-clone dependency audit found `bf87073` alone had 9/16 404s; compiled 41-file backend manifest.

### `2026-12-22` (Main session `923c84d7`, 47 user turns; Slice 1: `a68201bf`)
- **PR #1 Merge & `v2.2.0` (10:09–10:30):** Pushed 41-file manifest `ef1639f`; merged PR #1 into `main` as `753b12a`; tagged `v2.2.0-five-workspaces`.
- **AI Router Unblock & `v2.2.1–v2.2.3` (10:38–12:05):** Online models first (LM Studio last resort); enabled cloud routes, expanded `ai_calls` 500→2,000, repaired BSE/SEBI/RBI RSS (`4/8 → 7/8 VERIFIED`), fixed Groq `Critical Review` `json_validate_failed` (`max_tokens 260→420` + `json_object` fallback). Proven live on session `576bb645`.
- **Perf Baseline P0–P5 on `perf/baseline` (12:09–14:15):** `f34c68c` (9 live patches), `9ce330e` (`Literal` import), `8df16c0` (P2 header-aware rate limits, `pytest.ini`), `bdb55f8` (P3 Critical Review enforcement, SQLite rate-limit persistence), `15e38d3` (P4 Home research health & quota panel), `5a8a53a` (P5 fixtures: `1432/1432` pytest, `10/10` core E2E, `$0.00` spend).
- **Fast Path v2 (14:23–14:53):** `1fa90d0` (zero-dict `accept_frame`, O(1) primitives), `72b2a4c` (`FastPathEngine`), `69a82a9` (attach in `app.py`, `/api/opportunities` cache), `8577dc8` (SWR, `BarAggregator`, protection, 5-module evaluator), `40138e3` (`PositionProtectionMonitor` sync + `NEXUS_LLM_ENABLED=false` deployed).
- **Hybrid v3 & Split-Key Router (15:01–16:08):** `d1a0c3d` (`hybrid_v3.py`, `/api/hybrid/status`), `7299a63` (revalidation, `MaterialChangeGate`, outcome ledger, Home telemetry), `ddc5125` (split-key role router + date-aware INR budget guard; pushed to `origin/perf/baseline`). Host restarted `2026-12-26`, stopping PID `13212`.

---

## Phase 3 — Skills, 17-Part Audit, M1a/M1b & E2E Swarm (`2026-12-27`)

### Skills, Obsidian UI & NSE Direct MCP (12:32–14:19 | Slice 1: `56a1e514`)
- Installed 20 Project-K skills globally into `C:\Users\PJ\.agents\skills\` (37 total); confirmed 0 local MCP configs in repo.
- Obsidian Emerald/Cyan redesign, IST `<time>` timestamps, exchange-scoped fetching, key-free NSE Direct MCP (`cmmkt`/`bhavcopy`).
- Pushed `6c7042a` to `origin/perf/baseline` (`1474/1474` pytest); UI verification passed 4/4 checks (`UPSTOX · UNAVAILABLE` unclipped, IST timestamps, `NSE MCP: ready`).

### 17-Part Trading Logic Audit (14:20–14:45 | Slice 1: `ffe87bf1`, `7f5a4017`, `e32b651e`, `5b424ad1`, `fd05df9a`)
- Five parallel read-only subagents extracted Parts 1–17 with `file:line` citations across indicators, strategies, specialists, gates, Risk Guardian, paise math, schedulers, news/corp intel, and configs.
- Compiled into `C:\Users\PJ\nexus-audit\trading-logic\NEXUS_PRO_TRADING_LOGIC_REPORT.md`.

### Audit Remediation Wave on `fix/audit-findings` (14:46–20:02 | Slices 2 & 3)
- 17 parallel subagents implemented disjoint remediation tasks; coordinator integrated **27 atomic commits (`27b3f84..af2abcf`)**:
  - **Safety & Config (A1–A7):** A3 router bypass fail-closed (`f69ab841`), A4 shortlist fail-closed (`878d30b7`), A5 Critical Review stricter-only merge + `FlagReview` alias (`f69ab841`), A6 non-secret config audits (`21c38b65`, `0aaa3aa6`, `84e020e3`, `60186e97`), A7 INR isolation & legacy decision archive CLI (`84e020e3`).
  - **Shortlist & Economics (B3–B6):** B4 queue aging / `EXPIRED_UNRUN` (`0aaa3aa6`), B5 `horizon_cost_feasibility()` (`b507a81a` — at ₹100 ref, `intraday` 2%/4% 0/20, `swing` 5%/10% 0/20, `short_term` 3/20, `long_term` 12/20, `multibagger` 16/20), B3/D5 coverage floor & hint-only re-eval (`51c6f48a`).
  - **Backtests & Data Hygiene (C1–C3, D1–D8):** C1 `candidate_outcomes` + `label_outcomes.py` (`c04b1b76`), C2 deterministic entry RO backtest (`3ddb3a1a`: 19 trades, net `-₹306.03` vs `-₹158.18` random control), C3 order-flow `₹2,500` cost sizing (`8f03f386`), D1 canonical `backend/indicators.py` + `docs/INDICATOR_METHODS.md` (`89ea1bb0`), D2 `tick_size` helpers (`3e1f6f8d`), D3 split-gap warning `>=35%` (`995a4959`), D4 backfill CRC32 fingerprinting (`f5799dd1`), D6 nested `deterministic_five_review()` + LRU `VersionedEvidenceCache` + ATR falsy-zero fix (`645f1a07`), D7 `hybrid_v3` dedupe + SWR cap + conditional HTTP news fetch (`242ef8c7`), D8 atomic `set_active_exchange()` (`21c38b65`).
  - **UI Contracts (E1–E3):** Aligned WS JS contracts (`60186e97`), redirected Playwright screenshots to temp dir (`af2abcf`).
- Playwright vs baseline: `31/40` vs `27/40` (`0` introduced failures). Restarted `:8001` at `af2abcf`.

### Architecture v3.2 Fit Check, M0 Merge & M1a/M1b (20:03–21:05)
- Fit check recorded `D1=$0.00`, `D2/D5`; restored 57 QA screenshots while preserving 50 expected dirty entries.
- Merged `fix/audit-findings` (`af2abcf`) into `perf/baseline` as `73bc0ae` (pushed).
- On `feat/m1-schema-recorder`:
  - `3345d09`: Architecture v3.2 docs
  - `1877b0b`: M1a canonical `market_schema` + additive SQLite v18
  - `b047c15`: M1b non-blocking raw-tap recorder, DQ gate R1–R9, codec fallback (`.jsonl.zst` + `manifest.json`), hop timing
  - `a539ff1`: M1 tests/docs (pushed)

### Online AI E2E & 25-Agent Playwright Swarm Wave (21:07–23:59 | Slices 3, 4 & 5)
- `d5ef883` (Critical Review schema/tokens, Buddy prose, backup earnings, readiness stall) and `83fd3e7` (cutoff ratchet, Stage-3 stale quotes, Main Brain comms, Groq reasoning budget). Restarted `:8001` with `NEXUS_LLM_ENABLED=true`.
- 25-agent E2E swarm ran isolated specs (diagnosing 15–18x python fleet contention pushing cold imports to 40–72s, `demo_seed.py` missing-price crash, Sunday `2026-12-27` `weekend_quota.intraday=0` fixture bug, `#discover`/`#radar` triple-fetch `ERR_ABORTED`, and retired `#ws-mission`/`#lab`/`research-terminal` selectors).
- Landed **9 commits `59d0b9a..cf596bf`**: `87d6afe`/`59d0b9a` (`demo_seed.py`), `bcd00ab` (`E2E_START_TIMEOUT_MS` default 90s / shortlist 240s), `4cf16cd`/`8764813` (`shortlist-benchmark`), `855f448`/`8f5f772` (`a1-5-smoke`, `l9-lab`), `f69a7fb`/`f3fc35f` + `b86908c`/`219c842` (`demo-dataset`, `handover-provenance`), `e0ed4d6`/`c280de9` (`discover.js` dedupe), `f6d6ec1`/`a2d0398` (`l7-forecast`, `l8-terminal`), `6ace99b`/`cf596bf` (weekend fixture quota).
- Result: **`40/40` Playwright pass** (38 direct + 2 with `E2E_ALLOW_NO_AXE=1`); `@verify-safety` approved `83fd3e7..cf596bf` with 0 protected/dirty/DB edits.

---

## Phase 4 — Live-Data Audit, Multi-Provider AI, RC1 Integration & Cutover (`2026-12-28`)

### Live-Data 12-Agent Audit & Pre-Market Push (00:02–08:25 | Slices 5 & 6)
- 5 read-only auditors (`audit-shortlist-ai`, `audit-news-data`, `ux-home-shortlist`, `ux-discover-flow`, `ux-portfolio-settings`, `ux-research-predict`) diagnosed:
  - Duplicate `rank:1`/`score:100` weight inflation, SHA-256 re-queue loop hashing autoincrement `gate_verdict_id`, `if not feats` skipping DB load (`2,838/2,843` NSE bars present), `moneycontrol` RSS stale (`2024-04-23`) + Akamai HTTP 403, missing `5D` forecast, `candles?interval=1d` returning `n=1`, `news_match` 3-letter ticker misses, and UI/mobile clipping issues.
- 4 worktree fixers (`fix-shortlist-ai`, `fix-news-data`, `fix-backend-api`, `fix-frontend-ux`) landed **25 safety-approved commits (`958e143..f7bf52a`)**, incl. `fadad06` (1-char syntax fix caught by `@e2e-check` in `shortlist-panel.js:91`).
- Verification: `@safety-check` 109/109 safety pytest + 55/55 `redesign-safety`; `@e2e-check` 426/426 pytest + 11/11 Playwright + live `:8001` pass (confirming M1b `.jsonl.zst` + `manifest.json` written).
- Pushed `f7bf52a` (35 commits) to `origin/feat/m1-schema-recorder`. Wired NSE MCP keepalive/EOD sync (`9019c1b`, pushed).

### Multi-Provider Parallel AI & DPAPI Key Pool (08:27–09:16)
- `e43f2a2` + `a08f3b6`: Fan out across Groq + Gemini + OpenRouter, 3 parallel stocks, dropped legacy unique index.
- `d58abec`: Multi-API-key DPAPI pool with round-robin, failover, and Settings UI.
- `0d26479`: Locked **Gemini Slot #1 (`"gemini 2 api"`) as paid → Main Agent only, hard `₹950/mo` cap**; free keys run in parallel; fixed Activity table clipping.

### Morning Live Market Audit & Reliability Fixes (09:17–10:28 | Slices 6 & 7)
- **Session `8d37a8b6` Audit (09:19–09:21, Slice 6):** Upstox WS `CONNECTED` (304 subs, 20,190 ticks, 0 errors), FastPath p50/p95 `10.8/23.5µs`, book flat `₹10,000`, `0/3` 5-specialist complete (`entries_paused`, 0 completed 5m bars, Gemini 8/8 schema fail).
- **Live Fixes:** `fa29c44` (strict `json_schema` Gemini/Qwen, carry over prior 5m bars at open), `348e723` (opt-in cloud public news review + no-news neutral pass), `a2c22ad` (`HOLD OFF (No entry)` UI clarity), `379fdc4` (prompt refinement eliminating missing-YoY/broad-decline paralysis → **first `5/5 BUY` `#82 HARSHA`**, pushed `379fdc4`).
- **Wave A (`fd99cf10`, 09:53–09:55, Slice 7):** 0 `INVALID_OUTPUT` post-restart (41 calls), paid Slot #1 `₹0.5005/₹950`, 3/7 decisions hit 5/5 completion (`#75 RAMKY`).
- **Wave B (`12007404`, 10:17–10:23, Slice 7):** Diagnosed `#88 HARSHA` (`APPROVE` with non-empty `objections`), Gemini provider-scoped `5xx` cooldown, missing `503`/timeout key failover, and `window/2` timeout truncation. `@engine-fixer` implemented 4-file surgical fix (`157/157` pytest by `@verifier`), landed as `95363df`.

### Quant `rvol_tod`, Full-Stack Wiring Audit & Continuous Parallel Engine (10:31–12:06 | Slice 7 Wave C)
- On `feat/quant-rvol-gate-audit`: `9bf9651`, `5abe998`, `3e496a6` (pre-admission investor gate skip, calendar-driven `rvol_tod`, zero-fill missing bars, `rvol_cum_tod`, NOT replacing live `relative_volume`).
- **Wave C Audit (11:45–11:47):** Paper book active (`ORIENTHOT` 4 @ ₹180.18, `QPOWER` 1 @ ₹1750.75; net `-₹0.19`, fees `₹3.06`). Found `max_reviews_per_day=100` silent freeze at `10:53 IST`, shared-state concurrency races under `max_concurrent_reviews=4`, stale data mislabeling, `cost_feasibility_prescreen:false`, and unwired `hybrid_v3`/`SplitKeyRoleRouter` methods.
- On `feat/continuous-parallel-graceful-restart` (**11 commits `a19ad47..943e387`**): `review_id`-keyed isolation, persistent `PriorityReviewQueue`, `SessionPacer`, `RateLimitBucketStore`, `ReviewDedupeGate`, `PreAICheckTracker`, default-OFF two-wave review, `DrainController`, `StartupStateMachine`, restart script/runbook. Restarted `:8001` at `943e387`.

### `release/rc1` Integration, Stabilization & Cutover (13:01–14:49)
- Created `release/rc1` from `943e387`; merged `fix/audit-findings`, `feat/quant-rvol-gate-audit`, and `feat/continuous-parallel-graceful-restart`.
- Integration commits: `fb4bf5c` (drain/lifecycle/scheduler routes + Home banner), `22c4c29` (cutover runbook), `cfd31a4` (test reset).
- Fixed `CAP_REACHED` & held-position monitoring: `165429b` (`max_reviews_per_day` raised, pinned held positions WS tier 1 + REST fallback), `15a3365`, `6d691a3`, `2e8e4b0` (`settings_of` import fix; deployed `2e8e4b0`).
- **Stabilization wave (`fa52f1d..23e9139`, 6 commits):** Persisted REST fallback marks with freshness metadata, startup cool-off reset, shortlist duplicate supersede/block telemetry, truthful status taxonomy, Upstox 2h expiry warn.
- **Economics & budget wave (`774eff8`, `5981881`):** Explicit budget reason codes, excluded pre-AI skips from daily cap, isolated `intraday` vs `swing` feasibility.
- **Approved Cutover `2e8e4b0 → 5981881`:** `51/51` pytest gate passed; pre-cutover DB backup `388,575,232` bytes (`integrity_check: ok`); graceful drain completed; live configs applied (`ai_daily_calls=300`, 45 protected reserves, `intraday` 2.0%/4.5%/₹7,500/`min_reward_risk=1.5`, `swing.authorized=false`, `max_reviews_per_day=250`).
- **Final 3-Task Orchestration (14:46–14:49):** Safe audit & push of `release/rc1` (no merge to `main`, no force-push), ML training-data/logging audit, and this Project-K chat-memory backup.
