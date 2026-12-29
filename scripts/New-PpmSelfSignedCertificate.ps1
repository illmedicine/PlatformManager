<#
.SYNOPSIS
  Makes a self-issued HTTPS certificate for Platform Manager and writes it as the PEM files its "tls" setting reads.
.DESCRIPTION
  For when no company certificate is available. Browsers do not trust a self-issued certificate, so each person sees one warning the first
  time ("Advanced", then "Continue to ..."). The warning goes away for good once config\tls\server.cer is installed under Trusted Root
  Certification Authorities on their PC (a group policy can do that for everyone). Replace this certificate with a company one whenever
  one is issued: only the two files change.
  Writes config\tls\server.pem, server.key (readable only by you and administrators) and server.cer, then removes the temporary store entry.
.EXAMPLE
  .\scripts\New-PpmSelfSignedCertificate.ps1 -DnsName server.corp.example.com, server
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string[]]$DnsName,
    [ValidateRange(1, 5)][int]$Years = 2,
    [string]$OutDir
)
$ErrorActionPreference = 'Stop'
$DnsName = @($DnsName | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })  # powershell -File passes a comma list as one string
if (-not $OutDir) { $OutDir = Join-Path (Split-Path -Parent $PSScriptRoot) 'config\tls' }

$names = @($DnsName) + 'localhost' | Select-Object -Unique
$cert = New-SelfSignedCertificate -Subject "CN=$($DnsName[0])" -DnsName $names -CertStoreLocation Cert:\CurrentUser\My -KeyExportPolicy Exportable `
    -KeyAlgorithm RSA -KeyLength 2048 -HashAlgorithm SHA256 -NotAfter (Get-Date).AddYears($Years) -KeyUsage DigitalSignature, KeyEncipherment `
    -TextExtension @('2.5.29.37={text}1.3.6.1.5.5.7.3.1')
try {
    & (Join-Path $PSScriptRoot 'Export-PpmCertificate.ps1') -Thumbprint $cert.Thumbprint -OutDir $OutDir
    [IO.File]::WriteAllBytes((Join-Path $OutDir 'server.cer'), $cert.Export('Cert'))
} finally {
    Remove-Item -LiteralPath (Join-Path Cert:\CurrentUser\My $cert.Thumbprint) -Force
}
Write-Host ("Names: {0}. Valid until {1}. People must open the site by one of these names, or the browser adds a name warning." -f ($names -join ', '), $cert.NotAfter.ToString('yyyy-MM-dd'))
