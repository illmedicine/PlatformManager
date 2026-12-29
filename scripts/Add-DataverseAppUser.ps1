<#
.SYNOPSIS
  Adds the Platform Manager app registration as an application user in Dataverse environments so the
  dataverse module can read flow runs (commercial cloud). This changes the tenant: review with -WhatIf first.
.DESCRIPTION
  Uses the pac CLI signed in as a Power Platform administrator (pac auth create). Grants the given security role;
  start with the default and move to System Administrator only if the module still reports 403.
.EXAMPLE
  .\scripts\Add-DataverseAppUser.ps1 -ApplicationId <client-id> -EnvironmentId Default-<tenant-id> -WhatIf
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param(
    [Parameter(Mandatory)][guid]$ApplicationId,
    [Parameter(Mandatory)][string[]]$EnvironmentId,
    [string]$Role = 'System Customizer',
    [string]$Pac = 'pac'
)
$ErrorActionPreference = 'Stop'

foreach ($env in $EnvironmentId) {
    if ($PSCmdlet.ShouldProcess($env, "Add application user $ApplicationId with role '$Role'")) {
        & $Pac admin assign-user --environment $env --user $ApplicationId --role $Role --application-user
        if ($LASTEXITCODE -ne 0) { Write-Warning "pac exited with $LASTEXITCODE for $env" }
    }
}
