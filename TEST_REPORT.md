# NEXUS PRO test report

## Baseline before Investor Analysis Stage 1 · 10 December 2026

`.venv` on Python 3.15.1: `python -m pytest -q` → 152 passed in 78.54 s. `npm ci` could not run (corporate TLS inspection: SELF_SIGNED_CERT_IN_CHAIN), so Playwright e2e was not run.


## Investor Analysis Stage 1 final verification · 10 December 2026

| Scope | Observed result |
| --- | --- |
| Python suite on the merged branch | `python -m pytest -q`: **405 passed**, 0 xfailed (baseline was 152 passed). |
| Playwright `tests/terminal.e2e.mjs` | PASS at 4 viewports against an isolated fixture server, including the `#chart-investor` Investor analysis card. |
| Playwright `tests/workstation-bugs.e2e.mjs` | Fails at its precondition: the offline fixture has no live market coverage. Environmental. This test predates Stage 1. |

## Phase A and B checkpoints · 7 December 2026

| Scope | Observed result |
| --- | --- |
| Phase A targeted regression | 30 passed. Checked quote age, exclusion of illiquid marks, per-role AI allowance, cost-aware fills, authorization and verified-bid protective fallback. |
| Combined Python suite | 152 passed in 49.49 s. Tests used isolated databases. |
| Route and accessibility browser test | 30 registered routes passed, including Performance & Stress and Notifications. Covered keyboard focus, browser history, alias reload, the compact rail, scroll isolation and a single active activity socket. |
| Stateful Playwright workflows | Passed chart controls, paper fills, settings, backtest, report export, notifications, verified restore and restart on fixture servers. |
| Chrome DevTools and viewport checks | All six primary workspaces passed at 1280×720, 1366×768 and 1920×1080 at 100% and 125% zoom against the complete isolated backend. The 36-check matrix recorded zero browser errors or unintended horizontal overflow. |
| Production | No autonomous session or production order. Shutdown reached READY with zero open positions and zero unresolved orders. Port 8001 still uses the older backend pending process handover. |

See the [full implementation report](docs/PHASE_AB_IMPLEMENTATION_REPORT.md) for the measurement methods, screenshots, benchmark data, and rollback checkpoints.

## Dashboard evidence and scheduling remediation · 7 December 2026

| Verification | Observed result |
| --- | --- |
| Python regression | **137 passed**. Added cases cover per-role evidence, completed-candle freshness and intake while a review is running. Existing cases cover quote limits, provider failover, independent research, costs and recovery. |
| Tata Power with authenticated Upstox and real inference | A fresh independent run in an isolated database completed all five specialist reviews in **20.96 s** using separately dated 4 December daily bars, financial data and verified news. LM Studio answered three roles and Groq answered two after fallback. Eight provider requests were dispatched and zero orders were created. |
| KAPSTON with actual market evidence | A separate isolated monitor-only run captured a quote with **0.3 s** trade age. All five specialists returned valid local reviews. Critical Review finished within **20.73 s** of its start, and Main Brain returned **HOLD**. Six dispatches included a bounded clarification. Zero orders were created. |
| Authenticated Upstox quote samples | The 250-listing batch returned in **137 ms** with 71 fresh, 173 stale and six missing. The 500-listing batch returned in **144 ms** with 136 fresh, 353 stale and 11 missing. These are two observed API requests, with different listing counts. |
| Edge control workflows | Browser regression passed for the chart, settings, backtest, notifications, session export, backups, process restart and paper fills in an isolated database. It rendered desktop and mobile viewports. |
| Production Edge smoke test | Read-only browser checks confirmed Live AI Activity displayed 8,872 of 8,872 listings attempted and the Autonomous Engine displayed the last scan and shortlist status. [Live AI Activity](docs/screenshots/dashboard-production-live-2026-12-07.png) · [Autonomous Engine](docs/screenshots/dashboard-production-engine-2026-12-07.png) |
| Production deployment and migration | The operator approved ending the active session. It ended with zero open positions and zero unresolved orders. Verified backup `nexus-20261207T071540-ea57c4a2.sqlite` preceded the upgrade. Schema **14**, the dispatch column and zero foreign-key errors were verified after startup. |
| Production market-data check | Upstox reconnected, the real test timestamp was persisted, and the REST batch size is **500** with the same **300** equity streaming allocation. The sampled production snapshot had 8,872 attempted, **1,834 fresh**, **6,896 stale**, and **142 unavailable**. Six AI routes were ready. |
| Real historical shadow replay | 251 Tata Power daily bars were evaluated with ₹10,000, existing NSE fees, ten basis points of spread and five of slippage. The challenger was rejected for limited out-of-sample evidence and insufficient expectancy or stability. The existing champion lost 10.12% on the holdout after ₹274.81 in charges and three closed trades. No configuration or position was promoted. |
| Market execution qualification | No actual production trade was placed. Controlled tests cover protection, risk rejection, fees, slippage, budgets and recovery. The real-data tests verify research and feed behaviour. |

