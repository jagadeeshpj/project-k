\# NEXUS AI PRO — INSTITUTIONAL-GRADE TRADING TERMINAL REBUILD



\## 1. PROJECT MISSION



Act as a senior financial software engineering team, including a professional trading terminal designer, CSS specialist, React architect, quantitative trading engineer, AI systems engineer, backend developer, security engineer and DevOps specialist.



Completely upgrade my existing NEXUS AI application at:



http://127.0.0.1:8001/



The existing application is unacceptable. It resembles a basic prototype rather than professional trading software.



Build a complete, premium-quality, desktop-first financial trading workstation with autonomous AI trading intelligence.



Retain all requirements from my original NEXUS AI 4.0 specification.



This is a functional and architectural upgrade, not just a CSS redesign.



\## 2. NON-NEGOTIABLE DESIGN REQUIREMENTS



The website must NOT look like a generic AI-generated application.



Avoid:



\- Excessive rounded cards.

\- Purple gradients.

\- Neon borders.

\- Glassmorphism.

\- Decorative glowing elements.

\- Oversized headings.

\- Excessive whitespace.

\- Generic dashboard templates.

\- Unnecessary animations.

\- Emoji-based navigation.

\- Artificial AI illustrations.

\- Repeated identical cards.

\- Static placeholder charts.

\- Oversized buttons.

\- Landing-page-style layouts.

\- Marketing text inside the trading terminal.



The application must feel like professionally developed commercial trading software.



Study the functional and visual conventions of TradingView, Upstox Pro, Bloomberg Terminal, Interactive Brokers Trader Workstation, Zerodha Kite, Dhan and other established trading terminals.



Do not copy proprietary branding, logos, protected assets or unavailable proprietary source code.



Create an original NEXUS PRO design system based on established financial software usability principles.



\## 3. MANDATORY GITHUB RESEARCH



Before implementing the redesigned frontend, inspect actual relevant source files, screenshots, demonstrations, components, CSS and architecture from the following repositories.



\### Professional trading terminals



\- https://github.com/marketcalls/openalgo

\- https://github.com/Pendia/OpenAlgo-Charts

\- https://github.com/ordercraft-hq/terminal

\- https://github.com/cagriKarakulak/openchart-studio

\- https://github.com/marketcalls/yfinance-terminal

\- https://github.com/PSTRADE12/Open-Terminal

\- https://github.com/DangerDrome/openterminal

\- https://github.com/freqtrade/frequi

\- https://github.com/vnpy/vnpy



\### Financial charts and visualization



\- https://github.com/tradingview/lightweight-charts

\- https://github.com/klinecharts/KLineChart

\- https://github.com/klinecharts/pro

\- https://github.com/apache/echarts



\### Workspace and UI infrastructure



\- https://github.com/dockview/dockview

\- https://github.com/TanStack/table

\- https://github.com/TanStack/virtual

\- https://github.com/TanStack/query

\- https://github.com/pmndrs/zustand

\- https://github.com/shadcn-ui/ui

\- https://github.com/radix-ui/primitives

\- https://github.com/lucide-icons/lucide



\### AI and trading infrastructure



\- https://github.com/TauricResearch/TradingAgents

\- https://github.com/HKUDS/AI-Trader

\- https://github.com/langchain-ai/langgraph

\- https://github.com/nautechsystems/nautilus\_trader

\- https://github.com/QuantConnect/Lean

\- https://github.com/upstox/upstox-python

\- https://github.com/freqtrade/freqtrade

\- https://github.com/polakowo/vectorbt

\- https://github.com/microsoft/qlib



Search for additional relevant repositories rather than limiting research to this list.



For every selected implementation, document:



\- Repository URL.

\- Inspected commit.

\- Source-file paths.

\- Relevant functions and components.

\- CSS architecture.

\- Screenshots or actual visual examples where available.

\- Useful features.

\- License.

\- Dependencies.

\- Compatibility.

\- Security limitations.

\- Reuse or independent implementation decision.



Evaluate actual source code rather than relying only on README descriptions.



Do not claim to have inspected unavailable repositories.



Do not blindly install every framework.



Create docs/UI\_RESEARCH.md and docs/OPEN\_SOURCE\_REFERENCES.md.



\## 4. FRONTEND TECHNOLOGY



Prefer:



\- React.

\- TypeScript with strict mode.

\- Vite.

\- Custom CSS and CSS design tokens.

\- Tailwind CSS where useful.

\- Radix UI or selectively customized shadcn/ui components.

\- Dockview for professional docking layouts.

\- TradingView Lightweight Charts or KLineChart Pro.

\- Apache ECharts for analytical visualizations.

\- TanStack Table.

\- TanStack Virtual.

\- TanStack Query.

\- Zustand.

\- Lucide icons.

\- WebSocket-based streaming.



Evaluate compatibility before selecting dependencies.



Do not use default shadcn styling without customization.



The visual design must be controlled by a dedicated, consistent NEXUS design system.



Retain the existing backend where it is genuinely functional.



