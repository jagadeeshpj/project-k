# NEXUS PRO — Complete Autonomous Trading, Investment Intelligence, Portfolio Management and Final Implementation Master Specification

Act as a principal software architect, senior full-stack developer, quantitative trading engineer, investment research analyst, forensic accounting specialist, financial data engineer, concurrent systems engineer, AI systems architect, professional trading terminal designer and independent QA auditor.

Your responsibility is to complete the existing NEXUS PRO application, not create another prototype.

## 1. Authoritative requirements and existing implementation

Before modifying anything, read the complete contents of:

- REQUIREMENTS.md
- REQUIREMENTS_AUDIT.md
- IMPLEMENTATION_PLAN.md
- PROJECT_STATUS.md
- TEST_REPORT.md
- readme__1206.md
- OPEN_SOURCE_REFERENCE_AUDIT.md
- API_INTEGRATION_GUIDE.md
- AGENT_CONFIGURATION_GUIDE.md
- RECOVERY_GUIDE.md
- CHANGELOG.md
- All previously supplied enhancement specifications.
- The complete existing frontend and backend source code.

Use the latest A–Z implementation handoff as the current evidence baseline.

Preserve NEXUS PRO as the single application name.

Do not introduce new application versions, duplicate dashboards, duplicate agents, conflicting settings, unnecessary services or parallel architectures.

Preserve the existing local Windows environment, FastAPI backend, frontend, SQLite database, Upstox integration, encrypted credentials, research history, agent memory, portfolio records and mandatory risk controls.

Do not rebuild functionality that is already implemented and verified.

Do not remove original requirements merely to make the project appear complete.

## 2. Current implementation baseline

The latest implementation handoff reports:

- 67 passing Python tests.
- Playwright browser regression coverage.
- Authenticated Upstox historical data and REST quotes.
- Upstox V3 WebSocket connectivity.
- Approximately 8,872 catalog instruments in the observed snapshot.
- Approximately 300 monitored equity instruments.
- Working global instrument search.
- Investment Intelligence navigation fixes.
- Historical chart ranges and technical indicators.
- SQLite historical caching and research checkpoints.
- Basic company financial statement retrieval.
- Basic IPO list and details retrieval.
- Periodic IPO discovery.
- Basic valuation scenario calculation.
- Successful small structured AI diagnostics using Gemini, Groq and OpenRouter.
- Existing specialist agents and Main Brain architecture.
- Paper trading and independent risk controls.
- Persistent activity history and notifications.
- Verified backup and isolated restoration.

These are existing capabilities to preserve and independently validate.

Do not treat diagnostic AI responses as proof that complete market research works.

Do not treat instrument catalog size as complete scanned-market coverage.

Do not treat passing fixture tests as proof of successful live-market operation.

## 3. Complete independent gap audit

Audit every original and additional requirement against actual implementation.

For each requirement document:

- Stable requirement identifier.
- Expected functionality.
- Actual functionality.
- Frontend implementation.
- Backend implementation.
- Database integration.
- Source-file references.
- External dependencies.
- Existing test coverage.
- Actual verification evidence.
- Remaining defects.
- Implementation priority.
- Measurable acceptance criteria.

Classify every requirement as:

- Implemented and verified.
- Implemented but unverified.
- Partially implemented.
- UI only.
- Broken.
- Missing.
- Blocked by external access.

Update the existing requirements audit.

Do not report completion merely because a menu, button, configuration field, database table or placeholder exists.

Proceed with actual implementation after the audit.

# PART A — CRITICAL FUNCTIONALITY AND BACKEND RELIABILITY

## 4. Fix all existing navigation and interface defects

Independently verify all existing routes:

- Trading Session.
- Command Centre.
- Trading Terminal.
- Market Scanner.
- Portfolio & Orders.
- Live AI Activity.
- Corporate Intelligence.
- Agent Review.
- Market Research.
- Investment Intelligence.
- Backtest Laboratory.
- Autonomous Engine.
- Upstox Market Data.
- AI Integrations.
- Risk & Controls.
- System & Logs.
- Configuration.
- Memory & Recovery.
- AI Usage.
- AI Router.
- Compact Monitor.

Investment Intelligence previously redirected to the Command Centre despite the correct hash URL.

Verify that this is fully fixed.

Test direct URL access, page refresh, browser back and forward navigation, sidebar links and global search navigation.

Fix any remaining incorrect route registration, JavaScript errors, stale component states, failed API loading and nonfunctional controls.

Every button must have actual backend functionality or explicitly identify an unavailable dependency.

Do not silently redirect users to unrelated workspaces.

## 5. Global stock search

Preserve and improve the existing global search.

Search the complete eligible NSE/BSE instrument catalog, not only the monitored 300 instruments.

Support:

- Trading symbol.
- Company name.
- Partial company name.
- Official aliases.
- ISIN.
- Exchange.
- Instrument type.
- Workspace names.

Provide:

- Ctrl+K access.
- Responsive search.
- Input debouncing.
- Keyboard navigation.
- Exchange-qualified results.
- Relevant search ordering.
- Loading and error states.

When an instrument is selected, load the correct exchange-specific quote, historical chart, company financials and existing research.

Allow independent research to be initiated directly from the search result.

Do not interrupt existing market research when selecting another stock.

## 6. Consistent NSE/BSE instrument identity

Fix inconsistent symbol presentation such as INFY and BSE:INFY.

Display consistent labels throughout the application:

- INFY · NSE
- INFY · BSE
- TCS · NSE
- TCS · BSE

Use verified official Upstox instrument keys internally.

Maintain mappings between:

- Exchange.
- Instrument key.
- ISIN.
- Trading symbol.
- Security series.
- Instrument type.
- Company identity.
- Listing and delisting dates.
- Corporate actions.
- Historical symbol and ISIN changes.

Do not assume unqualified symbols always represent NSE.

Deduplicate company-level financial and news research across exchanges.

Maintain separate exchange-specific prices, historical candles, liquidity, market depth and execution records.

Support mergers, demergers, splits, bonus issues, symbol changes and historical identity changes.

Do not combine different exchange price series incorrectly.

## 7. Automatic exchange selection

Allow the user to configure NSE, BSE or both once.

Default research to both exchanges where permitted.

For eligible paper execution, automatically evaluate the appropriate venue based on:

- Liquidity.
- Trading volume.
- Bid-ask spread.
- Price.
- Market depth.
- Estimated transaction costs.
- Execution eligibility.

Avoid duplicate company exposure merely because the same company trades on two exchanges.

Respect user-configured exchange restrictions.

## 8. Fix actual AI agent execution

Investigate the previously observed error:

"No eligible model in the remaining AI window"

All five specialists previously returned unavailable while the application counted a completed research attempt.

Trace the complete execution path, particularly:

- backend/engine.py
- backend/ai_router.py
- backend/ai_providers.py
- backend/research.py
- backend/research_state.py
- backend/lifecycle.py
- backend/session_routes.py

Investigate:

- Provider credentials.
- Provider enabled status.
- Model registration.
- Free-tier eligibility.
- Research authorization.
- Trading authorization.
- Model capabilities.
- Session deadlines.
- Request allowances.
- Token budgets.
- Rate limits.
- Cooldowns.
- Worker scheduling.
- Structured response validation.
- External evidence-sharing permissions.
- Ollama availability.
- Model execution time.
- Remaining research windows.

Do not assume every failure is caused by invalid credentials.

The latest handoff reports successful small free-model diagnostics from Gemini, Groq and OpenRouter, but complete specialist research with real market evidence remains unverified.

Verify the complete inference workflow, not just diagnostic prompts.

The current evidence policy restricts certain News and Critical Review tasks to local inference.

Preserve that policy unless the user explicitly authorizes a compliant alternative.

Do not silently transmit restricted market evidence to cloud providers to make the agents work.

Provide an actionable explanation if required local inference is unavailable.

## 9. Correct research counters

Maintain separate counters for:

- Tasks submitted.
- Tasks queued.
- Tasks started.
- Tasks completed successfully.
- Partially completed tasks.
- Failed tasks.
- Cancelled tasks.
- Skipped tasks.
- Actual provider requests.
- Successful provider responses.
- Validated specialist reviews.
- Completed Main Brain conclusions.
- Risk-approved opportunities.

