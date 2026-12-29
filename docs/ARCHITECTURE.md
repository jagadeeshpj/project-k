# NEXUS PRO — System Architecture

Comprehensive architectural reference for **NEXUS PRO**, a local Indian cash-equity (NSE/BSE) research and **paper-trading** workstation running on Windows loopback (`127.0.0.1:8001`).

- **Companion Milestone Specs:** [Architecture v3.2 (M1a/M1b Passive Recorder)](ARCHITECTURE_V3_2.md) · [Market Schema](MARKET_SCHEMA.md) · [Decision Records](DECISION_RECORDS.md)
- **Operational Runbooks:** [Graceful Restart Runbook](GRACEFUL_RESTART_RUNBOOK.md) · [RC1 Cutover Runbook](RC1_CUTOVER_RUNBOOK.md) · [Windows Setup](WINDOWS_SETUP.md)
- **Project Overview & Folder Structure:** [README.md](../README.md)

---

## 1. System Overview & End-to-End Architecture

```text
+-----------------------------------------------------------------------------------+
|                        Five-Workspace Vanilla-JS Frontend                         |
|  HOME | DISCOVER | AI RESEARCH | PORTFOLIO | ACTIVITY | Settings | Buddy v2       |
|  (backend/static/ws/*, Lightweight Charts v5.3, REST + /api/stream?delta=1 WS)    |
+-----------------------------------------+-----------------------------------------+
                                          | Loopback HTTP / WS (localhost_settings guard)
                                          v
+-----------------------------------------------------------------------------------+
|                     FastAPI Workstation Server (backend/app.py)                   |
|  Lifespan Workers | Route Guards | Audit Logging | Graceful Drain Marker          |
+-------+-------------------------+--------------------------+----------------------+
        |                         |                          |
        v                         v                          v
+------------------+   +------------------------+   +------------------------------+
| Market Data Plane|   | Discovery & AI Plane   |   | Execution & Risk Plane       |
| - Upstox WS v3   |   | - Shortlist pipeline   |   | - Unanimous 5/5 gate check   |
| - Batched REST   |   | - ReviewDedupeGate     |   | - Investor Gate (cons->std)  |
|   (500 keys/call)|   | - PreAICheckTracker    |   | - Risk Guardian + daily loss |
| - Candle cache   |   | - Anti-Chase + 14:00   |   | - Paper fill + reservations  |
| - rvol_cum_tod   |   | - Cost-feasibility R:R |   | - Integer-paise ledger       |
| - FastPathEngine |   | - SessionPacer + Queue |   | - Stop/target + 15:20 exit   |
| - Raw-tap ->     |   | - AI Router (5 roles)  |   | - SHA-256 audit chain        |
|   MarketRecorder |   | - Main Brain synthesis |   | - Round-trip outcome hook    |
|   (DQ R1-R9)     |   | - Buddy v2 (free/local)|   |   (BUY + SELL fee R-mult)    |
+--------+---------+   +-----------+------------+   +---------------+--------------+
         |                         |                                |
         +-------------------------+--------------------------------+
                                   |
                                   v
+-----------------------------------------------------------------------------------+
|                    Storage & Telemetry (gitignored data/ dir)                     |
|  SQLite v18 (WAL, data/nexus.db)  |  data/market/v1/ (jsonl.zst / parquet / gz)   |
|  data/app-logs/nexus.log          |  data/audit-checkpoints/  |  data/backups/    |
+----------------------------------+------------------------------------------------+
                                   | Offline, post-close (market_hours_blocked=false)
                                   v
+-----------------------------------------------------------------------------------+
|                Offline Learning Loop v2 Plane (backend/learning/)                 |
|  Non-synthetic outcomes -> Critic & Mistakes -> Expiring Lessons & Cautionary     |
|  Controls -> Bounded Evolver -> Holdout Validator (300/100) -> Human Approval     |
|  Queue (promotes to MONITOR only) + Per-Agent Accountability                      |
+-----------------------------------------------------------------------------------+
```

---

