# Portable release: build and set up

## Build (source machine)
1. Commit everything you want shipped (the zip is built from `git archive HEAD`).
2. `powershell -NoProfile -File scripts\build-release.ps1` (add `-DryRun` to list files only).
3. Output in `dist\`: `nexus-pro-<sha>.zip`, `SHA256SUMS`, `RELEASE.json` (commit, date, schema version).
   Excluded always: `data/`, `*.db*`, backups, secrets, `.env`, other `.env.*`, `.venv`, `node_modules`, logs, tmp, `docs/handover/screenshots`.
   `.env.example` IS shipped as a sanitized template; the build refuses if it holds a value for a secret-looking key
   (TOKEN, SECRET, PASSWORD, API_KEY, ACCESS_KEY, CLIENT_SECRET).
4. Copy the three files to the personal laptop and verify: `(Get-FileHash nexus-pro-<sha>.zip).Hash` must match `SHA256SUMS`.

## Set up (personal laptop)
1. Unzip into a NEW empty folder (never over an existing install).
2. `powershell -NoProfile -File scripts\setup-nexus.ps1` (needs Python 3.11+; installs deps from `requirements.txt` into `.venv`; `-DryRun` only checks).
3. If it prints `EXISTING DATABASE FOUND` it stops (exit 3) and touches nothing. Follow `MIGRATION.md` (same folder):
   dry run first, then `--apply` only if happy.
4. Fresh install: creates an empty `data\` and `nexus.local.env`. Port defaults to 8001 (`-Port` to change).
5. Nothing is started or registered unless you pass `-StartService`. Real trading is locked in code and stays locked.