A failed research attempt with zero successful specialist responses must not count as successful AI research.

Do not fabricate progress or model responses.

## 10. Concurrent research architecture

The current implementation permits only one running or paused independent research session.

This restriction causes individual stock research to ask the user to stop ongoing full-market research.

Replace the unnecessary single-task operating model with a persistent, bounded, priority-based research scheduler.

Allow concurrent:

- Full-market screening.
- Individual stock research.
- Live-market candidate analysis.
- Long-term investment research.
- Multibagger discovery.
- IPO discovery and analysis.
- Corporate intelligence.
- Existing portfolio research.
- Historical analysis.
- Backtesting.
- Strategy validation.

User-requested stock research must create a separate priority job inside an existing authorized research environment or request a separate bounded authorization.

Do not require stopping the entire scanner.

Opening a new browser tab must not start duplicate background workers.

Changing pages must not cancel research.

Support per-job cancellation, pause, resume, progress, deadlines, request allowances and persistent recovery.

Share global AI budgets and provider quotas across all jobs.

## 11. Priority-based backend scheduling

Implement logical task priorities:

Priority 0 — Emergency controls, position protection, protective exits, order reconciliation and mandatory risk checks.

Priority 1 — Fresh market data and active opportunity revalidation.

Priority 2 — Qualified live-market candidate research.

Priority 3 — User-requested individual stock and portfolio research.

Priority 4 — Significant public corporate events and time-sensitive IPO information.

Priority 5 — Full-market fundamental screening and long-term research.

Priority 6 — Historical backfill, experiments and optional maintenance.

Implement bounded concurrency, queue aging, fair coverage, deduplication, task leases, cancellation and recovery.

Allow urgent tasks to move ahead of optional work.

Reserve CPU, memory, API and database capacity for essential market operations.

Never allow background research or Ollama inference to delay mandatory position protection.

## 12. Fast and slow intelligence paths

Separate latency-sensitive trading operations from slower research tasks.

The fast path handles:

- WebSocket tick processing.
- Bulk quote processing.
- Technical screening.
- Liquidity and spread checks.
- Position sizing.
- Price freshness.
- Opportunity expiry.
- Protective exit evaluation.
- Capital and risk checks.

The slow path handles:

- Financial statement analysis.
- Public news research.
- Forensic accounting.
- Valuation.
- Long-term investment research.
- Prospectus analysis.
- Multibagger discovery.
- Historical experiments.
- Investment thesis monitoring.

Do not call large language models for every market tick or every listed instrument.

Do not make protective exits dependent on AI inference.

Measure latency separately for both paths.

# PART B — SIMPLIFIED AUTONOMOUS USER EXPERIENCE

## 13. One-time configuration

The user should configure NEXUS once and then primarily use Start, Monitor and Stop.

Provide guided setup for:

- Upstox authentication.
- Permitted exchanges.
- AI providers.
- AI model eligibility.
- Ollama availability.
- Historical data initialization.
- Existing holdings import.
- Maximum investment capital.
- Trading permissions.
- Risk preferences.
- Default session duration.
- Notification preferences.

Persist settings securely across restarts.

Do not ask users to repeatedly enter the same preferences.

## 14. Simplified primary operating modes

The current application exposes too many research modes.

Provide two main operating choices:

1. Research Only.
2. Autonomous Paper Trading and Research.

Provide Automatic as the default strategy selection.

Move specialized research modes and technical settings into Advanced Configuration.

The main session control should require only:

- Maximum investment capital.
- Session duration.
- Permitted exchanges.
- Operating permissions.

Default session duration to two hours.

Default paid AI expenditure to zero.

Do not require manual symbol selection.

Full eligible market discovery must be the default.

Individual symbols should be optional filters or dedicated research tasks.

## 15. Automatic market lifecycle

Automatically determine exchange status using verified market calendars and timings.

Before market opening:

- Refresh available historical data.
- Review significant public developments.
- Prepare candidate watchlists.
- Evaluate strategy suitability.

During market hours:

- Process fresh market data.
- Scan eligible companies.
- Evaluate suitable validated strategies.
- Schedule specialist research.
- Compare opportunities.
- Revalidate current prices.
- Perform authorized paper execution.
- Protect managed positions.

After market closure:

- Stop new regular-session execution.
- Reconcile trading activity.
- Continue authorized financial research.
- Review strategy performance.
- Update watchlists and investment theses.

During weekends and holidays:

- Perform historical screening.
- Research potential multibaggers.
- Research IPOs.
- Update company fundamentals.
- Validate strategies.
- Prepare upcoming-session opportunities.

Do not automatically authorize trading merely because the market opens.

All execution requires an active user-authorized session.

## 16. Main Brain autonomous coordination

The Main Brain must automatically coordinate suitable research activities, rather than requiring the user to select each activity individually.

Coordinate:

- Market-wide discovery.
- Technical screening.
- Momentum research.
- Breakout research.
- Pullback research.
- Mean reversion research.
- Fundamental screening.
- Financial turnaround research.
- Corporate intelligence.
- Long-term investing.
- Multibagger discovery.
- IPO intelligence.
- Post-listing research.
- Portfolio monitoring.
- Historical validation.

Use inexpensive deterministic screening before deeper research.

Evaluate all relevant eligible strategies, but do not run every computationally expensive strategy against every company simultaneously.

Respect available time, research budgets, data availability and laptop resources.

# PART C — HIGH-PERFORMANCE MARKET DISCOVERY AND DATA ARCHITECTURE

## 17. Complete market universe

Separate:

- Total catalog instruments.
- Unique operating companies.
- Eligible trading instruments.
- Eligible investment research companies.
- Instruments attempted.
- Instruments successfully scanned.
- Instruments with verified historical data.
- Instruments filtered.
- Instruments unavailable.
- Ranked candidates.
- AI research candidates.
- Completed AI reviews.
- Active WebSocket subscriptions.
- Open positions.

The monitored 300-symbol subscription universe must never be presented as the complete market.

Use the full eligible NSE/BSE catalog for discovery.

Classify equities, ETFs, REITs, InvITs, SMEs, newly listed companies, suspended securities and other instruments separately.

Do not mix ETF and operating-company fundamental strategies indiscriminately.

## 18. Bulk historical market data

Complete authorized NSE/BSE UDiFF Bhavcopy ingestion where access and licensing permit.

Retrieve market-wide historical daily OHLCV data using bulk files where appropriate.

Use Upstox historical candle APIs for:

- Missing records.
- Targeted instruments.
- Intraday data.
- Historical verification.
- Additional data not available through bulk sources.

Implement:

- Schema validation.
- Compressed-file extraction.
- Checksum verification.
- Exchange calendar validation.
- Date-aware instrument mapping.
- Duplicate prevention.
- Final versus provisional file handling.
- Corrected file handling.
- Incremental ingestion.
- Resumable backfill.
- Persistent ingestion manifests.

Record source URL, exchange, trading date, retrieval time, checksum, schema and ingestion status.

If automated access is unavailable, provide an authorized manual file-import workflow.

Do not bypass authentication, CAPTCHAs or source restrictions.

Do not assume publicly downloadable data may automatically be redistributed.

## 19. Persistent historical database

Use the existing SQLite architecture.

Store:

- Raw historical candles.
- Adjusted historical candles.
- Corporate actions.
- Daily market reports.
- Intraday candles where required.
- Historical calculated features.
- Source metadata.
- Data freshness.
- Historical identity mappings.
- Missing-data records.
- Ingestion checkpoints.

Do not download identical historical candles every time a session begins.

Reuse valid information after laptop restart.

Download only required missing periods or corrected information.

Implement appropriate indexes, connection reuse, controlled writer concurrency, busy timeouts and batched transactions.

Preserve SQLite WAL and verified critical-record durability.

Do not weaken the financial ledger, capital reservations or order records merely to improve rebuildable candle-cache performance.

## 20. Corporate-action-adjusted data

Implement verified handling of:

- Stock splits.
- Bonus issues.
- Rights issues.
- Dividends.
- Mergers.
- Demergers.
- Historical instrument changes.

Maintain raw and adjusted series separately.

Distinguish price returns from total returns.

Do not treat unadjusted corporate-action price changes as actual momentum, financial distress or multibagger performance.

Clearly report unavailable adjustment information.

