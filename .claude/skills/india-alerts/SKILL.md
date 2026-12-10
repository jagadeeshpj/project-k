---
name: india-alerts
description: Review NEXUS PRO position and research alerts using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Review NEXUS PRO position and research alerts

Open `/#live` or read `/api/workstation/events` and `/api/workstation/state`. Report actual stop, target and system events with observed timestamps. Leave notifications and monitoring controlled by the existing settings.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
