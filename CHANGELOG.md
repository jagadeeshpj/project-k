# Changelog

## Investor Analysis Stage 1 · 10 December 2026

- Added deterministic investor analysis (`backend/investor_analysis.py`): same-quarter YoY earnings, trailing-twelve-month totals, promoter/FII/DII/mutual-fund ownership trends, tagged news and filings, and red flags, using data already fetched from Upstox. Rules and methods adapted from trader-skill (MIT); see `THIRD_PARTY_NOTICES`.
- Added mandatory investor gate (`backend/investor_gate.py`): FRESH/STALE/MISSING data state, PASS/HOLD/INSUFFICIENT_DATA verdicts, validated `flag_reviews`, and schema 15 table `investor_gate_verdicts`. Stale threshold defaults to 135 days (30 to 365).
- Added `GET /api/investor-analysis/{symbol}` and `GET`/`PUT /api/investor-gate/settings` (localhost only) and the Investor analysis card.
- Enforced the gate at engine approval, `commit_paper_fill` (before `RiskEngine`) and rotation `approval()`. SELL, protective and cancel orders are never gated; manual BUY is blocked by a non-PASS latest verdict for the symbol or the same ISIN. Live trading stays disabled.
- A confirmed CRITICAL flag cannot be cleared by AI review, only by fresh data (decision of 2026-12-10). Fail-closed handling of stale or unknown age, malformed flags, case-varied severity and PASS with non-FRESH data. Strict negation, full-title scan, and an allowlisted cloud projection with no headline text.
- Limits: Upstox gives no filing publication timestamps; Stage 3 sources are absent; live share-holdings shape verified only against a stub; `source_retrieved_at` is evidence build time; more than 6 flags gives a conservative HOLD. Pre-existing endpoints without `localhost_settings` (emergency-stop, PUT preferences, backtests, upstox instruments, WS stream) are unchanged.

## Critical fixes and six-workspace redesign · 7 December 2026

- Restored Performance & Stress, accessible workspace tabs, deep links and history. Added a dedicated Notifications tab.
- Separated exchange hours from quote freshness and source, and excluded freshly retrieved illiquid prices from executable coverage.
- Kept market-data intake within shared quotas and CPU/RAM bounds, isolated specialist retry budgets, and exposed shortlist decisions and latency evidence.
- Added observed book pricing and a priority-quote fallback to independent paper protection. Session cutoffs use existing authorization controls.
- Consolidated Overview and the six-workspace shell with shared polling, instrument selection, collapsible navigation and on-demand activity details.

## Dashboard evidence, scheduling and monitoring fixes

- Run eligible specialists independently of unrelated missing evidence and record precise candidate outcomes.
- Separate shortlist scheduling from a slow review, make the daily cap visible, and share cached published financial data across research modes.
- Report attempted listing coverage, quote freshness, discarded ticks, model dispatches, valid votes and important unread activity separately.
- Persist successful Upstox connection checks and add schema 14 for recorded trading-session AI dispatches.

## Local-first model backup

- Added a scoped Free Only fallback for independent research and AI Buddy when local models fail, using a reduced evidence projection.
- Added provider-compatible response schemas for local LM Studio inference and supported Groq GPT-OSS profiles. Compatible loopback requests share the local concurrency gate.

## Ollama outage fallback

- Eligible free cloud routes now use their actual projected payload size and retain time to run after a preferred provider stalls. A loopback OpenAI-compatible model can handle locally restricted evidence.
- Added an optional projection-only cloud setting for independent News and Critical Review. The existing paper entry requirements and evidence permissions are preserved.

## Dynamic NSE/BSE discovery and AI Buddy

- Added schema 13 for durable catalog coverage, independent discovery checkpoints, persistent conversations and research alerts.
- Replaced the static streaming preference with bounded priority allocation, evidence-led promotion and a rotating discovery allocation. Added search pagination and instrument picking to market workflows.
- Added the AI Buddy workspace with local conversation history, explicit quote provenance, compound growth scenarios, report export and review links. Smart and Deep reuse the current research queue and authorized AI Router.

## High-performance market intelligence

- Added batched warm screening, provider-paced cold screening, concurrent broad-job reviews, targeted research scope and short-lived exact-evidence reuse.
- Added cash-equity UDiFF imports, dated archive rankings and additive schema 12. Added native Windows memory sampling and research workload profiles.
- Added pooled Upstox reads, in-flight candle deduplication, WebSocket frame gap detection and streaming quality counters.

## Offline-session sector heatmap

- Sector refresh now loads verified sector labels and dated completed-session quotes independently of the trading session. The scanner shows the selected sector’s observed listings under the tiles.

## Paper capital rotation and reporting

- Added explicit authorization and a two-phase reservation and replacement workflow in Portfolio & Orders. The existing scanner, analyst consensus, paper ledger and protective exits participate in the workflow.
- Added schema 11 records for rotations and rejected paper intents. An existing ledger is backed up through the verified SQLite backup service before migration.
- Added reserved and available paper cash to Risk & Controls, rejection reasons to journal exports, profile classification refresh and corporate-action refresh. The checklist and estimate use the authorized intraday or delivery fee treatment.

## 6 December 2026 · Workstation and paper controls

- Added named watchlists, a sector heatmap and filter, three-timeframe trend review and chart marker controls.
- Added CSV/JSON fill journal, Portfolio performance and stress scenarios, and a persisted risk-sizing breakdown.
- Added a server-enforced manual buy checklist with expiring single-use approvals and transactionally recorded protection levels.
- Added SQLite schema 10 for completed candle range caching, metadata and reuse counters, watchlists, checklist approvals and sizing details.

