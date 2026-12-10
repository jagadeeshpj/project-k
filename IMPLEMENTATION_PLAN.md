# Implementation plan

## Critical fixes and six-workspace redesign · 7 December 2026

1. **Verified** · Check idle session and ledger, verify source and database rollback copies, and review staged backend code against the approved scope.
2. **Verified in fixtures and browser** · Complete P0 tasks 1, 2, 4, 6, 8 and 9. Restore the missing route and verify labels, keyboard focus, aliases, browser history and independent sidebar scrolling before structural work.
3. **Verified against isolated backend** · Consolidate shell navigation, status, polling and disclosures inside the six workspaces. Run Python, Playwright, Chrome DevTools, screenshot and performance checks.
4. **Pending handover** · Replace the manually managed port 8001 listener, then verify schema, paper status, credentials, market feed and browser health. The [implementation report](docs/PHASE_AB_IMPLEMENTATION_REPORT.md) contains the evidence and rollback sequence.

## Dashboard remediation · 7 December 2026

1. Verify market-data shapes, recorded decisions, model routes and shortlist limits against the reported incident.
2. Keep partial research useful while requiring all specialist approvals and independent risk. Separate data intake, shortlist admission and inference.
3. Record attempts, quote age, model dispatches and review outcomes separately. Verify the datastore migration, production restart, and isolated browser and paper lifecycle regressions.
4. Keep live market evidence separate from controlled tests. Reconcile any remaining coverage, expiry metadata and strategy validation gaps in the issue review.

## Dynamic discovery and conversational research acceptance

1. **Implemented** · Separate official NSE/BSE identity, persisted discovery coverage, stream allocation and order eligibility. Keep deterministic discovery independent of model availability.
2. **Implemented** · Integrate local Buddy conversations, the existing evidence stores and smart/deep research queue. Exercise restart, delayed and missing data, ambiguous listings, forecasts using stated assumptions, and paper order isolation.
3. **Pending market access and timing** · Measure authenticated coverage, temporary WebSocket promotions and demotions, provider throttling and live quote freshness during a regular exchange session. Record start and end timestamps and label observed versus attempted coverage.
4. **Pending eligible inference** · Validate Free Only specialist routing and full reports with an available authorized model. Keep deterministic coverage active throughout a provider outage.
5. **Pending feature work** · Add a verified point-in-time market-capitalization source, richer valuation and forensic evidence, portfolio correlation and scenario analysis, and thesis/valuation alert rules.

## Market intelligence performance acceptance

1. Delivered the isolated baseline, warm batch screening and existing-lane concurrency. The warm 8,872-instrument target passed in the synthetic benchmark.
2. Delivered bounded exchange reports, daily archive continuity screening and dashboard coverage. Automated licensed archive backfill and validated corporate action adjustments need separate evidence before they can extend those inputs.
3. Delivered selective non-execution research, review fingerprints, feed quality telemetry and research workload profiles. Verify real eligible models and market-hours feed recovery under observed load before accepting the remaining latency targets.
4. Continue to require independent price, authorization, compliance and risk approval for all existing paper entry paths. Validate actual normal-market operation separately.

## Capital rotation acceptance

The paper service and Portfolio controls are implemented. Runtime acceptance was deferred. Verify migration from an isolated copy and confirm that the automatic backup precedes the schema change. Then exercise two competing reservations, protective preemption, phase expiry, a partial-position exit, restart after confirmed sale and stale authorization under the existing regression suite. Treat genuine market-hours evidence and multi-fill modeling as separate acceptance items.

## Workstation delivery and remaining acceptance · 6 December 2026

| Order | Implementation | Measurable acceptance |
| --- | --- | --- |
| Delivered | Wire the portfolio reporting, persistent cache, watchlists, trend and marker controls into the current workspaces. Record the checklist and risk sizing in the existing ledger. | Verify instrument identity and partial-sale charges, replay a request without a second fill, reject a changed or expired checklist, persist protection and verify isolated migration. Inspect desktop Portfolio and mobile Investment Intelligence in Edge. |
| P0 | Add transactional reservation and capital rotation lifecycle to the existing ledger. Any replacement depends on verified proceeds and a fresh session and risk check. | Exercise contention, protective exits, partial proceeds, process termination at every lifecycle stage and idempotent reconciliation in temporary SQLite. |
| P1 | Fill in historical sector and corporate event evidence and extend performance analytics with observed excursions. | Publish provenance, coverage, timestamp bounds and sample sizes. Display unknown values when there is no qualifying observation. |
| P1 | Implement setup alert qualification and delivery once the cost-aware target can meet the required net reward-to-risk threshold. | Confirm persisted deduplication, session cap, expiry, pause/restart and zero order side effects under stale or incomplete evidence. |
| P1 | Verify configured models, authenticated market coverage and open-market paper behavior. | Record model transport and five usable responses independently. Replay entry, protection and reconciliation using explicitly authorized open-market paper settings. |

