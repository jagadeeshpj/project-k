# Project-K (NEXUS PRO) — Decisions & Configuration Memory

> Distilled record of permanent safety invariants, owner-approved configurations, architectural decisions, and known open P0/P1 findings as of **`2026-12-28 14:49 IST`** (`release/rc1` @ `5981881`). All secrets, API keys, and credentials are omitted or marked `[REDACTED]`.

---

## 1. Permanent Safety Invariants (Non-Negotiable)

These invariants were enforced across all 82 conversations and verified independently by `@verify-safety` (`#195`) and `@safety-check` (`#182`):

| Invariant | Required Value / Behavior |
| --- | --- |
| Trading Mode | **`PAPER` mode only** (`real_locked=True`) |
| Live Order Hard Lock | `REAL_ORDERS_PERMITTED=False`, `live_execution_enabled=false`, `real_broker_order_available=false` |
| Broker Integration | Upstox **read-only GET/WebSocket only** (`broker_execution=false`); outbound HTTP restricted |
| Research Consensus | **5/5 mandatory specialists** (Momentum, Quant, Fundamental, News, Critical Review) must complete before `BUY_ELIGIBLE` |
| Investor Gate | Mandatory gate with `PASS_TTL_SECONDS=300`; insufficient data fails closed (`INVESTOR_GATE_INSUFFICIENT_DATA`) |
| Risk Guardian | Deterministic gate evaluating net R:R, price drift, freshness, authorization, daily loss, and position limits |
| Critical Review Merge | Clarification round merges **stricter-only** outcomes (never softens `REJECT`/`HOLD` to `APPROVE`) |
| Emergency Stop | Global `#emergency` control visible across all 5 workspaces and 4 viewports |
| Manual Confirmation | Paper order ticket keeps `#pt-submit` disabled until `#pt-manual-confirm` checked |
| Host / Origin Protection | Non-local Host headers (e.g. `attacker.example`) rejected with `403` |
| Audit Chain & Accounting | Integer-paise `ROUND_HALF_UP` ledger accounting (`lifecycle.py`); append-only audit events |
| Protected Files | `real_broker.py`, `real_risk.py`, `trading_mode.py`, `daily_loss.py`, live `data/nexus.db` never weakened |
| Order Flow Scope | Read-only intelligence only — always `buy_eligible=False`, never emits `APPROVE` or Risk Guardian verdicts |

---

## 2. Owner-Approved Strategy & Budget Configurations (`release/rc1` @ `5981881`)

### AI Budget & Daily Caps
| Setting | Approved Value | History / Notes |
| --- | --- | --- |
| `ai_daily_calls` | **`300`** | Expanded from default; tuned at RC1 cutover from 500/2000 spikes |
| Protected reserves | **`45`** | Reserved from general scan budget for critical/held-position checks |
| `max_reviews_per_day` | **`250`** | Earlier `100` stalled engine at `10:53 IST` (Wave C audit); raised transiently to `500` in `165429b`, finalized to `250` on RC1 cutover; pre-AI skips excluded from cap (`774eff8`/`5981881`) |
| Provider policy | Online-first, **free tier primary** | LM Studio / Ollama strictly last resort; `allow_paid_specialists=false` |
| Cost-feasibility isolation | `intraday` vs `swing` isolated | Added in `774eff8`/`5981881` |

### Strategy Authorization
| Strategy | Authorized | Allocation | Stop % | Target % | Min Net R:R | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| **`intraday`** | **`true`** | **`₹7,500`** | **`2.0%`** | **`4.5%`** | **`1.5`** | Initially authorized on `2026-12-28` at `2%/4%`, max 3 pos, `₹50` risk; target raised to `4.5%` on RC1 cutover to clear `BASIC` tariff + slippage net R:R |
| **`swing`** | **`false`** | — | — | — | — | Temporarily tested mid-day `2026-12-28` (`₹2,500`, max 2), disabled in approved RC1 state (`swing.authorized=false`) |

### Cost-Feasibility Reference (`b507a81a`, Task B5)
At `₹100` reference price, `BASIC` tariff + adverse slippage (`5–50 bps`), notionals `₹500–₹10k`:
- `intraday` (2%/4%): `0/20` feasible (max net R:R `1.38`) — drove RC1 target increase to `4.5%`.
- `swing` (5%/10%): `0/20` feasible (max net R:R `1.42`).
- `short_term` (8%/16%): `3/20`; `long_term` (12%/30%): `12/20`; `multibagger` (15%/45%): `16/20`.

---

## 3. Paid Gemini Slot #1 Policy (Strict Credential Hygiene)

