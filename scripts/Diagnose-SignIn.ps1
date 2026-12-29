<#
.SYNOPSIS
  Finds out why a colleague is refused at the Platform Manager sign-in while an administrator is not. Run it in an ELEVATED PowerShell on the server.
.DESCRIPTION
  Platform Manager signs people in with NTLM through Windows. Windows (the domain controller and this server's own policy) decides, and Platform Manager
  only sees "refused". This script reads the server's Security log for that person's failed logons, decodes Windows' reason, and shows the
  settings that most often cause it: who holds "Access this computer from the network", who is denied it, and the NTLM restrictions.
  It changes nothing.
.EXAMPLE
  .\Diagnose-SignIn.ps1 -User PE35
#>
param([Parameter(Mandatory)][string]$User, [int]$Hours = 24)
$ErrorActionPreference = 'Stop'
if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  throw 'Open PowerShell with "Run as administrator" and run this again: the Security log and the rights list need it.'
}
$reasons = @{
  '0xC000006A' = 'Wrong password'; '0xC0000064' = 'No such user name (check the DOMAIN\id)'; '0xC000006D' = 'Logon failed (generic; see sub status)'
  '0xC000015B' = 'The account has NOT been granted the right to log on this way on this server ("Access this computer from the network")'
  '0xC0000072' = 'Account disabled'; '0xC0000234' = 'Account locked out'; '0xC0000070' = 'Account is not allowed to log on from this computer (Log On To restriction)'
  '0xC0000071' = 'Password expired'; '0xC0000224' = 'Password must be changed at next logon'; '0xC000006E' = 'Account restriction (time of day, or similar)'
  '0xC0000133' = 'Clock difference between the computers'; '0xC000018B' = 'No trust relationship / secure channel problem'
}

Write-Host "== Failed logons for '$User' in the last $Hours hours (Security log 4625)"
$since = (Get-Date).AddHours(-$Hours)
$hits = Get-WinEvent -FilterHashtable @{ LogName = 'Security'; Id = 4625; StartTime = $since } -ErrorAction SilentlyContinue | ForEach-Object {
  $d = @{}; ([xml]$_.ToXml()).Event.EventData.Data | ForEach-Object { $d[$_.Name] = $_.'#text' }
  if ($d.TargetUserName -like "*$User*") { [pscustomobject]@{ Time = $_.TimeCreated; Account = "$($d.TargetDomainName)\$($d.TargetUserName)"; From = $d.IpAddress; Package = $d.AuthenticationPackageName; LogonType = $d.LogonType
    Status = $d.Status; SubStatus = $d.SubStatus; Why = $(if ($reasons[$d.SubStatus]) { $reasons[$d.SubStatus] } elseif ($reasons[$d.Status]) { $reasons[$d.Status] } else { 'see the status codes' }) } }
}
if ($hits) { $hits | Select-Object -First 8 | Format-List } else { Write-Host '  None. Logon-failure auditing may be off, or the refusal happened before Windows logged it. Ask the person to try once more, then run this again.' }

Write-Host "`n== Who may log on to this server over the network"
$inf = Join-Path $env:TEMP 'rights.inf'
secedit /export /areas USER_RIGHTS /cfg $inf /quiet | Out-Null
$sid = { param($v) ($v -split ',') | ForEach-Object { $s = $_.Trim().TrimStart('*'); if (-not $s) { return }; try { (New-Object Security.Principal.SecurityIdentifier($s)).Translate([Security.Principal.NTAccount]).Value } catch { $s } } }
foreach ($r in 'SeNetworkLogonRight', 'SeDenyNetworkLogonRight') {
  $line = (Select-String $inf -Pattern "^$r\s*=").Line
  Write-Host ("  {0}: {1}" -f $r, $(if ($line) { (& $sid ($line -replace '^.*=\s*', '')) -join ', ' } else { '(not set)' }))
}
Remove-Item $inf -ErrorAction SilentlyContinue

Write-Host "`n== The account's own groups and the NTLM settings"
try { Write-Host ('  {0} is in: {1}' -f $User, ((net user /domain $User 2>$null | Select-String 'Local Group|Global Group' | ForEach-Object { $_.Line.Trim() }) -join ' | ')) } catch { }
$lsa = 'HKLM:\SYSTEM\CurrentControlSet\Control\Lsa'; $msv = "$lsa\MSV1_0"
Write-Host ("  LmCompatibilityLevel: {0}" -f (Get-ItemProperty $lsa -Name LmCompatibilityLevel -ErrorAction SilentlyContinue).LmCompatibilityLevel)
Write-Host ("  Restrict incoming NTLM (RestrictReceivingNTLMTraffic, 2 = deny all): {0}" -f (Get-ItemProperty $msv -Name RestrictReceivingNTLMTraffic -ErrorAction SilentlyContinue).RestrictReceivingNTLMTraffic)

Write-Host "`n== Which group policy sets that right, and when policy last applied"
try {
  $gp = Join-Path $env:TEMP 'ppm-gpresult.xml'
  gpresult /scope computer /x $gp /f | Out-Null
  $doc = [xml](Get-Content $gp -Raw)
  $applied = $doc.SelectSingleNode("//*[local-name()='ComputerResults']/*[local-name()='Time']")
  Write-Host ("  Computer policy last applied: {0}" -f $(if ($applied) { $applied.InnerText } else { 'unknown' }))
  $hits = $doc.SelectNodes("//*[local-name()='UserRightsAssignment'][*[local-name()='Name']='SeNetworkLogonRight']")
  if (-not $hits -or $hits.Count -eq 0) { Write-Host '  No group policy sets "Access this computer from the network" here: the list is local, so a grant made with Grant-NetworkLogon.ps1 should stay.' }
  foreach ($n in $hits) {
    $gpo = $n.SelectSingleNode("*[local-name()='GPO']/*[local-name()='Name']")
    $members = @($n.SelectNodes("*[local-name()='Member']/*[local-name()='Name']") | ForEach-Object { $_.InnerText })
    Write-Host ("  Set by group policy '{0}': {1}" -f $(if ($gpo) { $gpo.InnerText } else { '(name not shown)' }), ($members -join ', '))
  }
  Remove-Item $gp -ErrorAction SilentlyContinue
} catch { Write-Host "  Could not read the group policy report: $($_.Exception.Message)" }

Write-Host "`nIf the reason is 'has NOT been granted the right': the person is not in any account listed under SeNetworkLogonRight. Platform Manager runs on a workstation whose policy lets only some groups log on over the network. Someone who manages that policy has to add the people (best: one security group) to 'Access this computer from the network', or Platform Manager has to move to a server."