## Small-capital and agent safeguards · 6 December 2026

1. Verify broker tariffs and build a shared paise cost calculation. Completed for the documented cash-equity products and supported exchange classes. Verify dated schedules, authenticated broker estimates, DP, broker-plan persistence, the legacy comparison and the opening-window replay. [Test report](TEST_REPORT.md)
2. Complete settlement and the existing paper execution path. Add persistent partial order accounting and contract-note rounding, plus verified BSE rate discovery for additional scrip groups. Validate nonnegative cash, complete fee reconciliation and failed attempts during stale quotes.
3. Add the authoritative reservation and versioned rotation transaction service. Prove that an exit releases only confirmed eligible cash, a protective fill can supersede an exit intent, and a restarted process cannot execute a duplicate replacement. Link immutable portfolio horizon to capital sleeves before enabling rotation.
4. Expand point-in-time research experiments with independent validation and measured failure rates. Compare chronological held-out sessions against cash and strategy benchmarks. Gate any new trade behavior behind explicit promotion approval and existing independent protections.

## Master specification implementation order · 6 December 2026

| Phase | Status and dependency | Measurable acceptance |
| --- | --- | --- |
| P0 · Research reliability | Two-lane scheduler, accurate counters and router diagnostics implemented. Five real specialist responses require a compatible authorized local model or a separately authorized source-sharing policy that satisfies each specialist. | Independent focused and broad runs, durable queue/cancel/restart, zero false successes, five validated responses from actual configured models against permitted market evidence. |
| P0 · Portfolio and paper safety | My Holdings, separate account read projection, manual paper opt-in, position protection and transactional sizing implemented. Live account data requires broker-approved static-IP access. | Reconcile authenticated account rows or imported records with the independent paper ledger. Test permission precedence, all reservation categories, quote rejection, entry/protection, reporting and restart. |
| P1 · Market data and performance | Continue once P0 authorization and data constraints are established. | Ingest a permitted exchange sample with integrity checks, persist raw and adjusted histories with identifiers and dates, and measure identical cold/warm scans with published coverage and protection latency. |
| P2 and P3 · Operating controls and investment research | Depends on data provenance and capital rules. | Validate automatic market lifecycle, strategy-specific permissions, investment thesis updates, point-in-time fundamental screens, and IPO prospectus and application workflows. |
| P4 and P5 · Workstation and advanced quantitative tools | Expand the single browser workstation after the data, lifecycle and accounting contracts hold. | Verify workspace persistence, charts, watchlists, analytics, alert behavior and responsive operation against the [master specification](docs/MASTER_SPECIFICATION_1206.md). |

## V2.1 and V2.2

| Phase | Delivered | Next acceptance check |
| --- | --- | --- |
| Database and feed | Online backup, isolated restore, additive migration, authenticated historical and full quote reads | Validate normal open-market connection and holiday transitions across both venues. |
| Market discovery | Bounded REST scanning, actual coverage, filters, relative ranking, subscription rotation, circuits and pricing checks | Exercise a complete open-market cycle and quantify stale or unavailable quotes by venue. |
| Routing and opportunity lifecycle | Cloud evidence projection, local-only treatment of restricted analysis, dated expiry, independent in-transaction validation | Verify account eligibility and a fully authenticated five-analyst paper position cycle. |
| Research and operations | Shadow validation, live activity, native alerts, decision cards, session exports and compact monitor | Verify desktop rendering of native notifications and market-hours reporting. Build point-in-time strategy datasets before promotion. |

## On-demand sessions and model routing

| Priority | Delivered | Next measured check |
| --- | --- | --- |
| P0 | Session authorization, independent protection, integer-paise ledger and transactional entry window | Verify real open-market start and an orderly wind-down with a separately authorized paper session. |
| P0 | Protected provider configuration, free-only routing, model validation and bounded failover | Validate eligible Gemini and Groq inference inside verified free accounts. Check Ollama with a model sized for measured RAM. |
| P1 | Historical candle retrieval, range selection, indicator rendering and local cache | Validate open-market intraday refresh and wider instrument coverage. |
| P1 | Durable queue, memory, verified SQLite backups and Windows scripts | Test an interrupted scheduled backend and a Windows logon using a separately verified test ledger. |

