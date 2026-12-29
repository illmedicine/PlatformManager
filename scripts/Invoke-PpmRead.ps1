<#
.SYNOPSIS
  One read-only GET against a Microsoft admin API (Graph, Power Platform, Power BI, ARM) with Platform Manager's own token. Used for triage in VS Code chat.
  The client secret is read from the DPAPI file for this process only and is never printed or written.
.EXAMPLE
  .\scripts\Invoke-PpmRead.ps1 'https://graph.microsoft.com/v1.0/users?$search="displayName:Jane Doe"&$select=id,displayName'
  .\scripts\Invoke-PpmRead.ps1 'https://graph.microsoft.com/v1.0/groups/<id>/members/$count' -Text
#>
#Requires -Version 5.1
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Url, [int]$Pages = 1, [switch]$Text, [int]$MaxChars = 20000)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cfg = Get-Content (Join-Path $root 'config\powerplatform.json') -Raw | ConvertFrom-Json
$envName = if ($cfg.tenant.secretEnv) { $cfg.tenant.secretEnv } else { 'PPM_CLIENT_SECRET' }
if (-not [Environment]::GetEnvironmentVariable($envName, 'Process')) {
    $saved = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager\client-secret.dat'
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR((Get-Content $saved | ConvertTo-SecureString))
    try { [Environment]::SetEnvironmentVariable($envName, [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr), 'Process') }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}
try {
    $a = @((Join-Path $root 'tools\ppm_read.py'), $Url, '--pages', $Pages, '--max-chars', $MaxChars)
    if ($Text) { $a += '--text' }
    & python @a
} finally { [Environment]::SetEnvironmentVariable($envName, $null, 'Process') }
