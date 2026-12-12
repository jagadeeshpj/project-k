# NEXUS PRO session and recovery guide

## Paper costs and opportunity trace · SQLite schema 8

Schema 8 adds three tables for active paper position terms, recorded fill charges and opportunity price stages. Existing positions without terms retain the legacy fee during disposal. Back up the database before running the migration. The schema-7 backup `data/backups/nexus-20261206T080130-5958c7e6.sqlite` passed manifest verification and isolated restore. SQLite initializes schema 8 additively. The paper ledger retains integer-paise cash and order identities throughout.

## Research queue and holdings · SQLite schema 7

One broad market research job and one focused stock job may run at once. Additional jobs queue in their own lane within the 12-job limit. Their original deadline includes queued and paused time. Use **Market research → Research history** to select a job before pausing, resuming or stopping it. The worker reuses completed observations. A paused slot can be reassigned, so a resumed job may return to the queue. After restart, valid queued jobs can proceed while interrupted jobs require an explicit resume. Expired or stopped jobs retain their findings.

Migration 6 adds the per-lane queue index and provider dispatch timestamps. Migration 7 adds separate recorded holdings, broker snapshot and account refresh tables. Create and verify a backup before restarting a newer build. The verified pre-phase backup is `data/backups/nexus-20261206T043455-f81e2430.sqlite`. Run a verification restore in isolation and inspect it before considering a full offline restore. Windows DPAPI credentials are maintained separately from SQLite.

## Independent research and SQLite schema 5

Start research from the Trading Session or Market Research page. An active research run is independent of the trading clock. Pausing retains the original research deadline and reserved usage. Restart marks unfinished work interrupted and preserves completed rows. Select the interrupted run and choose **Resume** while its authorization remains valid. Start a new run after expiration. Safe shutdown readiness reports active or paused research until it is stopped or expires.

The additive schema 4 and 5 migrations retain the existing paper tables and add independent research, provider accounting, findings and completed-session feature snapshots. Financial and execution records retain `synchronous=FULL`. The verified pre-change copy is `data/backups/nexus-20261205T183749-b2f23f13.sqlite`. Use an isolated restore to inspect pre-change data.

## Activity and notifications

Open **Live AI Activity** to see the backend’s recorded work. **Market coverage** counts distinct symbols for which the REST scanner received a fresh usable quote during the selected session. Requested symbols with missing quotes appear under filters. WebSocket subscriptions and active positions have separate counts. Outside a session the scanner shows the latest recorded session or an unavailable reading.

Use **Open monitoring window** for the compact browser view. On Windows with Microsoft Edge installed, the local command below opens the same page as an app window and requests that it stay above other windows. Closing either window leaves the backend running. Pause and the emergency stop affect new entries. Position protection still requires the backend and current prices.

```powershell
.\scripts\open-nexus-monitor.ps1 -AlwaysOnTop
```

Desktop notifications are off by default. Enable them under **Live AI Activity → Notifications**, then **Save preferences** and use **Test desktop alert**. The alert worker uses the logged-in Windows desktop. Operating-system focus settings can suppress presentation. All events remain in the workstation history, including events suppressed by Do not disturb or frequency grouping.

