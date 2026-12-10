# NEXUS PRO · A–Z feature and validation handoff

**Snapshot date** 6 December 2026, India Standard Time.

The newest workspace change adds **Paper capital rotation** under **Portfolio & Orders**. Start an authorized paper session with **Close intraday**, manual buy and manual sell enabled. Select a managed position, its exit quantity and an eligible replacement. The scanner waits for its existing research and risk gates before selling, and the replacement can spend only confirmed sale proceeds. Cancelling after a confirmed sale leaves those proceeds in cash. Schema 11 and the new runtime flows await verification.

The latest extension adds saved watchlists, sector coverage, completed-candle reuse, chart markers, trend alignment, and Portfolio journal, stress and performance tools. A manual paper buy requires a current checklist approval. New autonomous fills display their recorded sizing. SQLite schema 10 was verified with temporary databases and a verified restore of a schema 9 fixture. The production observations below describe the earlier schema 8 run.

NEXUS PRO is a local Windows trading and investment research workstation. It uses authenticated Upstox market data, historical charts, SQLite, a configurable AI Router, independent research sessions and a simulated paper ledger. Live broker execution is disabled. The browser is the control surface for one local backend. Workers can continue while the browser is closed and the backend, Windows session and required connections remain available.

Use [REQUIREMENTS.md](REQUIREMENTS.md) and the [96-section master specification](docs/MASTER_SPECIFICATION_1206.md) as the acceptance contract. The latest dated sections of the [requirements audit](REQUIREMENTS_AUDIT.md), [project status](PROJECT_STATUS.md) and [test report](TEST_REPORT.md) distinguish production observations, mocked integrations and unfinished requirements.

| Workspace | Operating workflow |
| --- | --- |
| Portfolio & Orders | Select a date range, update performance or export the journal. Run a Nifty, custom or sector stress scenario. Select Fills to review the stored risk-sizing details where available. |
| Investment Intelligence | Create a saved list, then add NSE or BSE instruments and thesis notes. A completed research result can be copied into the selected list as provisional research. |
| Market Scanner | Select a classified sector tile to filter the opportunity list. Coverage depends on classified observations. |
| Trading Terminal | Toggle paper fill and corporate markers. Use Check trend to compare completed weekly, daily and hourly bars. A manual paper buy needs an active authorization, stop, target and recorded reason. |
| System & Logs | Review completed candle coverage and the latest day’s recorded persistent cache reuse. |

## 1. Current setup

| Item | Observed setup or shipped configuration |
| --- | --- |
| Local application | `http://127.0.0.1:8001/`. At 09:39 IST, `/api/health` returned `ok`, `PAPER`, and `live_execution_enabled=false`. |
| Installed toolchain | Python 3.14.0, Node.js 24.11.0 and npm 11.6.1 on the current Windows machine. |
| Pinned dependencies | FastAPI 0.165.2, Uvicorn 0.55.0, HTTPX2 2.18.0, Protobuf 7.36.2, WebSockets 17.4, Lightweight Charts 5.3.0, Playwright 1.65.2 and pytest 8.4.2. See [requirements.txt](requirements.txt) and [package.json](package.json). |
| Frontend | Static HTML, CSS and JavaScript served by FastAPI, with the pinned chart library served locally. Microsoft Edge is the tested Playwright channel. |
| Data store | `data/nexus.db` by default. SQLite schema 8 passed `quick_check`. The store uses WAL, foreign keys and `synchronous=FULL`. Default backup and isolated-restore directories are `data/backups/` and `data/restores/`. |
| Credentials | The backend stores Upstox and AI credentials in Windows DPAPI blobs under the current user’s `%LOCALAPPDATA%\NexusPro` directory. The SQLite file contains settings and operating records. Use the same Windows user to retain access to existing credentials. |
| Upstox snapshot | Analytics Token saved, V3 WebSocket `CONNECTED`, and dashboard prices `STALE` on Sunday. There were 304 subscriptions including indices and 8,872 catalog equities. These numbers describe different populations. |
| Session snapshot | Trading was `IDLE` and no research jobs were active after the safety-phase reload. The browser regression retained the earlier 1,157-instrument snapshot. Real isolated browser verification processed 16 instruments in a separate broad scan running alongside focused research. |
| AI and IPO settings observed | AI Router Free Only, paid routing authorization off, automatic IPO refresh enabled every 30 minutes with a two-page cap per stage. |