## 2. Non-Negotiable Safety & Trust Boundaries

1. **Strict Paper Mode (`backend/trading_mode.py`):** `REAL_ORDERS_PERMITTED=False` and `live_execution_enabled=False`. Real broker execution is permanently locked; no live or sandbox broker order endpoint exists.
2. **Read-Only Broker Boundary (`backend/upstox.py`, `backend/upstox_secret.py`):** Upstox integration uses HTTPS `GET` and the V3 market-data WebSocket only, with tokens wrapped via Windows DPAPI. Local/CSV holdings and read-only broker snapshots (`backend/holdings.py`) never become paper positions.
3. **Loopback Access Control:** Settings and mutation routes enforce the `localhost_settings` guard, rejecting foreign `Host` headers and non-loopback requests.
4. **Defense-in-Depth Entry Gate:** Autonomous paper entries must pass all independent gates:
   - **5/5 Specialist Unanimity:** `Momentum`, `News`, `Fundamental Research`, `Quantitative`, and `Critical Review` must independently approve.
   - **Deterministic Investor Gate (`backend/investor_gate.py`):** Verifies quarterly fundamentals (`consolidated` with automatic `standalone` fallback). Intraday entries are never exempted.
   - **Risk Guardian & Limits (`backend/core.py`, `backend/daily_loss.py`):** Enforces cash reservations, per-order/per-position risk caps, daily realized loss caps, reconciliation cleanliness (`unresolved == 0`), and Emergency Stop.
   - **Intraday Anti-Chase Guard (`backend/engine.py`):** Blocks late entries past `14:00 IST`, overextended VWAP entries, and parabolic exhaustion pre-AI.
5. **Ledger Integrity:** Cash, positions, fees, reservations, and fills use integer paise (`1 INR = 100 paise`) committed atomically with idempotent `execution_intents` and a SHA-256 hash-chained `audit_log`.
6. **Learning Loop Asymmetry (`backend/learning/`):** The learning plane has zero authority over live approvals, orders, or risk limits. Automated controls can only tighten caution (e.g., cooldowns, downgrade to monitoring); any loosening or parameter change requires untouched chronological validation and explicit human approval. Active flags (`advisory_notes_enabled`, `agent_predictions_enabled`) default to `False`.

---

## 3. Runtime Process, Threading & SQLite Concurrency Model

- **Single Loopback Server (`backend/app.py`):** FastAPI/Uvicorn serves JSON APIs, static ES modules, and the `/api/stream?delta=1` WebSocket from one process bound to `127.0.0.1:8001`.
- **Decoupled Lifespan & Thread Separation:**
  - `FastPathEngine` and `PositionProtectionMonitor` (`backend/fast_path.py`) process incoming quotes and monitor stops/targets independently of LLM calls, scanners, or disk I/O.
  - `MarketRecorder` (`backend/recorder.py`) runs on a dedicated daemon thread consuming raw tick tuples via non-blocking `queue.put_nowait()` (see [Architecture v3.2](ARCHITECTURE_V3_2.md)).
  - `backend/research.py` and `backend/research_state.py` isolate focused and broad research lanes with separate deadlines.
  - `backend/continuous_scheduler.py` manages bounded priority review workers (held positions ahead of prescreened candidates).
- **SQLite Write Discipline (`backend/core.py`):**
  - WAL journal mode (`PRAGMA journal_mode = WAL`) and `PRAGMA busy_timeout = 10000`.
  - Read-modify-write transactions use `BEGIN IMMEDIATE` and are kept strictly outside network and AI `await` blocks to prevent lock contention.

---

## 4. Market Data Ingestion, Caching & Passive Recorder

- **Upstox Read-Only Client (`backend/upstox.py`, `backend/upstox_wire.py`, `backend/upstox_routes.py`):**
  - Single WebSocket v3 feed (protobuf decoded in `upstox_wire.py`) with automatic reconnect and subscription restoration.
  - Scanner uses batched REST quote requests (up to `500` instrument keys per call) with a `60s` backoff cooldown after any HTTP `429` / `UDAPI10005`.
  - Held positions remain pinned in monitoring Tier 1 with REST quote fallback when WebSocket ticks stall on illiquid symbols.
