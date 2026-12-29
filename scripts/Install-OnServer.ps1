<#
.SYNOPSIS
  Installs PowerPlatform Manager on a hosting workstation, run ON that workstation, from the project folder on the network home drive.
.DESCRIPTION
  1. Copies the app to a local folder (running Python from a network share is slow and fragile).
  2. Writes the server's config: listen on all interfaces, but accept connections ONLY from -AllowFrom.
  3. Saves the client secret DPAPI-encrypted for the current Windows user (the encrypted file from another machine cannot be reused).
  4. Optionally opens the Windows Firewall for -AllowFrom only, and registers a start-at-logon task.
  Re-running updates the code and keeps the server's own config and secret. data and logs are not copied, except the
  reference decks in data\docs.
.EXAMPLE
  .\scripts\Install-OnServer.ps1 -UpdateOnly      # later updates: copy the latest code and decks, keep config and secret, restart
.EXAMPLE
  Set-ExecutionPolicy -Scope Process Bypass -Force
  .\scripts\Install-OnServer.ps1 -AllowFrom 10.81.2.237/32 -OpenFirewall -InstallStartupTask
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$Source = (Split-Path -Parent $PSScriptRoot),
    [string]$Destination = 'C:\Apps\PlatformManager',
    [ValidateRange(1024, 65535)][int]$Port = 8780,
    [string[]]$AllowFrom,
    [switch]$UpdateOnly,
    [switch]$OpenFirewall,
    [switch]$InstallStartupTask,
    [switch]$ReplaceSecret,
    [string]$ImportSecretFrom,
    [switch]$AllowBroadRange
)
$ErrorActionPreference = 'Stop'
if (-not $UpdateOnly -and -not $AllowFrom) { throw 'Give -AllowFrom (first install or a config change), or -UpdateOnly to update the code of an installed server.' }

function ConvertTo-PlainText([securestring]$s) {
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
}

# --- validate who may connect: this app has no sign-in, so the address list is the access control
foreach ($c in $AllowFrom) {
    if ($c -notmatch '^(\d{1,3}\.){3}\d{1,3}/(\d{1,2})$') { throw "AllowFrom '$c' must look like 10.81.2.237/32" }
    if ([int]$Matches[2] -gt 32) { throw "AllowFrom '$c' has an invalid prefix length" }
}

# --- python
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-ChildItem 'C:\Program Files\Python3*\python.exe', "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Select-Object -First 1 }
if (-not $py) { throw 'Python 3.9+ was not found. Install it (python.org or Software Center, tick "Add python.exe to PATH"), then re-run.' }
$pyExe = if ($py.Source) { $py.Source } else { $py.FullName }
& $pyExe -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"
if ($LASTEXITCODE -ne 0) { throw "Python at $pyExe is older than 3.9." }
Write-Host "Python: $pyExe"

# --- copy code
if ($PSCmdlet.ShouldProcess($Destination, "Copy from $Source")) {
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    $xf = @('*.pyc')
    if (Test-Path (Join-Path $Destination 'config\powerplatform.json')) { $xf += 'powerplatform.json' }
    robocopy $Source $Destination /E /XD (Join-Path $Source 'data') (Join-Path $Source 'logs') (Join-Path $Source '.git') (Join-Path $Source 'config\tls') __pycache__ /XF @xf /NFL /NDL /NP /R:2 /W:2 | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy failed with exit code $LASTEXITCODE" }
    # Reference decks (scripts\Import-ReferenceDeck.ps1) are the one part of data that travels with the app.
    $docs = Join-Path $Source 'data\docs'
    if (Test-Path $docs) {
        robocopy $docs (Join-Path $Destination 'data\docs') /E /NFL /NDL /NP /R:2 /W:2 | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "robocopy of data\docs failed with exit code $LASTEXITCODE" }
    }
    Write-Host "Copied to $Destination"
}

# --- update only: new code and reference decks are in place; keep config, secret, firewall and task, and restart the server
if ($UpdateOnly) {
    if (-not (Test-Path (Join-Path $Destination 'config\powerplatform.json'))) { throw "No installed server at $Destination. Run without -UpdateOnly first." }
    $cfgNow = Get-Content (Join-Path $Destination 'config\powerplatform.json') -Raw | ConvertFrom-Json
    $listenPort = if ($cfgNow.port) { [int]$cfgNow.port } else { $Port }
    $owner = Get-NetTCPConnection -State Listen -LocalPort $listenPort -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess
    if ($owner -and $PSCmdlet.ShouldProcess("process $owner on port $listenPort", 'Restart')) {
        Stop-Process -Id $owner -Force
        Start-Sleep -Seconds 2
    }
    $task = Get-ScheduledTask -TaskName 'PowerPlatform Manager' -ErrorAction SilentlyContinue
    if ($task) { Start-ScheduledTask -TaskName 'PowerPlatform Manager'; Write-Host "Restarted the 'PowerPlatform Manager' task." }
    else { Write-Warning "No 'PowerPlatform Manager' task: start the server yourself (scripts\Start-PowerPlatformManager.ps1 in $Destination)." }
    return
}

