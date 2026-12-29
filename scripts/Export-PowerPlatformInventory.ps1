<#
.SYNOPSIS
  Offline inventory of flows, apps and connections to CSV using the Power Platform admin module. Useful to cross-check the dashboard.
.EXAMPLE
  .\scripts\Export-PowerPlatformInventory.ps1 -OutDir .\data\export
#>
#Requires -Version 5.1
[CmdletBinding()]
param([string]$OutDir = (Join-Path (Split-Path -Parent $PSScriptRoot) 'data\export'))
$ErrorActionPreference = 'Stop'

if (-not (Get-Module -ListAvailable Microsoft.PowerApps.Administration.PowerShell)) {
    Install-Module Microsoft.PowerApps.Administration.PowerShell -Scope CurrentUser -Force
}
Add-PowerAppsAccount -Endpoint prod
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$envs = Get-AdminPowerAppEnvironment
$envs | Select-Object EnvironmentName, DisplayName, EnvironmentType, Location, IsDefault, CreatedTime |
    Export-Csv (Join-Path $OutDir 'environments.csv') -NoTypeInformation

$flows = foreach ($e in $envs) {
    Get-AdminFlow -EnvironmentName $e.EnvironmentName | Select-Object @{n = 'Environment'; e = { $e.DisplayName } }, FlowName, DisplayName, Enabled,
        CreatedTime, LastModifiedTime, @{n = 'Owner'; e = { $_.CreatedBy.displayName } }, @{n = 'OwnerId'; e = { $_.CreatedBy.userId } }
}
$flows | Export-Csv (Join-Path $OutDir 'flows.csv') -NoTypeInformation

$apps = foreach ($e in $envs) {
    Get-AdminPowerApp -EnvironmentName $e.EnvironmentName | Select-Object @{n = 'Environment'; e = { $e.DisplayName } }, AppName, DisplayName,
        CreatedTime, LastModifiedTime, @{n = 'Owner'; e = { $_.Owner.displayName } }, @{n = 'OwnerEmail'; e = { $_.Owner.email } }
}
$apps | Export-Csv (Join-Path $OutDir 'apps.csv') -NoTypeInformation

$conns = foreach ($e in $envs) {
    Get-AdminPowerAppConnection -EnvironmentName $e.EnvironmentName | Select-Object @{n = 'Environment'; e = { $e.DisplayName } }, ConnectionName,
        ConnectorName, DisplayName, CreatedTime, @{n = 'CreatedBy'; e = { $_.CreatedBy.displayName } }
}
$conns | Export-Csv (Join-Path $OutDir 'connections.csv') -NoTypeInformation

Write-Host ("Exported {0} environments, {1} flows, {2} apps, {3} connections to {4}" -f @($envs).Count, @($flows).Count, @($apps).Count, @($conns).Count, $OutDir)
