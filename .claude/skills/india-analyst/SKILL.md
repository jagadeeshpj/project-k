---
name: india-analyst
description: Read verified Indian company financial results using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Read verified Indian company financial results

Resolve the venue symbol and read `/api/investment/financials/{symbol}` or open `/#investment`. Separate fiscal period, publication and retrieval dates. Show unavailable data explicitly and link authorized evidence.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
