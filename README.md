# NEXUS PRO

Local Indian cash-equity (NSE/BSE) research and **paper-trading** workstation powered by FastAPI, SQLite (WAL mode, schema v18), Upstox read-only market data, a five-workspace vanilla-JS interface, multi-provider AI specialist reviews, NEXUS Buddy v2, and an offline Learning Loop v2 plane.

> **Paper-Trading Only:** Real broker execution is permanently locked in code (`REAL_ORDERS_PERMITTED=False`, `live_execution_enabled=False`). Upstox is strictly read-only for market data, historical candles, and permitted account snapshots—there is no live order placement path.

---

## Table of Contents

- [Safety & Invariants](#safety--invariants)
- [Architecture & Core Features](#architecture--core-features)
- [Repository & Folder Structure](#repository--folder-structure)
- [Quick Start (Windows PowerShell)](#quick-start-windows-powershell)
- [Environment Variables](#environment-variables)
- [Key API Endpoints](#key-api-endpoints)
- [Operations, Backfill & Graceful Restart](#operations-backfill--graceful-restart)
- [Testing & Linting](#testing--linting)
- [Documentation Index](#documentation-index)

---

## Safety & Invariants

- **Strict Paper Mode:** `REAL_ORDERS_PERMITTED=False` and `live_execution_enabled=False`. All fills, charges, stops, targets, and P&L are simulated in paper mode using integer-paise accounting.
- **Read-Only Broker Access:** Upstox Analytics / OAuth integration is limited to quotes, WebSocket v3 feeds, historical/intraday candles, and read-only snapshots.
- **Localhost Guard:** Settings and mutation routes enforce the `localhost_settings` guard (rejecting non-localhost hosts).
- **Unanimous Entry Gate:** Autonomous paper entries require:
  1. 5/5 independent specialist approvals (`Momentum`, `News`, `Fundamental Research`, `Quantitative`, `Critical Review`).
  2. Deterministic **Investor Gate** (consolidated financials with automatic standalone quarterly fallback; never bypassed for intraday).
  3. Deterministic **Risk Guardian**, cash reservations, per-trade risk/daily loss limits, and Emergency Stop checks.
  4. **Intraday Anti-Chase Guard** (`intraday_anti_chase_enabled=true`, VWAP extension, day-move exhaustion, and `14:00 IST` entry cutoff).
- **Tamper-Evident Audit Log:** Every order, fill, protective exit, and lifecycle event is recorded in a SHA-256 hash-chained `audit_log` verified against checkpoints in `data/audit-checkpoints/`.
- **Offline Learning Loop v2:** Runs strictly outside market hours on a separate reserved free-tier quota. Active feedback flags default to OFF (`advisory_notes_enabled=false`, `agent_predictions_enabled=false`).

---

## Architecture & Core Features

High-level dataflow (see full technical specification in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)):

```text
Five-Workspace Vanilla-JS UI  <── REST + WS ──>  FastAPI Server (127.0.0.1:8001)
   (#home, #discover, #ai-research,                  ├── Market Data (Upstox read-only WS v3 + cache + passive recorder)
    #portfolio, #activity, #settings,                ├── Pre-AI Funnel (shortlist, dedupe, investor gate, anti-chase, R:R)
    Buddy v2 drawer)                                 ├── AI Router (5 specialists + Main Brain + Buddy v2 free/local)
                                                     ├── Paper Execution (Risk Guardian, integer-paise ledger, audit chain)
                                                     └── Offline Learning Loop v2 (post-close only, human approval queue)
```

- **Five-Workspace UI (`backend/static/ws/`):** Vanilla-JS workstation with Lightweight Charts v5.3:
  - **HOME** (`#home`) — live engine state, session pacing, equity/cash/today's P&L, budget locks, and alerts
  - **DISCOVER** (`#discover`) — NSE/BSE market scanner, liquidity tiers, shortlist funnel, and order-flow radar
  - **AI RESEARCH** (`#ai-research`) — five-specialist reviews, Main Brain synthesis, evidence scopes, and decision history
  - **PORTFOLIO** (`#portfolio`) — paper positions, manual paper ticket, fills, charges, and Risk Guardian protection
  - **ACTIVITY** (`#activity`) — real-time audit stream, provider switches, and rejection/skip reasons
  - **Settings** (`#settings`) — Upstox auth, AI Router profiles, strategies, system recovery, and Learning Loop controls
  - `Ctrl+K` quick search opens instruments or workspaces.
- **Read-Only Market Data & Passive Recorder (`backend/upstox.py`, `backend/recorder.py`):**
  - Upstox WebSocket v3 + batched REST quotes (with automatic fallback for illiquid held positions and 429 cooldowns).
  - Persistent completed-bar SQLite cache (`candle_cache_bars`) and U-shaped NSE intraday cumulative volume normalization (`rvol_cum_tod`).
  - Canonical zero-side-effect `backend/market_schema/` package (`SCHEMA_VERSION = 1`, integer paise, UTC ns) + additive SQLite schema v18 (`market_instruments`, `corporate_actions`).
  - Non-blocking raw-tap recorder (`queue.put_nowait()`), `R1`–`R9` DQ gate (`backend/dq_gate.py`), and monotonic hop timing (`backend/hop_timing.py`) with tri-codec fallback (`parquet` → `jsonl_zst` → `jsonl_gz`).
- **Multi-Provider AI Router (`backend/ai_router.py`, `backend/ai_providers.py`, `backend/split_key_router.py`):**
  - Parallel, per-review-isolated execution across Gemini, Groq, OpenRouter, Ollama, and loopback-compatible endpoints.
  - Role-level schema reliability exclusions (e.g., `groq/openai/gpt-oss-120b` excluded from `Critical Review` and non-bypassable via preferences).
  - Per-model dispatch pacing & local 60s RPM caps (e.g., `groq/qwen/qwen3.8-27b` paced at `2.5s` / `20 RPM` to prevent upstream HTTP 429 bursts) and isolated circuit cooldowns (local budget/reservation errors never poison provider circuits).
  - Split-key router enforcing strict free vs. paid separation and hard local INR daily/monthly caps.
- **NEXUS Buddy v2 (`backend/buddy_chat_v2.py`, `backend/buddy_desk_metrics.py`):**
  - Multi-turn conversational prop-desk analyst using free/local inference only (never invokes the paid Gemini slot).
  - Deterministic Python math for VWAP, Anchored VWAP (20D or post-IPO), ATR, ADX, Opening Range (09:15–09:45 IST), RVOL, relative strength vs. Nifty 50, and net-of-NSE-charge expectancy.
- **Execution, Cost Model & Round-Trip Outcomes (`backend/core.py`, `backend/cash_equity_costs.py`, `backend/outcome_labeler.py`):**
  - Risk-based position sizing with integer-paise brokerage, STT, exchange, SEBI, stamp duty, GST, and DP modeling.
  - Protective stop/target monitoring and automatic `15:20 IST` intraday square-off (matching all open intraday positions across restarts).
  - `candidate_outcomes` records full round-trip net P&L and R-multiples including pro-rated BUY-leg + SELL-leg fees (leaving ledger `orders.realized_paise` and `cash` accounting untouched).
- **Graceful Lifecycle & Recovery (`backend/graceful_lifecycle.py`, `backend/recovery.py`):**
  - `POST /api/system/drain` checkpoints active state and WAL cleanly so restarts resume safely without stranding open intraday positions.
- **Offline Learning Loop v2 (`backend/learning/`):**
  - Mistake ledger, critic, expiring advisory lessons, cautionary asymmetry controls, bounded parameter evolver, chronological walk-forward validator, human approval queue (promoting only to `MONITOR`), and per-agent accountability.

---

## Repository & Folder Structure

Total tracked layout: `839` Git-tracked files across root, `backend/`, `scripts/`, `tests/`, `docs/`, `.agents/`, `.claude/`, and `logs-archive/` (runtime `data/` and `.env` are gitignored).

```text
Project-k/
├── .env.example                    # Template for local env vars (copy to .env; never commit .env)
├── .gitignore                      # Ignores data/, logs, DBs, .env, caches, and temp backups
├── package.json                    # Playwright E2E runner & lightweight-charts v5.3.0
├── package-lock.json               # Locked npm dependencies
├── pytest.ini                      # Pytest configuration
├── requirements.txt                # Runtime Python dependencies (FastAPI, Uvicorn, httpx2, etc.)
├── requirements-dev.txt            # Development/test dependencies
├── README.md                       # This document
├── CHANGELOG.md                    # Release and milestone changelog
├── API_INTEGRATION_GUIDE.md        # Upstox & AI provider setup guide
├── AGENT_CONFIGURATION_GUIDE.md    # Five-specialist & Main Brain configuration
├── RECOVERY_GUIDE.md               # Backup, restore, and crash recovery procedures
├── REQUIREMENTS.md                 # Master specification
├── REQUIREMENTS_AUDIT.md           # Implementation vs. specification audit
├── TEST_REPORT.md                  # Test coverage and verification log
├── DECISIONS_LOG.md                # Chronological engineering decisions
├── IMPLEMENTATION_PLAN.md          # Historical implementation roadmap
├── PROJECT_STATUS.md               # Project status snapshot
├── OPEN_SOURCE_REFERENCE_AUDIT.md  # Third-party reference review
├── THIRD_PARTY_NOTICES             # Open-source license notices
├── readme__1206.md                 # A-Z feature handoff inventory
├── Project-k_ stok_12052026_.txt   # Original requirements notes
│
├── backend/                        # FastAPI server, engine, AI routing, ledger & static UI (209 files)
│   ├── app.py                      # FastAPI entrypoint, lifespan workers & middleware
│   ├── core.py                     # SQLite Store (WAL, v18), ledger, orders, audit chain, round-trip outcomes
│   ├── lifecycle.py                # Trading sessions, IST market hours, intraday square-off
│   ├── graceful_lifecycle.py       # Graceful drain marker, WAL checkpoint & startup recovery
│   ├── recovery.py                 # Ungraceful crash reconciliation & recovery
│   ├── trading_mode.py             # Strict PAPER mode boundary constants
│   ├── paper_execution.py          # Paper order execution, reservations & fill helpers
│   ├── cash_equity_costs.py        # NSE/BSE intraday & delivery fee model + compute_r_multiple()
│   ├── daily_loss.py               # Intraday realized loss cap enforcement
│   ├── strategy_book.py            # Authorized horizons (intraday/swing/short/long/multibagger)
│   ├── logging_setup.py            # Rotating file logger (data/app-logs/nexus.log)
│   ├── migration_safety.py         # Safe additive schema migration guards
│   ├── schema_migrate.py           # SQLite schema version migrations
│   │
│   ├── engine.py                   # Autonomous scan/eval loop, anti-chase guard, protection monitor
│   ├── engine_routes.py            # /api/engine endpoints
│   ├── ai_providers.py             # Gemini, Groq, OpenRouter, Ollama & compatible HTTP adapters
│   ├── ai_router.py                # Ranked routing, exclusions, per-model pacing/RPM, circuits
│   ├── split_key_router.py         # Paid vs. free Gemini key isolation & INR budget caps
│   ├── rate_limit_buckets.py       # Persisted token/request rate-limit buckets
│   ├── budget_pacing.py            # Session-scoped AI call pacer
│   ├── continuous_scheduler.py     # Priority review worker pool
│   ├── review_dedupe.py            # Hash-based review deduplication gate
│   ├── pre_ai_checks.py            # Cheap deterministic pre-AI skip tracking
│   ├── two_wave_review.py          # Two-wave specialist dispatch helper
│   ├── external_evidence.py        # Cloud-safe evidence projection & redaction
│   ├── hybrid_v3.py                # Main Brain deterministic/hybrid synthesis
│   ├── buddy_chat_v2.py            # Conversational NEXUS Buddy v2 router & grounded prompts
│   ├── buddy_desk_metrics.py       # Deterministic VWAP/AVWAP/ADX/ATR/OR/RVOL/expectancy math
│   ├── buddy.py / buddy_analysis.py # Legacy Buddy helpers
│   │
│   ├── upstox.py                   # Read-only Upstox REST + WebSocket v3 client & candle loader
│   ├── upstox_routes.py            # /api/upstox/* auth, status & snapshot routes
│   ├── upstox_wire.py              # Protobuf market-feed decoder
│   ├── upstox_secret.py            # Local DPAPI/secret storage for Upstox token
│   ├── upstox_algo_data.py         # Read-only corporate/market helper endpoints
│   ├── candle_cache.py             # Completed historical bar SQLite cache
│   ├── exchange_archive.py         # Exchange archive bar storage
│   ├── quant_features.py           # NSE U-shaped intraday volume fraction & rvol_cum_tod
│   ├── indicators.py               # Technical indicators (EMA, RSI, ATR, ADX, VWAP, etc.)
│   ├── setup_score.py              # Deterministic setup scoring
│   ├── trend_alignment.py          # Multi-timeframe trend alignment
│   ├── order_blocks.py             # Supply/demand & order-block detection
│   ├── order_flow_*.py             # Order-flow engine, alerts, ranking, backtest, store & routes
│   ├── recorder.py                 # Passive raw-tap market recorder (parquet/jsonl.zst/jsonl.gz)
│   ├── dq_gate.py                  # Recorder-thread R1-R9 data-quality bitmask gate
│   ├── hop_timing.py               # Monotonic hop latency histograms & event-loop lag monitor
│   ├── fast_path.py                # Low-latency tick/quote processing path
│   ├── nse_mcp.py                  # Optional NSE MCP read-only helper
│   │
│   ├── shortlist_*.py              # Multi-stage shortlist pipeline, ranker, store, telemetry & routes
│   ├── news_*.py                   # News ingestion, matching, classification, risk & routes
│   ├── investor_gate.py            # Deterministic quarterly investor gate (consolidated -> standalone)
│   ├── investor_analysis.py        # Fundamental statement & ratio analysis
│   ├── investor_routes.py          # /api/investor/* routes
│   ├── intelligence*.py            # Corporate intelligence & IPO source tracking
│   ├── investment.py               # Valuation & investment helpers
│   ├── outcome_labeler.py          # candidate_outcomes & forward EOD labeling (zero lookahead)
│   ├── pit_snapshots.py            # Point-in-time feature snapshots
│   ├── walkforward.py              # Walk-forward strategy validation
│   ├── backtest.py                 # Historical replay & backtesting engine
│   ├── activity*.py                # Activity feed & SSE/event publishing
│   ├── decision_routes.py          # Decision inspection routes
│   ├── guardian_routes.py          # Risk Guardian & position protection routes
│   ├── session_routes.py           # Trading session lifecycle routes
│   ├── tracking*.py                # Candidate stage tracking & execution_trace.py
│   ├── broker_config.py / real_*.py # Read-only config & permanently locked real-trading guards
│   ├── market_board.py / terminal.py / watchlists.py / holdings.py / portfolio_tools.py
│   ├── research*.py / rotation.py / trade_plan.py / perf_log.py / demo_routes.py
│   │
│   ├── learning/                   # Offline Learning Loop v2 plane (15 modules)
│   │   ├── __init__.py
│   │   ├── schema.py               # Additive learning_* tables & indexes (schema v18)
│   │   ├── config.py               # Learning settings & default-OFF active flags
│   │   ├── provenance.py           # Real vs. synthetic/legacy data exclusion
│   │   ├── registry.py             # Strategy & trial registry
│   │   ├── mistakes.py             # Mistake ledger & classification
│   │   ├── critic.py               # Post-trade critic reviews from candidate_outcomes
│   │   ├── lessons.py              # Expiring advisory lessons memory
│   │   ├── controls.py             # Asymmetric cautionary controls & drift downgrade
│   │   ├── evolver.py              # Whitelisted bounded parameter proposals
│   │   ├── validator.py            # Untouched chronological walk-forward validation
│   │   ├── approval.py             # Human-only approval queue (promotes to MONITOR)
│   │   ├── accountability.py       # Per-agent calibration & accuracy tracking
│   │   ├── scheduler.py            # After-hours reserved-quota scheduler
│   │   └── routes.py               # /api/learning/* routes
│   │
│   ├── market_schema/              # Canonical M1a zero-side-effect schema v1 (5 modules)
│   │   ├── __init__.py
│   │   ├── models.py               # Tick, depth, bar & corporate-action models (UTC ns, paise)
│   │   ├── serialization.py        # Canonical serialization helpers
│   │   ├── sql.py                  # market_instruments & corporate_actions DDL
│   │   └── upstox_convert.py       # Upstox -> canonical schema conversion
│   │
│   ├── forecasting/                # Forecasting module (__init__.py, engine.py, forecast_routes.py)
│   └── static/                     # Vanilla-JS frontend & styles
│       ├── ws/                     # Five-workspace modules (home, discover, ai-research,
│       │                           # portfolio, activity, settings-x, buddy-drawer, shell,
│       │                           # tokens, ui, shortlist-panel, order-flow, guardian, etc.)
│       ├── _legacy/                # Legacy UI assets (2 files)
│       └── *.js / *.css            # Shared terminal, charts, sessions, watchlists & indicators
│
├── scripts/                        # Operations, maintenance, backfill & benchmarks (29 files)
│   ├── backfill_trading_day_bars.py # Read-only 5m/1d bar backfill (with intraday fallback & 1d synth)
│   ├── label_outcomes.py           # CLI for EOD forward outcome labeling
│   ├── nexus_migrate.py            # Additive SQLite migration CLI
│   ├── e2e_server.py               # Isolated server launcher for Playwright E2E
│   ├── start-nexus.ps1 / stop-nexus.ps1 / restart-nexus.ps1 / status-nexus.ps1
│   ├── graceful_restart.ps1        # Drain-verified restart helper
│   ├── backup-nexus.ps1 / restore-nexus.ps1 / test-recovery.ps1
│   ├── setup-nexus.ps1 / install-service.ps1 / uninstall-service.ps1
│   ├── Register-NexusStartup.ps1 / build-release.ps1 / open-nexus-monitor.ps1
│   ├── benchmark_scanner.py / benchmark_research.py / benchmark_shortlist.py / benchmark_upstox_routes.py
│   ├── backtest_deterministic_entry.py / verify_split_keys.py / archive_synthetic_decisions.py
│   └── demo_seed.py / demo_purge.py / demo_server.cmd / show-nexus-alert.ps1
│
├── tests/                          # Unit, integration, invariant & E2E tests (248 files)
│   ├── conftest.py                 # Shared fixtures & temp-DB isolation
│   ├── _network_guard.py           # Blocks accidental live HTTP calls in unit tests
│   ├── test_*.py                   # Core ledger, router, anti-chase, backfill, Buddy v2,
│   │                               # Learning Loop v2, migration safety & RC1 continuity suites
│   └── e2e/                        # Playwright browser E2E harness & specs
│       ├── run.mjs
│       ├── lib/                    # a11y, checks, devtools, redesign, server, visual helpers
│       └── specs/                  # Workspace smoke, visual, a11y & mutating flow specs
│
├── docs/                           # Architecture, runbooks, audits & visual history (286 files)
│   ├── ARCHITECTURE.md / ARCHITECTURE_V3_2.md
│   ├── DECISION_RECORDS.md / MARKET_SCHEMA.md
│   ├── GRACEFUL_RESTART_RUNBOOK.md / RC1_CUTOVER_RUNBOOK.md
│   ├── WINDOWS_SETUP.md / INDIA_SKILLS.md / INDICATOR_METHODS.md
│   ├── CORPORATE_INTELLIGENCE.md / INVESTOR_ANALYSIS.md
│   ├── MARKET_ENGINE_AUDIT.md / DISCOVERY_BUDDY_AUDIT.md
│   ├── MASTER_SPECIFICATION_1206.md / PHASE_AB_IMPLEMENTATION_REPORT.md
│   ├── learning-loop-v2-p0-preflight.md
│   ├── benchmarks/                 # Scanner, research & route benchmark JSONs (17 files)
│   ├── handover/                   # Phase/release handover notes (87 files)
│   ├── project-memory/             # Persistent project context docs (4 files)
│   ├── redesign/                   # UI redesign specs & screenshots (104 files)
│   ├── screenshots/                # Reference UI screenshots (51 files)
│   ├── references/                 # Reference docs (2 files)
│   └── superpowers/                # Design/spec notes (2 files)
│
├── .agents/skills/                 # Project-local agent skills (20 skills)
│   ├── india-{alerts,analyst,broker,budget,entry,exit,insiders,news,risk,scanner,timemachine}/
│   └── {indian-equity-research,market-data-engineering,news-event-catalyst-analysis,
│        nexus-agent-orchestration,portfolio-ledger-accounting,read-only-broker-integration,
│        release-validation-regression,security-secrets-privacy,smart-money-radar}/
│
├── .claude/                        # Project-local agent command files (11 files)
└── logs-archive/                   # Sanitized historical audit/log summaries (14 files)
```

**Gitignored local/runtime directories (created at runtime, never committed):**

- `.env` — local API keys and environment overrides (never commit).
- `data/nexus.db` (+ `-wal` / `-shm`) — live SQLite ledger, cache, decisions, and Learning Loop tables.
- `data/backups/` — verified `.backup()` database snapshots.
- `data/app-logs/nexus.log` — rotating application and `uvicorn.error` log.
- `data/market/v1/date=YYYY-MM-DD/` — passive market recorder output (batched `.jsonl.zst` parts + metadata).
- `data/audit-checkpoints/` — hash-chain checkpoints for `verify_audit_chain`.

---

## Quick Start (Windows PowerShell)

```powershell
# 1. Create virtualenv and install dependencies
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm ci

# 2. Configure local environment (optional; never commit .env)
Copy-Item .env.example .env

# 3. Start the workstation (paper mode only)
$env:NEXUS_LLM_ENABLED='true'
$env:NEXUS_RECORDER='true'
$env:NEXUS_RECORDER_FORMAT='auto'
$env:PYTHONDONTWRITEBYTECODE='1'
.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8001
```

Open `http://127.0.0.1:8001` (OpenAPI docs at `http://127.0.0.1:8001/docs`).

1. Open **Settings → Upstox market data** to connect your read-only token and test the feed.
2. Open **Settings → AI integrations** to register free/local provider profiles.
3. Start a paper session in **Monitor** or **Autonomous paper** mode from the workspace header.

> If Windows reports `WinError 10013` or setup was interrupted, see [Windows setup](docs/WINDOWS_SETUP.md).

---

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `NEXUS_DATABASE_PATH` | `data/nexus.db` | SQLite database path |
| `NEXUS_LLM_ENABLED` | `false` | Master switch for LLM specialist inference |
| `NEXUS_MARKET_MODE` | `live` | Set `fixture` only for isolated offline tests |
| `NEXUS_RECORDER` | `false` | Enable passive non-blocking raw-tap recorder (`queue.put_nowait()`) |
| `NEXUS_RECORDER_FORMAT` | `auto` | Tri-codec fallback: `parquet` → `jsonl_zst` → `jsonl_gz` |
| `NEXUS_RECORDER_QUEUE_SIZE` | `16384` | Recorder queue bound |
| `NEXUS_RECORDER_MIN_FREE_MB` | `512` | Minimum free disk threshold before recorder pauses writes |
| `NEXUS_RECORDER_DIR` | `<db_dir>/market` | Recorder output directory |
| `NEXUS_DQ_GATE` | `false` | Enable recorder-thread `R1`–`R9` DQ bitmask checks |
| `NEXUS_HOP_TIMING` | `false` | Enable monotonic hop histograms & event-loop lag monitor |
| `GEMINI_PAID_API_KEY` | empty | Optional paid Gemini slot for split-key router (`.env` only) |
| `GEMINI_FREE_API_KEY` | empty | Free Gemini slot for split-key router (`.env` only) |
| `NEXUS_ALLOW_PAID_SPECIALISTS` | `false` | Keep specialists on free/local tiers |
| `NEXUS_PAID_MONTHLY_CAP_INR` | `800` | Hard local INR monthly spend cap |
| `NEXUS_PAID_DAILY_CAP_INR` | `45` | Hard local INR daily spend cap |
| `NEXUS_FREE_MAX_CONCURRENCY` | `2` | Free-tier max concurrent requests |
| `NEXUS_FREE_MIN_SPACING_S` | `0.5` | Minimum spacing between free-tier calls (seconds) |

---

## Key API Endpoints

| Area | Endpoint | Description |
|---|---|---|
| Health & Lifecycle | `GET /api/health` | Mode (`PAPER`), `live_execution_enabled: false`, status |
| Health & Lifecycle | `POST /api/system/drain` | Graceful drain, WAL checkpoint & restart marker |
| Health & Lifecycle | `GET /api/system/recorder` | Passive recorder queue, format & disk telemetry |
| Market Data | `GET /api/upstox/status` | Token status, WebSocket state, read budget & latencies |
| Engine & Strategies | `GET /api/engine` | State, anti-chase guard, pacing, queue & active roles |
| Engine & Strategies | `GET /api/strategies` / `PUT /api/strategies` | Authorized horizons & risk/capital settings |
| Engine & Strategies | `GET /api/sessions` | Paper trading session history & controls |
| Portfolio & Risk | `GET /api/dashboard` | Cash, equity, today's P&L, fees & open positions |
| Portfolio & Risk | `GET /api/guardian/positions` | Protected positions, marks & stop/target status |
| Buddy v2 | `POST /api/buddy-v2` | Grounded prop-desk analyst chat (free/local only) |
| Learning Loop v2 | `GET /api/learning/status` | Readiness toward 300 signals, quota & market-hours gate |
| Learning Loop v2 | `GET /api/learning/settings` | Active flags (default OFF) & thresholds |
| Research & News | `GET /api/metrics/research` | AI usage, remaining reviews & wasted-call telemetry |
| Research & News | `GET /api/news/sources` | Configured exchange/RSS news sources |

---

## Operations, Backfill & Graceful Restart

- **Completed-Bar Backfill (post-close):**
  ```powershell
  $env:PYTHONPATH='.'
  $env:PYTHONDONTWRITEBYTECODE='1'
  .\.venv\Scripts\python.exe scripts/backfill_trading_day_bars.py --date 2026-12-29 --db data/nexus.db --limit 200 --intervals 5m,1d
  ```
  Automatically falls back to Upstox's read-only intraday `5m` endpoint when historical bars have not rolled over yet on `today_ist`, excludes in-progress bars, and synthesizes today's `1d` OHLCV bar after `15:30 IST` (`INSERT OR IGNORE`).
- **Outcome Labeling:** `.\.venv\Scripts\python.exe scripts/label_outcomes.py`
- **Graceful Restart:** Call `POST /api/system/drain` (confirm `wal_checkpoint_clean: true`) or use `scripts/graceful_restart.ps1`. See [Graceful Restart Runbook](docs/GRACEFUL_RESTART_RUNBOOK.md).
- **Backup & Integrity:** Use `scripts/backup-nexus.ps1` / `scripts/restore-nexus.ps1` (or SQLite `.backup()`), then verify `PRAGMA integrity_check = ok` and `verify_audit_chain(conn, "data/audit-checkpoints")`.

---

## Testing & Linting

On Windows, invoke pytest via `python -m pytest` inside `.venv`:

```powershell
# Python unit & integration tests (isolated temporary DBs, network guard enabled)
.\.venv\Scripts\python.exe -m pytest -q

# Fast static bug/undefined-name lint
.\.venv\Scripts\ruff.exe check --select F backend/ scripts/ tests/

# Playwright E2E browser tests (uses isolated temp DB/server for mutating specs)
npm run test:e2e
```

---

## Documentation Index

- [Architecture Overview](docs/ARCHITECTURE.md) · [Architecture v3.2](docs/ARCHITECTURE_V3_2.md) · [Decision Records](docs/DECISION_RECORDS.md) · [Market Schema](docs/MARKET_SCHEMA.md)
- [API Integration Guide](API_INTEGRATION_GUIDE.md) · [Agent Configuration Guide](AGENT_CONFIGURATION_GUIDE.md)
- [Graceful Restart Runbook](docs/GRACEFUL_RESTART_RUNBOOK.md) · [RC1 Cutover Runbook](docs/RC1_CUTOVER_RUNBOOK.md) · [Recovery Guide](RECOVERY_GUIDE.md)
- [Windows Setup](docs/WINDOWS_SETUP.md) · [India Skills Guide](docs/INDIA_SKILLS.md)
- [Requirements Audit](REQUIREMENTS_AUDIT.md) · [Test Report](TEST_REPORT.md) · [A–Z Handoff](readme__1206.md)
- [Changelog](CHANGELOG.md) · [Third-Party Notices](THIRD_PARTY_NOTICES)