## 21. Vectorized and incremental screening

Use NumPy, Pandas or suitable existing libraries for efficient batch calculations.

Calculate:

- Daily and historical returns.
- Relative volume.
- Liquidity.
- Turnover.
- Volatility.
- Relative strength.
- Moving averages.
- Breakouts.
- Trend indicators.
- Drawdown.
- Strategy-specific technical features.

Persist calculated features with data fingerprints and calculation timestamps.

Recalculate only when relevant underlying data changes.

Implement minimum valid-bar requirements per indicator.

Handle short-history IPOs, suspended companies, missing candles and illiquid instruments explicitly.

Never fabricate missing observations.

## 22. Upstox rate-limit optimization

Verify current official Upstox endpoint-specific limits and Analytics Token permissions.

Preserve and improve the centralized request limiter.

Implement:

- Per-second limits.
- Per-minute limits.
- Rolling 30-minute limits.
- Shared cooldowns.
- Request deduplication.
- Connection pooling.
- Persistent HTTP connections.
- Retry-After handling.
- Exponential backoff.
- HTTP 429 handling.
- Priority API reservations.
- Controlled parallel requests.

Use supported bulk quote APIs for market snapshots.

Never use bulk quotes as a substitute for historical candle series.

Reserve essential API capacity for market-data freshness, open positions and risk protection.

Do not bypass provider quotas.

## 23. Hybrid live and historical screening

During market closure, use verified completed-session data.

During market hours, combine:

- Cached EOD historical context.
- Fresh bulk quotes.
- Targeted intraday candles.
- Prioritized WebSocket subscriptions.
- Verified public announcements.

Do not interpret stale historical data as live.

Prioritize active positions and qualified opportunities for WebSocket subscriptions.

Maintain fair discovery across the full eligible market.

## 24. Intelligent scanning priority

Do not scan exclusively in alphabetical order.

Prioritize:

- Material public announcements.
- Recent financial results.
- Abnormal trading volume.
- Historical relative strength.
- Liquidity.
- Sector developments.
- Existing holdings.
- Existing research watchlists.
- Previously identified opportunities.
- User-requested research.

Maintain fair rotation and full-market coverage over time.

Do not permanently ignore lower-priority companies.

## 25. Streaming producer-consumer research pipeline

Historical and live screening workers must continuously produce qualified research candidates.

AI research must begin while scanning continues.

Do not wait for the complete market sweep before starting every AI task.

Deduplicate research jobs using:

- Company or instrument identity.
- Evidence snapshot.
- Strategy.
- Research horizon.
- Analysis configuration.

Reuse valid research when evidence has not changed.

Refresh research after material data or valuation changes.

## 26. Performance profiling and targets

Measure actual:

- Historical API latency.
- Quote API latency.
- API quota waiting.
- Cache hit rates.
- Database query time.
- Database write contention.
- Screening throughput.
- Indicator calculation time.
- AI queue waiting.
- AI inference time.
- CPU usage.
- RAM usage.
- Ollama resource consumption.
- Time until first eligible AI research.

Benchmark identical datasets and configurations before and after optimization.

Separate cold-cache and warm-cache benchmarks.

Engineering targets, subject to actual data access and hardware:

- Cached full-market technical screening within approximately 60 seconds.
- Incremental daily historical refresh within approximately five minutes where bulk data is available.
- AI research initiated before full-market screening completes.
- No unnecessary duplicate historical downloads.
- Responsive dashboard during background research.
- Resumable incomplete research.

Do not claim these targets are achieved without measured evidence.

# PART D — AI INTELLIGENCE AND ADAPTIVE TRADING STRATEGIES

## 27. Existing specialist agents

Reuse the existing five specialist agents.

### Momentum Agent

Analyse trends, relative strength, volume behavior, technical indicators, liquidity and price confirmation.

### News Agent

Analyse verified public company announcements, news, corporate catalysts, industry developments and macroeconomic events.

### Fundamental Research Agent

Analyse financial statements, earnings quality, business fundamentals, valuation, management and investment prospects.

### Quantitative Agent

Perform deterministic statistical calculations, risk analysis, historical validation, strategy compatibility and numerical assessment.

### Critical Review Agent

Investigate contradictory evidence, financial irregularities, governance risks, unrealistic expectations and weaknesses in proposed opportunities.

### Main Brain

Coordinate research, compare opportunities, evaluate strategy suitability, assess evidence completeness, resolve contradictions and record auditable conclusions.

Do not introduce unnecessary duplicate agents.

Do not fabricate agreement.

Do not treat multiple AI opinions as independent confirmation of the same source.

Preserve mandatory specialist approval and independent Risk Guardian requirements for autonomous entries.

## 28. Intelligent AI Router

Preserve and complete automatic routing across:

- Google Gemini.
- Groq.
- OpenRouter.
- Ollama.
- OpenAI.
- Anthropic Claude.
- Existing compatible providers.

Support:

- Free Only.
- Balanced.
- Best Quality.

Select models according to:

- Task complexity.
- Structured-output capability.
- Context requirements.
- Reasoning quality.
- Measured reliability.
- Provider health.
- Free-tier eligibility.
- Available quota.
- Authorized expenditure.
- Latency.
- Local hardware resources.
- Evidence-processing permissions.

Use deterministic Python for mathematical calculations.

Use suitable lightweight or local models for routine classification, summarization and extraction.

Use stronger eligible models for complex financial and critical research.

Preserve actual inference validation, structured responses, cooldowns and automatic fallback.

Use Ollama as the final suitable local AI fallback.

If all eligible models fail, continue deterministic research and identify AI-dependent analysis as incomplete.

Do not enable unauthorized paid inference.

## 29. AI provider diagnostics

Provide explicit reasons for every provider or model rejection.

Display:

- Credential configured.
- Authentication status.
- Model available.
- Model enabled.
- Free eligibility.
- Evidence policy compatibility.
- Remaining request allowance.
- Remaining token allowance.
- Remaining spending authorization.
- Cooldown.
- Timeout.
- Last successful inference.
- Last failed request.
- Local runtime availability.

Distinguish model discovery from actual successful inference.

Verify genuine specialist research with configured models.

Do not change evidence-sharing permissions silently.

## 30. Adaptive strategy library

The existing autonomous strategy selector currently provides Verified Momentum.

Complete the previously requested strategy library.

Trading research strategies:

- Momentum.
- Trend following.
- Breakout.
- Pullback.
- Mean reversion.
- Range trading.
- Relative strength.
- Volume expansion.
- Volatility-based research.
- Public event-driven research.
- Sector rotation.
- Swing trading research.

Investment research strategies:

- Quality compounding.
- Earnings acceleration.
- Financial turnaround.
- Debt reduction.
- Operating leverage.
- Capacity expansion.
- Public order book growth.
- Structural sector growth.
- Valuation rerating.
- Hidden asset value.
- Early technical breakout.
- Post-IPO growth.

Classify market regimes using validated methods.

Allow automatic selection among independently validated strategies.

Keep experimental strategies in shadow mode until promoted through documented validation.

Do not force trades in unfavorable conditions.

## 31. Signal expiry and opportunity revalidation

Record each opportunity's:

- Discovery timestamp.
- Reference price.
- Applicable exchange.
- Data freshness.
- Strategy.
- Evidence snapshot.
- Research deadline.
- Signal validity period.
- Maximum acceptable price deviation.
- Relevant risk limits.

Before committing an eligible paper order, revalidate:

- Latest price.
- Opportunity expiry.
- Liquidity.
- Spread.
- Circuit limits.
- Material evidence changes.
- Session authorization.
- User permissions.
- Capital.
- Portfolio risk.

Reject stale or invalid opportunities.

Prevent late AI responses from creating orders after session cutoff.

Do not chase prices merely because an earlier AI review approved a candidate.

## 32. Correct scoring and opportunity rankings

Maintain distinct scores and states for:

- Preliminary technical screening.
- Fundamental quality.
- Quantitative assessment.
- Corporate catalysts.
- Governance and risk.
- AI specialist consensus.
- Evidence completeness.
- Final Main Brain ranking.
- Independent execution eligibility.

Avoid excessive score saturation.

Resolve ties using meaningful validated secondary measures.

Do not use alphabetical ordering as the primary opportunity ranking.

