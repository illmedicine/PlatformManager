<#
.SYNOPSIS
  Makes the installed Platform Manager start when the workstation boots and keep running whether or not anyone is signed in.
.DESCRIPTION
  The task made by Install-OnServer.ps1 starts at logon and runs only while the user has a session, so a restart, sign-out or
  reboot leaves the app down until that user logs in again. This replaces it with a boot-time task that runs as the same user
  with a stored password. The same user is required because the saved client secret is DPAPI-encrypted for that account.
  Run it ON the hosting workstation, in a PowerShell opened as that user. If Windows answers "Access is denied", open it as Administrator.
  The password is read by Windows' own prompt and handed straight to the task scheduler; it is never written to a file.
  When the account password changes, run this script again (an expired password stops the task).
.EXAMPLE
  Set-ExecutionPolicy -Scope Process Bypass -Force
  .\scripts\Register-AlwaysOnTask.ps1 -Restart
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$Destination = 'C:\Apps\PlatformManager',
    [string]$TaskName = 'PowerPlatform Manager',
    [switch]$Restart
)
$ErrorActionPreference = 'Stop'

$script = Join-Path $Destination 'scripts\Start-PowerPlatformManager.ps1'
if (-not (Test-Path $script)) { throw "Not found: $script. Run Install-OnServer.ps1 first." }

$who = "$env:USERDOMAIN\$env:USERNAME"
$cred = Get-Credential -UserName $who -Message 'Windows password of the account that owns the saved client secret'
if (-not $cred) { throw 'Cancelled. Nothing was changed.' }
if ($cred.UserName -ne $who -and $cred.UserName -ne $env:USERNAME) { throw "Use ${who}; the saved secret can only be read by that account." }

$arg = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $script
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg -WorkingDirectory $Destination
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -User $cred.UserName -Password $cred.GetNetworkCredential().Password -RunLevel Limited -Force | Out-Null
$t = Get-ScheduledTask -TaskName $TaskName
Write-Host ("Task '{0}': trigger at startup, logon type {1}, runs whether or not {2} is signed in." -f $TaskName, $t.Principal.LogonType, $who)

if ($Restart) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
        Where-Object { $_.CommandLine -like "*$Destination*server.py*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Start-ScheduledTask -TaskName $TaskName
    Write-Host 'Restarted under the new task. Saved data loads at once; a fresh sync follows in the background.'
} else {
    Write-Host 'The running copy was left alone. Re-run with -Restart (or restart the task) so the new task owns it.'
}
