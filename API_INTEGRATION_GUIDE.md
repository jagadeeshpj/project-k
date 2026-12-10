# Nexus PRO API integrations

## Market discovery and AI Buddy

| Route | Contract |
| --- | --- |
| `GET /api/discovery` | Read coverage, actual equity subscriptions, recent allocation changes and Upstox request-window usage. Scanned counts measure unique attempts. Fresh, stale and unavailable observations are reported separately. |
| `PUT /api/discovery/policy` | Set the venue, sector, price range, liquidity, momentum, horizon or saved watchlist. The existing paper risk rules still apply. |
| `POST /api/discovery/focus` | Validate a venue-specific official equity symbol and request temporary streaming priority within the configured cap. |
| `GET /api/research/instruments?q=…&offset=…` | Search the official NSE/BSE roster by symbol, name or ISIN. Venue identity is preserved across every result. |
| `GET/POST /api/buddy/chats` | Search local conversations or begin one. Use `GET/PUT/DELETE /api/buddy/chats/{id}` to open, rename or remove it. |
| `POST /api/buddy/chats/{chat}/turns` | Provide an idempotency UUID, question, optional depth and up to four explicit symbols. This is a research request. |
| `GET /api/buddy/turns/{turn}/events` | Read ordered progress and the final report as server-sent events. Reconnection supports `Last-Event-ID`. Stop the conversation's active work with `POST /api/buddy/turns/{turn}/stop`. Existing shared research jobs can be managed from Market Research. |
| `GET/POST /api/buddy/alerts` | Inspect or create a price, corporate announcement or earnings alert. Price alerts observe existing fresh streaming quotes while the workstation runs. Cancel one with `DELETE /api/buddy/alerts/{id}`. |

## Workstation data and paper planning