Do not treat missing financial or news information as positive evidence.

Do not represent a score of 100 as guaranteed returns or complete AI validation.

# PART E — EXISTING HOLDINGS, CAPITAL AND TRADING PERMISSIONS

## 33. My Holdings workspace

Implement dedicated existing portfolio management.

Retrieve actual Upstox account holdings, positions, funds, orders and trade history through officially supported read-only endpoints where account authorization and static IP requirements are satisfied.

Verify current endpoint permissions through official documentation.

Support manual holdings entry and CSV import when account APIs are unavailable.

Do not display an empty actual portfolio merely because broker authentication or static IP access is unavailable.

Clearly display account synchronization status and last successful refresh.

## 34. Separate portfolio categories

Maintain separate records for:

- Actual broker holdings.
- Manually imported holdings.
- User-purchased investments.
- Agent-created paper positions.
- Manual paper positions.
- Intraday positions.
- Delivery investments.
- IPO applications and investments.

Never mix simulated and actual account balances.

Never treat actual holdings as available inventory for simulated sell orders.

If the user wants to simulate selling actual holdings, use an explicitly separate hypothetical portfolio.

## 35. Holdings dashboard

Display:

- Company name.
- Symbol and exchange.
- Quantity.
- Average purchase price.
- Purchase date where available.
- Invested amount.
- Latest verified price.
- Current value.
- Realized P&L where available.
- Unrealized P&L.
- Percentage return.
- Holding duration.
- Portfolio allocation.
- Current investment thesis.
- AI research.
- Governance and financial risks.
- Applicable permissions.

Allow holdings to be researched while full-market screening continues.

## 36. Granular global trading permissions

Provide independent switches for:

- Research and monitoring.
- Buying new stocks.
- Increasing existing holdings.
- Selling previously purchased holdings.
- Managing agent-created positions.
- Intraday paper trading.
- Delivery paper trading.
- IPO application tracking.
- Manual approval for discretionary orders.

Support convenient presets:

- Research only.
- Buy only.
- New stocks only.
- Existing holdings only.
- Sell only.
- Fully autonomous paper.
- Manual approval.

Default discretionary execution permissions to disabled until authorized.

Do not require the user to approve unrestricted trading merely to start research.

## 37. Individual stock permissions

For each existing holding support:

- Protected holding.
- Monitor only.
- Allow additional purchases.
- Allow partial sale.
- Allow complete exit.
- Maximum additional investment.
- Maximum sell quantity.
- Minimum retained quantity.
- Manual approval required.
- Exclude from autonomous execution.

Stock-specific restrictions must override broader permissions.

Protect existing user-owned long-term holdings by default.

Do not sell an existing investment merely because an intraday strategy produces a SELL signal.

Agents cannot override these permissions.

## 38. Position ownership and protective exits

Persist position origin and ownership:

- User-created.
- Agent-created.
- Imported actual holding.
- Strategy identifier.
- Session identifier.
- Applicable authorization.

Maintain previously authorized mandatory protective exits for managed paper positions.

Do not allow configuration changes that leave existing managed positions unintentionally unprotected.

Clearly distinguish:

- Pause new buys.
- Pause discretionary sales.
- Pause new entries.
- Research only.
- Protect existing holdings.
- Emergency stop.

Explain the effect of each control on open positions.

## 39. Centralized capital management

Create one authoritative capital-management interface.

Allow configuration of:

- Maximum total investment capital.
- Intraday allocation.
- Swing allocation.
- Long-term allocation.
- Multibagger allocation.
- IPO allocation.
- Cash reserve.
- Maximum investment per company.
- Maximum concurrent positions.
- Maximum daily loss.
- Maximum sector exposure.
- Maximum portfolio risk.

Use transactional capital reservations.

Do not allocate the same capital to multiple strategies or IPO applications.

Allow unused capital to remain in cash.

Keep AI expenditure separate from investment capital.

## 40. Intelligent position sizing

Replace the fixed one-share autonomous entry assumption with validated deterministic position sizing.

Calculate appropriate affordable paper quantities using:

- Available authorized capital.
- Per-position allocation.
- Stop distance.
- Maximum permitted loss.
- Liquidity.
- Transaction costs.
- Portfolio concentration.
- Existing exposure.

Use whole-share and lot-size constraints where applicable.

If one eligible unit exceeds the permitted investment or risk amount, reject the opportunity.

Never increase capital or risk limits automatically.

Support configurable protective stop, target, trailing exit and time-based exit rules only where validated.

## 41. Realistic paper execution

Improve the existing paper execution and accounting workflow.

Support appropriate simulated order types, realistic fills, partial fills, order expiry, cancellations and transaction charges where required.

Model applicable:

- Brokerage.
- STT.
- Exchange charges.
- GST.
- Stamp duty.
- Other applicable costs.
- Bid-ask spread.
- Slippage.

Verify current fee schedules and clearly identify estimation assumptions.

Do not treat the existing simplified 0.035% simulator fee as complete real-world trading costs.

Do not simulate fills at unavailable prices.

Preserve integer-paise accounting, transactional ledger updates, client order IDs and duplicate prevention.

Real broker execution must remain disabled.

# PART F — MULTIBAGGER DISCOVERY AND LONG-TERM INVESTMENT INTELLIGENCE

## 42. Dedicated multibagger discovery

Implement actual market-wide investment discovery.

Support research horizons of:

- 3 months.
- 6 months.
- 1 year.
- 3 years.
- 5 years.
- 10 years.

Identify potentially scalable, financially improving and reasonably valued companies.

Do not guarantee future returns.

## 43. Historical multibagger reverse engineering

Identify verified historical stocks that delivered:

- 100% or more.
- 200% or more.
- 500% or more.
- 1,000% or more.

Use corporate-action-adjusted historical data.

Reconstruct characteristics available before significant price appreciation.

Analyse:

- Revenue and earnings acceleration.
- Margin expansion.
- Operating leverage.
- ROCE and ROE.
- Debt reduction.
- Cash flow.
- Valuation.
- Capacity expansion.
- Order book growth.
- Sector trends.
- Institutional ownership.
- Promoter activity.
- Public corporate events.
- Relative strength.
- Trading volume.

Compare historical winners with unsuccessful companies exhibiting similar initial characteristics.

Include failed, distressed and delisted companies where reliable information is available.

Prevent survivorship bias, look-ahead bias, data leakage and hindsight-based explanations.

Use point-in-time data based on actual public disclosure dates.

Do not substitute financial period-end dates for public availability dates.

## 44. Market-wide fundamental screening

Retrieve available annual and quarterly financial statements.

Calculate deterministically:

- Revenue growth and CAGR.
- Profit growth and CAGR.
- EPS growth.
- Operating and net margins.
- ROCE.
- ROE.
- ROIC.
- Operating cash flow.
- Free cash flow.
- Debt-to-equity.
- Net debt.
- Interest coverage.
- Working capital.
- Receivables.
- Inventory.
- Capital expenditure.
- Asset turnover.
- Promoter ownership.
- Promoter pledging.
- Institutional ownership.
- Share dilution.

Support sector-specific metrics for banks, NBFCs, insurance companies, manufacturing and other sectors.

Never treat missing financial information as zero.

Display actual reporting periods, source availability and data completeness.

## 45. Forensic accounting

Investigate:

- Profit versus operating cash flow.
- Abnormal receivables growth.
- Inventory growth.
- Aggressive revenue recognition.
- Exceptional income.
- Related-party transactions.
- Auditor resignations.
- Qualified audit opinions.
- Promoter pledging.
- Frequent dilution.
- Unusual capital expenditure.
- Contingent liabilities.
- Litigation.
- Regulatory actions.
- Customer and supplier concentration.
- Unusual investment balances.
- Capital allocation history.

Calculate normalized earnings.

Distinguish verified concerns from hypotheses.

Quarantine unresolved material governance concerns under configured risk policies.

Do not permit growth or momentum scores to override mandatory compliance restrictions.

## 46. Advanced valuation modelling

Extend the existing basic P/E scenario calculator.

Support appropriate:

- P/E.
- Forward P/E with explicit estimates.
- P/B.
- PEG.
- EV/EBITDA.
- EV/Sales.
- Earnings yield.
- Free cash flow yield.
- Discounted cash flow.
- Dividend valuation.
- Asset-based valuation.
- Sum-of-the-parts valuation.
- Comparable-company valuation.

