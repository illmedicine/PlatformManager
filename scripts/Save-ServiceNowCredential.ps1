<#
.SYNOPSIS
  Saves the ServiceNow account Platform Manager reads with, encrypted for the Windows user that runs the service.
.DESCRIPTION
  Platform Manager only reads ServiceNow (GET requests to the Table API). It uses the access this account already has:
  your assignment groups' tickets, and any contract or vendor tables your roles can read.
  The password is asked for here, in this window (hidden), and is stored with Windows DPAPI for THIS user on THIS machine:
  it cannot be read by another user or copied to another machine. It is never written to the config file or the log.
  Run this as the same Windows account that runs Platform Manager, then restart the service.
.EXAMPLE
  .\scripts\Save-ServiceNowCredential.ps1
#>
#Requires -Version 5.1
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$user = (Read-Host 'ServiceNow user name (the one you sign in to ServiceNow with)').Trim()
if (-not $user -or $user -match '[\^\r\n]') { throw 'Enter your ServiceNow user name (it must not contain ^).' }
$pw = Read-Host 'ServiceNow password (hidden)' -AsSecureString
if ($pw.Length -eq 0) { throw 'No password was entered. Nothing was saved.' }
$dir = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$file = Join-Path $dir 'snow-credential.dat'
@{ version = 1; user = $user; password = (ConvertFrom-SecureString -SecureString $pw) } | ConvertTo-Json | Set-Content -Path $file -Encoding ASCII
Write-Host "Saved to $file (encrypted for $env:USERDOMAIN\$env:USERNAME)."
Write-Host 'Next: set servicenow.instance and modules.servicenow.enabled in config\powerplatform.json, then restart Platform Manager.'
