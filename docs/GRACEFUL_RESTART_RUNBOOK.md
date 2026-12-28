# NEXUS PRO — Graceful Restart Runbook (After Market Close)

> **Safety Locks:** Keep `REAL_ORDERS_PERMITTED=false`, `live_execution_enabled=false`, Upstox read-only, Risk Guardian deterministic, and manual confirmation unchanged. Never restart during NSE/BSE market hours (`09:15–15:30 IST`) or during an active session unless using explicit `-ForceInSession` + typed confirmation phrase.

## 1. Pre-Restart Dry Run
```powershell
.\scripts\graceful_restart.ps1 -DryRun
```
Expected: prints the 7 steps and exits `0` without calling drain or stopping any process.

## 2. Standard After-Close Restart (Not Executed Automatically)
```powershell
# 1. Confirm current session is ended and market is closed (after 15:30 IST)
.\scripts\graceful_restart.ps1 -Port 8001
```
Expected outputs:
1. `POST /api/system/drain` returns `drain.state = "DRAINING"`.
2. In-flight reviews finish (up to 90s deadline), remaining leased queue items return to `QUEUED`, SQLite WAL checkpoints, and `graceful_restart_marker` is written.
3. Server transitions to `DRAINED` and exits cleanly without forced kill.
4. New server starts using `.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8001`.
5. Startup state machine progresses `STARTING -> RECONCILING -> FEED_WAIT -> READY` (3-min cool-off with entries blocked until `READY`).

## 3. Post-Restart Verification Checklist
- `GET /api/health` returns `200 OK`, `REAL_ORDERS_PERMITTED=false`, `live_execution_enabled=false`, `PAPER` mode.
- `GET /api/fast-path` shows all open positions (`managed_positions` / `protected_positions`) synced and subscribed with depth.
- `GET /api/scheduler/settings` and queue stats confirm persisted queue items restored with zero duplicates.
- `provider_rate_limit_snapshots` confirms active cooldowns/exhausted quotas survived restart (and expired ones cleared).
- Home displays unified spend figure (USD + INR paid usage) with any active paid path clearly marked and cap/budget warnings uncollapsed.
- If a fresh `graceful_restart_marker` existed (< 10 min old), open session resumed in `PAUSED` entries state awaiting explicit owner resume.

## 4. Rollback
If the new branch fails health/reconciliation checks:
1. Stop the new process on port `8001`.
2. Switch back to the prior known-good commit (`95363df` on `feat/m1-schema-recorder`).
3. Restart with the same `.venv` command and verify `GET /api/health`, `reconcile() == 0`, and open position protection.
4. Additive tables (`scheduler_review_queue`, `pacing_state`, `provider_rate_limit_snapshots`) are safely ignored by older commits.
