param([string]$DataDir = "$env:LOCALAPPDATA\CEB Emailer", [string]$Executable = '')
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
if ($Executable) {
    $program = (Resolve-Path $Executable).Path
    $arguments = '--worker --once --data-dir "' + $DataDir + '"'
} else {
    $program = Join-Path $project '.venv\Scripts\pythonw.exe'
    if (-not (Test-Path $program)) { throw 'Run setup-windows.ps1 first, or specify -Executable with the packaged application path.' }
    $arguments = '-m ceb_emailer --worker --once --data-dir "' + $DataDir + '"'
}
$action = New-ScheduledTaskAction -Execute $program -Argument $arguments -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'CEB Emailer approved queue' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Processes only explicitly approved CEB Emailer messages. User must be logged on; PC must be on, awake and connected.' -Force | Out-Null
Write-Host 'Worker registered for this Windows user. It runs each minute while logged on, even when the main window is closed.'
