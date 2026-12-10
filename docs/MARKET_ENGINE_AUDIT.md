# Market intelligence engine implementation audit

This audit covers the 23-section performance specification. The production process and its existing database were inspected through read-only endpoints. Implementation, schema changes and order tests used isolated SQLite databases.

## Bottlenecks and baseline

- Historical screening checked the feature cache, ranked and committed one instrument per iteration. The scheduler also polled at half-second intervals between steps. The in-process warm fixture measured 8.486 seconds for 300 instruments before scheduler polling. The 60-instrument, 93-second run in the request was an earlier observation.
- Two persisted research lanes existed. A broad lane awaited its own specialist review before resuming screening. Candle requests used a shared quota gate, while each REST request opened its own transport.
- The WebSocket already rejected backwards trade timestamps. Identical observations still advanced the tick counter, and there was no cash-session silence monitor. An after-hours subscription could correctly be connected while its last trade was stale.
- At 21:40 IST on 6 December 2026, production reported 8,872 eligible catalog listings and 300 equity subscriptions. Exchanges were subsequently reported closed. Route readiness showed five registered models, zero eligible routes, local inference unavailable, and cloud market-evidence processing disabled. Provider configuration was preserved.

## Requirement trace

| Section | Status | Evidence and remaining work |
| --- | --- | --- |
| 1–2 Environment, audit and baseline | COMPLETE | Existing Windows/FastAPI/SQLite architecture retained, production data untouched, and isolated baseline measured. |
| 3 Concurrent engines | PARTIAL | Existing live scanner, position protection, corporate ingestion, broad/focused research and replay stay in one app. Broad research can screen while its analyst is in flight. Specialized features still share the existing workers. |
| 4 Data tiers | PARTIAL | Hot quote and candle caches, WAL-backed indexed storage, batched committed screening and raw archive tables are used. The measured workload met its warm target with SQLite. No external analytical store was added. |
| 5 Bulk history | PARTIAL | Reports are imported in a transaction with a content hash and checked OHLC, volume, date and exchange/ISIN identity. Imported history supplies the shared deterministic screen when the sequence is complete and prior closes are continuous. Missing inputs fall back to cached or fetched Upstox candles. Automated exchange downloads and a validated corporate-action-adjusted series remain open. |
| 6 Streaming | PARTIAL | Existing dynamic subscriptions, reconnect, quote batches and freshness controls plus duplicate counters and market-open frame-gap recovery. Test evidence for the new counter uses controlled frames. Normal open-market recovery requires live validation. |
| 7 Screening funnel | PARTIAL | Bulk raw movers, warm SMA/RSI and statistical ranks, a bounded shortlist, targeted research and existing deterministic execution gates. A complete incremental intraday indicator pipeline and the entire requested factor set remain open. |
| 8 Change-driven intelligence | PARTIAL | Completed-date feature cache and exact evidence, scope and policy fingerprints avoid repeated research. Transport retrieval timestamps do not invalidate unchanged findings. Feature-specific streaming invalidation remains open. |
| 9 Priority scheduling | PARTIAL | Independent existing critical protection, focused and broad research lanes, saved-watchlist queue priority, paused/expired commit guards, paced cold reads and event-driven continuation. Fine-grained adaptive work stealing and starvation evaluation remain open. |
| 10 Specialist selection | PARTIAL | Research selects existing specialist roles by mode and verified event type. Individual research retains all five specialists. Autonomous entry retains its independent checks and mandatory specialist votes. Separate agents named in the attachment were not added. |
| 11 Provider routing | PARTIAL | Existing eligibility, model measures, retries, circuit breakers, token and spend policies remain in force. Previously validated research can be reused under an exact match. Production currently has no eligible inference route. Free Only remains the default. |
| 12 Prefetch | PARTIAL | A dated instrument-master cache and watchlist-first queue improve work ordering. Event-specific background prefetch remains open. |
| 13 Corporate intelligence | PARTIAL | Existing public evidence ingestion, deduplication and compliance continue. No additional source entitlements were assumed. |
| 14 Research modes | PARTIAL | Existing seven research modes, verified venue dates and page-level mode controls remain. Targeted scope depends on the mode and events. Intraday full-market autonomous performance remains unverified. |
| 15 Startup and recovery | PARTIAL | Matching Start Research restores an unexpired checkpoint with its original deadline. Completed rankings remain readable. True authenticated end-to-end startup and provider reacquisition were not benchmarked. |
| 16 Paper trading | PARTIAL | Existing transactional ledger, stops, risk, stale-market rejection, rotation and fees were preserved. Full multi-fill and trailing-stop modeling and genuine open-market autonomous operation remain open. |
| 17 Laptop profiles | PARTIAL | Live, Balanced and Deep Research profiles bound optional work. Active trading and observed CPU, RAM, REST latency or cooldown reduce background concurrency. Direct Ollama resource attribution and disk saturation instrumentation remain open. |
| 18 Dashboard | PARTIAL | Existing workspaces show the profile, recent batch throughput and percentiles, archive rows and dated ranks, targeted review count and feed-quality counters. Full dashboard end-to-end update latency has not been instrumented. |
| 19 Performance | PARTIAL | See the benchmark below. Warm cached rankings cleared the 15-second target; cold history and specialist latency remain provider-dependent. |
| 20 Validation | PARTIAL | Isolated fixture and browser coverage, archive integrity, warm batch/recovery, cohort continuity, fingerprint scope, stream ordering and existing paper safeguards. Real provider and market-hours simulations remain separately tracked. |
| 21 Security | PARTIAL | Additive migration with verified pre-migration backup, bounded local file import, shared read-only transport and no broker execution. Operator credentials were untouched. As with the prior release, a deployment-wide security audit is outside the recorded workload checks. |
| 22–23 Delivery | PARTIAL | Implemented components, benchmark, coverage, restrictions and workflow are documented. The phases with external dependencies or larger unimplemented features remain open. |

