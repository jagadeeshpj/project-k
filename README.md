# NEXUS PRO

Local trading workstation with Upstox read-only market data, financial charts, a scanner, five-role AI reviews, manual and autonomous paper execution, and historical replay. Live broker execution is disabled. The production workstation starts without quotes until Upstox data is available.

## Start

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm ci
.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8001
```

Open http://127.0.0.1:8001. The workstation uses a five-workspace vanilla-JS interface: **HOME** (`#home`), **DISCOVER** (`#discover`), **AI RESEARCH** (`#ai-research`), **PORTFOLIO** (`#portfolio`), and **ACTIVITY** (`#activity`), plus **Settings** (`#settings`). API documentation is at `/docs`. Ctrl+K searches for an instrument or workspace.

Settings and mutation routes (including `PUT /api/preferences` and `POST /api/backtests`) enforce the `localhost_settings` guard. Real broker execution remains permanently locked (`REAL_ORDERS_PERMITTED=False`, `live_execution_enabled=False`).

### M1a/M1b Passive Market Recorder (Default OFF)

M1a freezes the canonical zero-side-effect `backend/market_schema/` package (`SCHEMA_VERSION = 1`, integer paise, UTC ns) and additive SQLite Schema v18 (`market_instruments`, `corporate_actions`). M1b adds a non-blocking raw-tap recorder (`backend/recorder.py`), recorder-thread DQ gate `R1`–`R9` (`backend/dq_gate.py`), and monotonic hop timing (`backend/hop_timing.py`), all disabled by default:

- `NEXUS_RECORDER=false` — enable passive raw-tap recording via `queue.put_nowait()` only.
- `NEXUS_DQ_GATE=false` — enable `R1`–`R9` DQ bitmask flagging in the recorder thread.
- `NEXUS_HOP_TIMING=false` — enable monotonic hop histograms & `EventLoopLagMonitor`.
- `NEXUS_RECORDER_FORMAT=auto` — tri-codec fallback: `parquet` → `jsonl_zst` (Python 3.14+ stdlib `compression.zstd`) → `jsonl_gz` (stdlib `gzip`).
- `NEXUS_RECORDER_QUEUE_SIZE=16384`, `NEXUS_RECORDER_MIN_FREE_MB=512`, `NEXUS_RECORDER_DIR=<db_dir>/market`.

Inspect recorder state on localhost via `GET /api/system/recorder`. See [Architecture v3.2](docs/ARCHITECTURE_V3_2.md), [Decision Records](docs/DECISION_RECORDS.md), and [Market Schema](docs/MARKET_SCHEMA.md).

Open **Upstox market data** to enter the Analytics Token and test the connection. Use **AI integrations** to enable inference and **Autonomous engine** to start in Monitor only. See the [API integration guide](API_INTEGRATION_GUIDE.md) and [agent guide](AGENT_CONFIGURATION_GUIDE.md).

Open **Market research** to run a broad scan and a focused stock review concurrently. Open **My Holdings** to track manual or CSV holdings and view permitted Upstox account snapshots. Paper positions and orders are listed under **Portfolio & orders**. Use [the A–Z handoff](readme__1206.md) for the complete feature inventory and [the requirements audit](REQUIREMENTS_AUDIT.md) to compare it with the master specification.

If setup was interrupted or Windows reports `WinError 10013`, see [Windows setup](docs/WINDOWS_SETUP.md).

The 11 project-local India Day Trader commands and their original MIT source archive are documented in the [India skills guide](docs/INDIA_SKILLS.md).

## Test

```powershell
.\.venv\Scripts\python.exe -m pytest -q
npm run test:e2e
```

The browser command uses the running app at port 8001 for screenshots. It launches a separate temporary database and server for mutating tests. Edge is the default Playwright browser channel.

## Paper account

The [Market research](http://127.0.0.1:8001/#market-research) workspace can run while trading is idle or the market is closed. Leave symbols blank to use the eligible NSE/BSE catalog or enter a symbol for focused research. Set duration and AI request limits independently. Use zero requests for deterministic research and keep spending caps at zero for free-only operation. The watchlist records its actual historical reference and reopening checks.

Investment Intelligence uses the existing Upstox read-only credential for reported company financials and IPO lists, with separate filters for mainboard and SME. **IPO source settings** controls automatic refresh and the page limit for each stage. The valuation form calculates illustrative price outcomes from entry P/E, exit P/E and assumed annual EPS growth. [Investment Intelligence](http://127.0.0.1:8001/#investment)

The server validates authoritative quote, normal session, freshness, quantity, cash, per-order cap, inventory and pause state. Autonomous entries also require all five agent approvals and an independent deterministic policy. The managed-position protection worker remains active while entries are paused. A test fixture can be enabled explicitly with `NEXUS_MARKET_MODE=fixture` for isolated tests. [Requirements audit](REQUIREMENTS_AUDIT.md) and [test report](TEST_REPORT.md) record coverage and open work.