- **Persistent Completed-Bar Cache & Backfill:**
  - `backend/candle_cache.py` stores completed `5m` and `1d` bars in `candle_cache_bars` (`INSERT OR IGNORE`, avoiding redundant historical API calls).
  - `scripts/backfill_trading_day_bars.py` queries Upstox historical candles first; when `target_date == today_ist` and historical `5m` returns `0` bars, it falls back to the read-only intraday `5m` endpoint (filtering strictly to completed bars `time + 300 <= now_ts`). Post-`15:30 IST`, missing `1d` bars are synthesized deterministically from completed `5m` bars. Past dates never invoke intraday fallback.
- **Time-of-Day Volume Normalization (`backend/quant_features.py`):**
  - Provides an NSE U-shaped `intraday_cum_volume_fraction()` curve (`09:15–15:30 IST`) and `load_adv20_daily()`.
  - `relative_volume` prefers `rvol_tod` (when `>= 10` historical 5m sessions exist), falls back to `rvol_cum_tod`, and uses single-bar ratio only when no `adv20_daily` is cached.
- **M1a/M1b Passive Market Recorder:**
  - Canonical zero-side-effect schema v1 in `backend/market_schema/` (`Tick`, `DepthLevel`, `Bar`, `CorporateAction`, integer paise, UTC ns).
  - Tri-codec storage in `backend/recorder.py` (`parquet` → `jsonl_zst` → `jsonl_gz`) with atomic `.tmp` → `fsync` → `os.replace()` writes and SHA-256 `manifest.json` verification.
  - Recorder-thread data-quality bitmask checks `R1`–`R9` (`backend/dq_gate.py`) and monotonic hop histograms (`backend/hop_timing.py`), exposed read-only at `GET /api/system/recorder`.
  - Full contract details: [Architecture v3.2](ARCHITECTURE_V3_2.md) and [Market Schema](MARKET_SCHEMA.md).

---

## 5. Candidate Funnel & Deterministic Pre-AI Gates

Before consuming any AI inference quota, every discovered symbol passes a deterministic funnel so scarce free-tier calls are spent only on eligible setups:

1. **Shortlist Pipeline (`backend/shortlist_*.py`):** Ranks the NSE/BSE universe into liquid tiers, persists stage progress, and tracks queue age/throughput/recovery.
2. **Review Deduplication (`backend/review_dedupe.py`):** Checks `should_review(..., record=False)` and stamps reviewed hashes via `record_reviewed()` **only** after a job is actually admitted/enqueued (preventing paced/capped drops from poisoning dedupe state).
3. **Pre-AI Check Tracker (`backend/pre_ai_checks.py`):** Records cheap deterministic skips separately so pre-AI rejections do not burn `max_reviews_per_day`.
4. **Investor Gate (`backend/investor_gate.py`):** Skips `INSUFFICIENT_DATA` or `STALE` candidates pre-admission (cached by data fingerprint, consolidated → standalone quarterly fallback, re-checked daily and on new filings/news).
5. **Intraday Anti-Chase Guard (`backend/engine.py`):** Defaults ON (`intraday_anti_chase_enabled=True`):
   - `LATE_INTRADAY_CUTOFF` — blocks new intraday entries past `intraday_entry_cutoff_hhmm` (`"14:00"` IST).
   - `OVEREXTENDED_VWAP` — blocks entries extended beyond `max_intraday_vwap_extension_pct` (`1.5%`) above intraday VWAP.
   - `PARABOLIC_EXHAUSTION` — blocks entries beyond `max_intraday_day_move_pct` (`7.0%`) from session open.
