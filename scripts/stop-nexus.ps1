param([ValidateRange(1024, 65535)][int]$Port = 8001)
$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName 'Nexus PRO Local Paper Workstation'
if ($task.State -ne 'Running') { return }
$base = "http://127.0.0.1:$Port/api"
$view = Invoke-RestMethod "$base/sessions" -TimeoutSec 5
if ($view.shutdown -ne 'READY') {
    Invoke-RestMethod "$base/recovery/prepare" -Method Post -TimeoutSec 5 | Out-Null
    $limit = (Get-Date).AddSeconds(30)
    do {
        $view = Invoke-RestMethod "$base/sessions" -TimeoutSec 5
        if ($view.shutdown -eq 'BLOCKED') { throw 'Open positions or unresolved orders block shutdown. Keep Nexus running.' }
        if ($view.shutdown -eq 'READY') { break }
        Start-Sleep -Seconds 1
    } while ((Get-Date) -lt $limit)
}
if ($view.shutdown -ne 'READY') { throw 'No verified shutdown backup yet. Nexus is still running.' }
Stop-ScheduledTask -TaskName $task.TaskName
