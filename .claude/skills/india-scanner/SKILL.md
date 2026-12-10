---
name: india-scanner
description: Screen NSE/BSE equities in NEXUS PRO using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Screen NSE/BSE equities in NEXUS PRO

Open Market Scanner at `/#scanner`. Read `GET /api/opportunities?view=all&limit=20` and `/api/scanner`. Report coverage and exchange-qualified symbols. Distinguish historical and technical scores from approvals. For one setup, call the setup-score endpoint described in the local guide.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
