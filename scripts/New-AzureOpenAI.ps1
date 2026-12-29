<#
.SYNOPSIS
  Creates an Azure OpenAI resource and model deployment for Platform Manager, and lets the Platform Manager app use it without a key.
.DESCRIPTION
  Run it in Azure Cloud Shell (PowerShell) or anywhere the Azure CLI is signed in as the person who owns the subscription.
  Needs Owner (or Contributor plus User Access Administrator) on the subscription, and permission to read the app in Entra ID.
  It stops at the first failure and prints the settings only when everything worked.
.EXAMPLE
  ./New-AzureOpenAI.ps1 -AppClientId <client-id> -Subscription <subscription-id>
#>
param(
  [Parameter(Mandatory)][string]$AppClientId,
  [Parameter(Mandatory)][string]$Subscription,
  [string]$ResourceGroup = 'rg-platform-manager-ai',
  [string]$Location = 'eastus2',
  [string]$Name = ('ppm-openai-' + (Get-Random -Minimum 10000 -Maximum 99999)),
  [string]$Deployment = 'ppm-gpt-4o',
  [string]$Model = 'gpt-4o',
  [string]$ModelVersion = '2024-11-20',
  [int]$CapacityK = 50
)
$ErrorActionPreference = 'Stop'
# The Azure CLI reports failure through its exit code, not an exception.
function Invoke-AzCli { $out = & az @args; if ($LASTEXITCODE -ne 0) { throw "az $($args[0..2] -join ' ') failed (exit $LASTEXITCODE)." }; $out }

Invoke-AzCli account set --subscription $Subscription
$sub = Invoke-AzCli account show --query '{name:name,id:id,tenant:tenantId}' -o json | ConvertFrom-Json
Write-Host "Subscription: $($sub.name) ($($sub.id)), tenant $($sub.tenant)"

$state = Invoke-AzCli provider show --namespace Microsoft.CognitiveServices --query registrationState -o tsv
if ($state -ne 'Registered') {
  Write-Host "Microsoft.CognitiveServices is '$state' on this subscription; registering it (needs Contributor or Owner)."
  Invoke-AzCli provider register --namespace Microsoft.CognitiveServices --wait
}
Invoke-AzCli group create -n $ResourceGroup -l $Location -o none
Invoke-AzCli cognitiveservices account create -n $Name -g $ResourceGroup -l $Location --kind OpenAI --sku S0 --custom-domain $Name --yes -o none
Invoke-AzCli cognitiveservices account deployment create -n $Name -g $ResourceGroup --deployment-name $Deployment `
  --model-name $Model --model-version $ModelVersion --model-format OpenAI --sku-name GlobalStandard --sku-capacity $CapacityK -o none

$spId = Invoke-AzCli ad sp show --id $AppClientId --query id -o tsv
$scope = Invoke-AzCli cognitiveservices account show -n $Name -g $ResourceGroup --query id -o tsv
if (-not $spId -or -not $scope) { throw 'Could not find the app or the new resource.' }
Invoke-AzCli role assignment create --assignee-object-id $spId --assignee-principal-type ServicePrincipal --role 'Cognitive Services OpenAI User' --scope $scope -o none

Write-Host "`nDone. Platform Manager settings:"
Write-Host "  endpoint:   https://$Name.openai.azure.com"
Write-Host "  deployment: $Deployment"
Write-Host "  auth:       entra (role 'Cognitive Services OpenAI User' granted to the app; it can take a few minutes to take effect)"
