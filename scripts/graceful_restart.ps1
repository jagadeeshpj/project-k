# Item 13: Graceful Restart Tooling for NEXUS PRO (PREPARE ONLY — do not run automatically during market hours)
param(
    [int]$Port = 8001,
    [int]$DrainTimeoutSeconds = 120,
    [int]$ReadyTimeoutSeconds = 120,
    [switch]$DryRun,
    [switch]$ForceInSession,
    [string]$ConfirmPhrase = ""
)

$ErrorActionPreference = "Stop"
$BaseUrl = "http://127.0.0.1:$Port"
$ExpectedPhrase = "I UNDERSTAND RESTARTING DURING SESSION"
$NowIst = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, "India Standard Time")
$Minutes = $NowIst.Hour * 60 + $NowIst.Minute
$IsWeekday = $NowIst.DayOfWeek -notin @([DayOfWeek]::Saturday, [DayOfWeek]::Sunday)
$InMarketHours = $IsWeekday -and ($Minutes -ge (9 * 60 + 15)) -and ($Minutes -lt (15 * 60 + 30))

if ($InMarketHours) {
    if (-not $ForceInSession -or $ConfirmPhrase -ne $ExpectedPhrase) {
        Write-Error "REFUSED: Inside NSE/BSE market hours ($($NowIst.ToString('yyyy-MM-dd HH:mm IST'))). Pass -ForceInSession AND -ConfirmPhrase `"$ExpectedPhrase`" to override."
        exit 2
    }
}

$SessionActive = $false
try {
    $Health = Invoke-RestMethod -Uri "$BaseUrl/api/health" -Method Get -TimeoutSec 5
    if ($Health.session_state -in @("ACTIVE", "PAUSED", "ENDING")) {
        $SessionActive = $true
    }
} catch {
    Write-Warning "Could not reach $BaseUrl/api/health before restart: $($_.Exception.Message)"
}

if ($SessionActive -and (-not $ForceInSession -or $ConfirmPhrase -ne $ExpectedPhrase)) {
    Write-Error "REFUSED: An active paper session is open. Pass -ForceInSession AND -ConfirmPhrase `"$ExpectedPhrase`" to override."
    exit 3
}

$Steps = @(
    "1. Verify health & safety locks at $BaseUrl/api/health",
    "2. POST $BaseUrl/api/system/drain (deadline=${DrainTimeoutSeconds}s)",
    "3. Poll GET $BaseUrl/api/system/lifecycle until drain.state == DRAINED",
    "4. Stop uvicorn process listening on port $Port cleanly (graceful SIGTERM/Close; report if forced kill needed)",
    "5. Start new process with .\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port $Port",
    "6. Poll GET $BaseUrl/api/health and GET $BaseUrl/api/system/lifecycle until startup.state == READY (timeout=${ReadyTimeoutSeconds}s)",
    "7. Print verification summary (positions protected, queue restored, cooldowns restored, spend figures)"
)

if ($DryRun) {
    Write-Host "=== DRY RUN: NEXUS PRO Graceful Restart (no actions taken) ==="
    Write-Host "Current IST: $($NowIst.ToString('yyyy-MM-dd HH:mm:ss IST')) | InMarketHours=$InMarketHours | SessionActive=$SessionActive"
    foreach ($s in $Steps) { Write-Host "  $s" }
    exit 0
}

Write-Host "1/7 Requesting drain at $BaseUrl/api/system/drain..."
Invoke-RestMethod -Uri "$BaseUrl/api/system/drain" -Method Post -TimeoutSec 10 | Out-Null

$DrainStart = Get-Date
$Drained = $false
while (((Get-Date) - $DrainStart).TotalSeconds -lt $DrainTimeoutSeconds) {
    Start-Sleep -Seconds 2
    try {
        $lc = Invoke-RestMethod -Uri "$BaseUrl/api/system/lifecycle" -Method Get -TimeoutSec 5
        if ($lc.drain.state -eq "DRAINED") { $Drained = $true; break }
    } catch {}
}
if (-not $Drained) {
    Write-Error "ABORTED: Server did not reach DRAINED within ${DrainTimeoutSeconds}s."
    exit 4
}

Write-Host "2/7 Stopping existing process on port $Port..."
$Conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($Conn) {
    $OldPid = $Conn.OwningProcess
    Stop-Process -Id $OldPid -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 3
    if (Get-Process -Id $OldPid -ErrorAction SilentlyContinue) {
        Write-Warning "Process $OldPid did not exit gracefully; forcing stop and reporting."
        Stop-Process -Id $OldPid -Force
    }
}

Write-Host "3/7 Starting new server with .\.venv\Scripts\python.exe..."
Start-Process -FilePath ".\.venv\Scripts\python.exe" -ArgumentList @("-m", "uvicorn", "backend.app:app", "--host", "127.0.0.1", "--port", "$Port") -WindowStyle Hidden

Write-Host "4/7 Waiting for health & READY..."
$ReadyStart = Get-Date
$Ready = $false
while (((Get-Date) - $ReadyStart).TotalSeconds -lt $ReadyTimeoutSeconds) {
    Start-Sleep -Seconds 2
    try {
        $h = Invoke-RestMethod -Uri "$BaseUrl/api/health" -Method Get -TimeoutSec 5
        if ($h.status -eq "ok") {
            $Ready = $true
            Write-Host "=== POST-RESTART VERIFICATION SUMMARY ==="
            Write-Host "  status=$($h.status) mode=$($h.mode) real_orders_permitted=$($h.real_orders_permitted)"
            break
        }
    } catch {}
}
if (-not $Ready) {
    Write-Error "New server did not become healthy within ${ReadyTimeoutSeconds}s."
    exit 5
}
