# Builds dist/nexus-pro-<sha>.zip (code only) + SHA256SUMS + RELEASE.json from `git archive`.
# -DryRun lists what would be packaged and writes nothing.
param(
    [string]$Ref = 'HEAD',
    [string]$OutDir,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $root 'dist' }

# Never ship data, databases, backups, secrets, envs, logs, temp files or screenshots.
$forbidden = @(
    '^(data|dist|backups|logs|tmp|\.venv|\.claude)/',
    '(^|/)migration-backups/',
    '\.premigrate-',
    '(^|/)nexus\.local\.env$',
    '(^|/)\.env\.(?!example$)',  # sanitized .env.example ships; every other .env.* never does
    '(^|/)(node_modules|\.venv|__pycache__)/',
    '^docs/handover/screenshots/',
    '\.(db|db-wal|db-shm|sqlite|sqlite3|log|key|pem|pfx|instance|dpapi)$',
    '(^|/)\.env$',
    '(^|/)[^/]*(secret|credential)[^/]*\.(json|txt|enc|key|dat)$'
)
# .env.example must stay a template: refuse to build if any secret-looking key carries a value
$envExample = Join-Path $root '.env.example'
if ((Test-Path $envExample) -and (Select-String -Path $envExample -Pattern '^\s*[A-Z0-9_]*(TOKEN|SECRET|PASSWORD|API_KEY|ACCESS_KEY|CLIENT_SECRET)[A-Z0-9_]*\s*=\s*\S' -Quiet)) {
    throw '.env.example contains a value for a secret-looking key; release refused'
}
$isForbidden = { param($n) foreach ($p in $forbidden) { if ($n -match $p) { return $true } }; $false }

Push-Location $root
try {
    $sha = (git rev-parse --short $Ref).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $sha) { throw "Cannot resolve git ref $Ref" }
    $commit = (git rev-parse $Ref).Trim()
    $tmp = Join-Path ([IO.Path]::GetTempPath()) "nexus-build-$sha-$PID.zip"
    git archive --format=zip -o $tmp $Ref
    if ($LASTEXITCODE -ne 0) { throw 'git archive failed' }
} finally { Pop-Location }

Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
$name = "nexus-pro-$sha"
$zipPath = Join-Path $OutDir "$name.zip"
$src = [IO.Compression.ZipFile]::OpenRead($tmp)
try {
    $keep = @($src.Entries | Where-Object { $_.Name -ne '' -and -not (& $isForbidden $_.FullName) })
    $skipped = $src.Entries.Count - $keep.Count
    # SCHEMA_VERSION lives in backend/core.py
    $schema = $null
    $core = $src.Entries | Where-Object { $_.FullName -eq 'backend/core.py' }
    if ($core) {
        $r = New-Object IO.StreamReader($core.Open())
        try { if ($r.ReadToEnd() -match '(?m)^SCHEMA_VERSION\s*=\s*(\d+)') { $schema = [int]$Matches[1] } } finally { $r.Dispose() }
    }
    if ($null -eq $schema) { throw 'SCHEMA_VERSION not found in backend/core.py' }
    if ($DryRun) {
        $keep | ForEach-Object { $_.FullName }
        Write-Host "DRYRUN: would write $zipPath ($($keep.Count) files, $skipped excluded, schema $schema, commit $commit)"
        return
    }
    New-Item -ItemType Directory -Force $OutDir | Out-Null
    if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
    $dst = [IO.Compression.ZipFile]::Open($zipPath, 'Create')
    try {
        foreach ($e in $keep) {
            $ne = $dst.CreateEntry($e.FullName, 'Optimal')
            $in = $e.Open(); $out = $ne.Open()
            try { $in.CopyTo($out) } finally { $out.Dispose(); $in.Dispose() }
        }
    } finally { $dst.Dispose() }
} finally { $src.Dispose(); Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }

$sha = [Security.Cryptography.SHA256]::Create()
$fs = [IO.File]::OpenRead($zipPath)
try { $hash = ([BitConverter]::ToString($sha.ComputeHash($fs)) -replace '-', '').ToLower() } finally { $fs.Dispose(); $sha.Dispose() }
[IO.File]::WriteAllText((Join-Path $OutDir 'SHA256SUMS'), "$hash *$name.zip`n")
[ordered]@{
    name = $name; commit = $commit; date = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    schema_version = $schema; files = $keep.Count; sha256 = $hash
} | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $OutDir 'RELEASE.json')
Write-Host "Built $zipPath ($($keep.Count) files, schema $schema)"
