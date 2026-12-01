param(
    [string]$OutputPath = "$env:LOCALAPPDATA\HarnessConsole\m1-live-pane.png",
    [int]$ProcessId = 0
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class HarnessCapture {
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out Rect r);
    [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr dc, uint flags);
    public struct Rect { public int Left, Top, Right, Bottom; }
}
"@
$process = Get-Process HarnessConsole | Where-Object {
    $_.MainWindowHandle -ne 0 -and ($ProcessId -eq 0 -or $_.Id -eq $ProcessId)
} | Select-Object -First 1
if (-not $process) { throw 'No HarnessConsole window found' }
$rect = New-Object HarnessCapture+Rect
if (-not [HarnessCapture]::GetWindowRect($process.MainWindowHandle, [ref]$rect)) {
    throw 'GetWindowRect failed'
}
$width = $rect.Right - $rect.Left
$height = $rect.Bottom - $rect.Top
if ($width -le 0 -or $height -le 0) { throw 'Invalid window rectangle' }
$bitmap = New-Object System.Drawing.Bitmap $width,$height
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
try {
    $dc = $graphics.GetHdc()
    try {
        if (-not [HarnessCapture]::PrintWindow($process.MainWindowHandle, $dc, 2)) {
            throw 'PrintWindow failed'
        }
    } finally { $graphics.ReleaseHdc($dc) }
    $directory = Split-Path -Parent $OutputPath
    if ($directory) { New-Item -ItemType Directory -Force $directory | Out-Null }
    $bitmap.Save($OutputPath, [System.Drawing.Imaging.ImageFormat]::Png)
} finally { $graphics.Dispose(); $bitmap.Dispose() }
Write-Output "Captured PID=$($process.Id) ${width}x${height}: $OutputPath"
Write-Output 'Inspect the PNG and reject blank captures before acceptance.'