\## 5. PROFESSIONAL CSS DESIGN SYSTEM



Create centralized design tokens for colors, typography, spacing, borders, shadows, elevations, interaction states and chart colors.



Suggested professional dark-theme palette:



```css

:root {

&#x20; color-scheme: dark;



&#x20; --bg-app: #0d1117;

&#x20; --bg-panel: #141a22;

&#x20; --bg-raised: #1b222c;

&#x20; --bg-hover: #222b36;

&#x20; --bg-selected: #21354b;



&#x20; --border-subtle: #252d38;

&#x20; --border-default: #303946;

&#x20; --border-focus: #4c96e8;



&#x20; --text-primary: #e3e8ef;

&#x20; --text-secondary: #a0aab8;

&#x20; --text-muted: #748091;



&#x20; --accent-primary: #4c96e8;

&#x20; --market-positive: #26a69a;

&#x20; --market-negative: #ef5350;

&#x20; --warning: #d6a84b;

&#x20; --critical: #e5484d;



&#x20; --font-ui: "Inter", "Segoe UI", sans-serif;

&#x20; --font-numeric: "IBM Plex Mono", Consolas, monospace;



&#x20; --font-xs: 11px;

&#x20; --font-sm: 12px;

&#x20; --font-base: 13px;

&#x20; --font-md: 14px;

&#x20; --font-lg: 16px;



&#x20; --radius-sm: 3px;

&#x20; --radius-md: 5px;

&#x20; --panel-gap: 6px;

&#x20; --toolbar-height: 36px;

&#x20; --table-row-height: 30px;

}

```



Refine these values through actual visual testing.



Requirements:



\- Compact rectangular panels.

\- Subtle one-pixel borders.

\- Consistent spacing.

\- Small corner radii.

\- Professional hover and focus states.

\- Tabular numerical alignment.

\- Right-aligned financial numbers.

\- Clear positive and negative price indicators.

\- Consistent chart and application themes.

\- Locally hosted fonts where possible.

\- Compact, standard and comfortable density options.

\- Accessible contrast.

\- Reduced-motion support.

\- Keyboard focus support.

\- Dark and light themes.



Do not mix arbitrary colors, inconsistent font sizes or unrelated component styles.



\## 6. DESKTOP WORKSTATION ARCHITECTURE



Use the entire available browser viewport.



Implement a professional application shell:



\- Compact top navigation.

\- Collapsible left navigation rail.

\- Market index ticker strip.

\- Resizable multi-panel central workspace.

\- Contextual right-side information panel.

\- Dockable bottom panel.

\- Persistent system status bar.



The main workspace must support:



\- Drag-and-drop panels.

\- Resizable panels.

\- Docking and undocking.

\- Tab groups.

\- Maximize and restore.

\- Multiple chart layouts.

\- Saved workspaces.

\- Layout reset.

\- Layout import and export.

\- Optional pop-out windows where supported.



Provide workspace presets:



1\. Intraday Trader.

2\. AI Autonomous Trading.

3\. Market Scanner.

4\. Swing Trader.

5\. Portfolio Management.

6\. Quantitative Research.

7\. Risk Monitoring.

8\. System Administration.



Persist each user's layout, chart preferences, watchlists and panel visibility.



Synchronize the selected instrument across linked charts, market depth, news, watchlists and AI analysis.



\## 7. GLOBAL HEADER



Display:



\- NEXUS PRO branding.

\- Current IST time.

\- Market open/closed status.

\- Current trading session.

\- NIFTY 50.

\- SENSEX.

\- BANK NIFTY.

\- INDIA VIX where available.

\- Broker connection.

\- Market feed freshness.

\- Main Brain status.

\- Current operating mode.

\- Notifications.

\- Global search.

\- Workspace selector.

\- Settings.

\- Emergency controls.



Provide a command palette opened using Ctrl+K.



Allow users to search symbols, pages, settings, strategies, orders and previous decisions.



\## 8. COMPLETE APPLICATION NAVIGATION



Organize the application into functional modules.



\### Trading



\- Command Centre.

\- Multi-chart Trading Terminal.

\- Market Watch.

\- All Stock Scanner.

\- Momentum Radar.

\- Sector Heatmap.

\- Market Breadth.

\- Order Book.

\- Trade Book.

\- Open Positions.

\- Holdings.

\- Portfolio.



\### Intelligence



\- Main Brain.

\- AI Agent Discussion Room.

\- Agent Consensus.

\- Opportunity Leaderboard.

\- News Terminal.

\- Corporate Announcements.

\- Global Markets.

\- Fundamental Research.

\- Technical Research.

\- Market Regime.

\- Trading Checkpoints.



\### Quantitative Research



\- Strategy Builder.

\- Strategy Management.

\- Backtesting.

\- Market Replay.

\- Strategy Tournament.

\- Shadow Trading.

\- Paper Trading.

\- Trading Journal.

\- Decision Replay.

\- Performance Analytics.



\### Administration



\- Risk Command Centre.

