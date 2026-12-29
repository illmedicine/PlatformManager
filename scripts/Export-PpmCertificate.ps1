<#
.SYNOPSIS
  Writes a certificate from the Windows certificate store as the two PEM files Platform Manager's "tls" setting reads.
.DESCRIPTION
  Microsoft Entra single sign-on needs the site on an https address. Request a server certificate for the host name people will type
  (from the company certificate authority, with an exportable private key), install it in the store, then run this once:
    .\scripts\Export-PpmCertificate.ps1 -Thumbprint <thumbprint>
  It writes config\tls\server.pem (certificate and chain) and config\tls\server.key (private key, readable only by you and
  administrators). Then add to config\powerplatform.json:
    "tls": { "certFile": "config/tls/server.pem", "keyFile": "config/tls/server.key" }
  Run it as the Windows user that runs the service. Renewing the certificate means running it again and restarting the service.
.EXAMPLE
  .\scripts\Export-PpmCertificate.ps1 -Thumbprint 3F1A... -Store Cert:\LocalMachine\My
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Thumbprint,
    [string]$Store = 'Cert:\CurrentUser\My',
    [string]$OutDir
)
$ErrorActionPreference = 'Stop'
if (-not $OutDir) { $OutDir = Join-Path (Split-Path -Parent $PSScriptRoot) 'config\tls' }

$cert = Get-Item -LiteralPath (Join-Path $Store ($Thumbprint -replace '\s', ''))
if (-not $cert.HasPrivateKey) { throw 'That certificate has no private key in this store.' }
if ($cert.PublicKey.Oid.Value -ne '1.2.840.113549.1.1.1') { throw 'Only RSA certificates are supported.' }

# Read the private key as RSA parameters: straight from the store, or failing that through a password-protected PFX round trip.
$p = $null
$errors = @()
$sources = @({ $cert }, {
        $pw = [Guid]::NewGuid().ToString('N')
        New-Object Security.Cryptography.X509Certificates.X509Certificate2($cert.Export('Pfx', $pw), $pw, [Security.Cryptography.X509Certificates.X509KeyStorageFlags]::Exportable)
    })
foreach ($get in $sources) {
    try { $p = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey((& $get)).ExportParameters($true); break } catch { $errors += $_.Exception.Message.Trim() }
}
if (-not $p) {
    throw "The private key could not be read ($($errors -join ' | ')). The key is probably marked non-exportable, which is normal for auto-enrolled machine certificates. Request a web-server certificate with 'Allow private key to be exported' turned on, or export a PFX and convert it: openssl pkcs12 -in server.pfx -nodes -out server.all.pem, then split the certificate and the key into server.pem and server.key."
}

function Join-Bytes {
    $l = New-Object 'System.Collections.Generic.List[byte]'
    foreach ($a in $args) { $l.AddRange([byte[]]$a) }
    Write-Output -NoEnumerate $l.ToArray()
}
function Get-Der([byte]$Tag, [byte[]]$Body) {
    $n = $Body.Length
    if ($n -lt 128) { $len = [byte[]]@($n) }
    elseif ($n -lt 256) { $len = [byte[]]@(0x81, $n) }
    elseif ($n -lt 65536) { $len = [byte[]]@(0x82, ($n -shr 8), ($n -band 0xFF)) }
    else { $len = [byte[]]@(0x83, ($n -shr 16), (($n -shr 8) -band 0xFF), ($n -band 0xFF)) }
    Write-Output -NoEnumerate (Join-Bytes ([byte[]]@($Tag)) $len $Body)
}
function Get-DerInt([byte[]]$Value) {
    $i = 0
    while ($i -lt $Value.Length - 1 -and $Value[$i] -eq 0) { $i++ }
    $v = [byte[]]@($Value[$i..($Value.Length - 1)])
    if ($v[0] -ge 128) { $v = Join-Bytes ([byte[]]@(0)) $v }
    Write-Output -NoEnumerate (Get-Der 0x02 $v)
}
$body = Join-Bytes (Get-DerInt ([byte[]]@(0))) (Get-DerInt $p.Modulus) (Get-DerInt $p.Exponent) (Get-DerInt $p.D) (Get-DerInt $p.P) (Get-DerInt $p.Q) (Get-DerInt $p.DP) (Get-DerInt $p.DQ) (Get-DerInt $p.InverseQ)
$keyDer = Get-Der 0x30 $body

function ConvertTo-Pem([string]$Label, [byte[]]$Der) {
    $b64 = [Convert]::ToBase64String($Der)
    $lines = for ($i = 0; $i -lt $b64.Length; $i += 64) { $b64.Substring($i, [Math]::Min(64, $b64.Length - $i)) }
    "-----BEGIN $Label-----`n" + ($lines -join "`n") + "`n-----END $Label-----`n"
}

# The certificate first, then the chain the server should also send (never the root).
$chain = New-Object Security.Cryptography.X509Certificates.X509Chain
$chain.ChainPolicy.RevocationMode = 'NoCheck'
[void]$chain.Build($cert)
$pem = ConvertTo-Pem 'CERTIFICATE' $cert.RawData
foreach ($e in @($chain.ChainElements | Select-Object -Skip 1)) { if ($e.Certificate.Subject -ne $e.Certificate.Issuer) { $pem += ConvertTo-Pem 'CERTIFICATE' $e.Certificate.RawData } }

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$certFile = Join-Path $OutDir 'server.pem'
$keyFile = Join-Path $OutDir 'server.key'
$utf8 = New-Object Text.UTF8Encoding $false
[IO.File]::WriteAllText($certFile, $pem, $utf8)
[IO.File]::WriteAllText($keyFile, (ConvertTo-Pem 'RSA PRIVATE KEY' $keyDer), $utf8)

# The key is readable only by the person running this and by administrators.
$acl = Get-Acl $keyFile
$acl.SetAccessRuleProtection($true, $false)
foreach ($who in @([Security.Principal.WindowsIdentity]::GetCurrent().Name, 'BUILTIN\Administrators', 'NT AUTHORITY\SYSTEM')) {
    $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($who, 'FullControl', 'Allow')))
}
Set-Acl -Path $keyFile -AclObject $acl
Write-Host "Wrote $certFile and $keyFile for '$($cert.Subject)' (expires $($cert.NotAfter.ToString('yyyy-MM-dd')))."
Write-Host 'Add to config\powerplatform.json:  "tls": { "certFile": "config/tls/server.pem", "keyFile": "config/tls/server.key" }'

