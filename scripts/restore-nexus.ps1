param(
    [Parameter(Mandatory)][string]$BackupName,
    [switch]$ReplaceOfflineLedger
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$operation = if ($ReplaceOfflineLedger) { 'restore' } else { 'verify' }
Push-Location $root
try {
    & '.\.venv\Scripts\python.exe' -m backend.recovery $operation --name $BackupName
    if ($LASTEXITCODE -ne 0) { throw 'Nexus restore failed.' }
} finally { Pop-Location }