\- Alerts.

\- Broker Management.

\- Data Providers.

\- AI Providers.

\- Configuration Centre.

\- Scheduler.

\- System Health.

\- Logs.

\- Database Management.

\- Security.

\- Backup and Restore.

\- Help and Documentation.



Do not create empty placeholder pages simply to satisfy the navigation list.



Clearly label pending functionality.



Prioritize a complete working workflow before expanding secondary screens.



\## 9. PROFESSIONAL CHARTING TERMINAL



Implement a real financial charting library.



Required chart features:



\- Candlestick charts.

\- OHLC bars.

\- Line and area charts.

\- Heikin Ashi where supported.

\- Volume.

\- Crosshair.

\- Price and time scales.

\- Zoom and pan.

\- Reset scale.

\- Full-screen chart.

\- Symbol switching.

\- Multi-chart layouts.

\- Synchronized crosshairs where supported.

\- Timeframe switching.

\- Indicator management.

\- Chart templates.

\- Price alerts.

\- Historical candle loading.

\- Incremental real-time updates.



Support available timeframes including 1m, 3m, 5m, 15m, 30m, 1h, 4h, 1D, 1W and 1M.



Only offer timeframes supported by actual source data or valid aggregation.



Indicators:



\- EMA.

\- SMA.

\- VWAP.

\- RSI.

\- MACD.

\- ATR.

\- Bollinger Bands.

\- Supertrend.

\- Relative volume.

\- ADX.

\- Stochastic.

\- Volume profile where sufficient source data exists.



Drawing tools:



\- Trend lines.

\- Horizontal lines.

\- Vertical lines.

\- Rectangles.

\- Support and resistance.

\- Fibonacci retracement where supported.

\- Price measurement.

\- Long-position visualization.

\- Risk-to-reward visualization.



Display actual paper order markers, entry prices, exits, targets and protective levels directly on charts.



Do not fabricate market depth, volume profiles, order flow or executed trades.



\## 10. ADVANCED STOCK SCREENER



Build a virtualized financial data grid capable of displaying thousands of eligible instruments without freezing the browser.



Provide configurable columns:



\- Symbol.

\- Company name.

\- Exchange.

\- Sector.

\- LTP.

\- Price change.

\- Percentage change.

\- Open, high, low and previous close.

\- Volume.

\- Relative volume.

\- Price acceleration.

\- Momentum score.

\- RSI.

\- VWAP deviation.

\- ATR.

\- Spread.

\- Liquidity.

\- Market capitalization where available.

\- News status.

\- Fundamental status.

\- Technical status.

\- Agent consensus.

\- Opportunity rank.

\- Risk status.

\- Final decision.



Features:



\- Multi-column sorting.

\- Advanced filtering.

\- Column selection.

\- Column resizing.

\- Column pinning.

\- Saved screeners.

\- Custom filters.

\- Watchlist creation.

\- Bulk selection.

\- Export to CSV.

\- Virtual scrolling.

\- Real-time row updates.

\- Symbol context menus.

\- Stock details drawer.



Provide presets for early momentum, breakouts, unusual volume, trend reversal, sector strength, top gainers, top losers and news catalysts.



Normalize opportunity scores between 0 and 100.



Show weighted score contributions.



\## 11. STOCK DETAILS WORKSPACE



Selecting any stock must open an integrated research workspace containing:



\- Live chart.

\- Price and volume statistics.

\- Technical indicators.

\- Market depth where available.

\- Recent trades where available.

\- Company overview.

\- Financial statements.

\- Quarterly results.

\- Financial ratios.

\- Corporate announcements.

\- News.

\- Peer comparisons.

\- Shareholding information.

\- AI analysis.

\- Historical decisions.

\- Strategy eligibility.

\- Risk observations.



Do not show invented financial information.



Display source, timestamp, freshness and coverage status for every major data category.



\## 12. MAIN BRAIN CONTROL CENTRE



Create a sophisticated operational interface for the Main Brain.



Maintain exactly six principal AI roles:



\- Main Brain.

\- Momentum Agent.

\- News Agent.

\- Fundamental Research Agent.

\- Quantitative Agent.

\- Critical Review Agent.



The five sub-agents must independently analyse shortlisted opportunities in parallel.



The Main Brain coordinates:



\- Candidate selection.

\- Evidence collection.

\- Agent communication.

\- Contradiction resolution.

\- Opportunity ranking.

\- Trading proposals.

\- Position reassessment.

\- Final decision explanations.



Display:



\- Active tasks.

\- Queued candidates.

\- Current candidate.

\- Agent availability.

\- Processing latency.

\- Agent votes.

\- Consensus.

\- Evidence freshness.

\- Rejections.

\- Token consumption.

\- AI costs.

\- Current strategy.

\- Main Brain decisions.

\- Historical decision outcomes.



All displayed decisions must originate from actual backend records.



Do not generate decorative fake agent activity.



\## 13. LIVE AGENT DISCUSSION ROOM



Build a professional chronological discussion interface.



