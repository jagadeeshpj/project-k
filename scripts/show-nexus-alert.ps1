$ErrorActionPreference = 'Stop'
$notice = [Console]::In.ReadToEnd() | ConvertFrom-Json
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = [Windows.Forms.NotifyIcon]::new()
try {
    $icon.Icon = [Drawing.SystemIcons]::Information
    $icon.Text = 'NEXUS PRO'
    $icon.Visible = $true
    if ($notice.sound) { [System.Media.SystemSounds]::Exclamation.Play() }
    $icon.ShowBalloonTip(5000, 'NEXUS PRO', [string]$notice.message, [Windows.Forms.ToolTipIcon]::Info)
    $elapsed = [Diagnostics.Stopwatch]::StartNew()
    while ($elapsed.ElapsedMilliseconds -lt 6000) {
        [Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 100
    }
} finally {
    $icon.Visible = $false
    $icon.Dispose()
}