The snapshot records what the local app reported at the time of documentation. Use fresh endpoints and include the observation time when relying on runtime values.

## 2. Start, configure and operate

From PowerShell in the project directory, use the existing virtual environment if it is installed. For a new setup run:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm ci
.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8001 --no-access-log
```

Open `http://127.0.0.1:8001/`. The local API documentation is at `http://127.0.0.1:8001/docs`. A single process owns a ledger. Check the current service before starting another process against it. [Windows setup](docs/WINDOWS_SETUP.md)

```powershell
Invoke-RestMethod 'http://127.0.0.1:8001/api/health'
```

1. **Upstox Market Data** to configure the existing read-only data connection. Select **Analytics Token**, enter the credential locally, supply issue/expiry metadata, choose venue and subscription cap, and save. **Test connection** checks authenticated REST separately from WebSocket and price freshness. The OAuth option accepts an access token already issued by Upstox.
2. **AI Integrations** to save and enable approved providers. Discover model IDs and register profiles in **AI Router**. Confirm free-tier eligibility before marking a model free. The structured diagnostic tests actual inference separately from discovery. External market-evidence sharing has a separate setting.
3. **Trading Session** for market-hours operation. Choose **Monitor only** to exercise discovery first. Choose **Autonomous paper** only when explicitly authorizing simulated entries under the selected session and its limits. The server validates conditions before starting.
4. **Market Research** for independent or after-hours work. Select mode, duration, shortlist and AI limits. Enter a symbol for focused research or leave symbols blank for an eligible-catalog sweep. Set AI requests to zero for deterministic screening. Pause, resume and stop control research independently of trading.
5. **Live AI Activity**, **Market Scanner**, **Portfolio & Orders**, and **AI Usage** to inspect outcomes. For a planned shutdown, use the session readiness controls and handle open positions, unresolved intents and active research before shutting down. [Recovery guide](RECOVERY_GUIDE.md)

`NEXUS_DATABASE_PATH` selects a database file. `NEXUS_MARKET_MODE=fixture` enables synthetic test data and belongs with a separate test ledger. Leave it unset in the ordinary workstation. `.env.example` documents the database variable. Export variables in the shell or pass them through the process launcher when overriding defaults.

## 3. Workspace map

Append the route to `http://127.0.0.1:8001/`. The first 20 entries are sidebar destinations.

| Workspace | Route | Function |
| --- | --- | --- |
| Trading Session | `#session` | Preflight, authorization, pause/resume, extension, end and readiness. |
| Command Centre | `#command` | Indices, equity, cash, P&L, chart, ranked opportunities, ticket and recent reviews. |
| Trading Terminal | `#chart` | Historical/intraday chart, replay, quote timestamp, financials and stored research. |
| Market Scanner | `#scanner` | Paginated market observations, coverage, ranking and AI/risk views. |
| Portfolio & Orders | `#portfolio` | Paper positions, fills, marks, P&L and manual ticket. |
| My Holdings | `#holdings` | Protected local manual and CSV records, issuer research and read-only account snapshots gated by the Upstox static-IP setup. |
| Live AI Activity | `#live` | Work in progress, events, approvals, fill details, notifications and reports. |
| Corporate Intelligence | `#intelligence` | Source status, event radar, public evidence, warnings and compliance holds. |
| Agent Review | `#agents` | Stored decisions and a focused research entry point. |
| Market Research | `#market-research` | Independent research sessions, watchlist, findings and lookup. |
| Investment Intelligence | `#investment` | Financial statements, IPO discovery, long-term research links and what-if valuation. |
| Backtest Laboratory | `#research` | Historical simulations and shadow walk-forward evaluation. |
| Autonomous Engine | `#engine` | Analyst and scanner controls, candidate policy, provider preferences and worker status. |
| Upstox Market Data | `#upstox` | Read-only credential, quote feed, subscription controls and data requests. |
| AI Integrations | `#providers` | Credential setup, model discovery, availability and provider limits. |
| Risk & Controls | `#risk` | Paper order controls and current risk status. |
| System & Logs | `#system` | Backend, audit and storage diagnostics. |
| Configuration | `#settings` | Validated appearance/preferences and JSON transfer/revision history. |
| Memory & Recovery | `#recovery` | Agent memory, checkpoints, cache and backups. |
| AI Usage | `#usage` | Tokens, request history and estimated AI costs. |
| AI Router | `#ai-router` | Routing mode, model eligibility, diagnostic tests and fallback policy. |
| Corporate Intelligence Settings | `#intelligence-settings` | Sources, symbols, cadence, freshness, materiality and review allowances. |
| Compact Monitor | `#monitor` | Separate compact session/activity view. |