Every agent message should contain:



\- Agent name.

\- Role.

\- Timestamp.

\- Instrument.

\- Candidate or proposal identifier.

\- Structured analysis summary.

\- Evidence.

\- Source reference.

\- Approval, rejection or abstention.

\- Blocking objections.

\- Processing duration.



The Main Brain must request targeted clarification when agents disagree.



Show the final decision and reasons.



Support:



\- Candidate filtering.

\- Agent filtering.

\- Decision filtering.

\- Search.

\- Expandable evidence.

\- Historical replay.

\- Export.

\- Consensus progress.



Every mandatory agent must approve before an entry becomes eligible.



The deterministic risk engine retains veto authority.



\## 14. AUTONOMOUS TRADING ENGINE



The system must not depend on manually clicking Analyse.



Implement the complete background trading lifecycle:



Market ingestion → Data validation → Stock scanning → Opportunity ranking → Parallel agent analysis → Main Brain decision → Consensus → Independent risk validation → Paper execution → Position monitoring → Automatic simulated exits → Reporting.



Prioritize existing position protection over new trade analysis.



Ensure the system continues operating when the browser is closed.



Support BUY, SELL, HOLD, WAIT, REJECT, CANCEL, REASSESS and NO\_TRADE decisions.



Do not permit direct unrestricted broker order access from any LLM.



\## 15. COMPLETE CONFIGURATION CENTRE



This is a mandatory requirement.



The user should be able to configure almost everything from the website itself.



Do not require repeated modification of Python source files, YAML or environment files for routine settings.



Create a categorized settings interface with search, validation, descriptions, tooltips, change tracking and persistent storage.



\### A. General settings



\- Application name.

\- Currency.

\- Timezone.

\- Date format.

\- Time format.

\- Default exchange.

\- Default market.

\- Default workspace.

\- Language.

\- Number formatting.



\### B. Appearance settings



\- Dark or light theme.

\- Accent color.

\- Chart theme.

\- Chart candle colors.

\- Font size.

\- UI density.

\- Sidebar width.

\- Panel spacing.

\- Watchlist appearance.

\- Table row height.

\- Animation preference.

\- Saved layouts.

\- Default chart timeframe.

\- Default indicators.



\### C. Broker settings



\- Broker selection.

\- Upstox connection.

\- API credential configuration through secure local entry.

\- Authentication status.

\- Token expiry.

\- Connection test.

\- Reauthentication workflow.

\- Sandbox status.

\- Broker account details.

\- Market-data permissions.

\- Trading permissions.

\- Static-IP readiness.

\- API rate-limit status.

\- Broker disconnection handling.



Never display full secrets after saving.



\### D. Market data settings



\- NSE/BSE selection.

\- Eligible instrument universe.

\- Index subscriptions.

\- Sector subscriptions.

\- Feed subscription mode.

\- Maximum subscriptions.

\- Detailed-feed allocation.

\- Market-data refresh policy.

\- Candle retention.

\- Historical-data period.

\- Stale-data threshold.

\- Reconnection policy.

\- Data provider preference.



\### E. Scanner settings



\- Scanner enable/disable.

\- Scan frequency.

\- Minimum stock price.

\- Maximum stock price.

\- Minimum liquidity.

\- Minimum volume.

\- Minimum relative volume.

\- Momentum thresholds.

\- Technical indicator filters.

\- Sector filters.

\- Exchange filters.

\- Restricted stocks.

\- Candidate shortlist size.

\- Candidate cooldown.

\- Opportunity score weights.

\- Minimum candidate score.



\### F. AI provider settings



\- OpenAI.

\- Gemini.

\- Anthropic Claude.

\- Ollama.

\- Compatible local inference providers.

\- Provider-specific model selection.

\- API credential configuration.

\- Connection test.

\- Request timeout.

\- Daily token budget.

\- Monthly cost budget.

\- Concurrency limit.

\- Fallback provider.

\- Health status.



Provider credentials must remain server-side.



\### G. Main Brain settings



\- Main Brain provider and model.

\- Enabled strategies.

\- Opportunity evaluation frequency.

\- Candidate queue capacity.

\- Maximum concurrent candidates.

\- Decision timeout.

\- Proposal expiration.

\- Clarification round limits.

\- Evidence freshness policy.

\- Confidence display settings.

\- Decision journaling.

\- Research cache policy.



The Main Brain cannot change its own permissions or mandatory risk policies.



\### H. Individual agent settings



For all five specialised agents:



\- Agent name.

\- Model provider.

\- Model.

\- Analysis timeout.

\- Token budget.

\- Enabled analysis capabilities.

\- Permitted tools.

\- Data sources.

\- Prompt version.

\- Evidence requirements.

\- Cache duration.

\- Agent performance.

\- Test analysis.

\- Restore default configuration.



Do not allow mandatory agents to be silently bypassed.



\### I. Consensus settings



\- Strict unanimous entry consensus.

\- Mandatory five-agent approval.

\- Evidence validity duration.

