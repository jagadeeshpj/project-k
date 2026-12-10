$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName 'Nexus PRO Local Paper Workstation'
if ($task.State -ne 'Running') { Start-ScheduledTask -TaskName $task.TaskName }
