$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    & '.\.venv\Scripts\python.exe' -m pytest -q tests/test_lifecycle.py
    if ($LASTEXITCODE -ne 0) { throw 'Nexus recovery tests failed.' }
} finally { Pop-Location }
