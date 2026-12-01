# Send a message to a harness tmux session from Windows (Grok Bot).
#   .\send-session.ps1 -List
#   .\send-session.ps1 -Session hg -Message "run the tests" [-DryRun] [-Wait 30] [-Force] [-Json]
# Uses the distro and backend recorded in last-launch.txt. Prefers session_send.py beside this
# script (staging/standalone), otherwise beside backend.py, while sharing backend's --harness-dir.
param(
    [string]$Session,
    [string]$Message,
    [string]$Pane,
    [switch]$List,
    [switch]$DryRun,
    [int]$Wait = 0,
    [switch]$Force,
    [switch]$Json
)
$ErrorActionPreference = 'Stop'
$launch = Join-Path $env:LOCALAPPDATA 'HarnessConsole\last-launch.txt'
$values = @{}
foreach ($line in Get-Content $launch) {
    $t = $line.TrimStart([char]0xFEFF)
    if ($t -match '^(--\w+) (.+)$') { $values[$Matches[1]] = $Matches[2].Trim() }
}
$distro = $values['--distro']; $backend = $values['--backend']
if (-not $distro -or -not $backend) { throw "missing --distro or --backend in $launch" }
$harnessDir = $backend -replace '/console/[^/]+$', ''
if ($harnessDir -eq $backend) { $harnessDir = ($backend -replace '/[^/]+$', '') -replace '/[^/]+$', '' }
$localPy = Join-Path $PSScriptRoot 'session_send.py'
if (Test-Path $localPy) {
    $script = (& wsl.exe -d $distro --exec wslpath -u $localPy).Trim()
} else {
    $script = ($backend -replace '/[^/]+$', '') + '/session_send.py'
}
if ($List) {
    $argv = @('list'); if ($Json) { $argv += '--json' }
    & wsl.exe -d $distro --exec python3 $script @argv
    exit $LASTEXITCODE
}
if (-not $Session -or -not $Message) { throw 'pass -Session NAME -Message TEXT (or -List)' }
$argv = @('send', '--harness-dir', $harnessDir, '--wait', [string]$Wait)
if ($Pane) { $argv += @('--pane', $Pane) }
if ($DryRun) { $argv += '--dry-run' }
if ($Force) { $argv += '--force' }
if ($Json) { $argv += '--json' }
$argv += @('--', $Session, '-')
# The message goes through stdin so quoting never mangles it.
$prevEncoding = $OutputEncoding
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try {
    $Message | & wsl.exe -d $distro --exec python3 $script @argv
} finally {
    $OutputEncoding = $prevEncoding
}
exit $LASTEXITCODE
