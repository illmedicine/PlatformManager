<#
.SYNOPSIS
  Adds a PowerPoint deck to Platform Manager as a reference document (data\docs\<Id>), shown on the page it belongs to.

.DESCRIPTION
  Opens a read-only copy of the deck in PowerPoint, exports every slide as a 1280x720 JPEG, copies the original
  .pptx beside them and writes doc.json (title, author, slide titles). data\ is git-ignored, so the deck and its
  figures never reach the repository. Re-running keeps any review notes already in doc.json and refreshes the slides.
  Install-OnServer.ps1 copies data\docs to the server.

.EXAMPLE
  .\scripts\Import-ReferenceDeck.ps1 -Path "$env:USERPROFILE\Downloads\deck.pptx" -Id fabric-deck-2026 -Topic fabric
#>
[CmdletBinding(SupportsShouldProcess)]
param(
  [Parameter(Mandatory)][string]$Path,
  [Parameter(Mandatory)][ValidatePattern('^[a-z0-9][a-z0-9-]{0,62}$')][string]$Id,
  [string]$Title,
  [string]$Author,
  [string]$Prepared,
  [string]$Topic
)
$ErrorActionPreference = 'Stop'
$src = (Resolve-Path $Path).Path
if ([IO.Path]::GetExtension($src) -ne '.pptx') { throw 'Only .pptx files are supported.' }
$root = Split-Path $PSScriptRoot -Parent
$dest = Join-Path $root "data\docs\$Id"
if (-not $PSCmdlet.ShouldProcess($dest, "Export $([IO.Path]::GetFileName($src))")) { return }

$tmp = Join-Path $env:TEMP "ppm-deck-$Id"
Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $tmp, $dest | Out-Null
Copy-Item $src "$tmp\deck.pptx"

$pp = New-Object -ComObject PowerPoint.Application
$slides = @()
try {
  $deck = $pp.Presentations.Open("$tmp\deck.pptx", $true, $false, $false)
  foreach ($s in $deck.Slides) {
    $image = 'slide-{0:D2}.jpg' -f $s.SlideIndex
    $s.Export((Join-Path $tmp $image), 'JPG', 1280, 720)
    $heading = ''
    foreach ($shape in $s.Shapes) {
      if ($shape.HasTextFrame -and $shape.TextFrame.HasText) {
        $t = ($shape.TextFrame.TextRange.Paragraphs(1).Text -replace '\s+', ' ').Trim()
        if (-not $heading) { $heading = $t }
        if ($shape.Type -eq 14 -and $shape.PlaceholderFormat.Type -in 1, 3) { $heading = $t; break }
      }
    }
    $slides += [ordered]@{ n = $s.SlideIndex; title = $heading.Substring(0, [Math]::Min(120, $heading.Length)); image = $image }
  }
  $deck.Close()
} finally {
  $pp.Quit()
  [Runtime.InteropServices.Marshal]::ReleaseComObject($pp) | Out-Null
}

Get-ChildItem $dest -Filter 'slide-*.jpg' | Remove-Item -Force
Copy-Item "$tmp\slide-*.jpg" $dest
$file = ([IO.Path]::GetFileNameWithoutExtension($src) -replace '[^A-Za-z0-9._-]+', '-').Trim('-') + '.pptx'
Copy-Item $src (Join-Path $dest $file) -Force

$manifest = Join-Path $dest 'doc.json'
$doc = [ordered]@{}
if (Test-Path $manifest) {
  $old = Get-Content $manifest -Raw | ConvertFrom-Json
  foreach ($p in $old.PSObject.Properties) { $doc[$p.Name] = $p.Value }
}
if ($Title) { $doc.title = $Title } elseif (-not $doc.title) { $doc.title = [IO.Path]::GetFileNameWithoutExtension($src) }
if ($Author) { $doc.author = $Author }
if ($Prepared) { $doc.prepared = $Prepared }
if ($Topic) { $doc.topic = $Topic }
$doc.file = $file
$doc.slides = $slides
$doc.importedAt = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
[IO.File]::WriteAllText($manifest, ($doc | ConvertTo-Json -Depth 8), (New-Object Text.UTF8Encoding $false))
Remove-Item $tmp -Recurse -Force
Write-Host "Added $($slides.Count) slides to $dest"