**Ctrl+K** opens global search. Stocks and workspace links have separate groups. Search accepts ticker, company or partial name, official short name, exchange and ISIN, including eligible equities outside the subscription list. Choose an instrument by click or arrow keys and Enter. `/?symbol=<symbol>#chart` opens the matching venue. Use `BSE:` in a BSE symbol. `/?company=<symbol>#investment` prefills financials and `/?symbol=<symbol>#market-research` prefills individual research.

## 4. A–Z feature inventory

| Feature | How it works today | Evidence and boundary |
| --- | --- | --- |
| **A · AI agents and autonomous engine** | Five specialists cover Momentum, News, Fundamental Research, Quantitative, and Critical Review. The Main Brain coordinates server-collected evidence. Structured votes must cite recognized evidence IDs. Unanimous approvals without blocking objections are required for autonomous paper entry, followed by independent validation. A bounded clarification can record disagreement while the original veto stands. | Evidence, schema, and order safeguards have fixture coverage. The actual open-market pipeline through successful autonomous paper execution remains unverified. [Engine](backend/engine.py) |
| **B · Backtesting** | SMA and buy-and-hold simulations use authenticated Upstox bars or labeled user CSV bars. The simulator uses next-open fills, shared delivery or intraday charges, configurable execution friction, and optional intraday opening windows. The legacy fee is selectable for comparison. | Historical opening-window replay, future-bar exclusion and browser workflows are verified. Reported results are simulated. [Backtester](backend/backtest.py) · [Test report](TEST_REPORT.md) |
| **C · Charts** | Lightweight Charts renders candles, OHLC bars, line or area. Includes crosshair/OHLC, zoom, fit, fullscreen, volume, SMA 20, EMA 20, RSI 14, MACD and intraday VWAP. Intraday presets are 1m, 5m, 15m and 30m. Range choices include 1D, 2D, 5D, 7D, 1M, 3M, 6M, YTD, 1Y, 3Y, 5Y, MAX and Custom. Custom dates offer minute, hour and calendar intervals. Empty current-day history can lead to dated prior bars. | Real charts and supported browser controls were verified. Multi-chart/linking, drawings, additional indicators, event and execution overlays, chart export and replay-speed controls are pending. [Chart UI](backend/static/terminal.js) · [Indicators](backend/static/chart-indicators.js) |
| **D · Database and durability** | SQLite stores the ledger, fills, positions, intents, sessions, observations, ranks, AI reviews, source evidence, intelligence, checkpoints, request budgets, settings, notifications and caches. Monetary execution accounting uses integer paise. Additive migrations preserve older records. | Schema 8 and stored data integrity verified. Keys are held in the Windows vault. [Store](backend/core.py) · [Lifecycle](backend/lifecycle.py) · [Research schema](backend/research_state.py) |
| **E · Execution and emergency controls** | Manual paper buys and sales require the matching session opt-in and a fresh cash-equity quote. Automatic entries use an authorized session, a linked proposal, independent validation and deterministic sizing under cash, volume and stop risk. Entry pauses preserve the managed protection worker. | Paper and protective paths have fixture coverage. An authenticated Sunday order attempt returned HTTP 409 with zero fills. Live execution is disabled. [Paper endpoints](backend/app.py) · [Ledger guards](backend/core.py) |
| **F · Financial statements** | Fetches available Upstox consolidated statements by ISIN. Shows annual and quarterly income, with annual balance sheet and cash flow when available. Calculates comparable year-over-year growth, margins, earnings and annual cash conversion from known data. | Authenticated INFY returned four annual and four quarterly periods. Period-end dates, retrieval times, and actual publication times are distinct. Point-in-time disclosure history remains incomplete. [Financial evidence](backend/investment.py) |
| **G · Global instrument discovery** | Ctrl+K is debounced and keyboard navigable. It queries both eligible venue catalogs, identifies the series, and opens the correct chart, quote and available company research. Symbol, company name, recorded aliases, ISIN and exchange are supported. | A real off-subscription BSE instrument and full-name results on both exchanges were verified. [Global search](backend/static/global-search.js) · [Catalog endpoint](backend/research.py) |
| **H · Historical data and replay** | Dated replay steps or plays through chart bars. Historical research establishes the last completed exchange date from the calendar and index candles. Cached candles and calculated historical features are stored separately from trade data. | Sunday research used 69 actual INFY daily candles through 4 December. Cached feature reuse, replay and recovery have test evidence. Replay has no authority to price paper fills. [Market research](backend/research.py) · [Candle data](backend/upstox.py) |
| **I · IPO Intelligence** | Read-only IPO lists support upcoming, open, closed and listed stages, mainboard/SME filters and paging. Details can include price band, lot size, aggregate subscription, timeline, registrar and public prospectus links. A periodic worker records stage coverage and deduplicates notifications. | Real IPO lists/details passed. A bounded background pass found 99 distinct issues. Prospectus extraction, category subscription history, allocation and applications are pending. [IPO service](backend/investment.py) |
| **J · Journal, activity and reports** | Persists scan, filter, provider, review, risk, order and protective events. Provides decision and fill details and JSON/CSV session reports. Portfolio blotter separates positions and fills. | Reports and browser downloads were tested. Consolidated multi-period journal, cost-adjusted attribution and portfolio benchmark analytics remain open. [Activity and reports](backend/activity_routes.py) |
| **K · Knowledge, evidence and memory** | Stores role dispositions, rationale, model use where retained, evidence links, conclusions, historical findings and research checkpoints. Prior findings can inform reviews while current evidence drives fresh decisions. | Review actual timestamps, source links and provider records. A full thesis lifecycle and editable evidence graph remain open. [Memory](backend/lifecycle.py) · [Company findings](backend/market_board.py) |
| **L · Live market data** | Upstox V3 WebSocket decodes Protobuf LTPC. The dashboard tracks timestamps, exchange phase and freshness. Market states distinguish live, stale, disconnected and explicit fixtures. Dynamic subscriptions can prioritize managed positions and shortlist candidates. | Real authentication, socket connection, quotes and historical data were observed. Closed-market snapshots can have stale last prices even with a connected socket. [Upstox transport](backend/upstox.py) |
| **M · Market Scanner and rankings** | Eligible NSE/BSE cash-equity discovery is paced in REST batches. Views cover preliminary, in-review, reviewed, approved, long-term, rejected, gainers/losers, unusual volume, catalysts, fundamental growth, all scanned and monitored. Technical ranking uses verified inputs and separate liquidity tie-breakers. A broader same-date historical scan can stand ahead of a short one. | Browser validation showed 1,157 of 8,872 processed and 300 equity subscriptions separately. Data-dependent views can be empty. Full-sweep acceptance and validated multibagger rankings remain open. [Discovery](backend/market_intelligence.py) · [Board](backend/market_board.py) |
| **N · Notifications** | WebSocket activity updates, persisted unread state, configurable categories and severity, alert grouping, quiet mode, and optional Windows desktop/sound. Compact monitor opens separately, with an optional Edge always-on-top script. | Activity history, browser preferences and reconnect were tested. Native Windows popup visibility, minimized delivery and always-on-top behavior still need local acceptance. [Activity](backend/activity.py) · [Monitor](scripts/open-nexus-monitor.ps1) |
| **O · Operations** | One local FastAPI process serves the UI and workers. Trading has wind-down, end and safe-shutdown readiness. Readiness reports current research, open positions and unresolved work as applicable. PowerShell scripts support optional Windows logon startup and controlled stopping. | Local restart and restore tested. Scheduled startup registration and behavior at an actual Windows logon remain to be verified. [Application](backend/app.py) · [Session service](backend/session_routes.py) |
| **P · Portfolio and paper accounting** | New ledgers start at ₹10,000. Paper inventory, recorded holdings and Upstox account snapshots are separate. Cash, cost basis, positions, fills, fees, order identities and daily realized results persist. Equity depends on usable marks. | Idempotency, balances, CSV persistence and restart passed in isolation. Authenticated account snapshots require the static-IP setup. Strategy sleeves and IPO reservations remain open. [Paper ledger](backend/core.py) · [Holdings](backend/holdings.py) |
| **Q · Quantitative checks** | Session screening uses momentum, quoted turnover, spreads, circuit limits and verified breadth where available. Historical features include returns, trend, volatility, RSI and relative volume. Walk-forward uses fixed challenger rules, chronological folds, a held-out test, and spread/slippage/charge estimates. | Fixed-rule testing and a bounded real history evaluation were observed. The auto strategy is Verified Momentum. A larger promoted strategy library and verified adjusted multi-regime datasets are pending. [Risk and discovery](backend/market_intelligence.py) · [Walk-forward](backend/walkforward.py) |
| **R · Research sessions, watchlists and recovery** | Supports automatic, live, after-market, weekend/holiday, pre-market, long-term, individual and full historical-screen modes. A focused job and a broad scan can run side by side. Each keeps its own deadline, budget, queue position and findings. The provisional watchlist records its reference date and reopening checks. | Real Sunday research, two-tab concurrency, weekday holiday fixtures, checkpoint resumption and reopening guards passed. A provisional after-hours candidate cannot authorize a trade. [Worker](backend/research.py) · [Session state](backend/research_state.py) |
| **S · Settings, security and configuration** | Stores theme, density, default symbol/chart preferences and configuration revisions. Separate settings govern Upstox, providers, model routing, engine, research, corporate evidence, notifications and backups. Sensitive settings use loopback/origin checks and DPAPI. | Preference persistence and restore tested. This is a local single-user app. Multi-user authorization, internet-facing deployment and dockable workspace layouts remain open. [Preferences](backend/terminal.py) · [Credential storage](backend/upstox_secret.py) |
| **T · Trading sessions and time** | Trading uses IST and an official cash-market calendar. Supports monitor/paper, fixed/custom/manual/market-close duration, pause/resume/extend/end, wind-down and readiness. An expired authorization has no automatic restart path. | Trading/session transitions have fixture coverage. Independent research may continue with trading idle. [Trading lifecycle](backend/lifecycle.py) · [Session service](backend/session_routes.py) |
| **U · Upstox data tools** | UI and API support LTP, full quote/depth, candles, market status/timings/holidays, FII/DII, option chain and contracts, instrument news, company profile, statements, holdings, ratios, corporate actions, competitors and read-only brokerage estimates. Option chains use expiry. Funds/margin reads have a static-IP settings gate and depend on Upstox authorization. | Entitlements vary by dataset. Authenticated quotes, candles, financials, and IPO reads are documented. Margin calculation POST, OAuth login exchange and broker order execution are outside the implementation. [Read-only routes](backend/upstox_routes.py) · [Provider guide](API_INTEGRATION_GUIDE.md) |
| **V · Valuation and investment views** | Price-only earnings scenarios use entry/exit P/E, assumed annual EPS growth and 3, 6, 12, 36, 60 or 120 months. Displays price multiple, annualized outcome and growth needed for 2×, 3×, 5× and 10×. Investment Intelligence links to available long-term, fundamental and post-listing views. | Scenario formulas and form tested. Validated multibagger discovery, peer/DCF valuation, thesis monitoring and named investment watchlists remain pending. [Valuation service](backend/investment.py) |
| **W · Windows backups and restore** | Online SQLite backup with checksums, integrity, retention, free space and an isolated verification path. Optional offline replacement uses a checkpointed database and explicitly named backup. DPAPI credentials stay in the Windows profile. | Backup and isolated restore passed. Replacement is a separate operator-authorized action. [Recovery backend](backend/recovery.py) · [Windows restore helper](scripts/restore-nexus.ps1) |
| **X · Exchange and corporate evidence coverage** | Official equity series and suspension matching, four tracked indices, and configured Upstox, PIB, Federal Reserve, World Bank and mapped SEC source inputs. Corporate event evidence records provenance, deduplication, materiality, warning tags and public links. Compliance holds block affected automated entries. | Coverage depends on authorized feeds and configured sources. Direct exchange archives, licensing and category completeness acceptance and UDiFF ingestion remain open. [Sources](backend/intelligence_sources.py) · [Corporate evidence guide](docs/CORPORATE_INTELLIGENCE.md) |
| **Y · Yield, usage and cost reporting** | Separates paper performance and backtest returns from AI usage and estimates. Free Only, Balanced and Best Quality route according to provider/model eligibility, task context, quotas, history and cooldown. Usage is reserved before inference and reconciled where reported. | Real Gemini, Groq and OpenRouter free diagnostics passed. Paid inference, Ollama runtime and verified investment performance benchmarks remain open. [AI Router](backend/ai_router.py) · [Accounting](backend/ai_providers.py) |
| **Z · Zero live execution** | The local order API writes simulated fills. Market data is read-only. Research and replay use separate records. Fixtures use a separately selected mode. | Completion of backtesting, technical rankings or AI review alone cannot establish live broker readiness. [Order API](backend/app.py) · [Test report](TEST_REPORT.md) |