## 0.3.0 · Market data and autonomous engine

| Priority | Delivered slice | Next acceptance check |
| --- | --- | --- |
| P0 | Analytics Token DPAPI vault, official GET dataset allowlist, public instrument masters, V3 transport and decoding | Save the real token locally, test REST, then observe fresh V3 ticks in a normal session. |
| P0 | Paper risk boundary, transactional stop/target persistence, no prices while disconnected | Verify a complete actual-data paper cycle over multiple sessions and close the remaining entry checkpoints. |
| P1 | Seven AI transports, model discovery, scoped inputs, strict structured review and bounded clarification | Run each selected provider with its real model and verify usage, latency, fallback and per-role configuration. |
| P1 | Persistent configuration, background scans, activity and protection | Exercise recovery across host restarts and market holidays, add durable jobs, backups, reconciliation and notifications. |

## Original phases

| Phase | Dependencies | Deliverable and acceptance check |
| --- | --- | --- |
| 1 · Baseline and research | Specification and workspace access | Preserve files and database, map each numbered requirement, inspect source and license at pinned revisions. |
| 2 · Terminal shell | Phase 1 | One workstation with linked navigation, instrument selection, density and theme, connection state and working keyboard search. Check desktop screenshots at all three required sizes. |
| 3 · Trading workspace | Phase 2 | Candles, OHLC, line and volume, crosshair, supported intervals, watchlist, search and sort. Switch instruments and exercise chart controls in a browser. |
| 4 · Configuration | Phase 2 | Typed server schema, atomic saves, rollback and audited changes. Confirm appearance and scanner changes survive reload and process restart. |
| 5 · Data | Phases 3–4 | Explicitly labelled simulation, then read-only broker adapter with credentials and entitlement. Verify stale/unavailable states without silently substituting fixtures. |
| 6 · Intelligence | Phases 4–5 | Five independently evaluated roles, unanimous gate, searchable review records and verified provider evidence. Test missing evidence, rejection and timeout. |
| 7 · Automation and risk | Phases 5–6 | Browser-independent scanning, paper-only execution, protective exits, duplicate suppression and risk checkpoints. Test lifecycle and restart against isolated data. |
| 8 · Research and analytics | Phases 5–7 | Historical strategy comparison with next-bar fills, costs and reproducible run metadata. Reconcile portfolio totals against fills. |
| 9 · Secondary workflows | Phases 4–8 | Operational monitoring, provider settings, recovery, notifications and additional research modules. Verify each supported workflow end to end. |
| 10 · Release validation | All phases | Unit, integration, browser, recovery and performance checks; reconcile this plan and the audit with test evidence. Live execution requires a separate release decision. |
## Independent research and investment dependencies

1. Independent research and authenticated historical baseline. Acceptance is a completed weekend research run with persisted evidence and zero resulting orders, an explicit holiday test, and reopening checks isolated from execution. Delivered and verified for the scenarios recorded in `TEST_REPORT.md`.
2. Shared financial data and read-only IPO discovery. Acceptance is official authenticated balance sheet, cash-flow and income records, explicit handling for absent fields, timestamped IPO records and documented prospectus links. Delivered for the measured endpoints. Next acceptance adds authorized announcement archives, actual filing dates and revision-aware, issuer-wide coverage.
3. Performance and verified history. Acceptance is cache reuse under the same universe and date range, separate cold/warm measurements, corporate-action-adjusted series with delisted comparators, auditable UDiFF ingestion and safe restart with deduplicated leases. Shared limits and feature reuse delivered. Full coverage and performance comparison are outstanding.
4. Validated investment strategies and IPO analysis. Depends on verified point-in-time financials, data rights for explicit sources, corporate-action history and accepted extracted prospectus claims. Acceptance requires chronological untouched holdouts, both winners and failures, issuer-level and strategy-level coverage, and captured downside/cost metrics before any promotion.
5. Investment portfolio operations and final integration. Depends on verified historical analysis, comparable paper-ledger allocations, restart-safe reservations and permission to exercise applicable official account APIs. Acceptance includes duplicate prevention, explicit holds, thesis history, and a full authorized open-market paper session.

