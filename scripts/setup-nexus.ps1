# Run on the target machine from the unzipped release folder. Never touches an existing database.
# -DryRun skips venv/pip (checks + detection only). Services start only with -StartService.
param(
    [ValidateRange(1024, 65535)][int]$Port = 8001,
    [string]$DataDir,
    [string]$PythonExe = 'python',
    [switch]$StartService,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $DataDir) { $DataDir = Join-Path $root 'data' }

# 1. Python >= 3.11
$ver = & $PythonExe -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ($LASTEXITCODE -ne 0 -or [version]$ver -lt [version]'3.11') { throw "Python 3.11+ required (found '$ver')." }
Write-Host "Python $ver OK"

# 2. venv + deps (user-run only; skipped in -DryRun)
if ($DryRun) { Write-Host 'DRYRUN: skipping venv and pip install' }
else {
    $venvPy = Join-Path $root '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $venvPy)) { & $PythonExe -m venv (Join-Path $root '.venv'); if ($LASTEXITCODE) { throw 'venv failed' } }
    & $venvPy -m pip install -r (Join-Path $root 'requirements.txt')
    if ($LASTEXITCODE) { throw 'pip install failed' }
}

# 3. Existing installation? Look at the target data dir, NEXUS_DATABASE_PATH and any *.db in the data dir.
$candidates = @()
if ($env:NEXUS_DATABASE_PATH) { $candidates += $env:NEXUS_DATABASE_PATH }
foreach ($d in @($DataDir, (Join-Path $root 'data'))) {
    if (Test-Path -LiteralPath $d) { $candidates += @(Get-ChildItem -LiteralPath $d -Filter '*.db' -File -ErrorAction SilentlyContinue | ForEach-Object FullName) }
}
$existing = @($candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) })
if ($existing.Count -gt 0) {
    Write-Host "EXISTING DATABASE FOUND: $($existing[0])"
    Write-Host 'Setup stops here and will not touch it. Review the migration plan first (dry run, writes nothing):'
    Write-Host "  .venv\Scripts\python.exe scripts\nexus_migrate.py --target `"$root`""
    Write-Host 'Only after reviewing it, add --apply (it snapshots and verifies before any change).'
    exit 3
}

# 4. Fresh install: empty data dir + local config. Real trading stays locked (code constant, not configurable).
New-Item -ItemType Directory -Force $DataDir | Out-Null
$cfg = Join-Path $root 'nexus.local.env'
if (-not (Test-Path -LiteralPath $cfg)) {
    "NEXUS_PORT=$Port`nNEXUS_DATABASE_PATH=$(Join-Path $DataDir 'nexus.db')`n" | Set-Content -Encoding ASCII $cfg
}
Write-Host "Fresh install ready. Data dir: $DataDir  Port: $Port  Real trading: LOCKED"
if ($StartService) {
    & (Join-Path $PSScriptRoot 'install-service.ps1') -Port $Port
    & (Join-Path $PSScriptRoot 'start-nexus.ps1')
} else {
    Write-Host "Not started. To run: .venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port $Port"
    Write-Host 'Or re-run with -StartService to register and start the Windows task.'
}
