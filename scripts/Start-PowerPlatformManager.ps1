<#
.SYNOPSIS
  Starts PowerPlatform Manager. The client secret is held in this process only and is never written to disk by this script.
.EXAMPLE
  .\scripts\Start-PowerPlatformManager.ps1            # live, if config\powerplatform.json exists
  .\scripts\Start-PowerPlatformManager.ps1 -Demo      # generated demo data, no network calls
#>
#Requires -Version 5.1
[CmdletBinding()]
param([int]$Port = 0, [switch]$Demo)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cfgPath = Join-Path $root 'config\powerplatform.json'
$py = (Get-Command python -ErrorAction Stop).Source
$serverArgs = @((Join-Path $root 'tools\server.py'))
if ($Port -gt 0) { $serverArgs += @('--port', $Port) }

if ($Demo -or -not (Test-Path $cfgPath)) {
    $serverArgs += '--demo'
} else {
    $cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json
    $envName = if ($cfg.tenant.secretEnv) { $cfg.tenant.secretEnv } else { 'PPM_CLIENT_SECRET' }
    if ($cfg.tenant.auth -ne 'delegated' -and -not [Environment]::GetEnvironmentVariable($envName, 'Process')) {
        $saved = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager\client-secret.dat'
        $secure = if (Test-Path $saved) { Get-Content $saved | ConvertTo-SecureString }
                  else { Read-Host "Client secret for app $($cfg.tenant.clientId)" -AsSecureString }
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        try { [Environment]::SetEnvironmentVariable($envName, [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr), 'Process') }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    }
    # ServiceNow (optional, read only): the account saved by Save-ServiceNowCredential.ps1, held in this process only.
    $snowFile = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager\snow-credential.dat'
    if ($cfg.modules.servicenow.enabled -and (Test-Path $snowFile)) {
        $snow = Get-Content $snowFile -Raw | ConvertFrom-Json
        $sb = [Runtime.InteropServices.Marshal]::SecureStringToBSTR(($snow.password | ConvertTo-SecureString))
        try { [Environment]::SetEnvironmentVariable('PPM_SNOW_PASSWORD', [Runtime.InteropServices.Marshal]::PtrToStringBSTR($sb), 'Process') }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($sb) }
        [Environment]::SetEnvironmentVariable('PPM_SNOW_USER', [string]$snow.user, 'Process')
    }
    # Tableau (optional, read only): the personal access token saved by Save-TableauCredential.ps1, held in this process only.
    $tabFile = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager\tableau-credential.dat'
    if ($cfg.modules.tableau.enabled -and (Test-Path $tabFile)) {
        $tab = Get-Content $tabFile -Raw | ConvertFrom-Json
        $tb = [Runtime.InteropServices.Marshal]::SecureStringToBSTR(($tab.secret | ConvertTo-SecureString))
        try { [Environment]::SetEnvironmentVariable('PPM_TABLEAU_PAT_SECRET', [Runtime.InteropServices.Marshal]::PtrToStringBSTR($tb), 'Process') }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($tb) }
        [Environment]::SetEnvironmentVariable('PPM_TABLEAU_PAT_NAME', [string]$tab.name, 'Process')
    }
}

Write-Host 'Starting PowerPlatform Manager (Ctrl+C to stop)'
try { & $py @serverArgs }
finally {
    if ($envName) { [Environment]::SetEnvironmentVariable($envName, $null, 'Process') }
    [Environment]::SetEnvironmentVariable('PPM_SNOW_PASSWORD', $null, 'Process')
    [Environment]::SetEnvironmentVariable('PPM_SNOW_USER', $null, 'Process')
    [Environment]::SetEnvironmentVariable('PPM_TABLEAU_PAT_SECRET', $null, 'Process')
    [Environment]::SetEnvironmentVariable('PPM_TABLEAU_PAT_NAME', $null, 'Process')
}
