# NEXUS PRO · Phase A and B implementation report

7 December 2026 · Windows · SQLite schema 14

Phase A was verified before the workspace redesign began. The combined build passed the isolated Python and browser checkpoints. Deployment of its backend to the manually managed port 8001 listener remains pending a process handover.

## Phase A · Critical functional fixes

| Approved task | Implementation and evidence |
| --- | --- |
| 1 · Freshness and closed-market presentation | The shell shows exchange status separately from price source and freshness. It distinguishes LIVE, STALE, HISTORICAL, MARKET CLOSED and UNAVAILABLE, with timestamps in IST. REST receipt time and last trade time are separate. Zero-volume or illiquid observations remain available for diagnosis and contribute zero executable coverage. The Phase A fixture verifies that a freshly retrieved illiquid record cannot authorize an entry. [Discovery](../backend/market_intelligence.py) · [Terminal](../backend/static/terminal.js) |
| 2 · Market-data intake | Full-depth tier sizes, the fast tier and concurrent REST work are bounded by configuration, provider limits and measured host resources. The existing rolling budget governs requests. The first completed batch can enter ranking while later batches run. Stream subscription updates validate caps and apply deltas. Fixtures cover resource limits, independent batch progress, quote ordering and depth eligibility. [Upstox client](../backend/upstox.py) · [Upstox V3 feed](https://upstox.com/developer/api-documentation/v3/get-market-data-feed/) · [Full quotes](https://upstox.com/developer/api-documentation/get-full-market-quote-v3/) · [Rate limits](https://upstox.com/developer/api-documentation/rate-limiting/) |
| 4 and 6 · Specialist routing and timing | Activity distinguishes missing verified evidence, unavailable routes, pending work, provider failures and validated votes. Candidate details expose recorded queue, evidence, provider round-trip, parse, retry and risk measurements when available. A SQLite reservation protects the first attempt of each eligible specialist from another role’s retries. Five valid approvals and deterministic risk are still required for autonomous paper entry. [Engine](../backend/engine.py) · [Provider router](../backend/ai_providers.py) · [Activity API](../backend/activity_routes.py) |
| 8 · Shortlist caps | The existing caps and cooldowns remain in effect. The shortlist records why candidates were dropped and exposes the capacity, use and available AI allowance. Fixtures exercise cooldown, review capacity and exhausted budget. [Engine](../backend/engine.py) · [P0 tests](../tests/test_p0_fixes.py) |
| 9 · Paper execution and protection | The engine uses observed ask and executable depth for entries, checks the shared charges and net risk, and prices protection from verified bid depth. A fresh priority REST quote provides a fallback. Protection remains pending if usable bid evidence is unavailable. A regression verifies a protective fill while new entries are stopped. Session wind-down and optional session cutoffs are resolved from the authorization. [Engine](../backend/engine.py) · [Session lifecycle](../backend/lifecycle.py) |
| Routing and accessibility | Restored `#performance`. Direct navigation, aliases, unknown-route recovery, history, reload, roving keyboard focus, tab activation, search Escape, and independent sidebar scrolling passed in Playwright. [Route registry](../backend/static/nexus-store.js) · [Navigation regression](../tests/workspace-navigation.e2e.mjs) · [WAI-ARIA tabs](https://www.w3.org/WAI/ARIA/apg/patterns/tabs/) |

The review removed the undeployed fixed opening buffer so the existing opening-range checks and session controls govern timing. The old stored opening field remains readable. The separate undeployed replay draft was retired in favor of the existing Backtest Laboratory and walk-forward service. This change did not retune scores or raise safety caps. The focused Phase A checkpoint finished with **30 passing tests**.

In the deterministic cost fixture, a ₹2,500 allocation and ₹50 maximum stop risk supported 20 shares. Starting from a ₹100 reference ask, the modeled entry was ₹100.10. The ₹98.10 stop and ₹104.10 target modeled exits at ₹97.98 and ₹103.97. Gross loss and reward before friction were ₹40 and ₹80. The test used 5 basis points each for slippage, market impact and exit spread. Cost assumptions came from the fixture, including the configured 10-basis-point brokerage.

| Leg | Brokerage | STT | Exchange | Stamp duty | GST | Total charges | Modeled fill friction |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Entry | ₹2.00 | ₹0 | ₹0.06 | ₹0.06 | ₹0.37 | ₹2.49 | ₹2.00 |
| Stop exit | ₹1.96 | ₹0.49 | ₹0.06 | ₹0 | ₹0.36 | ₹2.87 | ₹2.40 |
| Target exit | ₹2.08 | ₹0.52 | ₹0.06 | ₹0 | ₹0.39 | ₹3.05 | ₹2.60 |

The other per-leg charges rounded to zero. Modeled net downside was ₹47.76 and net upside was ₹71.86. The ratio of 1.505 passed the Phase A draft’s minimum net reward-to-risk rule of 1.5. Those are controlled inputs and simulated outcomes.

## Phase B · Six-workspace redesign

| Workspace | Primary workflow |
| --- | --- |
| Overview | See the authorized session mode, equity and cash, market coverage, recent decisions, actual research activity and position protection. Open the matching workspace from each status row. |
| Trading Terminal | Work from a linked instrument selection across charts, scanner and session controls. Open indicator, marker and replay controls as needed. Previous chart requests are cancelled when leaving the workspace. |
| AI Command Center | See active specialists, Main Brain and Risk Guardian. Follow candidate processing, inspect decisions and costs in a focus-managed drawer, and open technical event details on demand. The activity stream closes on departure before another opens. |
| Research Studio | Open Market Research, AI Buddy, Investment and IPOs, or Corporate Intelligence from one workspace. Direct links hydrate the same modules as tab navigation. |
| Portfolio & Analytics | Review paper positions and fills, Performance & Stress, recorded holdings or the existing Backtest Laboratory. The historical aliases remain valid. |
| Settings | Configure market data, AI providers, risk, fees and notifications. Review system health, storage and recovery. Checkpoint detail is expandable, and the notifications form has its own deep link. |

The compact header keeps PAPER MODE and Emergency Stop accessible. Desktop navigation and the main panel scroll independently. At narrow widths the rail opens over the workspace, keeps the footer accessible, and returns focus when dismissed. Shared reads coalesce concurrent requests, pollers are scoped to their active route, and browser history restores each workspace’s scroll position. The release uses the existing frontend, FastAPI, SQLite and pinned chart dependency.

## Verification

| Check | Result |
| --- | --- |
| Python | **152 passed in 49.49 s** on isolated test databases. The suite includes real-cost arithmetic, provider routing, independent protection, paper authorization, persistence and recovery. |
| Playwright navigation | **30 registered routes passed**. This includes all 29 previous routes and the new Notifications route, plus keyboard focus, back and forward, reload, search, unknown-route recovery, sidebar scrolling and a single activity WebSocket during rapid navigation. |
| Playwright workflows | The isolated browser run exercised chart controls, paper fills, settings persistence, backtesting, Live AI Activity, notification preferences, session exports, backup restore and process restart. |
| Chrome DevTools and responsive QA | The six workspace defaults and the restored Performance and Notifications views resolved to the expected modules. The updated isolated backend rendered **36 checks** at 1280×720, 1366×768 and 1920×1080 at native **100% and 125% browser zoom**. Chromium reported zero page or main-area overflow and zero console errors in the final matrix. Effective 125% CSS viewports were 1024×576, 1093×614 and 1536×864. The compact navigation regression also tested a 390 px viewport and a short desktop viewport. |
| API and schema compatibility | Both builds expose the same 121 documented HTTP method/path combinations. The production database reported schema 14, SQLite quick-check OK and zero foreign-key errors. |
| Production status | The deployment check found an idle session, no active research, no positions and zero unresolved orders. Shutdown preparation reached READY. The workstation’s restart script could not find a registered scheduled task for this manually launched instance. The execution tool rejected direct termination of the existing process. Port 8001 continued to serve the new static files with the older Python backend. Its later read-only smoke passed after reconnecting the authorized Upstox feed. Upstox reported CONNECTED with 304 subscriptions after hours. Overview showed MARKET CLOSED, 0 fresh observations and the previous scan’s actual timestamp. |

The browser workflows used a fixture under a separate port and database. No autonomous production session or production order was started. The final verification does not establish open-market quote coverage, autonomous paper fills, latency under real market activity, or a trading edge.

## Screenshots

| Workspace | Before at Stage 1 | After against the updated isolated backend |
| --- | --- | --- |
| Overview | [Before](../../nexus-stage1-audit/before-overview.png) | [1366 × 768](../../nexus-stage1-audit/phase-b-verified/overview-1366x768-100.png) · [125%](../../nexus-stage1-audit/phase-b-verified/overview-1366x768-125.png) |
| Trading Terminal | [Before](../../nexus-stage1-audit/before-terminal.png) | [1366 × 768](../../nexus-stage1-audit/phase-b-verified/terminal-1366x768-100.png) · [125%](../../nexus-stage1-audit/phase-b-verified/terminal-1366x768-125.png) |
| AI Command Center | [Before](../../nexus-stage1-audit/before-ai-center.png) | [1366 × 768](../../nexus-stage1-audit/phase-b-verified/ai-center-1366x768-100.png) · [125%](../../nexus-stage1-audit/phase-b-verified/ai-center-1366x768-125.png) |
| Research Studio | [Before](../../nexus-stage1-audit/before-research-studio.png) | [1366 × 768](../../nexus-stage1-audit/phase-b-verified/research-studio-1366x768-100.png) · [125%](../../nexus-stage1-audit/phase-b-verified/research-studio-1366x768-125.png) |
| Portfolio & Analytics | [Before](../../nexus-stage1-audit/before-portfolio.png) | [1366 × 768](../../nexus-stage1-audit/phase-b-verified/portfolio-1366x768-100.png) · [125%](../../nexus-stage1-audit/phase-b-verified/portfolio-1366x768-125.png) |
| Settings | [Before](../../nexus-stage1-audit/before-settings.png) | [1366 × 768](../../nexus-stage1-audit/phase-b-verified/settings-1366x768-100.png) · [125%](../../nexus-stage1-audit/phase-b-verified/settings-1366x768-125.png) |

[Full viewport result index](../../nexus-stage1-audit/phase-b-verified/viewport-results.json) · [Production after-hours Overview](../../nexus-stage1-audit/phase-b-production-overview-after-hours.png)

## Performance comparison

Three paired local Edge runs loaded the archived and current frontend against the same isolated backend at 1366 × 768, via a shared local proxy. The browser WebSocket connected in both builds. The proxy kept the archived frontend’s write requests away from the backend. The following values are medians unless marked as a maximum. Navigation measures hash change through two animation frames. Renderer CPU measures main-thread task time during an 11-second idle sample after setup. Memory is renderer JavaScript heap.

| Measurement | Before | After |
| --- | ---: | ---: |
| Idle renderer CPU time | 29.5 ms | 26.6 ms |
| JavaScript heap | 3.15 MiB | 3.17 MiB |
| DOM nodes | 7,079 | 6,893 |
| Idle API requests in 11 seconds | 4 | 4 |
| Workspace navigation | 29.7 ms | 26.6 ms |
| Slowest measured navigation | 32.8 ms | 33.6 ms |
| First contentful paint | 132 ms | 128 ms |

Median navigation improved in this sample. Idle API traffic stayed level and JavaScript heap rose slightly. An earlier benchmark with both WebSockets disconnected showed slower first paint after the change. The small fixture samples do not establish production throughput or memory gains. Production process CPU and RAM require an equivalent after-deployment sample. [Connected samples](../../nexus-stage1-audit/phase-b-performance-connected.json) · [Disconnected samples](../../nexus-stage1-audit/phase-b-performance-comparable.json)

## Rollback and handover

1. Before stopping or replacing a service, confirm the active session is empty, research is idle, the position list is empty, unresolved orders equal zero, and the recovery shutdown indicator is READY.
2. The [pre-change source archive](../../nexus-stage1-audit/phase-ab-rollback/pre-phase-ab-20261207T170727.zip) was checked against 128 source-file SHA-256 values. Its SHA-256 is `aeeb5372b46737249a6edc59adda86eccf404414e87c2061a02996c1886758dc`. It contains the files on disk before Phase A, including drafts that were newer than the already-running process. Inspect the archive diff before restoring both backend and frontend together. Keep the current build in a separate directory while restoring.
3. The pre-change database `data/backups/nexus-20261207T113726-4512ab3c.sqlite` passed integrity verification and isolated restore. Its SHA-256 is `39fb27dddc34cffc5b4b1d55c362519ea2f53af2daf8166216bf4a8b7cfb6367`. The pre-deployment database `data/backups/nexus-20261207T120022-16a2c992.sqlite` also passed isolated restore, with SHA-256 `bfd136b4df40af0902f5edf029e28c08af690711b7efec4c6af18c1cf19d0f3f`.
4. This release requires no schema migration. A code-only rollback keeps the current ledger and credential store. If ledger recovery becomes necessary, preserve the current ledger, verify the selected backup with the isolated restore command, and follow the [offline recovery procedure](../RECOVERY_GUIDE.md).
5. Once the old manual listener stops, run the existing local Uvicorn launch command from the project directory with the production database and no fixture environment. Check `/api/health`, PAPER mode, `live_execution_enabled=false`, the session and ledger state, SQLite schema and integrity, authenticated feed status, and the browser console. Start a new trading authorization only with explicit operator approval.