In **Upstox market data**, set the quote batch size and spacing. The worker downloads both cash-equity catalogs and matches the official suspension file by instrument key, trading series and exchange token. The configured exchange and cap select the base WebSocket subscriptions. The priority list adds managed positions and shortlisted symbols. Models receive market-related cloud evidence only if external processing has been verified and explicitly enabled under **Autonomous engine**. The News and Critical Review agents require local inference in this release because the cloud projection excludes raw evidence text. [Upstox instrument files](https://upstox.com/developer/api-documentation/instruments/) · [BSE equity circular](https://www.bseindia.com/markets/MarketInfo/DownloadAttach.aspx?attachedId=8a7fec3a-95bc-4bd2-82de-76e2a84e2915&id=20250429-51)

**Backtest laboratory → Walk-forward validation** uses a separate shadow research ledger. Select at least 150 historical daily NSE candles. The evaluation uses Upstox’s current published delivery-charge assumptions, configurable spread and slippage, and a fixed holdout. It displays its single-instrument coverage limit. [Upstox charges](https://upstox.com/brokerage-charges/) · [Upstox full quote limits](https://upstox.com/developer/api-documentation/get-full-market-quote-v3/)

## V2.2 database migration and rollback

Schema 2 adds the market, opportunity and notification tables. Schema 3 adds shadow evaluations and historical paper protection parameters. The upgrade preserved prior portfolio data, settings and DPAPI credentials. The verified pre-change database is `nexus-20261205T180832-ce821ebc.sqlite`. Use **Verify isolated restore** before restoring a snapshot. Archive the post-upgrade ledger and use the offline restore procedure below if a rollback is required. Keep the application version and ledger schema matched when going back to an older build.

## Start and end a session

1. Start the local backend and open **Trading session** at `http://127.0.0.1:8001/#session`.
2. Choose a duration, universe, paper capital limit, wind-down interval and end policy. The defaults are two hours, a 10-minute wind-down and monitor-only mode. Choose **Autonomous paper** when you want the five-agent workflow to create simulated entries.
3. Select **Validate & start**. NEXUS checks fresh Upstox data, official cash-market hours, recent bars and news connectivity, the SQLite ledger and eligible AI model discovery. The authorized end is capped by the earliest applicable market close. During monitor-only sessions, the scanner can run even when models are unavailable.
4. Select **End Session & Prepare Shutdown** and wait for **Ready**. A pending reconciliation or open paper position blocks readiness. The monitor remains available while NEXUS and fresh market data are available. The laptop and internet connection must remain available for protective exits.

The intraday close policy attempts to close managed paper positions with a fresh quote during wind-down. The delivery policy also closes managed positions and leaves separately entered holdings for review. Manual review and continued monitoring leave positions in the ledger. Outside an active authorization, restarted workers monitor restored managed positions and begin research only after you explicitly start a new session.

During a session, the loss cap uses realized trading-day P&L including paper charges and fills from earlier sessions. The system uses India Standard Time for trading-day attribution. Open position values require fresh marks. Existing cash, positions and orders stay in the SQLite ledger across sessions.

## Run on Windows

Run these commands from the project directory. The project virtual environment must already exist for scripts that run Python.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm ci
.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8001 --no-access-log
```

The supplied logon task runs with the current Windows user’s limited privileges and DPAPI identity. If starting via Task Scheduler, stop the foreground backend after shutdown readiness passes before starting the scheduled instance. Task Scheduler restarts the process after failure and the per-ledger lock enforces one backend. A restart restores monitoring and reconciliation and leaves new-session authorization idle.

```powershell
.\scripts\install-service.ps1
.\scripts\start-nexus.ps1
.\scripts\status-nexus.ps1
.\scripts\stop-nexus.ps1
.\scripts\restart-nexus.ps1
.\scripts\uninstall-service.ps1
```

Use the same `-Port` for registration and stop, restart, or status scripts if you change the default. `stop-nexus.ps1` obtains the server's readiness check before stopping the scheduled process. Task Scheduler registration and behavior after a Windows logon still need local verification.

## Back up, verify and restore

**Memory & recovery** provides an online SQLite backup, checksum and isolated restore verification. Optional scheduled backups use the retention and free-space thresholds in that workspace. Verified backups are in `data/backups/` and isolated restore copies are in `data/restores/` when using the default database. The SQLite backup contains the ledger, settings and research. Credential blobs are held separately by the Windows user profile. Restoring on a machine or Windows account without those credentials requires entering them again locally.

```powershell
.\scripts\backup-nexus.ps1
.\scripts\restore-nexus.ps1 -BackupName <backup-file-name>
.\scripts\test-recovery.ps1
```

Only use `restore-nexus.ps1 -BackupName <backup-file-name> -ReplaceOfflineLedger` when you intend to replace the stopped application’s ledger. This operation acquires the instance lock, verifies the source, creates a verified backup of the existing ledger and writes the restored ledger through SQLite. A corrupt backup fails verification before restoration. After a restore, start the backend, inspect the recovery checkpoint and compare fills, cash, and positions before authorizing a new session.

Backups labelled `pre-*` (made before each schema migration or restore) are never pruned by retention; delete old ones by hand from `data/backups/` once they are no longer needed.
