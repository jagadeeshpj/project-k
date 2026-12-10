---
name: india-insiders
description: Review India public disclosures and deal reports using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Review India public disclosures and deal reports

Read `/api/intelligence/events` and inspect available public promoter, institutional and deal categories. A public report or trading pattern cannot establish improper activity. Quarantine any suspected confidential source and retain provenance.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
