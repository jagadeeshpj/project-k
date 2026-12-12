# M2 release notes (2026-12-11)

Branch `m2/integration` (worktree `wt-sl-int`), built on top of `shortlist/integration` @ 25998d5. Not pushed.
**Real Trading is LOCKED** (`REAL_ORDERS_PERMITTED = False`). Nothing was deployed to port 8001, and no migration has been run.

## What was added
| Area | Result |
|---|---|
| Rotation capital | Rotation buys and the cash they reserve while pending count against the intraday strategy's capital, position limit and per-trade risk. An unauthorized strategy refuses the rotation, the strategy is checked before the source position is sold, and protective exits are never blocked. |
| Real Trading backend | `trading_mode.py` and `real_broker.py`. `GET/PUT /api/trading-mode`: a REAL request returns 423 and is audited. `preview_order` is a dry run that evaluates every gate, using the same strict five-specialist check as rotation (exactly 5 reports, one per role, each with a source, at most 90 s old). `place_order` raises before any I/O. |
| Trading Mode UI | A Settings section shows the lock, the readiness checklist, an honest 423 refusal, and the broker panel. |
| Upstox broker config | The order token is stored DPAPI-encrypted in `upstox-order.dpapi`, separate from the market token, and is never echoed. Input is validated and the localhost/origin guards apply. Saving it does not unlock anything. |
| Ledger isolation | Schema v16 adds `real_orders`, `real_positions`, `real_fills` and `real_cash_events`. The migration is additive and idempotent. Tests show paper flows never touch `real_*`. |
| Five-specialist end-to-end | 37 tests drive the real autonomous entry path. Only 5/5 approval plus gate PASS plus an authorized strategy plus an open session produces an order. A mutation test confirms the suite catches a 4/5 rule. |
| Migration tooling | `backend/schema_migrate.py`, `backend/migration_safety.py`, `scripts/nexus_migrate.py` and `docs/handover/MIGRATION.md`. Dry run is the default. |
| Portable release | `scripts/build-release.ps1` builds a zip with no data, DBs or secrets. `scripts/setup-nexus.ps1` stops if a DB already exists and prints the migration dry-run command instead. See `docs/handover/RELEASE.md`. |
| UI defects | All 7 from `ui-verification.md` are fixed. |
| Test gaps | The 7 untested features now have 68 pytest cases plus a drawers spec, and 12 destructive actions are covered on isolated DBs. |

## How the personal laptop's data is protected
- Its DB is migrated in place, from a staged copy, after a verified snapshot.
- Rows are verified by primary key, the swap is atomic, and any failure rolls back.
- An office DB is never copied over it. The optional `--import-research-from` merges research-history tables only.
- `%LOCALAPPDATA%\NexusPro\*.dpapi` credentials are never written, and are only backed up. They restore only on the same machine and Windows user.

## Independent Opus review
No critical findings. All 2 important and 6 minor findings were fixed:
- **Important:**
  - The five-approval preview was looser than the engine's check.
  - Migration backups could have been committed to git.
- **Minor:**
  - The release excludes lacked `.dpapi` and env files.
  - A failed swap could delete the live WAL file.
  - The corrupt-target rollback fallback lost the WAL file.
  - A tampered manifest could redirect where secrets are restored.
  - Secret hashes appeared in the migration report.
  - The trading-mode GET route had no localhost guard.

## Tests (final merged build)
- **pytest: 1079 passed, 0 failed.**
- **Playwright: 31 specs, all pass.** In the full run, shortlist-workflow failed once on timing (the scan finished between polls). On rerun it hit the known Windows SQLite read error, which got the same retry fix as the provenance spec, and then it passed.

## Not done / limitations
- **Research performance:** the agent did not finish within the time limit, and nothing was merged. The 15-minute research-cycle benchmark still fails with a 30 s/call local model. Its branch `m2/perf` holds no commits.
- **Real Trading:** locked by design. There is no real-ledger-aware risk engine yet; risk validation uses the paper cap. `preview_order` has no route, and there is no confirmation mechanism.
- **Migration:** prepared, not run. Waiting for you to provide the personal-laptop installation.
- **Defects reported but not fixed:**
  - Adding a watchlist member returns a bare 500 when the instrument master can't be fetched.
  - The decision drawer drops the evidence link when `published_at` is a number (fixture data only).
  - Six spots still use native `confirm()`.
  - Untrack, member Remove and the CSV/report imports have no confirmation step. Whether they need one is your call.

## M3 update (same day): open items closed
- **Real Trading safeguards, still locked:**
  - `backend/real_risk.py` is a risk engine that reads the real ledger only.
  - `backend/real_confirm.py` issues one-time, 60-second order tokens tied to the exact order. A valid token still cannot place an order.
- **Unified daily loss limit, for paper and real separately (`backend/daily_loss.py`):**
  - Days follow IST (Asia/Kolkata).
  - Daily P&L counts realized, unrealized and charges, with no double counting.
  - Overnight shares are measured from the previous trading day's close, accepted only if it is at most 5 days old. Otherwise the entry price is used and flagged.
  - Every holding must have a current price; if any doesn't, buys are blocked and no breach is recorded.
  - Every BUY path is gated: manual, autonomous and rotation. Protective exits are never blocked.
  - A breach is stored per ledger and IST day. It survives restarts and price recovery, and the engine's price tick records breaches caused by unrealized losses.
  - Position sizing uses the full daily loss.
- **Research performance:** one research job is shared across all horizons of a symbol, and new symbols go first. The 2 s/call cycle went from 457 s to 143 s.
  - The 30 s/call target cannot be met under the five-specialist rule: 20 symbols × 5 reviews × 30 s = 3000 s or more, against a 900 s target. Meeting it needs a faster model or parallel model instances.
- **UI:** all native `confirm()` dialogs are replaced with the in-app dialog. Untrack, member Remove, CSV import and report import now ask for confirmation. Watchlist member add returns 502 instead of a bare 500.
- **Reviews:** two independent Opus reviews of the daily-loss logic. All findings are fixed except one minor partial:
  - The cost basis is blended when a same-day buy came before the first sell. It only matters when the previous close is unavailable.
- **Tests:**
  - Full pytest: 1123 passed, 0 failed.
  - After the last fix: the 233 affected tests pass (risk, rotation, engine, gates, migration).
  - Browser: trading-mode, destructive-actions, l8-terminal, redesign-quality 448/448, and terminal.e2e on an isolated server all pass.
- **Release:** `dist/nexus-pro-4ba00b6.zip`, 402 files, schema 16. It contains no data, databases or credentials. Schema 16 is unchanged, so personal-laptop migration compatibility is preserved.

## Final release
- **Same-day cost basis fixed:** the overnight basis is recovered when a same-day buy precedes the first sell. This was the one partial item above.
- **`.env.example` shipped:** sanitized template; the build refuses if it holds a value for a secret-looking key.
- **Migration test added:** preservation of extra DB files, backups and settings in the install.
- **Artifact:** `nexus-pro-<commit>.zip (see RELEASE.json beside it)`, SHA256 `the hash listed in SHA256SUMS beside the zip`. Install steps: `docs/handover/MIGRATION.md`.
- **Verification:** reuses the full run above (1123 pytest passed); affected suites were rerun after each fix.
- **Deferred to after the personal-laptop install:** hardware-specific research performance tuning and further app testing.