\- Maximum debate rounds.

\- Maximum analysis time.

\- Contradiction handling.

\- Timeout handling.

\- Rejection cooldown.

\- Missing-information policy.

\- Proposal revalidation.



Strict consensus must remain mandatory for the configured six-agent entry workflow.



\### J. Capital and risk settings



\- Paper-trading capital.

\- Authorized trading capital.

\- Maximum position allocation.

\- Maximum total portfolio exposure.

\- Maximum planned risk per trade.

\- Maximum daily loss.

\- Maximum weekly loss.

\- Maximum drawdown.

\- Maximum open positions.

\- Maximum daily trades.

\- Maximum consecutive losses.

\- Maximum sector exposure.

\- Cash reserve.

\- Minimum liquidity.

\- Maximum spread.

\- Maximum slippage.

\- Allowed instruments.

\- Restricted instruments.

\- Minimum strategy reward-to-risk.

\- Cooldown rules.



All changes must be validated and audited.



Risk controls must be independently enforced by the backend.



\### K. Execution settings



\- Monitor-only mode.

\- Paper trading.

\- Broker sandbox.

\- Supervised live.

\- Controlled automatic mode.

\- Paper execution latency.

\- Simulated spread.

\- Simulated slippage.

\- Transaction-cost model.

\- Supported order types.

\- Order timeout.

\- Retry policy.

\- Reconciliation interval.

\- Entry restrictions.

\- Protective exit policy.

\- Partial-fill policy.

\- Position management.

\- Intraday square-off policy.



Real-money execution must remain disabled until separately authorized and all compliance, testing and operational requirements pass.



\### L. Strategy settings



For every implemented strategy:



\- Enable or disable.

\- Strategy version.

\- Trading session.

\- Timeframe.

\- Entry conditions.

\- Exit conditions.

\- Indicator parameters.

\- Market regime.

\- Position sizing.

\- Protective levels.

\- Profit-taking conditions.

\- Maximum holding period.

\- Backtesting results.

\- Paper-trading status.

\- Live authorization status.



New and modified strategies must require validation before live deployment.



\### M. News settings



\- News source configuration.

\- Refresh interval.

\- Company filters.

\- Sector filters.

\- Materiality threshold.

\- Duplicate detection.

\- Source verification policy.

\- News expiration.

\- Corporate announcement monitoring.

\- Global event monitoring.



\### N. Alerts settings



\- Price alerts.

\- Volume alerts.

\- Momentum alerts.

\- Agent decision alerts.

\- Order alerts.

\- Trade alerts.

\- Risk alerts.

\- Failed exit alerts.

\- Broker connection alerts.

\- Authentication expiry alerts.

\- System health alerts.

\- Daily summaries.

\- Dashboard notifications.

\- Windows notifications.

\- Optional Telegram and email integrations.



\### O. Scheduler settings



\- Pre-market preparation.

\- Market opening procedures.

\- Scanner schedule.

\- News refresh.

\- Research refresh.

\- End-of-day reconciliation.

\- Daily reporting.

\- Backtesting schedule.

\- Database maintenance.

\- Backup schedule.

\- Health checks.



Use actual exchange calendars and broker trading restrictions.



\### P. System settings



\- CPU resource budget.

\- Memory budget.

\- Worker concurrency.

\- Queue capacity.

\- Database retention.

\- Log retention.

\- Market-data storage limits.

\- Automatic restart policy.

\- Background job configuration.

\- Health monitoring.

\- Data export.

\- Cache management.



\### Q. Security settings



\- Local authentication.

\- Session timeout.

\- Credential management.

\- Trading authorization.

\- Audit logging.

\- Remote access restrictions.

\- Emergency controls.

\- API permissions.



Bind to localhost by default.



\### R. Backup and restore settings



\- Database backup.

\- Configuration backup.

\- Workspace backup.

\- Strategy export.

\- Scheduled backups.

\- Backup history.

\- Restore verification.

\- Backup retention.

\- Configuration import and export.



Secrets must be excluded from ordinary exports.



\## 16. CONFIGURATION IMPLEMENTATION RULES



Build a schema-driven configuration system.



Every setting must have:



\- Stable configuration key.

\- Data type.

\- Default value.

\- Allowed values or validation constraints.

\- Human-readable description.

\- Applicable operating mode.

\- Restart requirement.

\- Sensitivity classification.

\- Configuration version.



Implement:



\- Backend validation.

\- Persistent storage.

\- Save and Apply.

\- Unsaved-change warnings.

\- Reset to defaults.

\- Configuration version history.

\- Change audit logs.

\- Configuration rollback.

\- Safe import and export.

\- Clear restart-required indicators.



Do not create settings controls that have no actual backend effect.



Every functional setting must be wired to its relevant service.



Critical policy updates must be atomic and explicitly authorized.



\## 17. PROFESSIONAL ORDER MANAGEMENT



Build comprehensive interfaces for:



\- Order proposals.

\- Pending orders.

\- Open orders.

\- Filled orders.

\- Partial fills.