- **Slot #1 (`"gemini 2 api"`)** is stored via Windows DPAPI in the multi-key pool and is the **only paid key**.
- **Scope:** Reserved for `main_agent` / advisory Main Brain only. **`allow_paid_specialists=false`** — specialist agents must never use the paid slot.
- **Hard Spend Cap:** **`₹950 / month`** (`paid_monthly_inr` tracked separately per IST day in `paid_ai_usage_inr`; free `ai_spend_usd` never masks INR spend).
- **Observed Spend During `2026-12-28`:** `₹0.5005` (`09:54 IST`) → `₹1.4777` (`10:19 IST`) → `₹7.78` (`11:46 IST`, `0.82%` of cap).
- **Credential Rule:** **Never print, log, commit, echo, or serialize raw key/secret/token values.** Reference only slot label or `[REDACTED]`.
- **Free Pool Keys:** 2 free Google Gemini keys + Groq (`gpt-oss-20b`, `gpt-oss-120b`, `qwen3.8-27b`) + OpenRouter free tier run in parallel with key-level failover (`15s` block on `500/502/503/504`/transient).

---

## 4. Major Architecture Decisions

### Five-Workspace UI Consolidation (`v2.2.0-five-workspaces`, `753b12a`)
- Replaced 21-link sidebar with **5 active workspaces**: `#home`, `#discover`, `#ai-research`, `#portfolio`, `#activity` (+ `#settings`).
- Legacy routes (`#mission`, `#radar`, `#lab`, `research-terminal`) redirect via `nexus-store.js:63-75`.
- Pre-existing dirty `ws/{guardian,mission,radar}.{js,css}` are unmounted legacy files.
- Theme: Obsidian Emerald/Cyan; IST `<time>` timestamps enforced across views.
- Global `NSE` / `BSE` / `BOTH` exchange switcher synced atomically via `set_active_exchange()` (`BEGIN IMMEDIATE` transaction, `21c38b65`).

### Architecture v3.2, M1a & M1b (`feat/m1-schema-recorder`)
- **`3345d09` — Architecture v3.2 Docs:** Canonical contract for data ingestion, feature freshness, and deterministic safety gating.
- **`1877b0b` — M1a:** Canonical `market_schema` + additive SQLite schema `v18`.
- **`b047c15` — M1b:** Non-blocking raw-tap market recorder with DQ gates `R1–R9`, codec fallback (`.jsonl.zst` + `manifest.json`), and hop-timing telemetry. Verified live writing NSE/BSE `date=2026-12-27` files on `:8001`.
- **`a539ff1`:** M1 test suite and documentation.

### Quant `rvol_tod` & Continuous Parallel / Graceful Restart
- **`feat/quant-rvol-gate-audit` (`3e496a6`):** Calendar-driven `rvol_tod`, zero-fill missing bars, median variant, `rvol_cum_tod`, pre-admission investor gate skip. Decision: **do NOT replace live `relative_volume`** without validation.
- **`feat/continuous-parallel-graceful-restart` (`943e387`):** `review_id`-keyed isolation, persistent `PriorityReviewQueue`, `SessionPacer`, `RateLimitBucketStore`, `ReviewDedupeGate`, `PreAICheckTracker`, default-OFF two-wave review, `DrainController`, `StartupStateMachine`, graceful cutover script/runbook.

### News, Data Sources & Upstox Auth
- **7/8 news sources `VERIFIED`:** `moneycontrol` (`business.xml`) is stale (`2024-04-23`, `>961d`) and returns **HTTP 403 AkamaiGHost** across 15 tested RSS URLs with the app UA. Decision: **do NOT spoof UA or silently swap URL**; record `http_status` honestly (`4f5d6a4`).
- **NSE Direct MCP:** Key-free live source verified (`bhavcopy` 3.45M records, 7,210 symbols); active keepalive/EOD sync wired in `9019c1b`.
- **Upstox OAuth:** Daily tokens expire at `03:30 IST`. Owner advised to consider read-only 1-year Analytics Token for uninterrupted market-open operation.

### Prompt & Reliability Rules
- Strict `json_schema` on Gemini/Qwen (`fa29c44`) eliminated `INVALID_OUTPUT` (0/41 post-restart).
- `APPROVE => objections=[]` explicitly mandated in prompt (`95363df`).
- Cloud `5xx`/timeouts scoped to `scope="model"` (not `"provider"`) with 15s per-key failover (`95363df`).
- Opt-in cloud public news review + no-news neutral pass (`348e723`).
- `HOLD` action kept literal in API/tests (`l4-decisions.spec.mjs`); UI clarifies `"HOLD OFF (No entry)"` (`a2c22ad`).

---

## 5. Known Open P0 / P1 Audit Findings & Deferred Items

> Items below were explicitly flagged in Slices 1–7 and remain **open, unmounted, or unverified** unless separately closed on `release/rc1`:

### P0 / High-Priority Operational & Correctness Gaps
1. **Stale data vs `LIVE` labeling (Wave C `#164`):** Before RC1 stabilization wave (`fa52f1d..23e9139`), `91.3%` fast-path screen stale, `89.2%` shortlist bars from `2026-12-24`, order-flow `HISTORICAL_CACHE` (7.5d old) labeled `LIVE`, and `20/20` alerts `ORIENTHOT: STALE_FEED`. Verify full closure after RC1 cutover.
2. **Pre-AI cost/data waste (`#164`):** `cost_feasibility_prescreen:false` and missing candles/financials burned LLM calls before R:R or gate rejection; verify live enforcement after `774eff8`/`5981881`.
3. **Hardcoded Gemini model bypass (`#163`):** `engine.py:1254` and `buddy_analysis.py:246` hardcode `gemini-3.5-flash` instead of reading `SplitKeyConfig` (`gemini-3.8-flash`).
4. **Config mismatch (`#163`):** `AI_EXECUTION_MODE=HYBRID` vs `NEXUS_LLM_ENABLED` divergence can confuse readiness checks.
5. **Unwired architecture modules (`#163`):** `SplitKeyRoleRouter` execution methods, `hybrid_v3` (`MaterialChangeGate`, `synthesize_hybrid`, `evaluate_sell_thesis`, `rank_capital_allocation`, `UpstoxCombinedLimitAllocator`), and `PriorityCandidateQueue` (write-only) are status-only/unwired.
6. **Protection sync gap (`#163`):** `fill_protection()` skips `sync_protected_positions()`.

### P1 / Performance, Data & QA Gaps
7. **Deterministic entry edge negative (Task C2, `3ddb3a1a`):** RO simulation (6 syms, 4,944 5m bars) yielded 19 trades, **net `-₹306.03`** (WR `31.6%`, PF `0.246`), underperforming random control (`-₹158.18`) by `-₹147.85`. Entry logic requires statistical validation before any capital scaling.
8. **Slow UI / sync DB routes (`#163`, `#164`):** `/api/metrics/research`, `/api/opportunities`, `/api/sessions` run expensive sync SQLite queries; Wave C measured `#portfolio` p95 `101.5s`, `#home` p95 `67.2s`, `fast-path.cache` `0%` hit rate, `queue_depth=516`.
9. **Hidden critical alerts on Home (`#162`):** AI route blocks, `BUDGET LOCKED`, and `SHARED KEY WARNING` live inside collapsed `<details id="home-system-details">` (`home.js:658`); `home.js:466` swallows sub-fetch errors while updating timestamp.
10. **`ai_spend_usd:0.0` masks INR spend (`#164`):** UI surfaces free USD counter prominently while paid Gemini INR spend (`paid_ai_usage_inr`) is tracked separately.
11. **Incomplete Slice 3 subagent test handoffs (`#194`):** Earlier `fix/audit-findings` subagents D2 (`3e1f6f8d`, `test_round_to_tick_integer_paise_no_float_drift` failed), A7 (`84e020e3`), C1 (`c04b1b76`), and D5/B3 (`51c6f48a`) ended before final replies (subsequently integrated/reworked during `27b3f84..af2abcf`; confirm D2/C1/A7 tests in RC1 push gate).
12. **Indicator methodology drift (`89ea1bb0`):** `docs/INDICATOR_METHODS.md` records Cutler `%`-return RSI in `shortlist_features.py`/`research.py` and gap-ignoring range in `order_blocks.py`; live scoring intentionally left unchanged pending controlled evaluation.
13. **Missing `axe-core` dependency (`#181`, `#195`):** `redesign-quality.spec.mjs` requires `E2E_ALLOW_NO_AXE=1` locally (`91/105` checks skipped without `axe-core`).
14. **Legacy unmounted dirty files & `double-paise()` (`#162`):** Unmounted `ws/guardian.js:336` has a `double-paise()` bug; do not re-mount legacy files without fixing.
15. **Moneycontrol RSS (`#195`, `#182`):** `FAILED:stale` (`2024-04-23`) and Akamai HTTP 403; remains honestly flagged rather than spoofed.
16. **Minor open UX/config gaps:** No UI editor for `/api/shortlist/settings` (`#195`); no `breakouts` backend endpoint (`#162`); `ai-research.js` is manual-only (no auto-poll); `shortlist_config.py:182` weekend zeroing nuance; `15s` `readiness_cache` misses `rate_limits`/extra key edits (`#163`); `GET /api/engine` omits `evidence_paused`/per-symbol active jobs (`#163`); legacy offline tests failing under strict A3 `router=None` guard (`f69ab841`).
17. **Upstox token expiry (`#182`, `#185`):** Token expires daily at `03:30 IST`; switch to read-only 1-year Analytics Token recommended for unattended opens.