## Local-first model backup · 7 December 2026

- **134 Python tests passed in 68.28 seconds**. Edge showed six eligible routes on the running workstation and the independent-research backup enabled.
- All five specialists produced actual, validated LM Studio responses against isolated controlled evidence. Five registered Gemini, Groq and OpenRouter profiles answered separate real synthetic provider diagnostics.
- In an isolated test with an unreachable local endpoint, all five specialists produced validated responses via Groq, including the first request's measured local-to-cloud switch. Both tests used separate SQLite files and produced zero orders.
- The pre-restart database backup was verified. Production readiness returned six eligible profiles, zero blocked specialists, the local route available and live execution disabled. Only the authorized independent-research cloud backup was enabled.

## AI Buddy company and holding follow-ups · 7 December 2026

- **132 Python tests passed in 46.75 seconds**. The regression covers the user's Tata Power wording, both purchase prices, follow-up context, unavailable AI, venue selection and absence of ledger or holdings writes.
- Edge verified the updated production page and API with read-only requests. An isolated 390-pixel browser reproduced both holding inputs, confirmed the dated calculations and opened the evidence workspace on Tata Power from a URL initially carrying another symbol. The sampled lookup and cached holding response took 2.51 and 1.44 seconds respectively.

## AI Buddy deployment repair · 6 December 2026

- The running workstation's Buddy conversations and alerts endpoints returned HTTP 200 after restart. Before restart, the Buddy conversations endpoint returned HTTP 404.
- Verified the pre-restart backup `nexus-20261206T171018-d99ed82f.sqlite`. The migrated database reported schema 13, all four Buddy tables and zero foreign-key errors. The existing scan continued under its original deadline and the Upstox WebSocket reconnected.
- Edge loaded the production Buddy page successfully. In an isolated database, the Research button submitted a question, streamed the expected scenario result and reopened the saved report after reload.

## Ollama outage fallback · 6 December 2026

- **131 Python tests passed in 29.21 seconds**. Isolated tests covered all five independent specialists using a projected cloud fallback, local-only routing to a loopback backup, cloud permission enforcement, and readiness reporting.
- Edge verified the independent research option starts disabled, persists when authorized, and is revoked when external evidence permission is removed.
- The new router sent a synthetic diagnostic to the configured Free Only Groq profile `openai/gpt-oss-120b`. Valid JSON arrived in **1,242 ms**. The diagnostic used an isolated database and no market, portfolio or private research evidence.
- The running workstation still had an active research job and external evidence processing disabled. No production model settings or paper records were changed.

## Dynamic discovery and NEXUS AI Buddy · 6 December 2026

| Evidence type | Observed result |
| --- | --- |
| Full Python suite | **125 passed in 29.97 s** with temporary databases. JavaScript syntax checks passed for the terminal, shared picker, discovery pane and AI Buddy. |
| Deterministic and mocked integration | The new tests use isolated SQLite files. They exercise a market larger than its subscriptions, coverage across restart, both exchange venues, a top-ranked unsubscribed instrument, listing changes, same-ISIN listings, stale execution rejection, Buddy clarification and multiple companies, cached pricing, provider failure, idempotent requests, chat restart, portfolio scenario and alerts. |
| Full-size exchange fixture | **8,872 of 8,872 listings attempted** in **36 batches** of at most 250, with **4.309 s** of local processing. The fixture supplied fresh quotes and skipped network and configured pacing delays. |
| Public Upstox master fetch | Both Suzlon listings resolved in **5.321 s** on the first public lookup. The warmed Infosys ISIN lookup returned both exchanges in **0.588 s**. This verifies public instrument search. |
| Edge and browser regression | Existing workstation E2E passed on 1366×768, 1920×1080, 2560×1440 and 390×844. The focused Buddy and scanner flows covered saving a BSE policy, reload persistence, official symbol lookup, accurate missing quote labelling, JSON export, price alert creation and cancellation, a paper stress scenario and desktop and mobile rendering. No page errors were recorded. Sampled browser runs took **0.779–4.270 s** for the growth scenario and **1.028–1.582 s** for the company card. These are individual observations using isolated databases. |
| Running workstation · read only | Port 8001 reported **8,872** catalog listings, **300** equity subscriptions plus four indexes, **4,145** successful historical observations from **4,245** attempts, and **0** eligible models out of five registered profiles. The WebSocket reported connected with closed equity segments. Live execution remained disabled. |
| Remaining verification | New build authenticated REST coverage, open-market streaming rotation, real-data paper fills and real specialist inference have no acceptance result. The existing running workstation and its database were left in place. |

[Desktop capture](docs/screenshots/buddy-desktop-1366x768.png) · [Mobile capture](docs/screenshots/buddy-mobile-390x844.png) · [Audit](docs/DISCOVERY_BUDDY_AUDIT.md)

