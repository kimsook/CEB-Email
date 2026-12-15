$ErrorActionPreference = 'Stop'
Unregister-ScheduledTask -TaskName 'CEB Emailer approved queue' -Confirm:$false
Write-Host 'CEB Emailer background task removed.'
