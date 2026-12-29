<#
.SYNOPSIS
  Exports the saved client secret to a passphrase-protected file that another machine can import. Run this on the machine where the secret is saved.
.DESCRIPTION
  The saved secret is encrypted for THIS Windows user on THIS machine (DPAPI), so the file cannot simply be copied.
  This re-encrypts it with AES-256 using a key derived from a passphrase you choose; Install-OnServer.ps1 -ImportSecretFrom reads it.
  The secret is handled in this process only. The transfer file is deleted by the importing script.
.EXAMPLE
  .\scripts\Export-PpmSecret.ps1
#>
#Requires -Version 5.1
[CmdletBinding()]
param([string]$OutFile = (Join-Path (Split-Path -Parent $PSScriptRoot) 'data\ppm-secret-transfer.json'))
$ErrorActionPreference = 'Stop'

function ConvertTo-PlainText([securestring]$s) {
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
}

$src = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager\client-secret.dat'
if (-not (Test-Path $src)) { throw "No saved secret at $src" }
$secret = Get-Content $src | ConvertTo-SecureString

$p1 = ConvertTo-PlainText (Read-Host 'Choose a transfer passphrase, 12+ characters (hidden)' -AsSecureString)
$p2 = ConvertTo-PlainText (Read-Host 'Repeat the passphrase (hidden)' -AsSecureString)
if ($p1 -ne $p2 -or $p1.Length -lt 12) { throw 'Passphrases differ or are shorter than 12 characters. Nothing was written.' }

$salt = New-Object byte[] 16
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($salt)
$iterations = 200000
$key = (New-Object Security.Cryptography.Rfc2898DeriveBytes($p1, $salt, $iterations)).GetBytes(32)
$blob = ConvertFrom-SecureString -SecureString $secret -Key $key
$p1 = $null; $p2 = $null; $key = $null

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $OutFile) | Out-Null
@{ version = 1; iterations = $iterations; salt = [Convert]::ToBase64String($salt); blob = $blob } | ConvertTo-Json | Set-Content -Path $OutFile -Encoding ASCII
Write-Host "Wrote $OutFile"
Write-Host 'Now run Install-OnServer.ps1 on the hosting workstation with -ImportSecretFrom pointing at this file.'
