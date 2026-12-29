<#
.SYNOPSIS
  Adds the people named in Platform Manager's User, Contracts and Admin roles to this PC's local "Remote Desktop Users" group, so group policy lets them sign in over the network. Run in an ELEVATED PowerShell, or as the SYSTEM task that Register-RdpSyncTask.ps1 creates.
.DESCRIPTION
  Group policy gives "Access this computer from the network" to Administrators and Remote Desktop Users on this PC. Membership of that local group is not undone by a policy refresh, so this is how the
  people in the roles get in without changing the policy. It only ADDS people; it never removes anyone.
  Be aware that Remote Desktop Users also lets a person sign in to this PC with Remote Desktop, not just reach Platform Manager.

  Who is added: everyone named in config\powerplatform.json under sso.roles.<role>.users, plus anyone added to those roles on the Users & roles page (data\roles.json).
  Roles given by an Entra group (sso.roles.<role>.groups) are not expanded here: add the people in them by name, or give the group to the policy owner.
  Each person is found in Active Directory by user principal name; if that finds nobody, by mail address, but only when exactly one enabled account matches. Anyone it cannot place uniquely is listed and skipped.
.EXAMPLE
  .\Add-RoleUsersToRemoteDesktopUsers.ps1 -WhatIf     # shows who would be added; needs no elevation
.EXAMPLE
  .\Add-RoleUsersToRemoteDesktopUsers.ps1
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param([string]$Root, [string[]]$Roles = @('admin', 'contracts', 'user'), [switch]$Quiet, [string]$LogPath)
$ErrorActionPreference = 'Stop'
if (-not $Root) { $Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path) }   # $PSScriptRoot is empty in a param default under Windows PowerShell 5.1
$say = { param($t) if (-not $Quiet) { Write-Host $t } }
if (-not $WhatIfPreference -and -not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  throw 'Open PowerShell with "Run as administrator" and run this again (or use -WhatIf to only look).'
}

# Everyone named in the chosen roles
$people = [ordered]@{}
$cfg = Get-Content (Join-Path $Root 'config\powerplatform.json') -Raw | ConvertFrom-Json
foreach ($r in $Roles) {
  foreach ($u in @($cfg.sso.roles.$r.users)) { if ($u) { $people[$u.ToString().Trim().ToLower()] = $r } }
}
$rosterFile = Join-Path $Root 'data\roles.json'
if (Test-Path $rosterFile) {
  $roster = Get-Content $rosterFile -Raw | ConvertFrom-Json
  foreach ($r in $Roles) { foreach ($e in @($roster.members.$r)) { foreach ($a in $e.upn, $e.mail) { if ($a) { $people[$a.ToString().Trim().ToLower()] = $r } } } }
}
$groups = ($Roles | ForEach-Object { @($cfg.sso.roles.$_.groups).Count } | Measure-Object -Sum).Sum
& $say ("{0} address(es) named in the {1} role(s); {2} role group(s) are not expanded." -f $people.Count, ($Roles -join ' and '), $groups)

$esc = { param($s) ($s -replace '\\', '\5c' -replace '\*', '\2a' -replace '\(', '\28' -replace '\)', '\29' -replace "`0", '\00') }
$find = {
  param($filter)
  $s = New-Object DirectoryServices.DirectorySearcher
  $s.Filter = $filter
  [void]$s.PropertiesToLoad.AddRange(@('samaccountname', 'objectsid', 'useraccountcontrol'))
  $s.FindAll() | ForEach-Object { $_ }
}
$resolved = @{}   # NTAccount name -> the address it came from
$skipped = @()
foreach ($addr in $people.Keys) {
  if ($addr -notmatch "^[a-z0-9._%+'-]+@[a-z0-9.-]+$") { $skipped += "$addr (not a plain mail address)"; continue }
  $e = & $esc $addr
  $hit = @(& $find "(&(objectCategory=person)(objectClass=user)(userPrincipalName=$e))")
  if ($hit.Count -eq 0) { $hit = @(& $find "(&(objectCategory=person)(objectClass=user)(mail=$e)(!(userAccountControl:1.2.840.113556.1.4.803:=2)))") }
  if ($hit.Count -eq 0) { $skipped += "$addr (not found in Active Directory)"; continue }
  if ($hit.Count -gt 1) { $skipped += "$addr (matches $($hit.Count) accounts: $(($hit | ForEach-Object { $_.Properties['samaccountname'][0] }) -join ', '); add the right one by hand)"; continue }
  if ([int]$hit[0].Properties['useraccountcontrol'][0] -band 2) { $skipped += "$addr (account is disabled)"; continue }
  $sid = New-Object Security.Principal.SecurityIdentifier ([byte[]]$hit[0].Properties['objectsid'][0]), 0
  $resolved[$sid.Translate([Security.Principal.NTAccount]).Value] = $addr
}

$group = Get-LocalGroup -SID 'S-1-5-32-555'
# ADSI instead of Get-LocalGroupMember, which throws when the group holds an account that no longer resolves
$have = @()
$adsi = [ADSI]"WinNT://$env:COMPUTERNAME/$($group.Name),group"
foreach ($m in @($adsi.Invoke('Members'))) {
  $p = ($m.GetType().InvokeMember('AdsPath', 'GetProperty', $null, $m, $null) -replace '^WinNT://', '') -split '/'
  $have += (($p | Select-Object -Last 2) -join '\').ToLower()
}
$added, $already = @(), @()
foreach ($name in ($resolved.Keys | Sort-Object)) {
  if ($have -contains $name.ToLower()) { $already += $name; continue }
  if ($PSCmdlet.ShouldProcess($name, "Add to local group '$($group.Name)' on $env:COMPUTERNAME")) {
    try { Add-LocalGroupMember -Group $group -Member $name; $added += $name } catch { $skipped += "$name ($($_.Exception.Message))" }
  }
}
& $say ("`nAdded to '{0}': {1}" -f $group.Name, $(if ($added) { $added -join ', ' } else { '(nobody new)' }))
& $say ("Already members: {0}" -f $(if ($already) { $already -join ', ' } else { '(none)' }))
if ($skipped) { & $say "`nNot added:"; $skipped | ForEach-Object { & $say "  $_" } }
& $say "`nThis group also allows Remote Desktop to this PC. Nobody was removed."
if ($LogPath -and $added) {
  $line = '{0:s} added to {1}: {2}' -f (Get-Date), $group.Name, ($added -join ', ')
  $old = if (Test-Path $LogPath) { @(Get-Content $LogPath -Tail 400) } else { @() }
  Set-Content -Path $LogPath -Value ($old + $line)
}