## 5. How the end-to-end paths work

### Market-hours discovery and paper execution

1. Load the NSE/BSE instrument files and apply series and suspension eligibility. Market discovery uses paced REST quote batches. Upstox WebSocket subscriptions are a separate, bounded input.
2. Record distinct instruments attempted, usable observations, filtering reasons, ranked rows, in-progress research, and completed reviews. The preliminary score uses observed metrics such as movement, liquidity, spread and freshness. Missing evidence does not confer approval.
3. In an authorized session, shortlisted candidates are enriched with eligible candles, issuer news, company financial data and corporate events. Specialists return structured opinions and rationale. Provider usage and failures are recorded. The Main Brain stores the conclusion.
4. Every autonomous paper entry must pass the session window, five approvals, corporate compliance, deterministic risk checks and fresh market validation. The order transaction checks the proposal, research lease, validation timestamp and price, available capital and risk. Verified Momentum sizes a whole-share position under those limits, with a simulator stop at 98% of entry and target at 104%.
5. Ledger writes commit paper cash, position/cost basis, charges, fill, intent and audit history together. Managed positions can be exited by the protection worker on qualifying fresh prices. A stale or disconnected feed can leave exits awaiting usable data.

**Manual ticket behavior matters for requirements validation.** It requires a fresh normal-session NSE/BSE cash-equity quote in production, obeys the simulator cash, inventory, per-trade and emergency checks, and applies the session gate to buys when a session is open. A manual buy can use the ordinary paper controls when no session is open and shutdown is clear. Manual sells rely on held inventory. The five-agent gate belongs to autonomous entry. See [paper route](backend/app.py), [order transaction](backend/core.py) and [session guards](backend/lifecycle.py).

