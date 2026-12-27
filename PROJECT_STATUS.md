# NEXUS PRO project status

## M1a/M1b — Schema Freeze, Non-Blocking Raw-Tap Recorder & DQ Gate (`feat/m1-schema-recorder`) · 27 December 2026

Implemented Architecture v3.2 finalization ([docs/ARCHITECTURE_V3_2.md](docs/ARCHITECTURE_V3_2.md), [docs/DECISION_RECORDS.md](docs/DECISION_RECORDS.md) covering `D1`–`D5`), **M1a** pure zero-side-effect `backend/market_schema/` package + additive SQLite **Schema v18** (`market_instruments`, `corporate_actions`; [docs/MARKET_SCHEMA.md](docs/MARKET_SCHEMA.md)), and **M1b** passive raw-tap seam (`UpstoxMarket.raw_tick_listeners` invoking `put_nowait()` only, outside `self.lock`, before silent drop branches), recorder-thread DQ gate `R1`–`R9` (`backend/dq_gate.py`), monotonic hop timing + `EventLoopLagMonitor` (`backend/hop_timing.py`), tri-codec fallback writer/reader (`parquet` → `jsonl_zst` via Python 3.14 stdlib `compression.zstd` → `jsonl_gz` via stdlib `gzip`, atomic `.tmp` + `fsync` + SHA-256 + `os.replace()` + `manifest.json`, low-disk cutoff, crash recovery; `backend/recorder.py`), and localhost-guarded `GET /api/system/recorder`. All runtime flags (`NEXUS_RECORDER`, `NEXUS_DQ_GATE`, `NEXUS_HOP_TIMING`) default **OFF**; live port `8001` and live `data/nexus.db` (`user_version=17`) remain untouched. Synthetic soak (`300` symbols): paced `3,000 ticks/s` achieved **0 drops**, `cb_p99 = 18.5 µs` (`zst`, `16.45 B/tick`) / `15.4 µs` (`gz`, `26.50 B/tick`), event-loop lag `p50 = 8.2 ms` / `7.8 ms`; unthrottled `100,000`-tick burst hit `246k ticks/s` enqueue (`cb_p99 = 2.2 µs`) with zero errors/integrity errors. Full isolated pytest: **1,666 passed** initially with **8 version/worker-pin updates** (v17→v18 and adding `EventLoopLagMonitor` + M1b modules to S1 reachability), re-verified **117/117 passed** (`1,674` total tests, `0` failures). Key Playwright specs: **6/6 passed** (`redesign-safety` `55/55`, `home-header`, `l1-shell` `0` warnings, `paper-trading-workflow`, `emergency-sell-hold`, `redesign-perf` **`52/52`** uncontended with `#home` LCP **`1,304 ms`**; prior contended run alongside full pytest was `51/52`, `#home` LCP `2,676 ms`).

## Audit Findings Remediation (`fix/audit-findings`) · 27 December 2026

Remediated the 17-part read-only trading-logic extraction audit across 25 task commits on `fix/audit-findings` (from `perf/baseline` @ `6c7042a`; no push, merge, deploy, or live DB migration applied). Key highlights: pending paper order pre-trade guards & reservations (`A1`), investor gate expiry on manual BUY (`A2`), router-required cloud inference (`A3`), fail-closed corrupt shortlist settings (`A4`), post-news vote sealing & Critical Review clarification merge (`A5`), localhost guards on `PUT /api/preferences` & `POST /api/backtests` + settings audit trails + warning logs (`A6`), paid INR table isolation & legacy synthetic exclusion & truthful `split_key_routing` status (`A7`), `news_approvability` diagnostics (`B1a`), scalar `deterministic_metrics` allowlist (`B2a`), shortlist deterministic gate hints & queue aging & early no-data checks (`B3`/`B4`/`B6`), horizon cost-feasibility helper & opt-in prescreen (`B5`), offline look-ahead-safe shadow outcome labeler (`C1`), offline deterministic entry-rule `SIMULATION` backtest (`C2`), actual-notional order-flow costs (`C3`), reference indicators doc (`D1`), tick-size validation & conservative rounding (`D2`), unadjusted split-gap warnings (`D3`), shortlist hash checksum (`D4`), factor coverage renormalization (`D5`), nested `Engine.evidence()` support in `deterministic_five_review` (`D6`), cache bounds & citation fix & RSS conditional headers (`D7`), unified exchange focus sync (`D8`), UI contract alignment (`E1`), and legacy JS archival (`E2`). Live trading stays strictly locked (`REAL_ORDERS_PERMITTED=False`, `live_execution_enabled=False`). Verified isolated `pytest tests/`: **1,655 passed, 0 failed** (`423.90s`). Playwright E2E (`tests/e2e/run.mjs`): **31/40 passed** (including `redesign-safety` 55/55); 9 failures classified as legacy selectors, missing optional `axe-core` (`redesign-quality` `content=0` failed), `demo_seed.py:250` `DailyLossBlocked`, and `shortlist-workflow` row timeout. Full report: `C:\Users\PJ\nexus-audit\fix-report\FIX_REPORT.md`.