## High-performance market intelligence

| Check | Observed result |
| --- | --- |
| Full Python suite | `python -m pytest -q` passed **120 tests in 38.30 seconds** with temporary databases. The existing paper, checklist, rotation and recovery regressions ran alongside archive ingestion, continuity, warm batching, selective scopes, fingerprint stability, stream deduplication, concurrent candle reuse and checkpoint resume. |
| Edge regression | `npm run test:e2e` passed the existing workstation workflows at four viewport sizes with an isolated fixture service. |
| Official archive and Edge | NSE 3 December UDiFF ZIP imported **2,792** eligible listings. The identical retry reported a duplicate. A separate Edge import populated 12 ranked rows in **641 ms** from upload through visible results on that run. No page errors were recorded. |
| Warm comparison | The original 300-stock fixture took **8.486 s**. The batched fixture took **0.165–0.183 s**. Warm processing of the full-size synthetic 8,872-stock cohort took **2.467–2.692 s** with zero external requests. Latest batch p50/p95/p99 was **68.03 / 153.01 / 183.27 ms**. |
| Running production, read only | The earlier backend reported 8,872 catalog listings, 300 equity subscriptions and live execution disabled. Its market data connection was up with closed segments and an aged last trade. AI readiness reported five registered profiles and zero eligible routes. |

Production startup, market-hours paper fills, real AI inference, licensed BSE archive coverage and end-to-end cold performance have no acceptance result from this phase. The browser screenshot shows the actual NSE file import in an isolated app. [Archive screenshot](docs/screenshots/research-archive-1366x768.png) · [Full audit](docs/MARKET_ENGINE_AUDIT.md)

## Deferred testing for paper capital rotation

Python AST parsing and the JavaScript syntax check were used for source verification. The test suite, browser workflows, market connection and production migration were deferred at the operator’s request. The previous phase’s 108-test result applies to the earlier schema 10 build. [New isolated test cases](tests/test_rotation.py)

## Workstation and paper controls · 6 December 2026

| Check | Evidence |
| --- | --- |
| Python regression suite | `python -m pytest -q` passed **108 tests in 33.69 seconds**. |
| Manual paper checklist | Mocked fresh exchange feed and a deterministic IST clock. The API rejected a missing approval, quantity change, elapsed approval and newly imposed issuer hold. One approved fill recorded its stop and target, the idempotent retry returned the original order, and the protective exit still worked while emergency stop was active. |
| Ledger and reports | Isolated tests checked a partial sale, fully closed position count, CSV/JSON output, including booked charges in net P&L, whole-share sizing, exact settlement, concurrent allocation and custom/sector scenarios with fixed cash. A disconnected quote remained unavailable. |
| Market data and research | Controlled tests checked persistent cache reuse across store reopen, retrieval of missing dates only, exclusion of a forming hourly candle, refusal of a new short, exact-venue fill events and handling of quotes without sector data. |
| Backup and migration | Verified and restored a temporary schema 9 backup, then upgraded both copies to schema 10. Preserved prior paper cash and order records and passed SQLite foreign-key checks. |
| Browser | Edge Playwright used temporary databases and separate ports. It exercised the four existing viewport targets, saved and reopened a watchlist, downloaded an actual CSV, ran stress and report controls, and checked the marker endpoint and toggles. The trend empty-state response was intercepted for browser testing. Backend trend arithmetic was tested separately. |

[Desktop portfolio reports](docs/screenshots/portfolio-reports-1366x768.png) · [Mobile watchlists](docs/screenshots/watchlists-390x844.png)

This phase used simulated fills and mocked exchange and trend observations. Exchange-hours paper execution, real-model reasoning for the five specialist agents and real corporate-action marker coverage require separate acceptance. Live execution remains disabled.

## India skill integration and workstation checks · 6 December 2026

| Check | Result |
| --- | --- |
| Source archive and installation | Verified the pinned ZIP hash and CRC. Parsed 24 upstream Python files as source and checked all 11 project-local Claude definitions. Each loaded definition is explicitly invoked by the operator. No Claude model request was made for this verification. |
| Python | `python -m pytest -q` passed **99 tests in 34.59 seconds**. Added tests for readiness and role eligibility, distinct approvals and stale validations, score threshold, close-only SELL handling, and completed opening range. |
| Existing Playwright | `npm run test:e2e` against an isolated Windows/Edge environment passed four viewport sizes plus the existing chart, paper ledger, configuration, backtest, activity, recovery and restart workflows. |
| New browser paths | Edge verified the Trading Session no-profile banner and AI Router navigation, the `INFY · BSE` terminal label, venue-specific setup submission, opening-range details and the 390 px viewport. The sampled BSE setup displayed **3/9 · AVOID**. |
| Schema and production boundary | The isolated app initialized schema 9. The existing operator workstation and credentials were not restarted or reconfigured for this phase. |

[Installed skills, exact files and test commands](docs/INDIA_SKILLS.md)

