---
name: india-timemachine
description: Replay Indian cash equities with NEXUS PRO costs using the local Windows workstation. Use only when the operator invokes this skill.
disable-model-invocation: true
---

# Replay Indian cash equities with NEXUS PRO costs

Use Backtest Laboratory (`/#research`) and `/api/backtests` for dated intraday or delivery replay. Compare the existing strategies with cash using the same bars, costs and window. Describe outcomes as historical simulations and report the sample size. The local engine supplies its own replay and walk-forward modes.

Use the existing loopback app at `http://127.0.0.1:8001`. Check `/api/health` for `live_execution_enabled=false` first. Preserve the venue (`INFY` for NSE, `BSE:INFY` for BSE) and URL-encode path parameters. These commands can only read data or calculate research and paper previews. Keep credentials and private market/account data out of external requests. If the local API is unavailable, report that state and keep missing values unknown.

See `docs/INDIA_SKILLS.md` for source attribution and workstation procedures.
