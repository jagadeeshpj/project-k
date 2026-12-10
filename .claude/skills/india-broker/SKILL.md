---
name: india-broker
description: Review a NEXUS PRO paper order ticket using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Review a NEXUS PRO paper order ticket

Open the existing local paper ticket at `/#chart` and use `/api/orders/estimate` for a preview when a current eligible server quote exists. The operator confirms directly in the workstation. Keep all broker tools and connectors out of this workflow, including Kite, live orders and account credentials. Never call order submission endpoints.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