\- Cancelled orders.

\- Rejected orders.

\- Unknown outcomes.

\- Trade history.

\- Position history.

\- Broker reconciliation.



Display actual status transitions.



Provide advanced order-ticket interfaces for supported paper and sandbox operations.



Include estimated charges, available funds, quantity validation and risk information.



Ensure paper execution cannot accidentally route an order to a live broker.



\## 18. PORTFOLIO AND PERFORMANCE



Implement:



\- Equity curve.

\- Intraday P\&L.

\- Realised P\&L.

\- Unrealised P\&L.

\- Net P\&L after charges.

\- Cash balance.

\- Reserved capital.

\- Portfolio allocation.

\- Sector exposure.

\- Drawdown.

\- Trade distribution.

\- Win rate.

\- Profit factor.

\- Expectancy.

\- Strategy performance.

\- Monthly return calendar.

\- Cumulative returns.

\- Benchmark comparison.

\- Agent performance.

\- Execution quality.

\- Trading charges.

\- AI operating costs.



Use financial charts and compact analytical tables.



Support filtering by date, instrument, strategy, session and trading mode.



Do not present simulated performance as real trading results.



\## 19. RISK COMMAND CENTRE



Implement all 15 original mandatory checkpoints:



1\. Broker authentication and connection.

2\. Market session and instrument eligibility.

3\. Fresh and complete market data.

4\. Liquidity and spread validation.

5\. Valid strategy conditions.

6\. News and company risk validation.

7\. Five-agent consensus.

8\. Main Brain approval.

9\. Reward, risk and cost validation.

10\. Capital and exposure validation.

11\. Daily loss and risk limits.

12\. Final price and proposal freshness.

13\. Broker and regulatory compliance.

14\. Duplicate-order prevention and reconciliation.

15\. Valid execution authorization.



Show actual PASS, FAIL, PENDING, EXPIRED and NOT\_APPLICABLE states with explanations.



Provide risk utilization dashboards.



Implement separate emergency controls for pausing entries, cancelling pending entry orders and maintaining protective exits.



Do not make an emergency stop accidentally disable position protection.



\## 20. BACKTESTING LABORATORY



Create a professional research interface supporting:



\- Strategy selection.

\- Instrument universe.

\- Date ranges.

\- Strategy parameters.

\- Starting capital.

\- Transaction charges.

\- Slippage.

\- Execution assumptions.

\- Benchmark.

\- Walk-forward testing.

\- Out-of-sample testing.

\- Equity curves.

\- Drawdown.

\- Trade history.

\- Parameter comparison.

\- Strategy comparisons.

\- Agent evaluation.



Historical testing must avoid look-ahead bias, data leakage and unrealistic fills.



Compare multi-agent decisions against simpler rule-based strategies.



\## 21. SYSTEM MONITORING



Build an operational dashboard displaying:



\- Backend service status.

\- Market-data worker.

\- Scanner worker.

\- AI orchestration worker.

\- Risk engine.

\- Paper execution engine.

\- Position monitor.

\- Database.

\- Scheduler.

\- CPU utilization.

\- RAM utilization.

\- Disk utilization.

\- Feed latency.

\- Queue depth.

\- API request rates.

\- AI processing latency.

\- AI token consumption.

\- Uptime.

\- Recent errors.

\- Recovery activity.



Implement searchable structured logs with severity filters.



Never display a healthy status for a service that has not actually been checked.



\## 22. UPSTOX INTEGRATION



Verify current official documentation:



https://upstox.com/developer/api-documentation/



Implement supported:



\- OAuth authentication.

\- Instrument master.

\- Live market WebSocket.

\- Historical candles.

\- Intraday candles.

\- Quotes.

\- Market depth.

\- Portfolio.

\- Holdings.

\- Positions.

\- Orders.

\- Order updates.

\- Sandbox operations.



Handle authentication expiration, rate limits, connection loss and reconnection.



Verify current SEBI and exchange requirements before implementing live execution.



Never bypass static-IP, authentication or broker restrictions.



The default application must operate safely in paper mode without real-money execution.



\## 23. DATA INTEGRITY



Every financial data widget must indicate its status:



\- LIVE.

\- DELAYED.

\- HISTORICAL.

\- SIMULATED.

\- STALE.

\- DISCONNECTED.

\- UNAVAILABLE.



Do not substitute synthetic prices when a real feed disconnects without clearly changing the data mode.



Do not fabricate stock prices, agent discussions, order history, financial figures or performance metrics.



Display actual monitored instrument coverage instead of claiming unlimited market access.



\## 24. LOCAL PERFORMANCE OPTIMIZATION



The initial system runs on my ASUS Vivobook Windows 11 laptop.



Requirements:



\- No dedicated GPU dependency.

\- Efficient rendering.

\- Virtualized large tables.

\- Incremental chart updates.

\- WebSocket event batching.

\- Avoid unnecessary React re-renders.

\- Lazy-load secondary pages.

\- Efficient background workers.

\- Bounded processing queues.