6. **Cost-Feasibility Prescreen (`backend/cash_equity_costs.py`):** Computes realistic NSE/BSE round-trip brokerage, STT, exchange, SEBI, stamp duty, GST, and spread assumptions, enforcing `min_reward_risk` (`1.5`) per strategy horizon independently.
7. **Budget Pacing & Priority Queue (`backend/budget_pacing.py`, `backend/continuous_scheduler.py`):** `SessionPacer` scopes pacing to the active session, protects reserved capacity for held positions/Buddy/Risk Guardian, and surfaces `WINDOW_PACED` / `CAP_REACHED` truthfully.

---

## 6. Multi-Agent AI Research, Router Hardening & NEXUS Buddy v2

### Five-Specialist Review & Main Brain
- **Specialists:** `Momentum`, `News`, `Fundamental Research`, `Quantitative`, and `Critical Review` run independently with **per-review state isolation** keyed by `(review_id, role)` (`backend/engine.py`), preventing evidence or provider-attribution leakage across concurrent reviews.
- **Cloud-Safe Evidence Projection (`backend/external_evidence.py`):** Projects only authorized, anonymized fields to cloud providers while exposing `rvol_cum_tod`, `vwap_distance_pct`, `day_move_from_open_pct`, and `intraday_range_pos_pct` to technical specialists.
- **Synthesis (`backend/hybrid_v3.py`):** Main Brain synthesizes real specialist findings; deterministic Risk Guardian independently evaluates every proposal.

### AI Router Hardening (`backend/ai_router.py`, `backend/ai_providers.py`, `backend/split_key_router.py`)
- **Provider Adapters:** Gemini, Groq, OpenRouter, Ollama, and loopback-compatible endpoints with structured JSON schema validation and secret redaction.
- **Role-Level Exclusions (`ROLE_MODEL_EXCLUSIONS`):** `("groq", "openai/gpt-oss-120b")` is excluded from `Critical Review` (non-bypassable via `preferred`, evaluated after `remaining_requests == 0` quota checks) due to repeated upstream schema rejects, routing Critical Review to Gemini Flash or other complex free models.
- **Per-Model Pacing & Local RPM Caps:**
  - `DEFAULT_MODEL_PACING`: `("groq", "qwen/qwen3.8-27b")` paced at `2.5s` via isolated per-model locks so unrelated Groq models are never blocked.
  - `DEFAULT_MODEL_RPM_CAPS`: `("groq", "qwen/qwen3.8-27b")` capped at `20` requests per rolling 60s window in both `ranked()` and `begin()` to curb burst HTTP `429`s locally.
  - Initial 429 backoff floor raised from `10s` to `20s` (capped `<= 182s`).
- **Circuit Hygiene & Rate-Limit Buckets (`backend/rate_limit_buckets.py`):** Local `"budget"` / `"reservation"` exhaustion errors are classified as `BUDGET_BLOCKED` so they never poison `ai_router_circuits`. Upstream rate-limit headers persist across restarts.
- **Split-Key Free/Paid Isolation (`backend/split_key_router.py`):** Keeps free specialists isolated from paid Gemini Slot #1 and enforces hard local INR daily/monthly spend caps (configured via `.env`).