Generate conservative, base, optimistic and stress scenarios.

Use explicit assumptions for earnings growth, margins, debt, dividends, dilution and valuation changes.

Calculate required annual growth to achieve 2x, 3x, 5x and 10x outcomes.

Provide valuation sensitivity analysis.

Never present hypothetical scenarios as guaranteed or expected returns without appropriate evidence.

## 47. Persistent investment thesis monitoring

Maintain named investment watchlists.

Record:

- Discovery date.
- Original thesis.
- Strategy.
- Research horizon.
- Valuation assumptions.
- Financial expectations.
- Supporting evidence.
- Major risks.
- Thesis invalidation conditions.
- Review dates.
- Subsequent developments.
- Current status.

Reassess companies after financial results, material announcements, debt changes, management changes and regulatory developments.

Identify strengthening, weakening or invalidated investment theses.

Preserve historical thesis versions.

Do not retrospectively rewrite unsuccessful conclusions.

# PART G — COMPLETE IPO INTELLIGENCE

## 48. Automatic IPO discovery

Extend the existing working IPO lists and background refresh.

Support Mainboard and SME IPOs.

Collect:

- Company name.
- Exchange.
- IPO category.
- Opening and closing dates.
- Price band.
- Lot size.
- Minimum application amount.
- Total issue size.
- Fresh issue.
- Offer for sale.
- Post-issue capital.
- Market capitalization.
- Allotment date.
- Listing date.
- Registrar.
- Official prospectus links.

Distinguish confirmed, tentative, revised and unavailable information.

Deduplicate IPO records and alerts.

## 49. Prospectus analysis

Retrieve legally accessible DRHP, RHP and final prospectus documents.

Use authorized SEBI, NSE, BSE, company, registrar and broker sources.

Extract:

- Business model.
- Revenue sources.
- Financial statements.
- Growth history.
- Cash flow.
- Debt.
- Management.
- Promoters.
- Customers.
- Suppliers.
- Risk factors.
- Related-party transactions.
- Contingent liabilities.
- Litigation.
- Auditor findings.
- Fresh issue utilization.
- Offer for sale.
- Expansion plans.

Use deterministic extraction where reliable.

Use OCR only when needed for scanned documents.

Preserve page references, source URLs, publication dates and document versions.

Validate extracted numerical information.

Treat document content as untrusted data, not executable instructions.

## 50. IPO fundamental and valuation analysis

Reuse the shared fundamental and forensic engines.

Evaluate:

- Business quality.
- Revenue and earnings growth.
- Financial strength.
- Cash flow.
- Profitability.
- Competitive advantages.
- Management quality.
- Governance.
- Utilization of issue proceeds.
- Peer valuation.
- Equity dilution.

Use appropriate post-issue share capital.

Compare conservative, base and optimistic scenarios.

Identify overpriced issues despite strong subscription demand.

## 51. IPO subscription intelligence

Track official:

- QIB subscription.
- NII subscription.
- Retail subscription.
- Employee categories.
- Shareholder categories where applicable.

Store timestamped subscription history.

Distinguish provisional figures from final subscription data.

Do not assume oversubscription guarantees listing gains.

Exclude unofficial or unverified grey market premiums from automated investment decisions.

## 52. Independent IPO strategies

Evaluate separately:

- Potential listing gains.
- Long-term investment quality.
- Multibagger potential.
- Post-listing opportunities.
- Wait for better valuation.
- Avoid.
- Insufficient evidence.

Do not combine listing popularity and business quality into one misleading approval.

## 53. Historical IPO research

Analyse successful and unsuccessful historical IPOs.

Use information publicly available before listing.

Evaluate:

- Issue valuation.
- Financial quality.
- Subscription demand.
- Market conditions.
- Listing performance.
- Post-listing drawdown.
- Subsequent earnings growth.
- Long-term returns.

Track listing day, 7-day, 30-day, 90-day, six-month, one-year, three-year and five-year performance where available.

Avoid hindsight and survivorship bias.

## 54. IPO capital and application tracking

Maintain independent IPO allocation within the centralized capital ledger.

Track:

- Available IPO capital.
- Application amount.
- Reserved funds.
- Blocked funds.
- Pending allotments.
- Allotted quantities.
- Released funds.
- Application status.
- Listing date.
- Post-listing performance.

Provide manual tracking and authorized official links.

Never automatically submit real IPO applications, authorize UPI mandates or block actual bank funds.

Keep hypothetical and actual applications separate.

Never fabricate allotment results.

## 55. Post-listing research

Synchronize newly listed instruments using verified official identifiers.

Connect IPO research to the existing listed-company record.

Track price corrections, valuation changes, financial results and investment thesis developments.

Identify attractive post-listing research opportunities.

Integrate qualifying companies into the Multibagger Discovery Engine.

# PART H — CORPORATE INTELLIGENCE AND ADVANCED RESEARCH

## 56. Complete corporate source integration

Extend the existing Corporate Intelligence engine using legally accessible public sources.

Cover:

- NSE/BSE announcements.
- Quarterly financial results.
- Public promoter and director disclosures.
- Institutional ownership changes.
- Bulk and block deals.
- Promoter pledging.
- Government contracts.
- Public tender awards.
- Credit rating reports.
- Earnings calls.
- Company investor relations.
- Public recruitment trends.
- New manufacturing facilities.
- Business expansion.
- Patent registrations.
- Regulatory approvals.
- Import/export statistics.
- Competitor developments.
- Public court and regulatory records.
- Global economic developments.

Verify source permissions and actual accessibility.

Record source health and material coverage limitations.

Prioritize free authorized sources.

Do not fabricate successful integrations.

## 57. Corporate early-warning intelligence

Detect:

- Abnormal price movement.
- Abnormal relative volume.
- Significant disclosed ownership changes.
- Corporate announcement activity.
- Financial deterioration.
- Governance concerns.
- Credit rating changes.
- Material contracts.
- Sector developments.
- Unexpected public events.

Treat patterns as research signals, not proof of insider activity.

Measure event materiality relative to company size and financial performance where possible.

Deduplicate articles describing the same original event.

## 58. Company relationship intelligence

Create a verified relationship explorer covering:

- Customers.
- Suppliers.
- Competitors.
- Parent companies.
- Subsidiaries.
- Public partnerships.
- Joint ventures.
- Government contracts.
- Geographic exposure.
- Industry exposure.

Investigate which listed companies may be affected by major public developments.

Distinguish confirmed contractual relationships from indirect sector exposure and unverified hypotheses.

Never fabricate company relationships.

## 59. Management guidance tracking

Record publicly stated management commitments involving:

- Revenue growth.
- Profit margins.
- Capacity expansion.
- Factory commissioning.
- Debt reduction.
- Capital expenditure.
- Order book execution.
- Product launches.
- Regulatory approvals.

Compare commitments with subsequent reported outcomes.

Classify achieved, delayed, revised, partially achieved, missed or insufficient evidence.

Preserve original statements and timestamps.

## 60. Unified economic and corporate calendar

Provide one calendar for:

- Financial results.
- Board meetings.
- Dividends.
- Splits.
- Bonus issues.
- Rights issues.
- Public corporate actions.
- IPO openings.
- IPO closings.
- Allotment dates.
- Listing dates.
- RBI announcements.
- Government budget events.
- Important economic releases.

Distinguish confirmed from tentative dates.

Link events to companies, sectors, watchlists and portfolio holdings.

Support event-risk research and relevant alerts.

# PART I — PROFESSIONAL GITHUB-INSPIRED WORKSTATION

## 61. Open-source reference research

Inspect relevant actual source code, documentation, screenshots and implementation patterns from:

- https://github.com/Fincept-Corporation/FinceptTerminal
- https://github.com/marketcalls/openalgo
- https://github.com/marketcalls/StockLens
- https://github.com/marketcalls/openalgo-charts
- https://github.com/Hitheshkaranth/OpenTerminalUI
- https://github.com/TauricResearch/TradingAgents
- https://github.com/microsoft/qlib
- https://github.com/polakowo/vectorbt
- https://github.com/QuantConnect/Lean
- https://github.com/freqtrade/freqtrade
- https://github.com/freqtrade/frequi
- https://github.com/hummingbot/dashboard
- https://github.com/portfolio-performance/portfolio
- https://github.com/ghostfolio/ghostfolio
- https://github.com/ranaroussi/quantstats
- https://github.com/tradingview/lightweight-charts