### Independent research, investment and reopening

1. Determine the venue’s market phase and completed reference session using official timings and benchmarks. Select a targeted or eligible-catalog universe. Historical research can proceed with trading idle.
2. Load verified historical bars, calculate screening metrics, rank eligible candidates, and retain filter reasons. Deeper shortlisted work can add public-source evidence, ratios and issuer financial statements. No quoted market value is invented when the feed is unavailable.
3. Route eligible models within the research window, budget and evidence policy. Store technical results even if models are unavailable. Findings show when specialist research completed and what evidence was available. A provisional shortlist has its own source and date.
4. Pause/stop as needed. Explicitly resume a valid interrupted research checkpoint. At reopening the worker checks fresh data, changed price and public evidence for provisional items. New paper entry still requires the separate session and current trade-risk gate.

### Defaults and enforcement points

| Area | Shipped defaults and limits to verify |
| --- | --- |
| Paper account | New ledger ₹10,000 and per-buy cap ₹2,500 inclusive of estimated shared cash-equity charges. Managed entry blocks when three positions already exist. Quantity is bounded and sells cannot exceed available paper inventory. |
| Trading session | Monitor only, Verified Momentum, 120 minutes, 10-minute wind-down, ₹5,000 session capital, ₹300 daily realized loss cap, 30 AI requests, zero paid allowance, manual-review end policy. The official close and wind-down cap entry. |
| Research | Automatic mode, 120 minutes, 30 AI requests, shortlist 15 and zero paid allowance. Duration 5–720 minutes and request limit 0–500. One focused and one broad run can execute concurrently, with up to 12 jobs across running, queued and paused states. |
| Market transport | Analytics credential mode, initially disabled until configured. Defaults are NSE subscription venue, 300 equities, 250 instruments per REST quote batch, two-second batch spacing, and subscription rotation. Selectable base cap is 4,900 equities plus four indices. Full-market discovery can cover both venues regardless of base subscriptions. |
| Freshness and throughput | General quote age uses a 60-second window and normal venue phase. Autonomous validation adds stricter checks. The local REST limiter uses 1-second, 60-second and 1,800-second windows with shared cooldown and reserved capacity for priority reads. Normal and priority budgets are enforced in the transport. |
| AI Router | Free Only, automatic routing, paid authorization off and default maximum four attempts. Provides Gemini, Groq, OpenRouter, Ollama, OpenAI, Anthropic and an approved compatible endpoint adapter. Free, Balanced and Best Quality modes enforce profile, account and session settings. Cloud evidence sharing defaults off. News and Critical Review use local inference under the current evidence policy. |
| IPO refresh and backups | IPO refresh defaults on every 30 minutes, two pages per stage. Automatic backups default off. Scheduled backup defaults retain seven and require 128 MB free space. |