### NEXUS Buddy v2 (`backend/buddy_chat_v2.py`, `backend/buddy_desk_metrics.py`)
- Multi-turn conversational prop-desk equity analyst routed strictly to free/local inference (never calls paid Gemini Slot #1).
- Deterministic intent classification (`stock_analysis`, `buy_or_not_verdict`, `return_simulation`, `stock_comparison`, `portfolio_qa`, `general_market_qa`) and strict NSE/BSE ticker alias resolution with conversation memory.
- All quantitative math is computed deterministically in Python (`backend/buddy_desk_metrics.py`): `ADX-14/+DI/-DI`, `ATR-14/%`, market/stock regime, `1D/5D` RS vs. Nifty 50, intraday `VWAP`, 20D/post-IPO Anchored `VWAP`, Opening Range (`09:15–09:45 IST`), `RVOL`, `PDH/PDL`, trigger/stop/T1/T2 plan, and net-of-NSE-charge expectancy.

---

## 7. Paper Execution, Risk Guardian, Accounting & Outcomes

- **Integer-Paise Ledger (`backend/core.py`, `backend/paper_execution.py`):** All prices, fees, realized P&L, cash balances, and reservations are stored in integer paise. `Store.snapshot()` computes both cumulative `realized_net_paise` and IST date-scoped `today_realized_net_paise` / `today_fees_paise`.
- **Strategy Book (`backend/strategy_book.py`):** Manages independent authorization, risk-per-trade, stop/target, `min_reward_risk`, and optional/uncapped `capital_rupees` (`None` resolves dynamically to available paper cash / equity) across `intraday`, `swing`, `short_term`, `long_term`, and `multibagger`.
- **NSE/BSE Charge Model (`backend/cash_equity_costs.py`):** Computes brokerage, STT, exchange fees, SEBI turnover fee, stamp duty, GST, and delivery DP charges plus standardized `compute_r_multiple(net_pnl_paise, net_risk_paise)`.
- **Protection & Cross-Session Square-Off (`backend/lifecycle.py`, `backend/engine.py`):**
  - Protective stops and targets fire on live ticks (including gap logic on startup).
  - `intraday_positions_to_close()` matches **all** open `managed_positions` with `product='intraday'` (not only the current `session_id`) so restarts never strand intraday trades past `15:20 IST`.
- **Round-Trip Trade Outcomes (`backend/core.py`, `backend/outcome_labeler.py`):**
  - On `SELL` fills, `commit_paper_fill` replays prior `FILLED` orders for the open lot (`id < order_id`), pro-rates BUY-leg entry fees across partial sells with exact paise conservation, and writes full round-trip `total_charges_paise` (`charge + entry_fee_paise`), `net_pnl_paise` (`realized - entry_fee_paise`), and standardized `r_multiple` into `candidate_outcomes` without modifying `orders.realized_paise` or `cash` ledger accounting.

---

## 8. Graceful Drain, Restart & Crash Recovery

- **Drain Sequence (`backend/graceful_lifecycle.py`, `POST /api/system/drain`):**
  1. Locks new entries (`entries_allowed=False`).
  2. Checkpoints active scheduler tasks and flushes SQLite WAL cleanly (`wal_checkpoint_clean: true`).
  3. Writes a signed/validated graceful drain marker with timestamp and expected return window.
- **Startup Recovery (`backend/app.py`):**
  - If a valid graceful drain marker matches the active session / IST trading day, `recover_session_on_startup()` resumes in paused-entries state with downtime logged (skipping slow redundant `PRAGMA quick_check` when `wal_checkpoint_clean=True`).
  - Missing or corrupt markers fall back cleanly to `recover()` (`backend/recovery.py`), marking ungraceful sessions `INTERRUPTED` and keeping startup blocked until `READY`.
- **Additive Migrations (`backend/migration_safety.py`, `backend/schema_migrate.py`, `scripts/nexus_migrate.py`):** Schema changes are strictly additive (current `PRAGMA user_version = 18`), preserving rollback compatibility with verified `.backup()` snapshots and `verify_audit_chain(conn, "data/audit-checkpoints")`.
- Full procedure: [Graceful Restart Runbook](GRACEFUL_RESTART_RUNBOOK.md) · [RC1 Cutover Runbook](RC1_CUTOVER_RUNBOOK.md).

---

## 9. Offline Learning Loop v2 Plane (`backend/learning/`)

A strictly offline, non-executing research plane integrated inside the existing FastAPI app and SQLite v18 database (12 `learning_*` tables, 23 indexes):

```text
candidate_outcomes (non-synthetic only via provenance.py)
  -> critic.py       (post-trade structured critique, idempotent)
  -> mistakes.py     (mistake ledger & taxonomy)
  -> lessons.py      (expiring advisory lessons memory)
  -> controls.py     (asymmetric cautionary controls & drift downgrade)
  -> evolver.py      (whitelisted bounded parameter proposals)
  -> validator.py    (untouched chronological walk-forward + holdout check:
                      300 total signals / 100 holdout minimum)
  -> approval.py     (human-only localhost queue; promotes to MONITOR only)
  -> accountability.py (per-agent calibration & accuracy)
  -> scheduler.py    (after-hours only; separate reserved free quota)
```

- Exposed via `backend/learning/routes.py` (`/api/learning/status`, `/api/learning/settings`, etc.).
- Remains in `WAITING_FOR_DATA` / `INSUFFICIENT_DATA` until minimum chronological thresholds (`300` total / `100` holdout) are met; never claims profitability and never auto-promotes.

---

## 10. Frontend Five-Workspace Architecture (`backend/static/ws/`)

- **Vanilla-JS ES Modules:** Zero build step; uses pinned local `lightweight-charts` (`5.3.0`) from `package.json`.
- **Shell & Event Bus:** `shell.js`, `tokens.css`, and `ui.js` drive hash navigation (`#home`, `#discover`, `#ai-research`, `#portfolio`, `#activity`, `#settings`), emit `nexus:view` events for lazy tab hydration, handle `Ctrl+K` quick search, and apply live deltas from `/api/stream?delta=1`.
- **Workspace Modules:**
  - `home.js` / `home.css` — engine state, `WINDOW_PACED` / `CAP_REACHED`, unified spend & budget warnings, today's P&L.
  - `discover.js` / `order-flow.js` / `shortlist-panel.js` — scanner, order-flow radar, shortlist funnel.
  - `ai-research.js` / `decisions.css` / `gate-panel.js` — five-specialist review cards, evidence isolation, investor gate details.
  - `portfolio.js` / `guardian.js` / `paper-ticket.js` — positions, fills, charges, protection status, manual paper ticket.
  - `activity.js` / `activity.css` — audit log, provider switches, rejection reasons.
  - `settings-x.js` / `sessions.js` / `intelligence.js` — Upstox auth, AI Router profiles, strategies, system recovery & Learning Loop controls.
  - `buddy-drawer.js` / `buddy-drawer.css` — slide-out NEXUS Buddy v2 conversational drawer.

---

## 11. Storage & Data Topology

| Path (gitignored) | Format | Contents |
|---|---|---|
| `data/nexus.db` (+ `-wal`/`-shm`) | SQLite (WAL, v18) | Ledger (`orders`, `positions`, `managed_positions`, `paper_fill_costs`, `paper_order_sizing`, `execution_intents`), sessions (`trading_sessions`), AI (`ai_router_attempts`, `ai_router_circuits`, `decisions`), market cache (`candle_cache_bars`, `market_instruments`, `corporate_actions`), outcomes (`candidate_outcomes`), audit (`audit_log`), and 12 `learning_*` tables |
| `data/market/v1/date=YYYY-MM-DD/` | `jsonl.zst` / `parquet` / `jsonl.gz` + `manifest.json` | Passive M1b raw-tap tick/depth/bar partitions with DQ flags |
| `data/app-logs/nexus.log` | Rotating text log | Application, engine, router, lifecycle & single-line `uvicorn.error` logs |
| `data/audit-checkpoints/` | JSON | SHA-256 hash-chain checkpoints for `verify_audit_chain` |
| `data/backups/` | SQLite `.db` | Verified `.backup()` snapshots taken before migrations or cutovers |

---

## 12. Verification & Testing Architecture

- **Unit & Integration Suites (`tests/`, `248` files total incl. E2E):** Run via `.\.venv\Scripts\python.exe -m pytest -q`. Every test uses isolated `tmp_path` SQLite databases (`tests/conftest.py`) and `tests/_network_guard.py` prevents accidental live HTTP requests.
- **Static Checks:** `.\.venv\Scripts\ruff.exe check --select F backend/ scripts/ tests/` catches undefined names and broken imports.
- **Browser E2E (`tests/e2e/`):** `npm run test:e2e` runs Playwright specs (`tests/e2e/specs/`) covering smoke, accessibility, visual checks, and mutating flows against an isolated temp server/database (`scripts/e2e_server.py`).
- **Benchmarks (`scripts/benchmark_*.py`):** Scanner, research, shortlist, and Upstox route latency benchmarks archived in `docs/benchmarks/`.