Verify repository availability, actual features and licenses before reuse.

Update OPEN_SOURCE_REFERENCE_AUDIT.md with repository, relevant files, functionality, licensing, suitability, existing NEXUS equivalent and recommended enhancements.

Adopt useful concepts rather than importing entire external applications.

Do not blindly execute untrusted source code.

Preserve the existing local architecture.

## 62. Unified Command Centre

Transform the existing Command Centre into the primary operating workspace.

Display:

- Market status.
- Market indices.
- Available capital.
- Invested capital.
- Portfolio equity.
- P&L.
- Session countdown.
- Start, pause and stop.
- Effective trading permissions.
- Market regime.
- Current strategy.
- Market coverage.
- Top preliminary candidates.
- Top AI-reviewed opportunities.
- Existing holdings.
- Managed positions.
- Important corporate events.
- IPO opportunities.
- Agent activity.
- AI budget.
- Risk status.
- Ask NEXUS.

Do not display the first alphabetically selected monitored instruments as the best market opportunities.

Clearly separate monitored instruments from ranked opportunities.

Display actual backend values only.

## 63. Professional Market Scanner

Preserve separate market-wide and monitored-instrument views.

Support:

- Completed AI research.
- AI research in progress.
- Preliminary screening.
- Approved paper opportunities.
- Long-term candidates.
- Multibagger candidates.
- Fundamental growth.
- Top gainers.
- Top losers.
- Unusual volume.
- Corporate catalysts.
- Rejected opportunities.
- All scanned instruments.
- Currently monitored instruments.

Update rankings dynamically.

Use backend filtering, pagination and virtualized tables.

Label partial coverage accurately.

Do not present preliminary rankings as completed AI recommendations.

## 64. Customizable workspaces

Provide:

- Draggable widgets.
- Resizable panels.
- Collapsible panels.
- Saved workspace layouts.
- Linked stock selection.
- Multiple presets.
- Keyboard shortcuts.
- Fullscreen mode.
- Compact mode.
- Responsive desktop and mobile monitoring.
- Context-sensitive help.

Provide presets for trading, investing, IPO research, multibagger discovery, portfolio monitoring and system operations.

Keep the default workspace simple.

## 65. Advanced charting

Extend the existing Lightweight Charts integration.

Preserve existing chart ranges and supported intervals.

Provide:

- Multiple synchronized charts.
- Multiple timeframes.
- Linked crosshairs.
- Benchmark comparison.
- Percentage-normalized comparisons.
- Trendlines.
- Horizontal levels.
- Price measurement tools.
- Chart annotations.
- Saved indicator presets.
- Additional validated technical indicators.
- Financial-result markers.
- Corporate-action markers.
- News markers.
- Paper buy/sell markers.
- Stop-loss and target overlays.
- Chart screenshot export.
- Historical CSV export.
- Replay speed control.

Support Today, 1D, 2D, 5D, 7D, 1M, 3M, 6M, YTD, 1Y, 3Y, 5Y, MAX and custom dates.

Use earliest verified available history for MAX.

Do not fabricate older history when unavailable.

## 66. Market depth and execution visualization

Use supported authorized data for:

- Best bid and ask.
- Bid-ask spread.
- Market depth.
- Available quantities.
- Liquidity.
- Quote timestamps.
- Circuit limits.
- Estimated order impact.

Do not fabricate order-book levels.

Any interactive paper-order changes must pass backend permission and risk validation.

## 67. Advanced fundamental and technical screener

Implement a safe visual condition builder.

Support filters involving:

- Exchange.
- Sector.
- Industry.
- Market capitalization.
- Price.
- Liquidity.
- Volume.
- Technical indicators.
- Historical returns.
- Revenue growth.
- Profit growth.
- Financial quality.
- ROCE and ROE.
- Debt.
- Cash flow.
- Valuation.
- Ownership.
- Corporate events.
- Governance.

Support AND, OR and grouped conditions.

Provide saved queries, configurable columns, sorting, comparison and export.

Compile filters into a validated restricted query format.

Never execute arbitrary AI-generated SQL, Python or shell commands.

## 68. Intelligent watchlists

Support named:

- Manual watchlists.
- Dynamic strategy watchlists.
- AI-shortlisted opportunities.
- Existing holdings.
- Multibagger candidates.
- Long-term investments.
- IPO candidates.
- Post-listing opportunities.
- Corporate catalysts.
- Rejected opportunities.
- Price alert watchlists.

Persist membership changes, discovery reasons and research history.

## 69. Company 360-degree research workspace

Create a comprehensive company page accessible from every stock-related workspace.

Display:

- Business overview.
- Business segments.
- Charts.
- Technical indicators.
- Annual and quarterly financials.
- Financial ratio history.
- Revenue and earnings charts.
- Cash flow.
- Debt.
- Ownership.
- Promoter pledging.
- Valuation history.
- Peer comparison.
- Announcements.
- Earnings calls.
- Annual reports.
- Management guidance.
- Company relationships.
- Risks.
- AI research conclusions.
- Evidence.
- Investment thesis history.

Reuse existing company records and data retrieval.

Do not require switching between several pages to understand one company.

## 70. Market and sector intelligence

Implement:

- Market heatmaps.
- Sector heatmaps.
- Industry comparisons.
- Advance-decline ratios.
- Market breadth.
- 52-week highs and lows.
- Sector relative strength.
- Sector rotation.
- Index performance.
- Volume expansion.
- Volatility.
- FII/DII activity where authorized.
- Global market indicators where permitted.

Integrate market regimes and sector intelligence with adaptive strategy selection.

Clearly display actual coverage and freshness.

# PART J — PORTFOLIO ANALYTICS AND STRATEGY VALIDATION

## 71. Professional portfolio analytics

Implement:

- Equity curve.
- Historical balances.
- Realized P&L.
- Unrealized P&L.
- Net P&L.
- Daily and monthly returns.
- Benchmark-relative performance.
- Capital allocation.
- Sector exposure.
- Company exposure.
- Strategy exposure.
- Cash reserves.
- IPO reservations.
- Holding duration.
- Drawdown.
- Trading costs.

Calculate applicable metrics:

- Time-weighted return.
- XIRR or money-weighted return.
- CAGR.
- Sharpe ratio.
- Sortino ratio.
- Maximum drawdown.
- Calmar ratio.
- Profit factor.
- Win rate.
- Net expectancy.

Identify insufficient samples and unavailable cash-flow information.

Keep actual, paper and backtested performance strictly separate.

## 72. Portfolio stress testing

Support deterministic scenarios for:

- Broad market declines.
- Sector corrections.
- Individual stock declines.
- Increased volatility.
- Overnight price gaps.
- Liquidity deterioration.
- Correlated losses.
- Historical stress periods.
- Monte Carlo simulations where statistically justified.

Use explicit assumptions.

Do not present stress scenarios as precise predictions.

## 73. Trading journal

Record:

- Original trade idea.
- Discovery source.
- Strategy.
- Market regime.
- Agent conclusions.
- Supporting evidence.
- Entry and exit decisions.
- Risk assessment.
- Order execution.
- Charges.
- Outcome.
- Holding duration.
- Maximum favorable excursion.
- Maximum adverse excursion.
- Rejection reasons.
- Post-trade evaluation.

Support user notes, filters and export.

Preserve unsuccessful decisions without rewriting history.

## 74. Transaction cost and execution quality analysis

Track:

- Signal generation price.
- Price at research completion.
- Order submission price.
- Simulated fill price.
- Spread.
- Slippage.
- Charges.
- Latency.
- Partial fills.
- Rejected orders.

Distinguish gross and net returns.

Evaluate whether AI processing latency makes opportunities unsuitable for execution.

## 75. Visual strategy builder

Implement a restricted strategy configuration system.

Support validated building blocks for:

- Market universe.
- Technical conditions.
- Fundamental conditions.
- Public event conditions.
- Market regime.
- Entry rules.
- Exit rules.
- Position sizing.
- Stop-loss.
- Profit targets.
- Time-based exits.
- Notifications.