## 6 December 2026 · India Day Trader integration

- Added eleven project-local Claude skills and the pinned original MIT archive.
- Added AI route readiness and per-job counters, a separate approved opportunity widget, and standard NSE/BSE labels.
- Added a setup score and opening-range review to the existing scanner and chart. Schema 9 adds a table for verified sector labels.

## 6 December 2026 · Cash-equity costs and execution measurements

- Added paper brokerage settings, shared charge estimates and per-order fee records. New paper position terms preserve product, origin and session ownership.
- Added paid-cost and stop-risk checks during sizing, plus a pre-AI target scenario that can decline uneconomic paper candidates.
- Added observed stage price and timing in Live AI Activity, gross/net paper performance and cost-aware opening-window replays in the existing Backtest Laboratory.
- Restricted automated wind-down to intraday positions authorized by that session. Added SQLite schema 8 tables and verified a pre-change backup.

## 6 December 2026 · Research queue, holdings and paper controls

- Added concurrent focused and broad research, persistent queue state, per-job controls and explicit inference outcome counts and eligibility diagnostics.
- Added My Holdings with local entry, CSV import, focused research and read-only account views gated by Upstox static-IP setup.
- Required separate manual buy and sell authorization in production paper sessions. Added transactional stop-based sizing for autonomous entries and retained independent managed-position protection.
- Added SQLite migrations 6 and 7 and isolated Python test bootstrap from the operator’s database and Windows secret directory.

## 6 December 2026 · Workstation fixes

- Rewired Ctrl+K to official instrument discovery and separated stock results from workspace navigation.
- Reconnected Command Centre and Market Scanner to the persisted scan and AI review records. Removed clipped streaming ranks and recomputed historical presentation on observed metrics.
- Linked off-subscription results to the correct venue chart, last observed quote, financials and research. Added route and browser asset revalidation checks.

## 6 December 2026 · Independent research and Investment Intelligence

- Added separately controlled research sessions, venue-specific historical screening, provisional watchlists and reopening checks with no order submission path.
- Added a global official catalog search and 2D, 7D, YTD and 3Y historical chart ranges.
- Added listed-company financials, read-only IPO discovery with configurable background refresh and deduplicated stage alerts, and earnings/valuation scenarios to Investment Intelligence.
- Introduced shared rolling Upstox REST limits, reserved critical read capacity and SQLite feature-cache fingerprints. Kept paper ledger durability at synchronous FULL.

## 2.2.0 — Live AI Activity and market-wide discovery

- Added durable activity events, reconnect cursors, real analyst status, read controls, native desktop alert worker and compact monitor.
- Added full-catalog NSE/BSE quote discovery, prioritized WebSocket rotation, rate-limit cooldowns, measured coverage and independent pre-fill market revalidation.
- Added opportunity records, evidence redaction for authorized cloud processing, paper decision cards, CSV/JSON session reports, and chronological shadow strategy validation.
- Added verified additive SQLite migrations. Existing paper ledger and Windows DPAPI credentials were preserved.

## 0.6.0 — AI Router and historical charts

- Added protected provider settings with blank-value defaults, clean validation, model discovery and model-specific routing profiles.
- Added free-only policy, authorized paid modes, quota and cooldown tracking, structured-model failover, a routing dashboard and local Ollama diagnostics.
- Added closed-market candle fallback, historical presets and custom dates, segmented and cached Upstox retrieval, and EMA, RSI, MACD and VWAP studies.

## 0.5.0 — on-demand sessions and recovery

- Added explicit paper session authorization, same-day loss controls, countdown, wind-down and shutdown readiness.
- Added a durable research queue, role-separated session memory, token reservations, and integer-paise paper accounting.
- Added per-ledger locking, SQLite integrity checks, verified online backup, isolated restoration, Windows deployment scripts and operations screens.

## 0.3.0 — Upstox and autonomous paper workflow

- Made Upstox the primary read-only pricing source. Added DPAPI credentials, V3 LTPC, official instrument discovery, data query panels, and session and freshness controls.
- Added historical playback and Upstox-sourced backtests. Disconnection leaves prices and position marks unavailable.
- Added encrypted AI provider settings, budgeted model calls, concurrent evidence-based reviews, fail-closed consensus, autonomous paper orders and independent protection.
- Added an operations workspace and Windows logon registration script. Broker execution remains disabled.

## 0.2.0 — paper workstation rebuild

- Preserved the source specs and existing SQLite data. Created the baseline audit, implementation plan and research ledger.
- Replaced the inline prototype with the NEXUS PRO terminal shell, custom design tokens, responsive navigation, keyboard search, scanner, blotter, ticket and operations workspaces.
- Added locally served Lightweight Charts with four chart styles, four simulator timeframes, volume, SMA, crosshair, zoom and fit.
- Added durable configuration, settings revisions, prior-value rollback and JSON transfer.
- Normalized opportunity scoring, added scheduled reviews and replaced majority approval with mandatory five-agent approval. Missing verified evidence is surfaced in the actual stored reviews.
- Made paper fill pricing server-authoritative. Added transactional validation, cash, position and audit updates and idempotent order requests.
- Added a separate chronological backtest lab with CSV input, buy-and-hold comparison, slippage and fees.
- Fixed clipped navigation headings, mobile overflow and out-of-order fill confirmation. Ran Python and browser tests and captured the supported viewports.
