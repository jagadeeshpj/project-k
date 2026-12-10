$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName 'Nexus PRO Local Paper Workstation' -ErrorAction SilentlyContinue
if ($task) {
    if ($task.State -eq 'Running') { throw 'Use stop-nexus.ps1 to prepare a safe stop before unregistering.' }
    Unregister-ScheduledTask -TaskName $task.TaskName -Confirm:$false
}
