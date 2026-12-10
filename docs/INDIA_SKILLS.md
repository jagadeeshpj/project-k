# India Day Trader skills for NEXUS PRO

The project includes 11 Claude slash commands under [`.claude/skills`](../.claude/skills). Start a Claude Code session in the NEXUS project directory to use them. They read or calculate against the existing Windows workstation at `127.0.0.1:8001`. Order confirmation takes place in NEXUS PRO’s existing paper ticket. The skill set does not install a broker connector.

The original India edition is saved as a [source ZIP](references/india-day-trader-skill/source.zip) with its [MIT license](references/india-day-trader-skill/LICENSE). It is pinned to `7417a8f0fa39a066fe5d4c728ab272ef69f1e7e4` and its SHA-256 is `9b32541ca66b91a1a4541483082f6da72a6d6f902f62ee367303c898d75fe56a`. The workstation commands are local adaptations. The upstream Python files were inspected as source. The pinned source documents its lineage from Jake Schincariol’s US edition. [India source](https://github.com/niftytrader36/india-day-trader-skill/tree/7417a8f0fa39a066fe5d4c728ab272ef69f1e7e4) · [US upstream](https://github.com/jakeschincariol/day-trader-skill)

| Command | NEXUS action |
| --- | --- |
| `/india-scanner` | Shows exchange-qualified market coverage and preliminary ranks. A focused setup can include the first 15 minutes of the regular-session opening range. |
| `/india-news` | Reviews authorized public announcements and their source dates. |
| `/india-entry` | Resolves the trading venue and checks the proposed setup and the latest recorded quote timestamp. |
| `/india-exit` | Reviews recorded protective levels for an existing paper position. |
| `/india-timemachine` | Uses the existing dated replay and walk-forward tools with NEXUS costs. Upstream Monte Carlo is available as source reference. |
| `/india-risk` | Reviews paper session readiness, timing and recorded independent risk status. |
| `/india-budget` | Reads session capital and previews costs without creating an order. |
| `/india-broker` | Opens the existing paper ticket for operator review. |
| `/india-alerts` | Reads the existing alerts and position activity. |
| `/india-analyst` | Opens supported quarterly and annual financial evidence. |
| `/india-insiders` | Checks available authorized public disclosures and deal records. |

## Changes and verification

| Change | Files | Verification |
| --- | --- | --- |
| Installed project skill wrappers and saved upstream reference | `.claude/skills/india-{alerts,analyst,broker,budget,entry,exit,insiders,news,risk,scanner,timemachine}/SKILL.md`, `docs/references/india-day-trader-skill/source.zip`, `docs/references/india-day-trader-skill/LICENSE` | Open a Claude Code session in Project-k and enter `/india-scanner`. The 11 definitions, source ZIP CRC, and SHA-256 passed local checks. |
| AI route readiness and job counts | `backend/engine_routes.py`, `backend/research.py`, `backend/static/index.html`, `backend/static/sessions.js`, `backend/static/activity.js`, `backend/static/terminal.css`, `tests/test_router_readiness.py` | Open Trading Session. The banner shows route readiness and links to AI Router. Live AI Activity distinguishes requests sent, responses, votes and each outcome. |
| Approved and preliminary boards | `backend/market_board.py`, `backend/static/market-board.js`, `backend/static/index.html`, `tests/test_market_board.py` | Open Command Centre and inspect the approved list above the preliminary screen. Five distinct valid votes, current independent validation and the authorized entry window are required for paper eligibility. |
| Venue display | `backend/static/instrument-utils.js`, `backend/static/terminal.js`, `backend/static/market-board.js`, `backend/static/global-search.js`, `backend/static/holdings.js`, `backend/static/activity.js`, `tests/terminal.e2e.mjs`, `tests/workstation-bugs.e2e.mjs` | Search for INFY and open the venue-specific chart. The terminal displays `INFY · NSE` or `INFY · BSE`, with the route and ledger identity preserved. |
| Setup and opening range | `backend/setup_score.py`, `backend/app.py`, `backend/core.py`, `backend/static/setup-score.js`, `backend/static/index.html`, `backend/static/terminal.css`, `tests/test_setup_score.py`, `tests/test_workstation_activity.py` | Open Market Scanner or Trading Terminal, enter a proposed price and click **Check setup**. Review the evidence behind the score and any missing inputs. The opening-range check uses the NSE/BSE setup pattern from the India scanner with NEXUS candle retrieval. |

The setup endpoint is `POST /api/scanner/setup-score?include_opening_range=true`. Send `symbol`, `exchange`, integer-paise `entry_price` and `side`. Optional sector and volume inputs remain unknown when coverage is unavailable. The score is capped at nine to reconcile the supplied point weights with the nine-point display. The submitted price informs the opening-range comparison. It does not price or authorize paper execution.

Run the targeted tests from PowerShell:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_setup_score.py tests/test_router_readiness.py tests/test_market_board.py
npm run test:e2e
```

Schema 9 adds one table for source-supplied sector observations. The original ledger and market sources are reused. The exact migration appears in [`backend/setup_score.py`](../backend/setup_score.py).

```sql
CREATE TABLE IF NOT EXISTS instrument_sectors (
    instrument_key TEXT PRIMARY KEY,
    sector TEXT NOT NULL,
    industry TEXT,
    updated_at TEXT NOT NULL
);
```