| Route | Contract |
| --- | --- |
| `GET /api/candles/cache-stats` | Counts durable completed bars and unique instruments. The hit rate and avoided API calls describe fully covered chunks on the latest recorded IST request date. |
| `GET /api/candles/{symbol}/markers` | Returns timestamped paper fills for the exact venue and corporate events with verified evidence. Use `BSE:SYMBOL` for BSE. |
| `GET /api/scanner/sector-summary` | Returns classified observed sector breadth with source and coverage. `GET /api/opportunities?sector=...` filters the scanner. |
| `POST /api/scanner/sector-summary/refresh` | Fills missing classifications and caches dated completed-session observations for the heatmap independently of trading sessions. Uses the [Upstox company profile](https://upstox.com/developer/api-documentation/get-company-profile/) and [daily OHLC quotes](https://upstox.com/developer/api-documentation/get-market-quote-ohlc-v3/), with historical candles as a bounded fallback. |
| `POST /api/candles/{symbol}/markers/refresh` | Imports [Upstox corporate action dates](https://upstox.com/developer/api-documentation/get-corporate-actions/) through the existing Corporate Intelligence policy. |
| `GET /api/scanner/trend-alignment` | Takes `symbol`, `exchange`, and optional `side`. Returns completed timeframe inputs, SMA, latest observed timestamp and warnings for missing evidence. |
| `GET/POST /api/watchlists` | Browse or create named watchlists. `PUT/DELETE /api/watchlists/{id}` manages a list. Membership uses the confirmed venue-specific instrument key. |
| `GET /api/portfolio/journal/export` | Use `format=csv` or `format=json` with optional `from=YYYY-MM-DD` and `to=YYYY-MM-DD`. Money uses paise or explicitly labeled rupee columns. |
| `GET /api/portfolio/performance-mirror` | Returns period performance, full-position sample counts, time windows and sample-qualified historical exclusion scenarios. |
| `POST /api/portfolio/stress-test` | Takes a supported `scenario` and optional `custom_pct` and `sector`. Returns paise estimates and warnings for missing market marks or sector data. |
| `POST /api/paper/validate-trade-plan` | Send venue, side, entry, stop and target in paise, quantity, reason and current session ID. An approved buy supplies an expiring `plan_id` for `POST /api/orders` in the existing paper workflow. |
| `GET/POST /api/portfolio/rotations` | Get the ledger view and eligible managed intraday positions, or authorize a specific source symbol, replacement, quantity and current session ID. Supply a UUID `id` to make retries idempotent. |
| `POST /api/portfolio/rotations/{id}/cancel` | Send the current `version`. Cancellation releases reserved shares or confirmed proceeds. Completed fills remain in the paper journal. |
| `POST /api/research/exchange-archive?exchange=NSE` | Upload the raw bytes of one completed cash-equity UDiFF CSV or ZIP up to 8 MiB. The same report is idempotent. `GET` returns archive coverage and `GET /api/research/exchange-archive/ranking?exchange=NSE` returns a dated provisional ranking. |
| `POST /api/research/sessions` | Set `performance_profile` to `live`, `balanced` or `deep`. The existing session status route reports recent screening throughput and p50/p95/p99 batch latency. |

## Upstox

Open **Upstox market data** at http://127.0.0.1:8001/#upstox. Select **Analytics Token**, paste the credential into the password field, and enter the creation and expiry dates shown in Upstox Developer Apps. Choose NSE, BSE or both and a subscription cap. Click **Save & connect**, then **Test connection**. The test verifies an authenticated REST quote address independently of the WebSocket connection. For standard OAuth, enter an access token already issued by Upstox and its expiry. Nexus does not perform the OAuth authorization-code exchange.

The credential is encrypted using per-user Windows DPAPI under the current Windows user's local application data directory. Start Nexus as the same user. SQLite receives only the credential metadata, and application responses omit the credential. Disconnect stops subscriptions. **Test connection**, independent research and requested historical instrument reads can use the saved token without an active stream. Account refresh requires an enabled connection and the static-IP setting.

| Data | Upstox source and behavior |
| --- | --- |
| Live feed | [Market Data Feed V3](https://upstox.com/developer/api-documentation/v3/get-market-data-feed/) and [one-time WSS authorization](https://upstox.com/developer/api-documentation/get-market-data-feed-authorize-v3/). Binary LTPC subscription and Protobuf decoder. Real-time trade timestamps and segment session state are required for paper fills. |
| Quotes and depth | [Market Quote API](https://upstox.com/developer/api-documentation/market-quote/). V3 LTP and full quote/depth from the read-only dataset form. |
| Historical and intraday candles | [Historical Data V3](https://upstox.com/developer/api-documentation/historical-data/). Intraday chart, dated historical replay and chronological backtests. Replay steps through historical bars and never supplies account execution prices. |
| Market status, timings, holidays, FII/DII | [Market Information](https://upstox.com/developer/api-documentation/market-information/). FII/DII defaults to daily NSE cash flow. |
| Fundamentals | [Company Fundamentals](https://upstox.com/developer/api-documentation/fundamentals/). Profile, balance sheet, cash flow, income statement, holdings breakdown, ratios, corporate actions and competitors. |
| News | [Instrument news](https://upstox.com/developer/api-documentation/get-news/). Requests are limited to explicit instrument keys. |
| Options | [Contracts and put/call chain](https://upstox.com/developer/api-documentation/option-chain/). Chain requires expiry. |
| Equity universe and breadth | [Instrument files](https://upstox.com/developer/api-documentation/instruments/), downloaded without the token. Breadth counts fresh, monitored cash equities with valid previous close values and represents the selected subscription universe. |
| Brokerage and margin | [Brokerage estimate GET](https://upstox.com/developer/api-documentation/get-brokerage/) is available. The [order margin calculator](https://upstox.com/developer/api-documentation/margin/) uses POST and is excluded from Analytics Token requests. |
| Account information | The credentials and connection status are shared with **My Holdings**. The local registered-static-IP setting records user confirmation, while Upstox verifies the connection IP. See the account endpoints below. |

[Upstox’s Analytics Token scope](https://upstox.com/developer/api-documentation/analytics-token/) documents one-year validity and the static-IP distinction. Standard LTPC subscriptions use one socket; the app caps the selected equities at 4,900 plus four indices. Market requests use a same-host GET allowlist. The paper execution code receives a price and proposal identity only and has no broker credential.

### My Holdings and account reads

`GET /api/holdings?dataset=holdings` returns local recorded holdings and the last saved broker snapshot for the selected dataset. `POST /api/holdings/broker/{dataset}/refresh` requests a broker read on demand. Upstox validates the calling static IP for account reads. The operator's current static-IP setting is off. Use manual entry or CSV in the meantime. [Upstox account eligibility](https://upstox.com/developer/api-documentation/announcements/analytics-token-static-ip/)

| Dataset | Official endpoint |
| --- | --- |
| `holdings` | `GET /v2/portfolio/long-term-holdings`. [Holdings](https://upstox.com/developer/api-documentation/get-holdings/) |
| `positions` | `GET /v2/portfolio/short-term-positions`. [Positions](https://upstox.com/developer/api-documentation/get-positions/) |
| `funds` | `GET /v3/user/get-funds-and-margin` with header `Api-Version: 3.0`. [Funds and margin](https://upstox.com/developer/api-documentation/get-funds-and-margin-v3/) |
| `orders` | `GET /v2/order/retrieve-all` for the current day's order book. [Order book](https://upstox.com/developer/api-documentation/get-order-book/) |
| `trades` | `GET /v2/charges/historical-trades`, equities, 50 results per page. Optional date range and page in the local refresh request. [Trade history](https://upstox.com/developer/api-documentation/get-historical-trades/) |

Account refreshes retain only display fields and retrieval timestamps in SQLite. Failed refreshes preserve the last successful view. Saving a replacement token clears old account snapshots. The broker’s snapshot mark is shown with the account retrieval time. Manual/CSV marks use exchange ticks and display their actual trade timestamp and freshness. Broker and recorded positions are separate from simulated inventory.

### Paper cost calculation

Risk & Controls saves the brokerage plan through local `GET` and `PUT /api/paper-costs`. Inputs use basis points for turnover-based intraday brokerage and integer paise for caps and DP. The documented Basic profile starts at 10 bps with a ₹20 intraday cap, a ₹20 delivery cap subject to 2.5%, and ₹20 DP before GST. Upstox’s authenticated estimate returned 6 bps for the sampled intraday turnover. A user can enter verified account pricing without changing existing position terms. Compare both products through `GET /api/upstox/data/brokerage?product=I` or `product=D` with the selected instrument, price, quantity and side. The broker estimate reports DP separately. [Public tariff](https://upstox.com/brokerage-charges/) · [Upstox brokerage calculator API](https://upstox.com/developer/api-documentation/get-brokerage/) · [Delivery cap](https://upstox.com/plus/)

The NSE rate schedules distinguish ₹297 per crore and ₹10 IPFT from 1 October 2024, and ₹307 per crore with IPFT treated as included from 1 March 2026. BSE paper fills require a verified rate and automatically support identified dual-listed Group A/B scrips. Other BSE groups require tariff evidence. The model includes applicable STT, stamp duty, SEBI and GST on taxable fees, and charges DP once per ISIN and IST day. Booked charges use the broker estimate convention. Daily contract-note reconciliation and exchange-specific whole-rupee STT allocation remain open. [NSE levies](https://www.nseindia.com/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies) · [SEBI fee GST circular](https://archives.nseindia.com/content/circulars/FATAX52993.pdf) · [BSE circular](https://www.bseindia.com/markets/MarketInfo/DownloadAttach.aspx?attachedId=8a7fec3a-95bc-4bd2-82de-76e2a84e2915&id=20250429-51#page=46) · [STT settlement](https://nsearchives.nseindia.com/content/circulars/cmtr5588.htm)

`POST /api/orders/estimate` uses the same local quote and terms as the paper order. `POST /api/backtests` accepts `product`, `session_window_minutes`, `fee_basis`, `spread_bps`, `slippage_bps`, `impact_bps`, and an optional request-level `brokerage_plan`. `current` applies current tariff normalization to historical bars, `dated` uses the available dated exchange rates, and `legacy` explicitly compares the former 0.035% fee. Backtests and the paper candidate screen model friction separately from charges. Paper fill records use actual observed eligible prices and do not assert measured market-impact deductions.

If the market is closed, expect session status and possibly a snapshot, with stale marks and disabled fills. The dashboard never falls back to fixture prices. For diagnostics, read **API errors**, **Last API latency**, **Subscriptions requested**, and **Ticks received**. At market open a successful auth test, a connected socket, and increasing tick count verify the real token. Live exec is disabled. Authenticated Upstox connectivity has not yet been verified with the user's credential.

## AI providers

Open **AI integrations**, select the provider, enter a model and API key if applicable, set token budgets, enable inference and save. **Test and discover models** calls the configured endpoint with the backend-stored key. Use only inference endpoints you control or explicitly trust. Enabling an external provider permits transmission of the shortlisted, role-relevant evidence necessary for its analysis; it does not send credentials or local account records in the prompt.

Adapters follow the [OpenAI Chat API](https://developers.openai.com/api/reference/resources/chat), [Gemini compatibility API](https://ai.google.dev/gemini-api/docs/openai), [Claude Messages](https://platform.claude.com/docs/en/api/messages), [Groq compatibility API](https://console.groq.com/docs/openai), [OpenRouter Chat API](https://openrouter.ai/docs/api/api-reference/chat/send-chat-completion-request), and [Ollama compatibility API](https://docs.ollama.com/api/openai-compatibility). Named cloud providers use fixed official base URLs. Ollama uses loopback. A custom compatible provider can use its approved HTTPS base or loopback for development. Provider accounts and model-specific entitlements are unverified.
## Historical chart ranges

The workstation requests current-day charts through Intraday Candle V3. When Upstox returns an empty current-day response, the chart loads the last day with recorded historical bars. Range presets use minute, daily, weekly or monthly candles according to the requested span. Custom dates allow minute, hour, daily, weekly and monthly intervals. Historical requests use date segments within Upstox limits, normalize bar timestamps and deduplicate by timestamp. Older data may be unavailable for individual instruments. [Upstox Historical Candle Data V3](https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/) · [Upstox Intraday Candle Data V3](https://upstox.com/developer/api-documentation/v3/get-intra-day-candle-data/)

Weekend historical bars remain display and research data. Live execution remains disabled, and the paper order ticket uses current eligible prices.
