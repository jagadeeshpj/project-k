param([ValidateRange(1024, 65535)][int]$Port = 8001)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'stop-nexus.ps1') -Port $Port
& (Join-Path $PSScriptRoot 'start-nexus.ps1')