\- Cached fundamental research.

\- Configurable AI budgets.

\- Persistent database.

\- Controlled storage growth.



Use deterministic calculations for the broad market scanner.



Invoke LLMs only for shortlisted candidates.



Measure actual CPU, memory, database growth, UI responsiveness and processing latency.



Do not introduce Kubernetes or unnecessary heavyweight infrastructure.



\## 25. PROFESSIONAL INTERACTION QUALITY



Every implemented button must work.



Every implemented menu must navigate correctly.



Every functional setting must persist.



Every chart must support its advertised controls.



Include:



\- Context menus.

\- Keyboard shortcuts.

\- Tooltips.

\- Confirmation dialogs for consequential actions.

\- Search.

\- Sorting.

\- Filtering.

\- Loading skeletons.

\- Useful empty states.

\- Actionable error messages.

\- Clear connection indicators.

\- Toast notifications.

\- Persistent notification history.

\- Accessible keyboard navigation.



No dead buttons, broken links or fake success messages.



\## 26. SECURITY AND RELIABILITY



Implement:



\- Protected local secrets.

\- Server-side credential access.

\- Input validation.

\- Localhost binding.

\- Application authentication.

\- Protected configuration endpoints.

\- Prompt-injection protection.

\- Independent risk enforcement.

\- Audit logging.

\- Database backups.

\- Order reconciliation.

\- Crash recovery.

\- Connection recovery.

\- Safe shutdown.

\- Health checks.

\- Background-worker supervision.



Do not expose broker credentials to AI agents or frontend code.



Do not permit automatic real-money execution merely because the application is installed.



\## 27. VISUAL QUALITY ASSURANCE



This is mandatory before declaring the frontend complete.



Use Playwright or another available browser testing tool to open the actual application.



Capture screenshots at:



\- 1366 × 768.

\- 1920 × 1080.

\- 2560 × 1440.



Inspect:



\- Overall financial-terminal appearance.

\- Panel alignment.

\- Chart sizing.

\- Typography.

\- Data density.

\- Text readability.

\- Color consistency.

\- Sidebar navigation.

\- Table alignment.

\- Configuration centre.

\- Dialogs.

\- Dropdowns.

\- Responsive behavior.

\- Overflow.

\- Scrollbars.

\- Keyboard navigation.



Fix all visible design defects.



Save screenshots under docs/screenshots/.



Do not simply claim the application looks professional without inspecting the rendered result.



Compare the finished interface against the visual conventions observed in the shortlisted open-source trading terminals.



\## 28. FUNCTIONAL TESTING



Test:



\- Automatic market scanning.

\- Opportunity scoring range.

\- Five-agent consensus.

\- Agent rejection.

\- Agent timeout.

\- Stale data rejection.

\- Independent risk enforcement.

\- Paper buy execution.

\- Paper sell execution.

\- Protective exits.

\- Duplicate-order prevention.

\- Portfolio accounting.

\- Settings persistence.

\- Workspace persistence.

\- Chart controls.

\- Navigation.

\- Broker disconnection.

\- Application restart.

\- Emergency controls.



Automated tests must never place real-money orders.



Record actual test results.



\## 29. IMPLEMENTATION PRIORITY



Do not attempt to create dozens of incomplete pages simultaneously.



Implement in this order:



Phase 1: Audit existing repository and research open-source UI references.



Phase 2: Build the professional CSS design system and application shell.



Phase 3: Implement dockable workspace, charts, watchlists and financial data grids.



Phase 4: Build the complete persistent configuration centre.



Phase 5: Integrate actual market-data services.



Phase 6: Implement Main Brain and agent discussion workspaces.



Phase 7: Implement autonomous paper trading, positions and risk monitoring.



Phase 8: Implement strategy research, backtesting and performance analytics.



Phase 9: Complete secondary workspaces and operational management.



Phase 10: Perform security, functional, visual and performance testing.



Every phase must produce a working deliverable.



\## 30. FINAL EXECUTION DIRECTIVE



Start modifying the actual existing project files immediately.



Do not respond with another theoretical architecture proposal.



First:



1\. Inspect the current repository.

2\. Create a Git checkpoint or backup.

3\. Identify working and broken components.

4\. Research the listed GitHub repositories.

5\. Select compatible libraries.

6\. Create the professional CSS design system.

7\. Rebuild the application shell.

8\. Implement the actual trading workspace.

9\. Implement the configuration centre.

10\. Connect the frontend to real backend functionality.

11\. Start the application.

12\. Open and inspect the actual rendered webpage.

13\. Fix visual and functional problems.

14\. Run automated tests.

15\. Update PROJECT\_STATUS.md.



If tools, credentials or external sources are unavailable, clearly document the blocker and continue with the parts that can be implemented.



Do not invent completed features.



Do not use hardcoded demonstration data as a substitute for finished functionality.



The final application must be a premium professional trading workstation with comprehensive market intelligence, six-agent AI coordination, independent risk controls, automated paper trading and a complete settings interface.



