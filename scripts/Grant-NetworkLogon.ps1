<#
.SYNOPSIS
  Lets a group sign in to Platform Manager with their own Windows credentials by adding it to "Access this computer from the network" on this PC. Run in an ELEVATED PowerShell.
.DESCRIPTION
  Platform Manager checks Windows credentials through this PC's own logon, and Windows refuses accounts that do not hold that right (SEC_E_LOGON_DENIED, 0x8009030C).
  The script shows who holds the right now, refuses if the group is on the matching deny list, saves the current rights to a backup file, adds the group and applies it.
  Run with -WhatIf first. If a domain policy (GPO) sets this right, it will put the old list back at the next policy refresh: the script warns when it sees one, and then the change has to be made in that policy.
  To undo: secedit /configure /db "$env:TEMP\ppm-undo.sdb" /cfg <the backup file it prints> /areas USER_RIGHTS
.EXAMPLE
  .\Grant-NetworkLogon.ps1 -WhatIf
.EXAMPLE
  .\Grant-NetworkLogon.ps1 -Group 'CORP\Domain Users'
#>
[CmdletBinding(SupportsShouldProcess)]
param([string]$Group = 'CORP\Domain Users')
$ErrorActionPreference = 'Stop'
if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  throw 'Open PowerShell with "Run as administrator" and run this again.'
}
$sid = (New-Object Security.Principal.NTAccount($Group)).Translate([Security.Principal.SecurityIdentifier]).Value
$name = { param($s) try { (New-Object Security.Principal.SecurityIdentifier($s)).Translate([Security.Principal.NTAccount]).Value } catch { $s } }

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backup = Join-Path $env:USERPROFILE "ppm-rights-backup-$stamp.inf"
secedit /export /areas USER_RIGHTS /cfg $backup /quiet | Out-Null
$read = { param($right) $l = (Select-String $backup -Pattern "^$right\s*=").Line; if ($l) { @(($l -replace '^.*=\s*', '') -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ }) } else { @() } }
$allow = & $read 'SeNetworkLogonRight'
$deny = & $read 'SeDenyNetworkLogonRight'

Write-Host "Group: $Group ($sid)"
Write-Host ('Allowed now: ' + (($allow | ForEach-Object { & $name $_.TrimStart('*') }) -join ', '))
Write-Host ('Denied now:  ' + $(if ($deny) { ($deny | ForEach-Object { & $name $_.TrimStart('*') }) -join ', ' } else { '(nobody)' }))

if ($deny | Where-Object { $_.TrimStart('*') -eq $sid }) { throw "$Group is on the 'Deny access to this computer from the network' list. Remove it there first; allowing it here would change nothing." }
if ($allow | Where-Object { $_.TrimStart('*') -eq $sid }) { Write-Host "$Group already holds the right. The refusal has another cause: run Diagnose-SignIn.ps1 -User <their id>."; return }

$gpo = gpresult /scope computer /r 2>$null | Select-String 'Applied Group Policy Objects' -Context 0, 8
if ($gpo) { Write-Warning "Domain policies apply to this PC. If one sets user rights, it will overwrite this change at the next refresh (about every 90 minutes):`n$($gpo.Context.PostContext -join "`n")" }

if (-not $PSCmdlet.ShouldProcess($env:COMPUTERNAME, "Add $Group to 'Access this computer from the network'")) { Write-Host "Backup of the current rights: $backup"; return }

$new = (@($allow) + "*$sid") -join ','
$cfg = Join-Path $env:TEMP "ppm-rights-$stamp.inf"
@('[Unicode]', 'Unicode=yes', '[Version]', 'signature="$CHICAGO$"', 'Revision=1', '[Privilege Rights]', "SeNetworkLogonRight = $new") | Set-Content $cfg -Encoding Unicode
secedit /configure /db (Join-Path $env:TEMP "ppm-rights-$stamp.sdb") /cfg $cfg /areas USER_RIGHTS /quiet
Remove-Item $cfg -ErrorAction SilentlyContinue

secedit /export /areas USER_RIGHTS /cfg $cfg /quiet | Out-Null
$now = (Select-String $cfg -Pattern '^SeNetworkLogonRight\s*=').Line
Remove-Item $cfg -ErrorAction SilentlyContinue
if ($now -match [regex]::Escape($sid)) { Write-Host "Done. $Group can now sign in. Nothing needs restarting; ask someone to try again. Backup of the old rights: $backup" }
else { Write-Warning "The change did not stick (a domain policy may have reapplied it). Backup of the old rights: $backup" }
