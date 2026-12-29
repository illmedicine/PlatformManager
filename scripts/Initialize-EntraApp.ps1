<#
.SYNOPSIS
  Creates the Entra app registration PowerPlatform Manager uses and grants its read-only API permissions (commercial cloud).
.DESCRIPTION
  Signs in interactively as a Global Administrator or Privileged Role/Application Administrator, then:
    1. creates a single-tenant app registration
    2. grants admin consent for application permissions on Microsoft Graph, Power BI Service and Office 365 Management APIs
    3. creates a client secret (shown once; optionally saved DPAPI-encrypted for this Windows user)
    4. writes config/powerplatform.json if it does not exist
  Power Platform admin APIs are NOT granted through Entra: run Register-ManagementApp.ps1 afterwards.
.EXAMPLE
  .\scripts\Initialize-EntraApp.ps1 -TenantId <tenant-guid> -SaveSecret
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][guid]$TenantId,
    [string]$DisplayName = 'PowerPlatform Manager',
    [ValidateRange(1, 24)][int]$SecretMonths = 6,
    [switch]$SaveSecret,
    [switch]$Delegated,
    [switch]$UseDeviceCode
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

$resources = @(
    @{ AppId = '00000003-0000-0000-c000-000000000000'; Name = 'Microsoft Graph'
       Roles = 'User.Read.All', 'Organization.Read.All', 'AuditLog.Read.All', 'Directory.Read.All', 'Reports.Read.All' },
    @{ AppId = '00000009-0000-0000-c000-000000000000'; Name = 'Power BI Service'; Roles = 'Tenant.Read.All' },
    @{ AppId = 'c5393580-f805-4401-95e8-94b4e7d6aaf0'; Name = 'Office 365 Management APIs'; Roles = 'ActivityFeed.Read' }
)

Import-Module Microsoft.Graph.Authentication, Microsoft.Graph.Applications
Connect-MgGraph -TenantId $TenantId -Scopes 'Application.ReadWrite.All', 'AppRoleAssignment.ReadWrite.All' -NoWelcome -UseDeviceCode:$UseDeviceCode

$access = @(); $grants = @()
foreach ($r in $resources) {
    $sp = Get-MgServicePrincipal -Filter "appId eq '$($r.AppId)'"
    if (-not $sp) { Write-Warning "$($r.Name) service principal not found in this tenant; skipping."; continue }
    $ids = foreach ($role in $r.Roles) {
        $ar = $sp.AppRoles | Where-Object { $_.Value -eq $role -and $_.AllowedMemberTypes -contains 'Application' }
        if (-not $ar) { Write-Warning "Role $role not found on $($r.Name)."; continue }
        $ar.Id
    }
    $access += @{ ResourceAppId = $r.AppId; ResourceAccess = @($ids | ForEach-Object { @{ Id = $_; Type = 'Role' } }) }
    $grants += @{ ResourceId = $sp.Id; RoleIds = @($ids); Name = $r.Name }
}

if (-not $PSCmdlet.ShouldProcess($DisplayName, 'Create app registration and grant admin consent')) { return }

$app = New-MgApplication -DisplayName $DisplayName -SignInAudience AzureADMyOrg -RequiredResourceAccess $access `
    -IsFallbackPublicClient:$Delegated
$appSp = New-MgServicePrincipal -AppId $app.AppId
foreach ($g in $grants) {
    foreach ($id in $g.RoleIds) {
        $null = New-MgServicePrincipalAppRoleAssignment -ServicePrincipalId $appSp.Id -PrincipalId $appSp.Id -ResourceId $g.ResourceId -AppRoleId $id
    }
    Write-Host "Granted $($g.RoleIds.Count) permission(s) on $($g.Name)"
}

$secret = Add-MgApplicationPassword -ApplicationId $app.Id -PasswordCredential @{
    DisplayName = 'PowerPlatform Manager'; EndDateTime = (Get-Date).AddMonths($SecretMonths) }

$cfgPath = Join-Path $root 'config\powerplatform.json'
if (-not (Test-Path $cfgPath)) {
    $cfg = Get-Content (Join-Path $root 'config\powerplatform.example.json') -Raw | ConvertFrom-Json
    $cfg.tenant.tenantId = "$TenantId"; $cfg.tenant.clientId = $app.AppId
    if ($Delegated) { $cfg.tenant.auth = 'delegated' }
    $cfg | ConvertTo-Json -Depth 10 | Set-Content -Path $cfgPath -Encoding UTF8
    Write-Host "Wrote $cfgPath"
}

if ($SaveSecret) {
    $dir = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager'
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    ConvertTo-SecureString $secret.SecretText -AsPlainText -Force | ConvertFrom-SecureString | Set-Content (Join-Path $dir 'client-secret.dat')
    Write-Host "Secret saved DPAPI-encrypted for $env:USERNAME on this machine only: $dir\client-secret.dat"
} else {
    Write-Host "Client secret (shown once, not saved): $($secret.SecretText)" -ForegroundColor Yellow
}
Write-Host "Client ID: $($app.AppId)"
Write-Host "Secret expires: $($secret.EndDateTime)"
Write-Host 'Next: .\scripts\Register-ManagementApp.ps1 -ApplicationId' $app.AppId
Disconnect-MgGraph | Out-Null
