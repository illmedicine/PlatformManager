<#
.SYNOPSIS
  Adds the Playwright package that lets Platform Manager run a private Microsoft Edge window for "Edit in Power Automate".
.DESCRIPTION
  Installs the package for the account that runs Platform Manager (pip --user). It does not download a browser: Microsoft Edge, already on Windows, is used.
  Then set "browserAssist": { "enabled": true } in config\powerplatform.json and restart Platform Manager.
#>
$ErrorActionPreference = 'Stop'
$py = (Get-Command python -ErrorAction Stop).Source
& $py -m pip install --user --quiet playwright
if ($LASTEXITCODE -ne 0) { throw 'pip could not install playwright.' }
& $py -c "import importlib.metadata as m; print('playwright', m.version('playwright'))"
$edge = @("$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe", "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $edge) { Write-Warning 'Microsoft Edge was not found on this PC.' } else { Write-Host "Edge found: $edge" }
