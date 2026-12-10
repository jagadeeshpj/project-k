---
name: india-risk
description: Review NEXUS PRO paper risk and readiness using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Review NEXUS PRO paper risk and readiness

Read `/api/sessions`, `/api/engine` and `/api/health`. Show current authorization, cutoff, provider evidence and independent risk state. Any incomplete or stale input remains unresolved. A research score cannot confer execution authorization.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
