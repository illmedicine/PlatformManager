<#
.SYNOPSIS
  Registers the app as a Power Platform management app so its service principal can call the admin APIs (commercial cloud).
.EXAMPLE
  .\scripts\Register-ManagementApp.ps1 -ApplicationId <client-id>
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory)][guid]$ApplicationId)
$ErrorActionPreference = 'Stop'

if (-not (Get-Module -ListAvailable Microsoft.PowerApps.Administration.PowerShell)) {
    Install-Module Microsoft.PowerApps.Administration.PowerShell -Scope CurrentUser -Force
}
Add-PowerAppsAccount -Endpoint prod   # sign in as a Power Platform administrator

if ($PSCmdlet.ShouldProcess("$ApplicationId", 'Register as Power Platform management app')) {
    New-PowerAppManagementApp -ApplicationId $ApplicationId
}
Get-PowerAppManagementApp -ApplicationId $ApplicationId