## Investor Analysis Stage 1 · 10 December 2026

Implemented on `feature/investor-analysis-stage1`. Deterministic earnings, ownership and filings analysis plus a mandatory investor gate: autonomous and rotation BUYs need a fresh gate PASS (matching candidate) at engine approval, `commit_paper_fill` and rotation approval; manual BUYs are blocked by any non-PASS latest verdict for the symbol or its ISIN on any venue. SELL, protective and cancel orders are never gated. A confirmed CRITICAL flag cannot be cleared by AI review, only by fresh data (user decision, 2026-12-10). Schema 15 adds `investor_gate_verdicts`. Live trading stays disabled. Full pytest suite 403 passed; Playwright `tests/terminal.e2e.mjs` passed at four viewports. Open: share-holdings response shape unverified against a live account; `source_retrieved_at` is evidence build time; five pre-existing endpoints lack `localhost_settings` and were left unchanged. [Details](docs/INVESTOR_ANALYSIS.md) · [Test report](TEST_REPORT.md)

## Critical fixes and six-workspace redesign · 7 December 2026

Phase A and Phase B are implemented and verified against an isolated backend. All 152 Python tests passed. Playwright passed 30 routes and the chart, paper, settings, analytics and recovery workflows. The six workspace defaults passed at 100% and 125% browser zoom across three desktop sizes with zero horizontal overflow. Port 8001 is awaiting handover from its manually launched older backend. The ledger is idle, shutdown readiness is verified and the configured read-only feed was reconnected. [Implementation, screenshots and rollback](docs/PHASE_AB_IMPLEMENTATION_REPORT.md)

## Dashboard evidence and scheduling fixes · 7 December 2026

The changes cover per-specialist evidence gating, closed-candle inputs, early news caching, trading shortlist scheduling, quote age classification, provider diagnostics and notification visibility. Real isolated Tata Power research completed all five specialists with local and cloud inference. A KAPSTON monitor-only run completed five local reviews and returned HOLD. After the operator approved ending the paper session, port 8001 was upgraded to schema 14 and restarted idle with a verified backup. Upstox reconnected and its successful test was saved. Production REST batches use 500 listings and WebSocket streaming keeps 300 equities. No production orders were placed. [48-item audit](docs/DASHBOARD_ISSUES_2026-12-07.md)

## Local-first model backup · 7 December 2026

LM Studio is serving Qwen2.5 3B on loopback. Port 8001 uses Free Only, automatic routing and six available profiles. The operator approved projected cloud fallback for independent research when no local route can handle the request. Paper entry retains its current local evidence requirements. Live readiness reported six eligible profiles and zero blocked specialists after the configuration was applied.

## AI Buddy company and holding follow-ups · 7 December 2026

Buddy resolves Tata Power from the official NSE/BSE instrument master. It defaults to NSE when both listings share the same ISIN and the user gave no venue. Holding statements use the conversation's resolved company, and the report calculates cost basis and unrealized P&L using the dated reference observation. The calculation stays in the conversation. Evidence links include the resolved symbol. Cached reports remain available when specialist inference cannot run. The updated build is running on port 8001.

## AI Buddy deployment repair · 6 December 2026

Port 8001 was serving updated frontend files from an older backend process. Buddy's API returned HTTP 404. The historical scan was paused at 5,036 observations and its SQLite backup was verified before switching to the current backend. Schema 13 opened with zero foreign-key errors. The scan resumed under its original identifier and deadline and subsequently reached 5,058 observations. Buddy now responds on port 8001. External evidence permissions stayed disabled.

## Ollama outage fallback · 6 December 2026

