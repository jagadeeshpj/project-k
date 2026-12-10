---
name: india-entry
description: Check an India paper entry setup using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Check an India paper entry setup

Resolve the venue through `/api/research/instruments?q=...`. Read `/api/research/instruments/{symbol}/quote` and run the setup score for the proposed entry. Use the setup detail to distinguish completed and current observations. Present evidence and timestamps for the user to review in Trading Terminal.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
