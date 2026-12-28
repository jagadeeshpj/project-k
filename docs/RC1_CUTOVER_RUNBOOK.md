# NEXUS PRO — `release/rc1` After-Close Cutover Runbook

> **Status:** Prepared on branch `release/rc1`. **DO NOT execute during NSE/BSE market hours (`09:15–15:30 IST`) or while an unconfirmed active session is open.**
> **Immutable Safety Locks:** `REAL_ORDERS_PERMITTED=false`, `live_execution_enabled=false`, Upstox strictly read-only, deterministic Risk Guardian, manual confirmation, Emergency Stop, integer-paise ledger, and audit chain.

## 1. Branch & Commit Lineage
- **Prior live commit (rollback target):** `95363df` (`feat/m1-schema-recorder`)
- **Current live commit on port `8001`:** `943e387` (`feat/continuous-parallel-graceful-restart`)
- **Release candidate:** `release/rc1` (contains `fix/audit-findings`, `feat/quant-rvol-gate-audit`, `feat/continuous-parallel-graceful-restart`, and RC1 wiring — all 6 new behavior flags default **OFF** except the concurrency-race fix and `fill_protection` sync).

## 2. Exact Cutover Commands (Owner Runs After `15:30 IST`)
```powershell
# 1. Confirm market is closed and active session is ended
Invoke-RestMethod http://127.0.0.1:8001/api/health

# 2. Take verified backup of live DB (including WAL/SHM)
$ts = Get-Date -Format "yyyyMMdd_HHmmss"
$bk = "backups\nexus_pre_rc1_$ts.db"
New-Item -ItemType Directory -Force -Path backups | Out-Null
Copy-Item data\nexus.db $bk -Force
if (Test-Path data\nexus.db-wal) { Copy-Item data\nexus.db-wal "$bk-wal" -Force }
if (Test-Path data\nexus.db-shm) { Copy-Item data\nexus.db-shm "$bk-shm" -Force }
Get-FileHash $bk -Algorithm SHA256

# 3. Verify integrity & audit chain on backup copy
.\.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect(r'$bk'); print('integrity:', c.execute('PRAGMA integrity_check').fetchone()[0]); c.close()"

# 4. Dry-run graceful restart script first
.\scripts\graceful_restart.ps1 -DryRun

# 5. Switch working tree cleanly to release/rc1 (after confirming no unintended dirty changes)
git status --short
git checkout release/rc1

# 6. Restart port 8001 cleanly on release/rc1 (exact env vars)
$c = Get-NetTCPConnection -LocalPort 8001 -State Listen -ErrorAction SilentlyContinue
if ($c) { Stop-Process -Id $c.OwningProcess; Start-Sleep -Seconds 3 }
$env:NEXUS_LLM_ENABLED='true'; $env:NEXUS_RECORDER='true'; $env:NEXUS_RECORDER_FORMAT='auto'; $env:PYTHONDONTWRITEBYTECODE='1'
Start-Process -FilePath ".\.venv\Scripts\python.exe" -ArgumentList @("-m","uvicorn","backend.app:app","--host","127.0.0.1","--port","8001") -WindowStyle Hidden
```

## 3. Expected Post-Cutover Verification Checklist
- `GET http://127.0.0.1:8001/api/health` → `{"status":"ok","mode":"PAPER","live_execution_enabled":false}`
- `GET http://127.0.0.1:8001/api/system/lifecycle` → returns `drain`, `startup`, `queue`, `pacing`, `rate_limits`, `dedupe`, `pre_ai`, `emergency_stop`
- `GET http://127.0.0.1:8001/api/engine` → includes `cap_reached`, `drain_state`, `startup_state`; all 6 new behavior flags default `false`
- `GET http://127.0.0.1:8001/api/scheduler/settings` → returns `200 OK` on localhost, `403` on non-localhost Host
- `GET http://127.0.0.1:8001/api/fast-path` → `protected_positions` matches open `positions` count
- `GET http://127.0.0.1:8001/api/ai-router/readiness` → includes truthful `unified_spend` (`usd` + `paid_daily_inr` + `paid_monthly_inr` + `paid_active`)
- Open Home (`http://127.0.0.1:8001/`) → confirm uncollapsed `[data-testid="home-rc-status-banner"]` displays spend and any active cap/drain/budget-lock warnings
- Verify `cash`, `positions`, `managed_positions` stops/targets, `strategy_book`, `emergency_stop`, and `audit_log` chain match pre-cutover snapshot

## 4. Rollback Plan (Tested Against Migrated Copy)
Additive tables (`scheduler_review_queue`, `pacing_state`, `provider_rate_limit_snapshots`) are safely ignored by older builds:
```powershell
# Stop RC1 process
$c = Get-NetTCPConnection -LocalPort 8001 -State Listen -ErrorAction SilentlyContinue
if ($c) { Stop-Process -Id $c.OwningProcess; Start-Sleep -Seconds 3 }

# Roll back to prior known-good commit (943e387 or 95363df)
git checkout 95363df

# Restart with identical .venv command and verify /api/health, /api/dashboard, /api/guardian/positions, /api/strategies
```
*(If a full DB restore is ever needed, stop the server first and restore `backups\nexus_pre_rc1_<ts>.db` over `data\nexus.db`, removing stale `-wal`/`-shm` files.)*
