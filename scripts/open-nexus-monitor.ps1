param(
    [ValidateRange(1024, 65535)][int]$Port = 8001,
    [switch]$AlwaysOnTop
)
$ErrorActionPreference = 'Stop'
$url = "http://127.0.0.1:$Port/?compact=1#monitor"
$paths = @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA) |
    Where-Object { $_ } | ForEach-Object { Join-Path $_ 'Microsoft\Edge\Application\msedge.exe' }
$edge = $paths | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $edge) {
    if ($AlwaysOnTop) { throw 'Microsoft Edge is required for the always-on-top app window.' }
    Start-Process $url
    return
}
Start-Process -FilePath $edge -ArgumentList "--app=$url" -WindowStyle Normal
if ($AlwaysOnTop) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class NexusMonitorWindow {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern IntPtr FindWindow(string className, string title);
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int width, int height, uint flags);
}
'@
    $stopwatch = [Diagnostics.Stopwatch]::StartNew()
    do {
        $window = [NexusMonitorWindow]::FindWindow('Chrome_WidgetWin_1', 'NEXUS PRO | Session Monitor')
        if ($window -ne [IntPtr]::Zero) {
            $flags = 0x0001 -bor 0x0002 -bor 0x0010
            if (-not [NexusMonitorWindow]::SetWindowPos($window, [IntPtr](-1), 0, 0, 0, 0, $flags)) {
                throw 'Windows could not set the monitor window to always on top.'
            }
            return
        }
        Start-Sleep -Milliseconds 250
    } while ($stopwatch.Elapsed.TotalSeconds -lt 12)
    throw 'The monitor was opened, but its Edge window handle was not found.'
}