The router can fail over to another eligible free cloud profile for authorized evidence or an OpenAI-compatible local model for restricted evidence. An optional engine setting extends cloud fallback to projected News and Critical Review during independent research. The running workstation has external evidence processing disabled and an active research job. Its process and permissions were left in place. A synthetic prompt to the saved free Groq model returned valid JSON through the new router in an isolated database.

## Dynamic market discovery and AI Buddy · 6 December 2026

- **Market Scanner → Full-market discovery** shows separate catalog, policy coverage, observed quote freshness, streaming allocations and Upstox usage. During an open exchange session, the read-only scanner can run independently of paper-trading authorization.
- **NEXUS AI Buddy** opens a local research conversation. Ask for a company, select a listing or compare listings. Pick Automatic, Quick Answer, Smart Research or Deep Investigation. Existing research and public evidence can be reused. Smart and Deep use the existing researcher and five specialist routes. Order review remains in Portfolio & Orders.
- This build adds schema 13 tables for discovery and conversations through the existing migration and verified backup flow. Verification used temporary databases. The running workstation on port 8001 and its original database were left in place.
- The read-only workstation check reported 8,872 catalog listings, 6,149 ISIN groups, 300 equity subscriptions and four indexes. The separate historical run had 4,245 attempts and 4,145 successful observations for 4 December. The router reported zero eligible models and unreachable Ollama. Open-market coverage and complete real-model research remain unverified.

## Market intelligence performance

- Research commits warm feature rankings in batches and keeps deterministic scanning running while a broad-job specialist review is in flight. Cold loads are bounded by profile, trading pressure and the provider quota.
- Market Research has exchange report import, dated archive rankings, Live/Balanced/Deep profiles and throughput readings. Upstox shares its REST transport, deduplicates identical candle requests and tracks duplicate, out-of-order and missing streaming frames.
- The source uses additive SQLite schema 12. Production was left running its previous build. Market-hours behavior, real specialist inference, general corporate-action adjustments and automated exchange backfills remain acceptance gaps. [Audit and benchmarks](docs/MARKET_ENGINE_AUDIT.md)

## Sector heatmap data recovery

- The refresh now loads completed closes as well as sector labels. With saved Upstox credentials it works independently of an active trading session. Completed data remains dated and the selected tile shows the listings behind its calculation.
- The running backend needs a normal restart to serve this change. The targeted runtime regression remains deferred. [Sector service](backend/workstation_market.py)

## Paper capital rotation and journal integration

- Portfolio & Orders now accepts a per-rotation authorization for an eligible managed intraday position. The existing scanner considers the requested replacement, the specialist agents review it, and independent logic compares the cost-adjusted replacement against holding or retaining cash.
- The sale, confirmation and proceeds reservation use one transaction. Replacement validation happens outside the write transaction. The buy then commits against only those confirmed proceeds. Emergency stop, pause, expiry and protective exits can release the reservation. Startup reconciles the ledger before cancelling interrupted rotations.
- The journal now exports recorded reasons for newly rejected paper requests. Sector tiles expose coverage and can load missing labels from Upstox profiles. The chart can refresh permitted corporate actions. The ticket applies the authorized product’s fees with reserved cash accounted for.
- Code is in the workspace. Tests, application startup and the production schema 11 migration were deferred. The production ledger and DPAPI credentials were untouched. [Acceptance ledger](REQUIREMENTS_AUDIT.md) · [Verification record](TEST_REPORT.md)

## Workstation and paper controls · 6 December 2026

- Portfolio now includes date-filtered journal download, performance analysis and stress testing. The summary uses actual paper ledger charges. Sample gates apply to historical what-if analysis. The blotter displays sizing details for new autonomously sized fills.
- Investment Intelligence supports saved watchlists with venue-specific membership and notes. Market Scanner supports a heatmap from classified observations. Trading Terminal adds independent trend checks and chart markers for fills and verified corporate events.
- The production-mode manual buy ticket requires a successful checklist. The application rechecks the exact order and expires or consumes its approval transactionally. Independent protection and the live-execution switch remain in their existing paths.
- Schema 10 adds cache, watchlist, checklist and sizing records. System & Logs shows persistent cache reuse. All acceptance runs for this phase used temporary databases. The operator’s app, database and credentials were left as found.
- Historical sector and excursion coverage, automatic opportunity alerts, real five-agent strategy inference and an authorized open-market paper lifecycle still require work or verification. [Acceptance ledger](REQUIREMENTS_AUDIT.md) · [Test report](TEST_REPORT.md)