## Performance comparison

| Isolated benchmark | Before | After |
| --- | ---: | ---: |
| Warm screening for 300 instruments | 8.486 s | 0.165–0.183 s |
| Warm screening for 8,872 instruments | Unmeasured | 2.467–2.692 s |
| First committed 256 ranked instruments in the 8,872 fixture | Unmeasured | 99.51–137.86 ms |
| Batch p50 / p95 / p99 in the latest 8,872 fixture | Unmeasured | 68.03 / 153.01 / 183.27 ms |

The benchmark measures cached feature lookup, ranking and SQLite commits. It does not include an exchange connection, cold historical downloads, external inference or browser rendering. The 8,872 fixtures are synthetic inputs sized to match the observed catalog. Reproduce the benchmark with `python -m scripts.benchmark_research`.

An official NSE report dated 3 December 2026 yielded 2,792 eligible rows in the isolated import. Its identical retry added zero rows. User-imported archive data keeps its provenance and supports provisional research. The archive check is separate from authorized market-hours paper execution. [NSE report portal](https://www.nseindia.in/all-reports/) · [UDiFF standard](https://www.bseindia.com/downloads1/Annexure_A_SEBI_guidance_document_having_the_UDiFF_Standards_for_Generation_and_Implementation.pdf)

Published Upstox limits allow up to 500 keys per bulk quote request and distinguish the standard request windows and Plus limits. NEXUS routes background requests below its reserved-capacity limits. [Upstox rate limits](https://upstox.com/developer/api-documentation/rate-limiting/)

## Live research workflow

Open **Market Research → Start research** in the updated app. Choose **Live market research**, the **Live** performance profile and the desired duration. Leave symbols blank for the catalog or enter an exchange-qualified shortlist. Keep the budget at zero for free-only or deterministic work. On the running page, use **Research progress** for queue and throughput, and **Live AI Activity** for actual dispatch and review outcomes.

The workflow remains independent of trading authorization. The existing Trading Session workspace separately controls autonomous paper execution. A started or resumed app requires access to its valid configured market data and any eligible inference provider requested by the job. Monitoring pauses while the application or laptop is offline.