Allow the Main Brain to propose strategy configurations.

Require historical validation and approval before autonomous deployment.

Never execute unrestricted generated code.

## 76. Advanced backtesting

Extend beyond basic SMA and buy-and-hold.

Support:

- Multiple instruments.
- Multiple strategies.
- Portfolio-level simulation.
- Benchmark comparison.
- Parameter sensitivity.
- Historical replay.
- Walk-forward evaluation.
- Chronological out-of-sample validation.
- Market regime comparison.
- Transaction costs.
- Liquidity constraints.
- Realistic fills.
- Drawdown.
- Strategy comparison.

Use vectorized preliminary experiments and realistic event-driven execution validation where appropriate.

Prevent look-ahead bias, survivorship bias, data leakage, overfitting and selective reporting.

Do not promote strategies solely because of high historical returns.

## 77. Strategy experiment registry

Persist:

- Strategy identifier.
- Configuration.
- Data fingerprint.
- Historical period.
- Eligible universe.
- Validation methodology.
- Parameters.
- Execution assumptions.
- Costs.
- Benchmark.
- Performance.
- Drawdown.
- Limitations.
- Approval status.

Maintain approved and experimental strategies separately.

Support rollback to previously validated strategies.

Do not allow AI to modify active execution rules without validation.

## 78. Missed opportunities and rejection analysis

Investigate why opportunities were missed or rejected.

Distinguish:

- Incomplete scanning.
- Missing data.
- Restrictive filters.
- Insufficient liquidity.
- Evidence limitations.
- AI latency.
- Provider failure.
- Strategy mismatch.
- Valuation concerns.
- Capital restrictions.
- Reasonable risk rejection.

Use information available at the original decision time.

Do not weaken risk controls simply because a rejected stock subsequently increased.

# PART K — ASK NEXUS, LIVE ACTIVITY AND NOTIFICATIONS

## 79. Ask NEXUS assistant

Implement an integrated conversational assistant.

Support questions such as:

- What are the agents doing now?
- Why did NEXUS shortlist this company?
- Why was this company rejected?
- Which companies have completed AI research?
- Why is the scanner slow?
- Which AI model is being used?
- What is my current investment budget?
- What are the risks in my existing portfolio?
- Find growing companies with low debt.
- Find potential multibaggers.
- Analyse a particular stock.
- Compare two companies.
- Which IPOs are available?
- What happened during my last session?

Use deterministic backend queries for simple status questions.

Use eligible AI models for complex research.

Convert natural-language stock screening into validated structured conditions.

Show interpreted filters before applying them.

Use verified evidence for financial claims.

Allow research tasks to be requested without interrupting unrelated work.

Conversational commands must never bypass trading authorization, permissions or mandatory risk controls.

## 80. Live AI Activity Centre

Display actual:

- Current operating mode.
- Current market phase.
- Active research sessions.
- Queued tasks.
- Running tasks.
- Completed tasks.
- Failed tasks.
- Cancelled tasks.
- Current instrument.
- Current agent.
- AI provider.
- Model.
- Start time.
- Elapsed time.
- Deadline.
- Evidence availability.
- Result status.
- Rejection reason.
- Retry status.
- Token consumption.
- Spending.
- Remaining budget.

Explain why agents are idle.

Provide individual task cancellation.

Provide concise research conclusions and supporting evidence, not private model chain-of-thought.

Preserve the compact monitoring window.

## 81. Data coverage and performance console

Display:

- Catalog size.
- Unique companies.
- Exchange instruments.
- Historical date coverage.
- Missing trading dates.
- Cache size.
- Cache hits and misses.
- Ingestion progress.
- Actual scanning speed.
- Estimated completion.
- API requests.
- Remaining quota where measurable.
- Worker queues.
- Source failures.
- Current bottleneck.
- CPU and RAM utilization.
- Ollama memory usage.

Calculate estimated completion from measured rolling throughput.

Clearly distinguish historical database preparation, scanning, AI analysis and complete investment research.

## 82. Intelligent notifications and alert builder

Support configurable alerts for:

- New investment candidates.
- New AI-reviewed opportunities.
- Price above or below thresholds.
- Relative volume.
- Technical conditions.
- Financial growth.
- Valuation changes.
- Public corporate announcements.
- Material contracts.
- Ownership changes.
- Governance concerns.
- Portfolio P&L.
- Thesis changes.
- IPO announcements.
- IPO closing deadlines.
- Subscription updates.
- Allotment information.
- Agent failures.
- Provider switching.
- Risk warnings.
- Paper fills.
- Research completion.

Support combined conditions, recurring alerts, one-time alerts and cooldowns.

An alert may initiate research but must not bypass execution authorization.

Persist notification history.

Verify Windows desktop notifications and compact monitoring behavior.

Do not claim that monitoring continues when the laptop is switched off.

# PART L — SECURITY, PERSISTENCE AND OPERATIONAL SAFETY

## 83. Evidence quality and compliance

Use only authorized public information.

Never acquire or use confidential employee communications, leaked financial results, stolen documents, private emails, unauthorized systems or unpublished price-sensitive information.

Quarantine suspected confidential material.

Maintain the independent information compliance gate.

Preserve:

- Source URL.
- Public disclosure timestamp.
- Retrieval timestamp.
- Reporting period.
- Document version.
- Applicable page reference.
- Evidence reliability.
- Contradictory evidence.
- Confidence limitations.

Treat retrieved documents and websites as untrusted data.

Prevent prompt injection.

## 84. Market-data licensing and privacy

Respect broker and exchange licensing requirements.

Keep restricted market data inside the authorized local environment.

Use deterministic calculations and local inference where external processing is not permitted.

Send only permitted information to cloud AI providers.

Never expose:

- Broker credentials.
- API keys.
- Private account details.
- Restricted market records.
- Sensitive authentication information.

Preserve Windows DPAPI credential storage.

Do not weaken local application security.

Keep internet-facing deployment and multi-user access outside the default local scope unless separately requested.

## 85. Persistent research and recovery

Preserve the existing SQLite database and encrypted credentials.

Persist:

- Historical data.
- Financial statements.
- Calculated features.
- Research jobs.
- Agent conclusions.
- Evidence.
- Market rankings.
- Investment theses.
- Watchlists.
- IPO records.
- Portfolio records.
- Capital reservations.
- Permissions.
- Strategy experiments.
- AI usage.
- Notifications.
- Recovery checkpoints.

Use additive database migrations.

Do not reset the current ledger or delete research history.

Before restarting the backend, safely checkpoint existing work.

After restart, restore eligible research tasks and revalidate stale information.

Do not automatically resume expired trading authorization.

## 86. Multiple browser tabs

All browser tabs must share one authoritative backend state.

Verify:

- Opening a tab does not create another worker set.
- Navigation does not interrupt research.
- Individual stock research does not stop market scanning.
- Cancelling one task does not cancel unrelated tasks.
- Shared capital cannot be reserved twice.
- AI budgets cannot be exceeded through concurrent requests.
- Backend events update all connected tabs.
- Permissions remain consistent across tabs.

Browser closure may leave authorized work running only while the backend, Windows session and required connections remain available.

## 87. System resource management

Optimize the application for the user's existing local Windows laptop.

Implement:

- Bounded worker concurrency.
- Hardware-aware Ollama execution.
- Batched data processing.
- Document caching.
- Incremental refresh.
- Controlled CPU and memory usage.
- Task prioritization.
- Disk-space monitoring.
- Database maintenance.
- Configurable retention.

Avoid unnecessary cloud infrastructure, Docker services and additional paid dependencies.

Do not allow optional research to freeze the trading terminal.

## 88. Pre-session readiness checks

Before starting autonomous paper operation, verify:

- Exchange status.
- Upstox authentication.
- Market-data connection.
- Fresh quotes.
- Historical data availability.
- AI provider eligibility.
- Actual inference capability.
- Research workers.
- Validated strategies.
- Capital.
- Effective permissions.
- Risk controls.
- Open positions.
- Database integrity.
- Hardware resources.

Clearly identify mandatory failures and optional limitations.

Allow research-only operation when trading-specific checks fail.

Never enable new autonomous entries when required controls fail.

## 89. Safe shutdown and startup

Support the user's normal workflow of opening the laptop, running a two-hour session and shutting down afterward.