## India skills and immediate workstation fixes · 6 December 2026

- Saved the pinned MIT India source archive and installed all 11 project-local Claude commands as NEXUS integrations. The active commands use the existing Upstox-backed local workstation and paper ticket. [Installation and verification](docs/INDIA_SKILLS.md)
- Added Trading Session AI route readiness, per-job pipeline counters, a dedicated approved list on Command Centre, shared exchange-qualified labels and a setup score with missing-data reporting and opening-range context. Tested against isolated SQLite. The operator’s workstation was not restarted for this phase. [Tests](TEST_REPORT.md)

## Small-capital cost and execution phase · 6 December 2026

- New paper positions use a shared Indian cash-equity charge model. It also drives stop-risk sizing, the pre-AI target scenario, Backtest Laboratory and walk-forward studies. Risk & Controls can store a verified paper brokerage plan. Existing positions and fills retain their original terms. [Cost model](backend/cash_equity_costs.py) · [API guide](API_INTEGRATION_GUIDE.md#paper-cost-calculation)
- SQLite schema 8 persists product, position origin and session, order charge components, and observed opportunity prices by stage. The scheduled close now targets managed intraday positions from the authorized session. Delivery and prior positions remain governed by their recorded protections. [Ledger](backend/core.py) · [Recovery](RECOVERY_GUIDE.md)
- Historical replay on eight complete Upstox dates, across three stocks and two capital levels, found that cash finished ahead of both simulated strategies. The sample does not establish a durable edge. [Results](TEST_REPORT.md)
- Genuine market-hours paper and evidence-bearing five-agent inference remain unverified. Transaction-safe portfolio rotation, capital sleeves and reservations, complete settlement and partial-fill modeling, and broader validation are tracked in the requirements audit. [Acceptance ledger](REQUIREMENTS_AUDIT.md#small-capital-and-agent-safeguard-extension--6-december-2026)

## Master specification · First safety and research phase · 6 December 2026

- Implemented a persistent research queue with independent focused and broad execution slots. One ticker can run while a full-market scan continues. The Activity Centre reports provider dispatch, usable responses, validated votes and research outcomes separately. Restart retains completed findings and the deadlines of queued jobs. [Research and recovery](RECOVERY_GUIDE.md)
- The existing Analytics credential returned real Sunday market data. The tested focused INFY job loaded the previous session’s evidence, recorded zero valid reviews and ended `FAILED` with an explicit model eligibility reason. The configured router had no profiles, cloud market evidence was disabled, and Ollama was disabled and unreachable. A simulated local transport independently verified all five reviews through the production validation path. [Test report](TEST_REPORT.md)
- My Holdings separates recorded investments from broker snapshots and the paper ledger. Manual entry, CSV import and investment notes are local. Real account synchronization awaits a broker-registered static IP. Its absence appears as an access state. Paper inventory cannot be created by importing actual or manually recorded holdings. [Account access](API_INTEGRATION_GUIDE.md#my-holdings-and-account-reads)
- Manual paper buys and sales require explicit session permissions. Managed paper entries use deterministic sizing and reserve available capital and stop risk in the same transaction as the fill. Protection can still run when discretionary orders are paused. [Agent configuration](AGENT_CONFIGURATION_GUIDE.md)
- Production at `127.0.0.1:8001` is running schema 7 with Upstox connected. Trading was idle at verification, with zero positions or unresolved execution intents. Full automated-market acceptance, stock-specific permissions, multi-strategy capital reservations and the later master specification phases are open. [Requirements audit](REQUIREMENTS_AUDIT.md)

## Critical workstation repair

- Ctrl+K now separates official catalog results from workspace destinations. Selecting an eligible instrument outside the subscription list opens its chart, timestamped Upstox quote, available financials and stored research.
- Command Centre and Market Scanner rank data from persisted market discovery and historical screening. They display actual coverage, a separate subscription count, incomplete evidence and completed AI research separately. A shorter scan for the same completed trading date cannot replace a broader snapshot. Technical ranks confer no order authorization.
- Investment Intelligence remains a separate route. The live browser check covers navigation, direct access, reload and browser history. Watchlist construction, thesis tracking and validated multibagger strategies remain pending features.
- The existing research run continued from its SQLite checkpoint after the updated Windows backend restarted. The verified backup is `data/backups/nexus-20261206T034449-11096d6e.sqlite`. [Verification details](TEST_REPORT.md)

## Independent research and Investment Intelligence · 6 December 2026

- **Market Research** runs independently of the trading session. **Start research** is available alongside **Start trading session**. Pause, resume and stop use a separate deadline and budget. Completed findings, provider usage, the watchlist and progress survive backend restart. An interrupted run can be resumed explicitly while its original authorization window remains valid.
- Sunday INFY research completed with 69 verified candles ending Friday, 4 December. A separate full-market smoke test loaded 8,872 eligible NSE/BSE instruments and screened 23 before it was stopped. Historical references stay timestamped and the Sunday order attempt returned HTTP 409 with an empty isolated paper ledger.
- **Investment Intelligence** loads annual/quarterly company results and Upstox IPO records by stage and segment. Real INFY data returned four annual and four quarterly periods. The background discovery pass found 99 distinct issues, including 60 listed issues across its configured two-page budget. Issue details linked to available prospectuses. The scenario calculator covers six horizons and explicit 2×, 3×, 5× and 10× thresholds. [Upstox company fundamentals](https://upstox.com/developer/api-documentation/announcements/company-fundamentals-api/) [Upstox IPO reference](https://upstox.com/developer/api-documentation/get-ipos/)
- The shared Upstox REST budget reserves capacity for connection recovery and final paper-entry validation. Completed-session feature snapshots are keyed by exchange instrument, session date and calculation. SQLite schema 5 adds those snapshots while retaining the paper ledger, account, credentials and recovery model. A repeat INFY run reused the feature calculation and returned the same reference and price. [Upstox REST limits](https://upstox.com/developer/api-documentation/rate-limiting/)
- Gemini, Groq and OpenRouter each returned the expected structured response through a free model. The diagnostic used a fixed input with no market or account data. Actual paid inference and live Ollama remain unverified. [Test evidence](TEST_REPORT.md)
- Historical investment and IPO validation still requires adjusted prices, actual filing dates, and verified winner/failure cohorts. Prospectus extraction, category-level IPO subscriptions, thesis monitoring, capital reservation, UDiFF ingestion and an actual open-market paper lifecycle remain outstanding. [Detailed requirement audit](REQUIREMENTS_AUDIT.md)

## V2.2 · Live AI Activity, market discovery and shadow validation

- **Live AI Activity** shows persisted scanner, analyst, provider, risk and paper execution events. It includes grouped notifications, unread state, a compact monitoring window, fill decisions and downloadable session reports.
- The market-discovery worker rotates through both official equity catalogs while a session is active. The verified catalog contained 8,872 unique discovery keys after applying the suspension list and series rules. REST observations support screening during stream interruption. Paper execution still needs a fresh streaming price and current independent market checks.
- **Backtest laboratory** supports chronological shadow walk-forward comparisons and configurable acceptance thresholds. The active paper strategy keeps its existing authorization path.
- Schema migrations are additive. The pre-change database backup was verified in an isolated restoration. Current market-hours paper validation and interactive Windows alert presentation remain open.

[Verification](TEST_REPORT.md) · [Requirements audit](REQUIREMENTS_AUDIT.md) · [Recovery and configuration](RECOVERY_GUIDE.md)

## 0.6.0 · Model routing, historical data and on-demand sessions

- The installed workstation runs at `http://127.0.0.1:8001`. **Trading session** provides explicit authorization, duration controls, a default 10-minute wind-down, restart recovery and verified shutdown backup. Prior fills, paper capital and same-day risk history persist across sessions.
- **AI integrations** supports independent provider settings, model registration, per-agent preferences, bounded failover and local quota controls. Free-only is the default. An incomplete set of validated reviews blocks AI-dependent entries. The read-only Groq model catalog worked using the existing credential. Gemini was tested with a mock provider and actual Windows DPAPI. Ollama was unavailable on the computer.
- **Command centre** and **Trading terminal** show authenticated historical candles when today has no data. Historical ranges, date controls and deterministic indicators use actual bars. Paper order prices still require live data.
- **Memory & recovery** provides FTS agent notes, SQLite backup and isolated restoration. **AI usage** shows persisted token and estimated spend aggregates. Windows deployment scripts are supplied. Logon registration, sustained operation, provider inference and a complete market-hours paper session remain local acceptance checks.

[Requirements audit](REQUIREMENTS_AUDIT.md) · [Verification](TEST_REPORT.md) · [Session and recovery guide](RECOVERY_GUIDE.md) · [Agent configuration](AGENT_CONFIGURATION_GUIDE.md)

## 0.4.0 · Corporate intelligence desk

- Running workers collect permitted official feeds into a SQLite evidence ledger. On the first workstation pass, PIB and the Federal Reserve each produced 20 records and World Bank indicators produced 10 annual observations. Upstox-dependent sources reported waiting for data.
- The dashboard offers dedicated trackers, a publication timeline, ranked material events, evidence correlation, source health and compliance review. New automated entries are independently blocked for held issuers. Suspect content is not retained.
- Configurable completed-bar and corporate-data signals feed the existing agents when eligible. Additional intelligence-triggered AI reviews are zero by default. Research triggers are opt-in and never directly authorize a trade.
- Direct licensed Indian exchange and specialist datasets are open work. Operator-attested links serve human research only. SEC live collection and Upstox-authenticated evidence collection remain unverified.

[Corporate intelligence guide](docs/CORPORATE_INTELLIGENCE.md) · [Requirements audit](REQUIREMENTS_AUDIT.md) · [Verification](TEST_REPORT.md)

## 0.3.0 · Upstox and autonomous paper engine

- Upstox is the primary market-data path. Windows DPAPI protects the credential, the V3 market feed and official GET dataset routes are implemented, and the instrument master determines the exchange universe. A disconnected feed supplies no fixture marks.
- The background engine supports monitor-only and autonomous paper modes. Five configured model reviews, strict unanimity and an independent transaction gate control paper entry. Managed stop/target exits run independently of new-entry pause. Broker live execution and sandbox are disabled.
- AI integration settings support seven providers, secure key handling, model discovery, model overrides, usage and token budgets. External provider credentials and authenticated Upstox sockets require local acceptance testing.
- A Windows logon registration script is provided and has not registered any task. Durable candidate queues, advanced risk checkpoints, wider production strategy design, prompt versioning, per-role budget/tools, provider failover, scheduled backups and notifications remain open.

The table below records the prior 0.2 workstation phase. See [API integrations](API_INTEGRATION_GUIDE.md), [agent configuration](AGENT_CONFIGURATION_GUIDE.md) and the [test report](TEST_REPORT.md) for current behavior and evidence.

## 0.2.0 · workstation baseline

The workstation runs at http://127.0.0.1:8001 in PAPER mode. Existing paper state and decisions were retained. A temporary source/database checkpoint was taken before the 0.2 rebuild.

| Phase | Delivered | Open work |
| --- | --- | --- |
| Baseline and source review | Section, settings and checkpoint audit. Pinned source and license review for a subset of the referenced repositories. | Remaining source and upstream visual review. |
| Shell and trading workspace | Custom dark/light terminal, nine working views, keyboard search, interactive chart, five-symbol scanner and blotter. | Docking, multi-chart layouts, workspace presets, virtualized market-wide scanner and advanced indicators. |
| Configuration | Schema-backed appearance, chart defaults and scanner settings with SQLite persistence, revisions, rollback, and JSON import/export. | Provider, risk, security, scheduling, backup and other settings categories. |
| Data and intelligence | Explicit simulated data, WebSocket account updates, background shortlisting, parallel deterministic reports and strict five-vote approval. | Read-only Upstox, authenticated data, provider-backed analysts, genuine evidence and clarification. |
| Paper execution and risk | Manual simulated buy/sell, fees, transactional risk checks, request idempotency and audited pause. | Autonomous order routing to the paper ledger, working-order lifecycle, all 15 entry checks and protective exits. |
| Research | SMA and buy-and-hold lab, CSV input, next-bar fills, costs, equity and drawdown. | Walk-forward, holdouts, saved research runs, tournaments and performance attribution. |
| Validation | Eleven passing Python tests, passing Playwright/Edge workflows including process restart, and reviewed desktop/mobile captures. | Failure injection, provider backoff/disconnect, resource profiling, accessibility and broader release coverage. |

Missing news or fundamental evidence still blocks an autonomous entry. Live execution is disabled.

[Requirements audit](REQUIREMENTS_AUDIT.md) · [Implementation plan](IMPLEMENTATION_PLAN.md) · [Test report](TEST_REPORT.md) · [Changelog](CHANGELOG.md)
