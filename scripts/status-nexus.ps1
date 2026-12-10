param([ValidateRange(1024, 65535)][int]$Port = 8001)
$ErrorActionPreference = 'Stop'
Get-ScheduledTask -TaskName 'Nexus PRO Local Paper Workstation' -ErrorAction SilentlyContinue | Select-Object TaskName,State
try {
    Invoke-RestMethod "http://127.0.0.1:$Port/api/sessions" -TimeoutSec 5 | Select-Object state,shutdown,uptime_seconds,unresolved
} catch { Write-Output 'Local backend unavailable.' }