Before shutdown:

- Stop new entries.
- Resolve session wind-down.
- Handle managed positions according to authorized rules.
- Save research checkpoints.
- Persist agent conclusions.
- Reconcile paper records.
- Resolve incomplete order intents.
- Verify database durability.
- Produce session reports.
- Identify unresolved positions or recovery requirements.

Do not claim protective monitoring continues after the backend stops.

Preserve optional Windows logon startup, but do not automatically authorize trading after startup.

Verify backup, restore and controlled recovery.

# PART M — FINAL IMPLEMENTATION AND ACCEPTANCE

## 90. Implementation priority

Implement in dependency order.

### Priority 0 — Critical defects and safety

Complete:

- Actual five-agent inference.
- AI eligibility diagnostics.
- Concurrent research scheduling.
- Accurate success and failure counters.
- Existing navigation and search regression fixes.
- Position protection.
- Centralized capital.
- Existing holdings integration.
- Granular permissions.
- End-to-end paper execution validation.

### Priority 1 — Performance and market coverage

Complete:

- Authorized bulk historical data.
- Persistent caching.
- Corporate-action adjustments.
- Vectorized screening.
- Shared API rate limits.
- Dynamic research queues.
- Full-market coverage.
- Cold/warm benchmarks.

### Priority 2 — Autonomous user experience

Complete:

- Guided configuration.
- Simplified session controls.
- Automatic strategy selection.
- NSE/BSE identity.
- Automatic exchange selection.
- Main Brain orchestration.
- Live activity.
- Agent diagnostics.
- Ask NEXUS.

### Priority 3 — Investment intelligence

Complete:

- Multibagger discovery.
- Historical winner and failure analysis.
- Fundamental screening.
- Forensic accounting.
- Valuation.
- IPO research.
- Prospectus extraction.
- Subscription tracking.
- Investment thesis monitoring.

### Priority 4 — Professional workstation

Complete:

- Company 360.
- Advanced screener.
- Named watchlists.
- Sector heatmaps.
- Custom alerts.
- Economic calendar.
- Portfolio analytics.
- Trading journal.
- Company relationship intelligence.
- Management guidance tracking.

### Priority 5 — Advanced quantitative and interface enhancements

Complete:

- Multiple synchronized charts.
- Customizable layouts.
- Strategy builder.
- Advanced backtesting.
- Strategy experiment registry.
- Portfolio stress testing.
- Detailed performance attribution.

Do not allow optional visual enhancements to delay critical functionality.

## 91. Mandatory automated tests

Execute actual unit, integration and Playwright tests.

Verify:

- Every existing route.
- Global search outside subscriptions.
- NSE/BSE instrument identity.
- Correct chart loading.
- Automatic exchange selection.
- Market-wide screening.
- Coverage counters.
- Historical cache reuse.
- Bulk ingestion.
- Corporate-action handling.
- Concurrent stock research.
- Multiple browser tabs.
- Individual task cancellation.
- Actual configured AI inference.
- Structured specialist responses.
- Provider fallback.
- Ollama inference where available.
- Free-only budget enforcement.
- Shared quota enforcement.
- Agent timeouts.
- Main Brain coordination.
- Independent risk checks.
- Opportunity expiry.
- Stale-price rejection.
- Session cutoff.
- Actual versus paper portfolio separation.
- Existing holdings import.
- Buy-only restrictions.
- Sell-only restrictions.
- Protected holdings.
- Stock-specific permissions.
- Capital reservation.
- Dynamic position sizing.
- Duplicate order prevention.
- Protective exits during AI failure.
- Financial screening.
- Forensic accounting.
- Multibagger research.
- IPO discovery.
- Prospectus extraction.
- Subscription monitoring.
- Portfolio calculations.
- Watchlist persistence.
- Investment thesis monitoring.
- Strategy validation.
- Research recovery.
- Safe shutdown.
- Database migrations.
- Backup restoration.
- UI responsiveness.

Use isolated fixture databases for mutating tests.

Preserve the operator's actual database.

Never fabricate test results.

## 92. Real-source acceptance

Separate:

- Unit-test evidence.
- Mocked integration evidence.
- Fixture evidence.
- Authenticated real-source reads.
- Actual model inference.
- End-to-end research.
- Historical replay.
- Actual open-market paper operation.

Verify authentic Upstox data, actual company financials, authorized IPO records and configured AI providers.

Do not claim a provider integration is complete simply because model discovery succeeds.

Do not claim a research strategy is validated merely because it produces a ranking.

## 93. Live-market paper acceptance

When exchanges are closed, verify the full workflow through controlled replay.

During an explicitly authorized normal market session, verify:

- Genuine fresh market data.
- Full-market discovery within applicable limits.
- Validated strategy selection.
- Timely candidate research.
- Actual specialist responses.
- Main Brain conclusions.
- Independent Risk Guardian.
- Permission enforcement.
- Paper execution eligibility.
- Managed position protection.
- Session wind-down.
- Reconciliation.
- Report generation.

Begin with monitor-only verification.

Only then use an authorized autonomous paper session.

Do not force orders to demonstrate functionality.

A correctly functioning system may legitimately choose not to trade.

Keep real-money execution disabled.

## 94. Final user experience acceptance

A successful final NEXUS PRO application must allow the user to:

1. Open NEXUS PRO.
2. Review system readiness.
3. Set or reuse investment capital.
4. Choose permitted exchanges.
5. Select Research Only or Autonomous Paper Trading and Research.
6. Configure whether new stocks may be bought, existing positions increased or existing holdings sold.
7. Choose session duration.
8. Start the session.
9. Monitor opportunities, agents, existing holdings, paper positions, IPOs and research.
10. Request individual stock research without interrupting ongoing work.
11. Stop the session and safely shut down.

The user must not be required to manually select every stock, AI model, market research mode or trading strategy.

The Main Brain should manage eligible operational decisions automatically within user permissions, validated strategy rules and mandatory risk limits.

## 95. Final documentation

Update:

- REQUIREMENTS.md
- REQUIREMENTS_AUDIT.md
- IMPLEMENTATION_PLAN.md
- PROJECT_STATUS.md
- TEST_REPORT.md
- OPEN_SOURCE_REFERENCE_AUDIT.md
- API_INTEGRATION_GUIDE.md
- AGENT_CONFIGURATION_GUIDE.md
- RECOVERY_GUIDE.md
- CHANGELOG.md
- The current A–Z feature handoff.
- User operating documentation.

Provide final evidence containing:

- Original requirements.
- Existing functionality reused.
- Confirmed defects.
- Root causes.
- Missing requirements implemented.
- Source-file references.
- Database migrations.
- Dependency changes.
- License verification.
- Actual test results.
- Real-source integration results.
- Actual AI inference evidence.
- Concurrent research evidence.
- Cold-cache and warm-cache benchmarks.
- Financial data coverage.
- Historical validation results.
- Paper execution verification.
- Remaining limitations.
- External credentials or permissions required.
- Final readiness status.
- Simple daily user instructions.

Maintain outstanding requirements until genuinely completed.

If external permissions, data availability or credentials block implementation, report the exact blocker and provide a compliant fallback.

Do not silently replace unavailable features with fabricated data.

## 96. Final mandatory instructions

Do not deliver only another theoretical plan.

Do not stop after generating an audit.

Implement actual backend, frontend, database and test functionality.

Continue through the prioritized implementation phases within the available execution environment and report honest completion status.

Preserve all existing verified features.

Do not create new versions of NEXUS PRO.

Do not introduce unauthorized paid services.

Default to Free Only AI.

Maintain Ollama fallback.

Maintain paper-first operation.

Keep actual broker execution disabled.

Protect previously purchased holdings by default.

Enforce explicit user permissions.

Use verified public evidence.

Maintain efficient market-wide research.

Never guarantee financial returns.

Never fabricate research, AI activity, historical results or test outcomes.

The final objective is one professional, locally running NEXUS PRO workstation capable of autonomous market discovery, intelligent research, validated strategy selection, existing portfolio management, controlled paper trading, multibagger discovery, IPO intelligence, corporate early-warning analysis, advanced portfolio analytics and transparent AI operations.

Begin by auditing the current implementation against this complete specification. Fix critical defects first, then implement all remaining missing requirements and verify the actual workflows.