## Small-capital costs and execution safeguards · 6 December 2026

| Check | Environment | Observed result |
| --- | --- | --- |
| Python regression | Isolated Python bootstrap and temporary databases | **92 passed in 75.08 s.** Includes attributed cost totals, ownership and horizon handling, transactional stale-quote rejection, future-bar exclusion, DP deduplication, per-order partial-fee increments, and stage-time accounting. |
| Official tariffs and authenticated brokerage estimator | Upstox GET charges API on the saved Analytics credential | Eight NSE/BSE samples at ₹5,000 or ₹10,000 matched when using the observed 6 bps account setting and comparing the broker subtotal before separate DP. Sample NSE ₹5,000 intraday buy/sell charges were ₹3.88/₹4.98, and a ₹10,000 delivery sell was ₹33.98 before DP and its GST. The public Basic plan used by default is 10 bps. [Upstox pricing](https://upstox.com/brokerage-charges/) · [Calculator API](https://upstox.com/developer/api-documentation/get-brokerage/) |
| Order and tax fixtures | Isolated paper ledger, no network | Dated NSE rate boundary, BSE rate verification, cumulative partial-fill fee increments, once-per-ISIN/day delivery DP across NSE/BSE, immutable position product, same-session intraday wind-down and stale transaction rollback passed. The daily STT settlement helper has unit evidence. Production-style paper fills use estimated per-order charges. |
| New browser workflow | Real local Edge and authenticated Upstox candles | Backtest Laboratory loaded 24 bars from 4 December for the 120-minute intraday window. Risk & Controls displayed its saved fee inputs, and Portfolio displayed gross and net fields. Desktop and 390 px mobile checks passed without page errors. [Desktop](docs/screenshots/backtest-costs-1206.png) · [Mobile](docs/screenshots/backtest-costs-mobile-1206.png) |
| Database and broker boundary | Local Windows app with verified backup preflight | Pre-phase schema 7 backup `nexus-20261206T080130-5958c7e6.sqlite` verified and restored in isolation. Migrated schema 8 passed SQLite `quick_check`. Production health remained paper-only, with Upstox WebSocket connected, zero positions and zero orders. |

### Authenticated two-hour replay sample

The sample used eight complete dates per instrument from 24 November through 4 December 2026 for INFY, TCS and RELIANCE. Each of the 24 instrument-day observations per portfolio size started with fresh capital. The fixed SMA used ten 5-minute bars. The benchmark entered on the second bar and held until the final eligible open. Both closed at the last open before 11:15 IST, used the public Basic costs, and modeled 10 bps spread, 5 bps slippage and 5 bps market impact. These are modeled fills and frictions. No parameters were selected using sample results. The same market dates are shared across instruments and are not independent statistical trials.

| Starting capital and strategy | Profitable / losing / no trade | Gross P&L | Charges | Friction | Net P&L across the replays | Worst window |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| ₹5,000 · SMA | 2 / 17 / 5 | ₹25.70 | ₹268.49 | ₹296.96 | −₹539.75 | −₹67.98 |
| ₹10,000 · SMA | 2 / 17 / 5 | ₹78.50 | ₹643.76 | ₹711.30 | −₹1,276.56 | −₹144.46 |
| ₹5,000 · intraday buy and hold | 4 / 20 / 0 | −₹147.10 | ₹245.10 | ₹271.04 | −₹663.24 | −₹80.91 |
| ₹10,000 · intraday buy and hold | 4 / 20 / 0 | −₹349.30 | ₹575.70 | ₹636.08 | −₹1,561.08 | −₹169.63 |
| Retaining cash, either balance | 0 / 0 / 24 | ₹0 | ₹0 | ₹0 | ₹0 | ₹0 |

None of the SMA replays reached ₹25 net profit. Losses of at least ₹25 / ₹50 / ₹100 occurred in 11 / 3 / 0 of 24 windows at ₹5,000 and 15 / 12 / 5 of 24 at ₹10,000. No SMA window lost ₹250 or more. The intraday benchmark reached ₹25 in three windows at both balances, and ₹50 in three windows at ₹10,000. No benchmark window reached ₹100. This sample supports comparison with retaining cash. It is too small to establish strategy profitability, promotion eligibility or capital depletion risk.

The extension retains open acceptance for full contract-note reconciliation, realistic multi-fill order types, complete price leakage attribution, transactional rotation and its crash recovery matrix, and an explicitly authorized normal-market paper session using actual five-specialist output.

## Master specification · Research, holdings and paper safety · 6 December 2026

| Check | Environment | Observed result |
| --- | --- | --- |
| Python regression | `python -m pytest -q`, isolated bootstrap | **75 passed in 44.69 s.** Bootstrap DB and secret directory now use a temporary workspace before test collection. Existing working files, fixtures and external dependencies were reused. |
| Live-route navigation | `node tests/workstation-bugs.e2e.mjs`, Edge on port 8001 | Passed 20 sidebar routes, off-subscription `BSE:CHOLAHLDNG` search and chart, 1,157 recorded observations versus 300 monitored equities, scanner pagination and desktop/mobile assertions. |
| Existing browser workflows | `npm run test:e2e`, Edge and isolated fixture | Passed at 1366×768, 1920×1080, 2560×1440 and 390×844. Verified chart, simulated fills, settings, backtest, activity, notifications, exports, backup restore and process restart. |
| Concurrent research and authentic market data | `node tests/research-operations.e2e.mjs`, isolated SQLite copy, saved Analytics Token | Broad scan processed 16 instruments during the final two-tab run. Focused INFY loaded 4 December evidence and reached `FAILED` on model eligibility. It sent zero provider requests, received zero validated votes and generated no orders. Pausing, queued resumption and targeted cancellation were exercised. |
| Specialist inference accounting | Mock HTTP transport through the existing Engine and Router | Five, four and zero validated specialist returns produced `COMPLETE`, `PARTIAL` and `FAILED` respectively. Request dispatch and usable responses were counted independently. This test did not call a real model. |
| Holdings | Mocked Upstox account API and Edge CSV lifecycle | Verified static-IP rejection before network access, projected responses across five account views, last-good snapshot after an error, and manual and CSV persistence. The browser used a QA record in the isolated DB and verified the paper ledger was identical before and after. The production static-IP gate was off, so no real account API request was made. |
| Paper permissions and sizing | Simulated fresh feed and SQLite fixtures | A fresh quote alone failed without an active session. Manual buy-only and sell-only permissions, protected managed positions, duplicate request IDs, zero affordable units and competing orders sharing stop-risk headroom passed. A protective fill still succeeded with the discretionary emergency stop active. |
| Migration and recovery | Operator DB backup and isolated restore | `nexus-20261206T043455-f81e2430.sqlite` passed manifest verification and restored into an isolated file. The initial test invocation inherited the working database path and triggered schema initialization during import. The bootstrap was corrected and all 75 tests reran on temporary paths. Production had zero open positions, paper orders or unresolved execution intents at the restart. Schema 7 passed `quick_check`. |
| Production read-only connection | Live service, 6 December, closed market | Health reported paper mode and live execution disabled. V3 WebSocket reported `CONNECTED` with 304 received observations and 304 subscriptions at the sampled check. The isolated authenticated REST quote check returned HTTP 200, measured at 98 ms. |

Screenshots are [research and provider eligibility](docs/screenshots/research-blocked-provider-1206.png), [My Holdings desktop](docs/screenshots/my-holdings-1206.png) and [My Holdings mobile](docs/screenshots/my-holdings-mobile-1206.png). Actual five-model inference requires a permitted configured model and supporting evidence. Authenticated broker account reads require a registered static IP. Normal-market paper acceptance requires an explicitly authorized session during regular exchange hours. Whole-market benchmarks, real account access and normal-market paper acceptance remain open.

## Critical workstation regression · 6 December 2026

| Check | Observed result |
| --- | --- |
| Reproduced score and coverage defect | Original `/api/scanner` returned 300 monitored equities, led by alphabetically tied `STALE` values at 100. A follow-up check found the independent historical formula also tied multiple entries at 100. After both repairs, the sampled top five historical ranks were 90.12, 89.62, 89.24, 88.98 and 88.59. |
| Real off-subscription search and chart | Ctrl+K found `BSE:CHOLAHLDNG` outside the 300 monitored instruments. Selecting it by keyboard loaded the BSE candle chart, an authenticated timestamped quote and annual financials. Full-name lookup returned both venue identifiers despite the abbreviated provider catalog name. |
| Scanner paging and coverage | The final browser rerun displayed 1,157 of 8,872 eligible instruments processed in the authenticated historical snapshot. Page 2 and return to page 1 worked. The scanner reported the separate 300-instrument monitored count and partial coverage. |
| AI and risk grouping | SQLite fixtures tested >300 retrieved observations, stale-row exclusion, insertion of five valid specialist reviews, and continued exclusion from paper approvals. The production view reported that no opportunity in the observed scan had five complete specialist reviews. |
| Investment and navigation | Playwright passed all 19 sidebar destinations, direct `/#investment`, refresh, back and forward. Annual financials and real listed IPOs loaded. The original reported routing symptom did not reproduce in a fresh browser before the repair. No JavaScript exceptions or console errors in the dedicated check. |
| Data preservation | Pre-change SQLite backup verified and restored in isolation. The first active run had 1,067 processed instruments at its controlled checkpoint and reached 1,069 after resuming. A subsequent run resumed from 63 to 68 processed instruments. Zero open positions, zero unresolved order intents and no active trading session during the restarts. |
| Historical snapshot selection | A shorter research run on the same reference date had processed 68 instruments. The scanner still displayed the broader 1,157-instrument snapshot for 4 December. A fixture independently verifies that a shorter stopped run cannot displace broader same-date coverage. |
| Python regression | `python -m pytest -q` passed 67 tests in 24.29 seconds on the final backend. |
| Existing browser regression | `npm run test:e2e` passed four viewport sizes and the existing chart, paper fills, settings, backtest, activity, notification, export, backup and process restart workflows. The selector for workspace search now follows the destination link semantics. |

The dedicated Playwright assertions run with `node tests/workstation-bugs.e2e.mjs` against the locally running app. Screenshots are `corrected-command-centre.png`, `corrected-global-search.png`, `corrected-market-scanner.png` and `corrected-investment-intelligence.png` under `docs/screenshots`. Native Windows notification delivery, a completely processed 8,872-instrument sweep, and a new approved trade through authentic open-market AI and risk checks were outside the observed test conditions.

## Independent research and investment data · 6 December 2026

| Check | Environment | Observed result |
| --- | --- | --- |
| Completed-session research and closed-market order gate | Real Analytics credential, isolated SQLite, Sunday | INFY completed with 69 daily bars through 4 December. Price remained a historical close. Paper BUY returned 409. Orders and positions remained empty. |
| Full-market setup and real request sample | Real NSE/BSE Upstox catalog | 8,872 eligible instruments, 23 screened, 17 ranked and 6 filtered before deliberately stopping. A full sweep was not measured. |
| Timing, holiday, budgets, reopen and paper boundaries | Controlled Python fixtures | Ordinary weekend and weekday holiday, special-session timing, independent controls through end of trading, no after-hours orders, fresh-price revalidation, provider quota and free/paid authorization. |
| Company financials | Authenticated Upstox | INFY returned four annual and four quarterly periods. Annual income statement, balance sheet and cash flow were all available. Latest annual FY ended 31 March 2026 and latest quarterly period ended 30 September 2026. Publication timestamps were absent. |
| IPO discovery | Authenticated Upstox | Returned 25 upcoming, 10 open and 30 listed records on the first page. Three individual detail responses returned actual RHP or DRHP links. No account endpoint or IPO write was called. |
| Automated IPO updates | Authenticated Upstox and isolated status-change fixture | Background worker collected 25 upcoming, 10 open, 4 closed and 60 listed issues, for 99 unique observations. Its 2-page listed cutoff was reported as partial coverage. An isolated stage transition generated a single persisted notification after repeated refreshes. |
| Provider inference | Real free-tier diagnostics, isolated service | Groq `openai/gpt-oss-120b` 884 ms, Gemini `gemini-3.5-flash-lite` 1,987 ms, OpenRouter `nvidia/nemotron-3-ultra-550b-a55b:free` 10,761 ms. Each returned validated structured JSON in one attempt. No market evidence was sent and no paid models were called. |
| Comparable repeat research | Same isolated INFY, date, budgets, machine and 69 bars | Feature-cache misses/hits were 1/0 then 0/1. Poll-based wall times 2.88 s and 2.93 s, including evidence and worker timing. No speedup established. Fixture repeat verifies the persisted feature cache survives reopening SQLite and avoids instrument candle requests. |
| Real browser review | Edge, isolated authenticated server | Research findings and the Investment Intelligence financial and IPO list/detail views were inspected at desktop and mobile widths. Horizontal table overflow stays inside the table. |
| Final Python regression | `python -m pytest -q` | 64 tests passed in 25.95 seconds. |
| Final browser regression | `npm run test:e2e` | Passed desktop layouts at 1366×768, 1920×1080 and 2560×1440 and mobile at 390×844. Isolated workflows passed for research start/pause/resume/stop, valuation scenarios, charting, paper fills, Live AI Activity, settings, reports and restart/restore. |
| Production reload | Local Windows process | SQLite schema 5 passed `quick_check`. Health reported paper mode and disabled live execution. Upstox WebSocket connected and reported 304 ticks and 304 subscriptions at the sampled closed-market check. Scenario form returned 33.1% for three years with unchanged P/E and 10% assumed annual EPS growth. |
| Backup and migration | Existing operator SQLite plus isolated verified copy | Pre-change backup manifest and integrity verified. Fixture migrations preserved order ID, accounting and data across schema version 5 and an isolated restore. |

Screenshots are in `docs/screenshots` including `research-completed-1366x900.png`, `research-390x844.png`, `investment-1366x900.png` and `investment-390x844.png`. Whole-market cold/warm benchmarks, full open-market paper acceptance, native Windows notification visibility, point-in-time strategy validation, prospectus extraction and actual Ollama inference remain unverified.

## V2.2 · Market discovery, activity and reliability

| Check | Observed result |
| --- | --- |
| Python regression | 50 tests passed. New controlled tests covered distinct instrument counts, quote filters, BSE group mapping, suspension-series matching, actual subscription messages, Retry-After, stale and unvalidated proposal rejection, atomic fill events, notification redaction and replay, migration preservation, and holdout separation. |
| Browser | Playwright rendered four desktop and mobile sizes. It exercised the activity WebSocket, separate compact browser, fill details, notification preferences and unread state, JSON/CSV report downloads, as well as paper order and isolated restart regression. [Desktop activity](docs/screenshots/activity-1366x768.png) · [Mobile activity](docs/screenshots/activity-390x844.png) · [Compact monitor](docs/screenshots/compact-monitor.png). |
| Official instrument catalogs | The NSE/BSE files contained 8,872 eligible unique discovery identifiers after exchange-series and suspension matching. NSE contributed 3,600 and BSE 5,272. These represent the eligible discovery catalog. Live scan coverage stays unavailable until an active session processes quotes. |
| Authenticated Upstox | The V3 stream connected and supplied 304 ticks. The full quote endpoint returned authenticated responses for INFY on both NSE and BSE. The historical chart returned 75 prior-session bars while the market was closed. A separate read-only research check used 246 daily INFY candles across three chronological validation folds. The challenger failed its configured shadow criteria. |
| Database preservation | Verified pre-change backup `nexus-20261205T180832-ce821ebc.sqlite` by checksum, SQLite integrity and foreign-key checks, and an isolated restore. Fixture migration preserved prior cash and order data while applying schema versions 2 and 3. |
| Dependencies and Windows scripts | `pip check` reported no broken dependencies. PowerShell scripts passed parser checks. Native notifications and always-on-top positioning still need interactive Windows presentation checks. |

The trade, rotation, transition and failure-injection tests used controlled fixtures. No paid AI call, live order or open-market autonomous session was used during validation. Open-market coverage, licensed external inference, actuation after a Windows logon and production strategy promotion remain open acceptance checks.

## 0.6.0 · AI Router and historical data

| Check | Actual result |
| --- | --- |
| Python regression | 40 tests passed. Router tests exercised Windows DPAPI key storage and preservation, outbound Gemini discovery, zero rates, sanitized validation, model-specific 429, `Retry-After`, fallback, provider recovery, malformed output, unavailable Ollama and exclusion of unverified and paid models in free-only mode. Provider inference responses in these tests came from test transports. |
| Authenticated Upstox REST and V3 | Weekend INFY verification returned 75 historical 5-minute candles for 4 December, 375 across five sessions, 21 daily candles for 1M, 61 for 3M, 125 for 6M, 247 for 1Y, 262 weekly candles for 5Y, and 288 monthly candles for MAX. The authenticated V3 stream reported connected with 304 ticks received in the final check. The closed market labeled those quotes stale. |
| Authenticated provider discovery | Groq’s model catalog returned 11 model IDs with reported context limits using the already configured credential. Gemini key save and discovery were tested with a fixture credential. A real Gemini credential was absent from the local profile. Ollama was unavailable. No paid inference was run. |
| Browser | Playwright opened the running backend in Edge at 1366×768, 1920×1080, 2560×1440 and 390×844. The isolated workflow passed chart controls, technical indicator selection, configuration, router profile and priority persistence, session controls, verified backup restore and restart recovery. [Historical chart](docs/screenshots/command-1366x768.png) · [AI Router](docs/screenshots/ai-router-1366x768.png). |
| Dependencies | `python -m pip check` found no broken requirements. |

The current tests do not establish model quality on live financial evidence, actual paid or free inference entitlement, market-hours candle updates, or end-to-end autonomous execution against a currently open market.

## 0.5.0 · Session and recovery verification

- Lifecycle tests covered cumulative same-day losses, decimal fill accounting, transactional rollback, research leases and expiry, pause protection, interrupted sessions, FTS memory, persistent AI reservations, SQLite lock, low disk, corrupt backups and safe shutdown blocked by open positions. The browser workflow verified the backup in an isolated copy.
- The Windows process test closed the browser while the session remained active, terminated the isolated server process tree, and started a new backend with the same database. The previous session became **Interrupted**, no session started automatically, and the paper ledger, prior settings and emergency stop survived.
- PowerShell scripts passed parsing. Actual Windows Task Scheduler registration, logon restart and external outage notification are unverified. [Trading session](docs/screenshots/session-1366x768.png) · [Mobile session](docs/screenshots/session-390x844.png) · [Recovery diagnostics](docs/screenshots/recovery-1366x768.png).

## 0.4.0 · Corporate intelligence

- Initial live source pass persisted 20 PIB releases, 20 Federal Reserve releases and 10 World Bank trade observations. A second pass after restart added zero duplicate records. The official PIB URL redirected until the supported regional query was supplied. The resolved English RSS items omit publication timestamps, so those timestamps remain unset. Upstox-dependent data was waiting for a configured feed and SEC collection was disabled.
- Python suite passed 27 tests. Intelligence tests cover duplicate clustering, source independence, conflicts, publication freshness, content exclusion, holds including ISIN, protected exits, completed-bar integrity, year-over-year comparison, source parsers and local settings.
- Playwright passed with desktop and mobile captures and isolated browser checks for public-reference intake, evidence details, compliance hold and discard, and persistent settings after process restart. [Radar](docs/screenshots/intelligence-1366x768.png) · [Settings](docs/screenshots/intelligence-settings-1366x768.png).

## 0.3.0 · Upstox and automation

- `python -m pytest -q`: **20 passed**. `python -m pip check`: no broken requirements.
- `npm run test:e2e`: **passed**. Opened the local workstation in Edge at the three desktop sizes and mobile. Inspected the [Upstox connection panel](docs/screenshots/upstox-1366x768.png) and [autonomous engine](docs/screenshots/engine-1366x768.png). Tested credential masking and provider/engine navigation on the running target. Order mutations and restart tests ran against a separate fixture database.

- Public HTTPS connectivity passed for the official NSE and BSE compressed instrument masters. The requests returned 88,616 and 31,037 rows respectively. The default NSE selection resolved 300 equities plus four indices.
- The real Upstox V3 authorization endpoint responded HTTP 401 on a request without credentials. This verifies reachability only. The user's Analytics Token has not been entered locally, so authenticated REST and live WSS traffic are unverified.
- Local test coverage includes actual Windows DPAPI encryption, redacted malformed requests, cross-origin settings rejection, fixture binary Protobuf decoding with a mocked socket, documented read-only request construction, the account static-IP gate, stale and disconnected quotes, historical normalization, paper execution, unanimous approvals and blocking objections, timeout and invalid model output, token budget, duplicate proposal and protective sell during pause.
- Context7, OpenAI Docs, Playwright MCP and Chrome DevTools MCP were not exposed in this workspace. Official provider references were checked directly, and the installed Edge browser was exercised with the local Playwright test runner.
- Real provider inference, upstream authenticated entitlement, interactive OAuth exchange, Task Scheduler registration, sustained worker recovery and market-close risk behavior were not tested.

## 0.2.0 · Workstation

Executed against the local Windows workspace on 5 December 2026 with Python 3.14, the project's virtual environment and Playwright using installed Microsoft Edge.

| Check | Actual result |
| --- | --- |
| `python -m pytest -q` | 11 passed. Coverage includes paper-only health, bounded scanner scores, candle aggregation, WebSocket snapshots, all five roles, evidence veto, order price validation, risk cap, emergency pause, fill accounting, idempotency, concurrent oversell prevention, settings persistence and next-open backtesting. |
| `npm run test:e2e` | Passed. Rendered all specified desktop viewports and tested 390×844. Verified chart data load, symbol/timeframe selection, area and SMA controls, scanner search and CSV download, confirmed paper buy/sell, order pause, keyboard search, five-role review, persisted theme/density, rollback, equity-chart backtest and fresh-process persistence. |
| `python -m pip check` | No broken requirements found. |
| Live local target | Health endpoint reported `PAPER` and `live_execution_enabled: false`. Browser mutations used an isolated database, not the operational account. |

## Visual verification

- Desktop Command centre at [1366×768](docs/screenshots/command-1366x768.png), [1920×1080](docs/screenshots/command-1920x1080.png) and [2560×1440](docs/screenshots/command-2560x1440.png).
- [Mobile 390×844](docs/screenshots/command-390x844.png), [configuration](docs/screenshots/configuration-1366x768.png), [command palette](docs/screenshots/command-palette-1366x768.png) and [backtest](docs/screenshots/backtest-1366x768.png).
- Earlier runs found a title-parsing bug and document overflow at mobile width. The corrected captures render the complete heading and keep the horizontal scrolling inside navigation and ticker regions. The paper ticket sits below the chart at laptop height and is directly accessible from Portfolio & orders.
- The first isolated browser fill assertion raced the account refresh. Fill confirmation now follows the refresh attempt and the test waits for the updated position count.

## Outstanding validation

| Requirement | Evidence or remaining validation |
| --- | --- |
| Automatic background scanning and agent rejection | Passed for the local fixture and missing-evidence HOLD. |
| Agent timeout and stale quote rejection | Not tested. External analysis timeouts and real provider freshness are unimplemented. |
| Automatic account buys and protective sells | Unimplemented. Tests validate manual paper fills and independent backtest buys/sells only. |
| Duplicate orders | Passed for repeats with the same request ID. Broker reconciliation is unimplemented. |
| Emergency controls | Passed for the single manual-fill pause. Separate entry-cancel/protective-exit controls remain open. |
| Workspace persistence | Chart defaults and density persisted. Docked layouts and presets are unimplemented. |
| Broker disconnection | Unverified. Workstation reports disconnected because no broker adapter is connected. |
| Application restart | Passed for recent fills, cash, pause and configuration history. Forced power-loss and restore drills remain open. |
| Performance and accessibility | Width, chart dimensions and keyboard search verified. Sustained-load profiling and full accessibility audit remain open. |
