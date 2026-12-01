param(
    [Parameter(Mandatory=$true)][string]$Distro,
    [Parameter(Mandatory=$true)][string]$Backend,
    [Parameter(Mandatory=$true)][string]$Session,
    [string]$Exe = "$PSScriptRoot\src\target\release\HarnessConsole.exe"
)
$ErrorActionPreference = 'Stop'
# Quote native Windows arguments, including embedded quotes and trailing slashes.
function Quote-Argument([string]$Value) {
    '"' + ([regex]::Replace(([regex]::Replace($Value, '(\\*)"', '$1$1\"')), '(\\+)$', '$1$1')) + '"'
}
$arguments = @('--distro', $Distro, '--backend', $Backend, '--session', $Session)
# The exe falls back to these when a shortcut starts it with no arguments.
[IO.File]::WriteAllLines((Join-Path $env:LOCALAPPDATA 'HarnessConsole\last-launch.txt'), [string[]]@("--distro $Distro", "--backend $Backend", "--session $Session"))
$p = Start-Process -FilePath $Exe -WorkingDirectory $PSScriptRoot -ArgumentList (($arguments | ForEach-Object { Quote-Argument $_ }) -join ' ') -PassThru
Start-Sleep -Seconds 8
$p.Refresh()
if ($p.HasExited) { Write-Output 'ALIVE=0'; exit 1 }
Write-Output "ALIVE=1 PID=$($p.Id)"
