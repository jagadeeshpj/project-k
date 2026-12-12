# Personal laptop migration runbook

Tool: `scripts/nexus_migrate.py`. It upgrades the personal Nexus database to the current schema in place (from a
staged copy, after a verified snapshot).

## What is preserved
- Personal DBs, financial records (orders, positions, holdings, audit log, trade plans, decisions), settings and
  research history. Every personal row is verified on a staged copy before the swap and again after it.
- Credentials: `%LOCALAPPDATA%\NexusPro\*.dpapi` (and any `*.dpapi` beside the DB). Never written, copied, deleted or
  imported; only checked as unchanged. They work only on the same machine and Windows user.
- An office DB is never copied over a personal DB.
- Real Trading stays locked (code constant). Deploying to port 8001 is a separate step, not part of this runbook.

## Steps
Replace `<OLD>` with the existing install folder, `<NEW>` with the new release folder.

1. Stop the running Nexus on the personal laptop:
   `powershell -NoProfile -File <OLD>\scripts\stop-nexus.ps1`
2. Unzip `nexus-pro-<commit>.zip (see RELEASE.json beside it)` into a NEW empty folder `<NEW>`. Never unzip over `<OLD>`.
3. Verify the zip. The hash printed must equal the `nexus-pro-<commit>.zip (see RELEASE.json beside it)` line in `SHA256SUMS` (expected `the hash listed in SHA256SUMS beside the zip`):
   `(Get-FileHash nexus-pro-<commit>.zip (see RELEASE.json beside it) -Algorithm SHA256).Hash`
4. From `<NEW>`, run setup pointing at the existing data dir:
   `powershell -NoProfile -File scripts\setup-nexus.ps1 -DataDir <OLD>\data`
   Expect `EXISTING DATABASE FOUND`, exit code 3, and a printed migrate command. Setup touched nothing. (Python 3.11+
   required; it creates `.venv` and installs `requirements.txt` first.)
5. Dry run (default; writes nothing to the target):
   `.venv\Scripts\python.exe scripts\nexus_migrate.py --target <OLD>`
   Check the report: `RESULT: OK`, no `REFUSED` or `FAILED`; `Schema plan` is what you expect; each `Secret file`
   line says `present, unchanged`; "all personal rows verified" step is present. Add `--report-file out.json` to keep it.
6. Only if step 5 is clean, apply:
   `.venv\Scripts\python.exe scripts\nexus_migrate.py --target <OLD> --apply`
   Order: ownership lock, snapshot + verify into `<data>\migration-backups\<stamp>\`, upgrade staged copy, verify rows,
   atomic swap, post-verify. The old DB is kept as `nexus.db.premigrate-<stamp>` (plus `-wal`/`-shm` copies).
   Any failure restores the old DB automatically (`rolled_back`).
7. Start the app from the install you intend to use and check it.

Exit codes: 0 ok, 1 failed (rolled back if it had swapped), 2 refused (nothing changed).
Refusals: target owned by a running server, target schema newer than this code, no `nexus.db` found, not a Nexus DB.

## Rollback
The CLI has no rollback flag. Stop Nexus, then either:
- Manual: rename `nexus.db.premigrate-<stamp>` (and its `-wal`/`-shm`) back to `nexus.db`, removing the migrated files first.
- Or from Python: `backend.migration_safety.rollback(manifest, db_path)` using the manifest in `migration-backups\<stamp>\`.
Credentials are untouched either way.

## Office research history (optional)
Do NOT pass `--import-research-from <office nexus.db>` unless you want it. It only merges research-history tables
(finished runs, historical screen/findings/features, shortlist research, news) with INSERT OR IGNORE; personal rows
always win, nothing else changes. Run the dry run with it first and read the eligible / inserted / skipped counts.
