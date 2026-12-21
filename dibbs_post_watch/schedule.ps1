[CmdletBinding(SupportsShouldProcess)]
param(
    [ValidateRange(1, 24)]
    [int]$EveryHours = 1,
    [switch]$AcceptDodNotice
)
$ErrorActionPreference = 'Stop'
if (-not $AcceptDodNotice) {
    throw 'Read https://www.dibbs.bsm.dla.mil/ first. Use -AcceptDodNotice only if authorized and consenting to automatic acknowledgement on each run.'
}
$pythonPath = & python -I -c 'import sys; print(sys.executable)'
if ($LASTEXITCODE -ne 0) { throw 'Python was not found.' }
$scriptPath = Join-Path $PSScriptRoot 'watch.py'
$taskName = 'DIBBS Awards by Post Date'
if ($PSCmdlet.ShouldProcess($taskName, "Register for the current Windows user every $EveryHours hour(s)")) {
    $action = New-ScheduledTaskAction -Execute $pythonPath -Argument ('-E -s "{0}" --accept-dod-notice' -f $scriptPath) -WorkingDirectory $PSScriptRoot
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Hours $EveryHours)
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal
}