## 6. Safe verification paths

| Area | Read-only local API |
| --- | --- |
| Core runtime | `GET /api/health`, `GET /api/dashboard`, `GET /api/system` |
| Upstox and chart | `GET /api/upstox/status`, `GET /api/research/instruments?q=Infosys`, `GET /api/research/instruments/{symbol}/quote`, `GET /api/candles/{symbol}` |
| Scanner coverage and results | `GET /api/scanner` for monitored instruments, `GET /api/opportunities?view=all&limit=10`, `GET /api/opportunities?view=reviewed`, `GET /api/opportunities?view=approved` |
| Company and research | `GET /api/opportunities/company/{symbol}`, `GET /api/research/sessions`, `GET /api/research/sessions/{id}/findings/{symbol}` |
| Investment and IPO | `GET /api/investment/settings`, `GET /api/investment/financials/{symbol}`, `GET /api/investment/ipos?status=listed`, `GET /api/investment/ipos/{slug}` |
| Sessions and controls | `GET /api/sessions`, `GET /api/engine`, `GET /api/ai-router`, `GET /api/usage`, `GET /api/recovery` |
| Holdings and account reads | `GET /api/holdings?dataset=holdings` returns manual records and last synchronized broker data if available. |
| Paper brokerage | `GET /api/paper-costs` shows the paper brokerage plan. [Cost guide](API_INTEGRATION_GUIDE.md#paper-cost-calculation) |
| Intelligence and live activity | `GET /api/intelligence/status`, `GET /api/intelligence/events`, `GET /api/workstation/state`, `GET /api/workstation/events`, `GET /api/workstation/report/{identifier}` |
| Browser streams | `WS /api/stream` for account/dashboard state and `WS /api/workstation/stream` for event updates with replay cursor. |

Run verification commands from the project root:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
npm run test:e2e
node tests/workstation-bugs.e2e.mjs
```

`npm run test:e2e` uses the live local app for screenshots and starts a temporary fixture server and database for mutating tests. The dedicated workstation check expects authenticated market data and a stored scan broader than the monitored set. Set `NEXUS_SCREENSHOT_URL` to point browser checks at another local app address. [General Playwright suite](tests/terminal.e2e.mjs) · [Workstation checks](tests/workstation-bugs.e2e.mjs)

For a manual fixture session, run a separate PowerShell with its own database and a free local port:

```powershell
$env:NEXUS_MARKET_MODE = 'fixture'
$env:NEXUS_DATABASE_PATH = Join-Path $env:TEMP ("nexus-validation-" + [guid]::NewGuid() + ".db")
.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8002 --no-access-log
```

Test codes, data freshness, provider availability and identities without exposing credentials. Prefer the working evidence in [TEST_REPORT.md](TEST_REPORT.md) for existing external acceptance and the source for exact endpoint restrictions.

## 7. Verified evidence and outstanding acceptance

- **Safety-phase verification:** 75 Python tests passed in 44.69 seconds. Edge verified 20 sidebar routes, four viewport sizes, concurrent authenticated research in two tabs, holdings CSV persistence and unchanged paper inventory. [Test report](TEST_REPORT.md)
- **Authenticated market and research:** Upstox socket and REST quotes, historical candles, annual/quarterly statements, IPO list/details and approved free-model diagnostics have actual observations. The recorded Sunday INFY research used 69 bars through 4 December. The closed-market paper buy returned 409 and its isolated ledger recorded no fills. Free diagnostic prompts produced verified small structured outputs from Gemini, Groq and OpenRouter. They did not transmit market evidence. [Independent research tests](TEST_REPORT.md#independent-research-and-investment-data--6-december-2026)
- **Persistence:** SQLite schema 8 `quick_check` returned `ok`. The pre-phase backup was verified in an isolated restore. [Recovery guide](RECOVERY_GUIDE.md) · [Test report](TEST_REPORT.md)
- **Visual references:** [Command Centre](docs/screenshots/corrected-command-centre.png), [Global Search](docs/screenshots/corrected-global-search.png), [Market Scanner](docs/screenshots/corrected-market-scanner.png), and [Investment Intelligence](docs/screenshots/corrected-investment-intelligence.png).

| Area | Remaining acceptance or implementation |
| --- | --- |
| Open-market paper flow | A real authorized market-hours run through full discovery, completed five-agent model research with real evidence, risk approval, paper entry, protection and reconciliation remains unverified. |
| Coverage and performance | Complete 8,872-instrument processing with real data, matched cold/warm benchmarks, UDiFF ingestion and broader validated company/announcement sources remain open. The observed eligible count is a dated snapshot. |
| Advanced charting and workspace | Dockable and saved layouts, draggable/resizable panels, multiple linked charts, benchmark comparisons, drawing persistence, advanced indicators, markers and chart exports remain pending. |
| Screening, strategies and portfolio | Named manual and dynamic watchlists, advanced condition builder, natural-language screening, heatmaps, full strategy library, formal promotion and richer portfolio analytics remain pending. |
| Investment and IPO research | Validated multibagger cohorts, corporate-action-adjusted price series, point-in-time filing data, prospectus extraction, allocation and application workflows, category subscription history, comparable valuation and thesis monitoring remain open. |
| AI acceptance | Real Ollama inference, actual paid inference with explicit authorization, and production validation of all five specialists together remain unverified. |
| Deployment and operations | Native notification visibility while minimized, Windows scheduled startup after logon, multi-user security and external deployment acceptance remain open. |
| Assistant and broker execution | Ask NEXUS and real broker reconciliation/execution are outside the deployed feature set. Paper and historical flows continue under local controls. |

## 8. Instructions for the independent reviewer

1. Read `REQUIREMENTS.md` and any separately supplied specifications first, retaining their original requirement IDs or assigning stable audit IDs. Treat this handoff as an implementation inventory and evidence index.
2. For every requirement, trace the actual UI control and route to the backend decision, persisted data or provider response. Verify behavior at the appropriate level. A documented capability of a provider and an existing dashboard element each need a tested application flow before being marked complete.
3. Use **Complete**, **Partial**, **Missing**, **Broken**, or **Not tested**. Include prerequisite, expected outcome, observed outcome, exact file/route or evidence, risk priority, and a measurable next acceptance test. Identify fixture evidence separately from authenticated reads and genuine open-market checks. Mark any external prerequisite precisely.
4. Start with read-only checks. Use an isolated database for simulated fills, provider failure cases, session transitions and restore tests. Preserve the operator’s current ledger, configuration, credentials and research. Follow the configured budgets and keep live execution disabled.
5. Verify the distinctions that affect correctness. Catalog size, attempted scans, successful observations and live subscriptions are separate counts. Historical prices and stale quotes have their own labels. Preliminary scores, specialist consensus, independent validation and completed paper execution are separate states.

### Copy-and-paste review request

> Read `readme__1206.md`, `REQUIREMENTS.md` and any attached requirements. Independently validate my current NEXUS PRO implementation one requirement at a time. Trace each claimed feature from the UI to the backend and persisted evidence. Use source inspection, safe live reads, Playwright and isolated fixture tests where applicable. Return a matrix with requirement ID, expected behavior, actual result, status, evidence, defects and a concrete acceptance test. Preserve credentials, research and the paper ledger, and distinguish observed behavior from unverified claims.

Related references: [Implementation plan](IMPLEMENTATION_PLAN.md) · [API integrations](API_INTEGRATION_GUIDE.md) · [Agent configuration](AGENT_CONFIGURATION_GUIDE.md) · [Open-source reference audit](OPEN_SOURCE_REFERENCE_AUDIT.md) · [Changelog](CHANGELOG.md).
