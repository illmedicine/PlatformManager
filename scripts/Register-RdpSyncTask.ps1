<#
.SYNOPSIS
  One-time setup, run in an ELEVATED PowerShell: lets Platform Manager keep the local "Remote Desktop Users" group in step with its roles, so a person added on the Users & roles page can really sign in.
.DESCRIPTION
  Group policy gives "Access this computer from the network" to Administrators and Remote Desktop Users on this PC, and the Platform Manager service runs as a normal user that cannot change that group.
  This script:
    1. copies Add-RoleUsersToRemoteDesktopUsers.ps1 to C:\ProgramData\PlatformManager, where only SYSTEM and Administrators can change it (a SYSTEM task must never run a file a normal user can edit);
    2. registers the scheduled task "Platform Manager Access Sync", running as SYSTEM, every 5 minutes and at startup;
    3. lets the account that runs Platform Manager start that task, so the Users & roles page can run it the moment someone is added;
    4. runs it once now, which adds everyone already on the roster.
  The task only ADDS people who are named in a Platform Manager role and found as one enabled account in Active Directory. It never removes anyone.
  To undo: Unregister-ScheduledTask 'Platform Manager Access Sync' -Confirm:$false
.EXAMPLE
  .\Register-RdpSyncTask.ps1
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
  [string]$Root,
  [string]$ServiceTask = 'PowerPlatform Manager',
  [string]$TaskName = 'Platform Manager Access Sync'
)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path   # $PSScriptRoot is empty in a param default under Windows PowerShell 5.1
if (-not $Root) { $Root = Split-Path -Parent $here }
if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  throw 'Open PowerShell with "Run as administrator" and run this again.'
}

$dir = Join-Path $env:ProgramData 'PlatformManager'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
icacls $dir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
$script = Join-Path $dir 'Sync-RdpUsers.ps1'
Copy-Item (Join-Path $here 'Add-RoleUsersToRemoteDesktopUsers.ps1') $script -Force
$log = Join-Path $dir 'access-sync.log'

$arg = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Root "{1}" -Quiet -LogPath "{2}"' -f $script, $Root, $log
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg
$triggers = @(
  (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)),
  (New-ScheduledTaskTrigger -AtStartup)
)
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Force | Out-Null

# The account that runs Platform Manager may start (not edit) the task.
$svc = Get-ScheduledTask -TaskName $ServiceTask -ErrorAction SilentlyContinue
if ($svc -and $svc.Principal.UserId) {
  $sid = (New-Object Security.Principal.NTAccount($svc.Principal.UserId)).Translate([Security.Principal.SecurityIdentifier]).Value
  $sddl = "D:(A;;FA;;;SY)(A;;FA;;;BA)(A;;FRFX;;;$sid)"
  $s = New-Object -ComObject 'Schedule.Service'; $s.Connect()
  $s.GetFolder('\').GetTask($TaskName).SetSecurityDescriptor($sddl, 0)
  Write-Host "Platform Manager runs as $($svc.Principal.UserId): it can start the task, nothing more."
} else {
  Write-Warning "Task '$ServiceTask' was not found, so the page cannot start the sync by itself; it still runs every 5 minutes."
}

Start-ScheduledTask -TaskName $TaskName
do { Start-Sleep -Seconds 2 } while ((Get-ScheduledTask -TaskName $TaskName).State -eq 'Running')
Write-Host "`nSynced. Last result: $((Get-ScheduledTaskInfo -TaskName $TaskName).LastTaskResult) (0 = success)."
if (Test-Path $log) { Write-Host "Added so far (log: $log):"; Get-Content $log -Tail 5 }
net localgroup 'Remote Desktop Users'
