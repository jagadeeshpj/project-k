---
name: india-exit
description: Review existing India paper position protection using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Review existing India paper position protection

Read holdings from `/api/dashboard` and the existing protection state from `/api/engine`. Review the protected stop and target already recorded for the exact paper symbol. Use `/#risk` for current controls. Never edit a protective trigger or infer an exit from a stale quote.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