The objective is not to make another attractive AI dashboard.



The objective is to build genuinely functional professional trading software.



BUILD NEXUS AI PRO NOW.

## 31. Upstox Analytics Token and autonomous engine (5 December 2026)

- Use the one-year Upstox Analytics Token as the primary read-only market credential. Support separately supplied standard OAuth access tokens for data only. Encrypt credentials using per-user Windows DPAPI or an equivalent vault. Never store them in Git, application logs, browser storage, model prompts or response bodies.
- Verify and implement V3 streaming, quotes/depth, intraday and historical candles, market information, company fundamentals, instrument news, options, FII/DII, instrument master, monitored-universe breadth and supported charge estimates. Gate account-specific GET requests behind registered static-IP configuration plus broker validation. Exclude POST-only margin calculation from Analytics Token operations.
- Provide live status, timestamps, subscription and tick counters, latency, expiry, error history, connection tests, disconnect and bounded automatic reconnect. Keep genuine, stale, disconnected, historical and explicit fixture modes distinct. Historical replay must not price paper orders.
- Implement browser-independent market discovery, deterministic shortlisting, bounded scheduling, genuine five-agent reviews, evidence collection, structured responses, bounded clarification, unanimous approval, independent paper risk checks, protective exits and persistent decision events. New-entry pauses must leave protection active. Preserve a separate broker execution boundary and keep live orders disabled.
- Provide locally secured configuration for Upstox and OpenAI, Gemini, Claude, Groq, OpenRouter, Ollama and compatible inference. Include model discovery where supported, per-role configuration, budgets, usage, validation, error status and safe fallback policies. Expose engine controls, worker health and actual decision activity.
- Verify authenticated connectivity only after local credential entry. Exercise malformed credentials and responses, missing votes, provider timeout/unavailability, stale/disconnected quotes, duplicate proposals, budgets, automatic paper entry and protection, restart and settings persistence in isolated tests. Record any unavailable tools or credentials and all unverified functionality.

## 32. Independent market research and investment intelligence (6 December 2026)

Research must have a lifecycle, deadline, request quota and cost authorization independent of the trading session. Research shall operate on authorized, timestamped evidence during live sessions, pre-open, after close, weekends and holidays. It shall support individual equity, full-market and long-term research. Completed findings, source metadata, provisional rankings, agent output and usage shall persist in the existing SQLite database. The existing Main Brain, five specialist agents, model router, activity events and compliance gate shall serve both workflows. A historical recommendation cannot confer trading authorization. Reopening requires fresh market data, evidence and all existing independent trading authorization and risk checks.

Investment Intelligence shall cover listed-company financials, multibagger discovery, IPOs and post-listing follow-up, with six supported investment horizons, source-level evidence, comparable valuations, governance analysis and versioned theses. Historical winners and failures require point-in-time disclosures and corporate-action-adjusted data. Price returns, total returns and scenarios must be explicitly distinguished. Missing fields remain unknown. IPO discovery and research use authorized public data. Paper investments, simulated IPO records, real-money workflows and AI spending require separate accounting and authorization controls. Use the existing paper-first architecture, credentials, funds and mandatory risk checks.

Market-wide research shall preserve exchange-specific prices while deduplicating issuer financial research. Respect Upstox endpoint limits and market-data permissions, reserve capacity for protection, persist verifiable calculation lineage, report measured progress and distinguish historic from current information. Authorized exchange-file ingestion shall use validated manifests and preserve raw versus adjusted series. Benchmark cold and warm runs on identical data and limits. Keep critical SQLite financial writes durable and preserve valid research checkpoints across restart without resuming expired trading sessions.

## 33. Complete NEXUS PRO master specification (6 December 2026)

The [96-section master specification](docs/MASTER_SPECIFICATION_1206.md) preserves the supplied requirements in full and defines the extension to this document. The [requirements audit](REQUIREMENTS_AUDIT.md), [implementation plan](IMPLEMENTATION_PLAN.md) and [test report](TEST_REPORT.md) record implementation status and acceptance evidence.

## 34. Small-capital execution economics and agent reliability (6 December 2026)

For authorized two-hour paper portfolios of ₹5,000 and ₹10,000, use dated Indian cash-equity costs, validated net-of-cost evidence, and comparisons with cash. Maintain integer-paise brokerage, settlement and reservation accounting. Measure stage prices, available quotes, elapsed time and execution friction from actual records. Keep shadow proposals separate from approved strategy settings. Historical profit thresholds are reporting metrics only.

Centralize capital and position reservations and rotation transitions in the existing SQLite ledger. Enforce immutable position origin and horizon, session and user permissions, stale-decision invalidation, idempotency, protective exit priority and recovery from reconciled ledger state. Preserve the existing five specialists and Main Brain, with bounded communication, measured worker health and isolated acceptance tests. Keep Free Only as the default and live execution disabled. [Acceptance ledger](REQUIREMENTS_AUDIT.md#small-capital-and-agent-safeguard-extension--6-december-2026)

