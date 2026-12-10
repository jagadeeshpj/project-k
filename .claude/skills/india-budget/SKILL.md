---
name: india-budget
description: Review available paper funds and NSE/BSE charge estimates using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Review available paper funds and NSE/BSE charge estimates

Read `/api/dashboard`, `/api/sessions` and `/api/paper-costs`. For a selected paper order, `POST /api/orders/estimate` with `symbol`, `side` and `quantity` returns a cost preview without a fill. Use integer paise for comparisons and refer to the session cap. Never reserve capital or submit an order.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
