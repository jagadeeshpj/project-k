param([ValidateRange(1024, 65535)][int]$Port = 8001)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'Register-NexusStartup.ps1') -Port $Port
