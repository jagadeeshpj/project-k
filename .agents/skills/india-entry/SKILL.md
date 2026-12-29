---
name: india-entry
description: Check an India paper entry setup using the local Windows workstation. Use only when the operator invokes this skill.
---


## Invocation and safety rules

- Use this workflow only when the operator explicitly requests this skill.
- Do not independently initiate trades, submit orders, or change workstation settings.
- Use only the existing local NEXUS PRO workstation at `http://127.0.0.1:8001`.
- Before accessing other workstation endpoints, verify `/api/health` reports `live_execution_enabled=false`.
- Preserve NSE/BSE instrument identity. Do not silently substitute one exchange for another.
- Treat missing, stale, incomplete, or conflicting evidence as unresolved.
- Never invent prices, quotes, financial values, disclosures, or timestamps.
- Do not expose API keys, tokens, passwords, account identifiers, or private data.
- Never call live broker order placement, modification, or cancellation endpoints.
- A research score or AI opinion is not execution authorization.
- If the local API is unavailable, report that clearly and do not fabricate results.
# Check an India paper entry setup

Resolve the venue through `/api/research/instruments?q=...`. Read `/api/research/instruments/{symbol}/quote` and run the setup score for the proposed entry. Use the setup detail to distinguish completed and current observations. Present evidence and timestamps for the user to review in Trading Terminal.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.