# --- config: copy tenant settings, then set listen address and allowed clients
$cfgPath = Join-Path $Destination 'config\powerplatform.json'
if (-not (Test-Path $cfgPath)) { throw "No config\powerplatform.json found in $Source. Run Initialize or copy config\powerplatform.example.json first." }
$cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json
$cfg | Add-Member -NotePropertyName host -NotePropertyValue '0.0.0.0' -Force
$cfg | Add-Member -NotePropertyName port -NotePropertyValue $Port -Force
$cfg | Add-Member -NotePropertyName allowedCidrs -NotePropertyValue (@('127.0.0.1/32', '::1/128') + $AllowFrom) -Force
[IO.File]::WriteAllText($cfgPath, ($cfg | ConvertTo-Json -Depth 10), (New-Object Text.UTF8Encoding $false))
Write-Host ("Config: listening on port {0}; allowed clients: {1}" -f $Port, (($cfg.allowedCidrs) -join ', '))

# --- client secret (DPAPI: usable only by this Windows user on this machine)
if ($cfg.tenant.auth -ne 'delegated') {
    $dir = Join-Path $env:LOCALAPPDATA 'PowerPlatformManager'
    $file = Join-Path $dir 'client-secret.dat'
    if ((Test-Path $file) -and -not $ReplaceSecret -and -not $ImportSecretFrom) {
        Write-Host "Client secret already saved for $env:USERNAME (use -ReplaceSecret or -ImportSecretFrom to change it)."
    } else {
        if ($ImportSecretFrom) {
            $t = Get-Content $ImportSecretFrom -Raw | ConvertFrom-Json
            $pass = ConvertTo-PlainText (Read-Host 'Transfer passphrase (hidden)' -AsSecureString)
            $key = (New-Object Security.Cryptography.Rfc2898DeriveBytes($pass, [Convert]::FromBase64String($t.salt), [int]$t.iterations)).GetBytes(32)
            $pass = $null
            try { $secure = ConvertTo-SecureString $t.blob -Key $key -ErrorAction Stop } catch { throw 'Wrong passphrase or damaged transfer file. Nothing was saved.' }
        } else {
            $secure = Read-Host "Paste the client secret VALUE for app $($cfg.tenant.clientId) (hidden)" -AsSecureString
        }
        $plain = ConvertTo-PlainText $secure
        $bad = [string]::IsNullOrWhiteSpace($plain) -or $plain.Length -lt 20 -or $plain -match '^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$'
        $plain = $null
        if ($bad) { throw 'That does not look like a secret Value (empty, too short, or a GUID, which is the Secret ID). Nothing was saved.' }
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        $secure | ConvertFrom-SecureString | Set-Content -Path $file
        Write-Host "Saved encrypted secret for $env:USERDOMAIN\$env:USERNAME"
        if ($ImportSecretFrom) { Remove-Item -LiteralPath $ImportSecretFrom -Force; Write-Host 'Deleted the transfer file.' }
    }
}

# --- firewall (needs an elevated prompt)
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$fw = "New-NetFirewallRule -DisplayName 'PowerPlatform Manager' -Direction Inbound -Protocol TCP -LocalPort $Port -RemoteAddress $($AllowFrom -join ',') -Profile Domain,Private -Action Allow"
if ($OpenFirewall) {
    if ($admin) {
        Get-NetFirewallRule -DisplayName 'PowerPlatform Manager' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
        Invoke-Expression $fw | Out-Null
        Write-Host "Firewall: port $Port open to $($AllowFrom -join ', ') only"
    } else {
        Write-Warning "Not elevated, so the firewall was not changed. In an Administrator PowerShell run:`n  $fw"
    }
}

# --- start at logon
if ($InstallStartupTask) {
    $who = "$env:USERDOMAIN\$env:USERNAME"
    $arg = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f (Join-Path $Destination 'scripts\Start-PowerPlatformManager.ps1')
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg -WorkingDirectory $Destination
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $who
    $settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
    Register-ScheduledTask -TaskName 'PowerPlatform Manager' -Action $action -Trigger $trigger -Settings $settings -User $who -RunLevel Limited -Force | Out-Null
    Write-Host "Task 'PowerPlatform Manager' will start the app when $who logs on (the secret is tied to this user, so it must stay logged in or disconnected, not signed out)."
}

Write-Host ''
Write-Host 'Done. To start now:'
Write-Host "  cd $Destination"
Write-Host '  .\scripts\Start-PowerPlatformManager.ps1'
Write-Host "Then open http://$([Net.Dns]::GetHostEntry('localhost').HostName):$Port/ from an allowed workstation."

