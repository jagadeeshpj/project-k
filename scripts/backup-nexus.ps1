$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    & '.\.venv\Scripts\python.exe' -m backend.recovery backup
    if ($LASTEXITCODE -ne 0) { throw 'Nexus backup failed.' }
} finally { Pop-Location }
