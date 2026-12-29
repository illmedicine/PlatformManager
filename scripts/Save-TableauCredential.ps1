<#
.SYNOPSIS
  Saves the Tableau personal access token Platform Manager reads with, encrypted for the Windows user that runs the service.
.DESCRIPTION
  Platform Manager only reads Tableau (GET requests to the REST API, after one sign-in with this token). It uses the access the token's owner already has:
  a site administrator's token sees every user and workbook on the site; any other token sees less.
  Create the token in Tableau: your account settings, Personal Access Tokens. The token name and secret are asked for here, in this window (the secret is hidden),
  and are stored with Windows DPAPI for THIS user on THIS machine: they cannot be read by another user or copied to another machine.
  They are never written to the config file or the log. Run this as the same Windows account that runs Platform Manager, then restart the service.
.EXAMPLE
  .\scripts\Save-TableauCredential.ps1
#>
#Requires -Version 5.1
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$name = (Read-Host 'Tableau personal access token NAME').Trim()
if (-not $name -or $name -match '[\r\n]') { throw 'Enter the token name exactly as Tableau shows it.' }
$secret = Read-Host 'Tableau personal access token SECRET (hidden)' -AsSecureString
if ($secret.Length -eq 0) { throw 'No secret was entered. Nothing was saved.' }
$dir = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$file = Join-Path $dir 'tableau-credential.dat'
@{ version = 1; name = $name; secret = (ConvertFrom-SecureString -SecureString $secret) } | ConvertTo-Json | Set-Content -Path $file -Encoding ASCII
Write-Host "Saved to $file (encrypted for $env:USERDOMAIN\$env:USERNAME)."
Write-Host 'Next: set tableau.server (and tableau.site if it is not the Default site) and modules.tableau.enabled in config\powerplatform.json, then restart Platform Manager.'
