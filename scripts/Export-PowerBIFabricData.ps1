<#
.SYNOPSIS
  Exports Power BI licensing, capacity, workspace and usage data from your tenant as CSV files that
  Platform Manager can analyse for a Power BI Premium (P-SKU) to Microsoft Fabric migration.

.DESCRIPTION
  READ-ONLY. This script only reads from Microsoft Graph, the Power BI admin API and (optionally) the
  Fabric admin API. It creates, changes and deletes nothing in your tenant.

  Run it in Azure Cloud Shell (PowerShell) as a user who is BOTH:
    - able to read users and licences in Entra ID (for example Global Reader, or Reports Reader plus
      Directory Reader), and
    - a Fabric administrator (needed for the Power BI / Fabric admin APIs and activity events).

  Output: a folder and a .zip containing
      users.csv                   licensed users and their licences
      skus.csv                    purchased vs assigned licences
      pbi-capacities.csv          Premium / Fabric capacities
      pbi-workspaces.csv          workspaces, capacity, region and migration-risk flags
      pbi-activity.csv            per user per capacity: views and creates in the activity window
      pbi-workspace-activity.csv  per workspace: events in the activity window
      export-info.json            when and how it was produced, plus any warnings

  The files identify individual people (UPNs) and workspace names. Handle the zip as sensitive: download
  it, delete it from Cloud Shell storage, and upload it only to Platform Manager.

.PARAMETER OutputRoot        Where to create the export folder. Default: the Cloud Shell home folder.
.PARAMETER ActivityDays      Days of Power BI activity to read, 1-28 (the activity API only serves the last 28 days). Default 28.
.PARAMETER SkipUsers         Do not read users/licences from Microsoft Graph.
.PARAMETER SkipActivity      Do not read Power BI activity events (the slowest step).
.PARAMETER SkipFabricItems   Do not call the Fabric admin API to flag workspaces containing Fabric items.
.PARAMETER TenantId          Tenant to sign in to when running outside Cloud Shell (Windows PC). Optional.

.EXAMPLE
  ./Export-PowerBIFabricData.ps1
.EXAMPLE
  ./Export-PowerBIFabricData.ps1 -ActivityDays 14 -SkipFabricItems
#>
[CmdletBinding()]
param(
  [string] $OutputRoot = $HOME,
  [ValidateRange(1, 28)] [int] $ActivityDays = 28,
  [switch] $SkipUsers,
  [switch] $SkipActivity,
  [switch] $SkipFabricItems,
  [string] $TenantId
)

$ErrorActionPreference = 'Stop'

# Commercial cloud endpoints.
$Script:Endpoints = @{
  'commercial' = @{ PowerBI = 'https://api.powerbi.com';            PbiResource = 'https://analysis.windows.net/powerbi/api';            Fabric = 'https://api.fabric.microsoft.com'; GraphEnv = 'Global' }
}

# Activities that count as consuming or authoring content. Adjust here if your definition differs.
$Script:ViewActivities   = @('ViewReport', 'ViewDashboard')
$Script:CreateActivities = @('CreateReport', 'EditReport', 'CreateDataset', 'PostImport', 'CreateDashboard', 'CreateDataflow', 'UpdateReportContent')

# Item types that belong to Power BI itself. Anything else in a workspace is a Fabric item.
$Script:PowerBiItemTypes = @('Report', 'SemanticModel', 'Dataset', 'Dashboard', 'PaginatedReport', 'Dataflow', 'Datamart', 'Scorecard', 'Metric')

#region ---------- Pure transformation functions (no network; unit-tested) ----------

function ConvertTo-UserRows {
  param($Users, [hashtable] $SkuPart)
  foreach ($u in $Users) {
    $assigned = @($u.AssignedLicenses)
    if ($assigned.Count -eq 0) { continue }
    $names = foreach ($a in $assigned) { if ($SkuPart.ContainsKey([string]$a.SkuId)) { $SkuPart[[string]$a.SkuId] } else { [string]$a.SkuId } }
    $last = $null
    if ($u.SignInActivity) {
      $last = $u.SignInActivity.LastSuccessfulSignInDateTime
      if (-not $last) { $last = $u.SignInActivity.LastSignInDateTime }
    }
    [pscustomobject][ordered]@{
      UserPrincipalName = $u.UserPrincipalName
      DisplayName       = $u.DisplayName
      Department        = $u.Department
      JobTitle          = $u.JobTitle
      AccountEnabled    = if ($u.AccountEnabled -eq $false) { 'False' } else { 'True' }
      UserType          = $u.UserType
      LastSignIn        = if ($last) { ([datetime]$last).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') } else { '' }
      Licenses          = ($names -join ';')
    }
  }
}

function ConvertTo-CapacityRows {
  param($Capacities)
  foreach ($c in $Capacities) {
    $admins = @($c.admins | Where-Object { $_ })
    [pscustomobject][ordered]@{
      Id = $c.id; Name = $c.displayName; Sku = $c.sku; Region = $c.region; State = $c.state
      AdminCount = $admins.Count; Admins = ($admins -join ';')
    }
  }
}

function ConvertTo-WorkspaceRows {
  param($Groups, $Capacities, [hashtable] $FabricItemWorkspaces, [bool] $FabricKnown)
  $capById = @{}
  foreach ($c in $Capacities) { if ($c.id) { $capById[([string]$c.id).ToLower()] = $c } }
  foreach ($g in $Groups) {
    $onDedicated = [bool]$g.isOnDedicatedCapacity
    $cap = $null
    if ($onDedicated -and $g.capacityId) { $cap = $capById[([string]$g.capacityId).ToLower()] }
    $gateway = $false
    foreach ($d in @($g.datasets)) { if ($d -and $d.isOnPremGatewayRequired) { $gateway = $true; break } }
    $hasFabric = ''
    if ($FabricKnown) { $hasFabric = if ($FabricItemWorkspaces.ContainsKey(([string]$g.id).ToLower())) { 'yes' } else { 'no' } }
    [pscustomobject][ordered]@{
      Workspace          = $g.name
      Id                 = $g.id
      Type               = $g.type
      State              = $g.state
      Capacity           = if ($cap) { $cap.displayName } elseif ($onDedicated) { '(unknown capacity)' } else { '(shared)' }
      Region             = if ($cap) { $cap.region } else { '' }
      'Has Fabric Items' = $hasFabric
      'Large Model'      = if ($g.defaultDatasetStorageFormat -eq 'Large') { 'yes' } else { 'no' }
      Gateway            = if ($gateway) { 'yes' } else { 'no' }
    }
  }
}

function ConvertTo-ActivitySummaries {
  <# Folds raw activity events into per-user-per-capacity and per-workspace summaries. #>
  param($Events, [string[]] $ViewActivities, [string[]] $CreateActivities)
  $users = @{}; $spaces = @{}
  foreach ($e in $Events) {
    $act = [string]$e.Activity
    $isView = $ViewActivities -contains $act
    $isCreate = $CreateActivities -contains $act
    $when = $null
    if ($e.CreationTime) { try { $when = ([datetime]$e.CreationTime).ToUniversalTime() } catch { $when = $null } }

    if (($isView -or $isCreate) -and $e.UserId) {
      $cap = if ($e.CapacityName) { [string]$e.CapacityName } else { '(shared)' }
      $key = ([string]$e.UserId).ToLower() + '|' + $cap
      if (-not $users.ContainsKey($key)) { $users[$key] = @{ User = ([string]$e.UserId).ToLower(); Cap = $cap; Views = 0; Creates = 0; Days = @{}; Last = $null } }
      $r = $users[$key]
      if ($isView) { $r.Views++ }
      if ($isCreate) { $r.Creates++ }
      if ($when) { $r.Days[$when.ToString('yyyy-MM-dd')] = 1; if (-not $r.Last -or $when -gt $r.Last) { $r.Last = $when } }
    }

    if ($e.WorkspaceId) {
      $wkey = ([string]$e.WorkspaceId).ToLower()
      if (-not $spaces.ContainsKey($wkey)) { $spaces[$wkey] = @{ Id = $wkey; Name = [string]$e.WorkSpaceName; Cap = [string]$e.CapacityName; Events = 0; Views = 0; Users = @{}; Last = $null } }
      $s = $spaces[$wkey]
      $s.Events++
      if ($isView) { $s.Views++ }
      if ($e.UserId) { $s.Users[([string]$e.UserId).ToLower()] = 1 }
      if (-not $s.Name -and $e.WorkSpaceName) { $s.Name = [string]$e.WorkSpaceName }
      if ($when -and (-not $s.Last -or $when -gt $s.Last)) { $s.Last = $when }
    }
  }
  $fmt = { param($d) if ($d) { $d.ToString('yyyy-MM-dd') } else { '' } }
  [pscustomobject]@{
    UserRows = @($users.Values | Sort-Object { - ($_.Views + $_.Creates) } | ForEach-Object {
      [pscustomobject][ordered]@{ User = $_.User; Capacity = $_.Cap; Views = $_.Views; Creates = $_.Creates; ActiveDays = $_.Days.Count; LastActivity = (& $fmt $_.Last) } })
    WorkspaceRows = @($spaces.Values | Sort-Object { - $_.Events } | ForEach-Object {
      [pscustomobject][ordered]@{ Workspace = $_.Name; WorkspaceId = $_.Id; Capacity = $_.Cap; Events = $_.Events; Views = $_.Views; Users = $_.Users.Count; LastActivity = (& $fmt $_.Last) } })
  }
}

function Merge-ActivitySummaries {
  <# Combines per-day summaries so a day's results can be folded in without holding every raw event. #>
  param($Accumulator, $Day)
  if (-not $Accumulator) { return $Day }
  $u = @{}
  foreach ($r in @($Accumulator.UserRows) + @($Day.UserRows)) {
    $k = $r.User + '|' + $r.Capacity
    if (-not $u.ContainsKey($k)) { $u[$k] = @{ User = $r.User; Cap = $r.Capacity; Views = 0; Creates = 0; Days = 0; Last = '' } }
    $u[$k].Views += [int]$r.Views; $u[$k].Creates += [int]$r.Creates; $u[$k].Days += [int]$r.ActiveDays
    if ($r.LastActivity -gt $u[$k].Last) { $u[$k].Last = $r.LastActivity }
  }
  $w = @{}
  foreach ($r in @($Accumulator.WorkspaceRows) + @($Day.WorkspaceRows)) {
    $k = [string]$r.WorkspaceId
    if (-not $w.ContainsKey($k)) { $w[$k] = @{ Id = $k; Name = $r.Workspace; Cap = $r.Capacity; Events = 0; Views = 0; Users = 0; Last = '' } }
    $w[$k].Events += [int]$r.Events; $w[$k].Views += [int]$r.Views
    $w[$k].Users = [math]::Max($w[$k].Users, [int]$r.Users)   # distinct users across days is not recoverable; the daily maximum is a lower bound
    if ($r.LastActivity -gt $w[$k].Last) { $w[$k].Last = $r.LastActivity }
    if (-not $w[$k].Name) { $w[$k].Name = $r.Workspace }
  }
  [pscustomobject]@{
    UserRows = @($u.Values | ForEach-Object { [pscustomobject][ordered]@{ User = $_.User; Capacity = $_.Cap; Views = $_.Views; Creates = $_.Creates; ActiveDays = $_.Days; LastActivity = $_.Last } })
    WorkspaceRows = @($w.Values | ForEach-Object { [pscustomobject][ordered]@{ Workspace = $_.Name; WorkspaceId = $_.Id; Capacity = $_.Cap; Events = $_.Events; Views = $_.Views; Users = $_.Users; LastActivity = $_.Last } })
  }
}

#endregion

#region ---------- API helpers (network) ----------

function Get-TokenSummary {
  <# Claims that explain a 401/403 (audience, scopes, roles, expiry). Never includes the token itself. #>
  param([string] $Token)
  try {
    $p = $Token.Split('.')[1].Replace('-', '+').Replace('_', '/'); while ($p.Length % 4) { $p += '=' }
    $j = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($p)) | ConvertFrom-Json
    "aud=$($j.aud) scp=$($j.scp) roles=$(@($j.roles) -join ',') expires=$([DateTimeOffset]::FromUnixTimeSeconds([int64]$j.exp).ToString('u'))"
  } catch { 'token claims could not be read' }
}

function Get-PlainToken {
  param([string] $ResourceUrl)
  $t = (Get-AzAccessToken -ResourceUrl $ResourceUrl -ErrorAction Stop).Token
  if ($t -is [System.Security.SecureString]) { $t = [System.Net.NetworkCredential]::new('', $t).Password }
  return $t
}

function Invoke-ReadOnlyApi {
  <# GET only. Retries throttling (429) and transient errors, honouring Retry-After. #>
  param([string] $Uri, [string] $Token, [hashtable] $Headers = @{})
  $h = @{ Authorization = "Bearer $Token" } + $Headers
  for ($i = 1; $i -le 6; $i++) {
    try { return Invoke-RestMethod -Method Get -Uri $Uri -Headers $h -TimeoutSec 120 }
    catch {
      $status = 0; $retry = 0
      if ($_.Exception.Response) {
        $status = [int]$_.Exception.Response.StatusCode
        try { $retry = [int]($_.Exception.Response.Headers.GetValues('Retry-After') | Select-Object -First 1) } catch { $retry = 0 }
      }
      if (($status -in 429, 500, 502, 503, 504) -and $i -lt 6) {
        $wait = if ($retry -gt 0) { [math]::Min($retry, 120) } else { [math]::Min(5 * $i, 60) }
        Write-Host "    throttled or busy (HTTP $status); waiting ${wait}s ($i/5)" -ForegroundColor DarkYellow
        Start-Sleep -Seconds $wait
        continue
      }
      throw
    }
  }
}

function Write-Csv {
  param($Rows, [string] $Path, [string[]] $Header)
  $arr = @($Rows)
  if ($arr.Count -gt 0) { $arr | Export-Csv -LiteralPath $Path -NoTypeInformation -Encoding UTF8 }
  else { ($Header -join ',') | Set-Content -LiteralPath $Path -Encoding UTF8 }
  Write-Host ("    {0}: {1:N0} rows" -f (Split-Path $Path -Leaf), $arr.Count)
}

#endregion

# Dot-sourcing the file (to unit-test the functions above) must not run the export.
if ($MyInvocation.InvocationName -eq '.') { return }

$ep = $Script:Endpoints['commercial']
$warnings = New-Object System.Collections.Generic.List[string]
$started = Get-Date
$stamp = $started.ToString('yyyyMMdd-HHmmss')
$out = Join-Path $OutputRoot "ppm-pbi-export-$stamp"
New-Item -ItemType Directory -Force -Path $out | Out-Null
Write-Host "Platform Manager Power BI export (READ-ONLY) -> $out" -ForegroundColor Cyan
Write-Host "Activity window: $ActivityDays day(s)." -ForegroundColor Cyan

if (-not (Get-Command Get-AzAccessToken -ErrorAction SilentlyContinue)) {
  throw 'The Az.Accounts module is not available. Run this in Azure Cloud Shell (PowerShell), or on a PC after: Install-Module Az.Accounts -Scope CurrentUser'
}

# ---- Power BI token (also proves the signed-in user can reach the admin API) ----
$inCloudShell = [bool]($env:ACC_CLOUD -or $env:AZUREPS_HOST_ENVIRONMENT -like 'cloud-shell*')
if (-not $inCloudShell -and -not (Get-AzContext)) {
  Write-Host 'Signing in to Azure in your browser (this gives the Power BI token)...' -ForegroundColor Cyan
  if ($TenantId) { Connect-AzAccount -TenantId $TenantId | Out-Null } else { Connect-AzAccount | Out-Null }
}
$azCtx = Get-AzContext
if ($azCtx) { Write-Host ("Signed in as {0} (tenant {1})" -f $azCtx.Account.Id, $azCtx.Tenant.Id) -ForegroundColor Cyan }
$pbiToken = Get-PlainToken -ResourceUrl $ep.PbiResource
Write-Host "Power BI token: $(Get-TokenSummary $pbiToken)" -ForegroundColor DarkGray

# Graph sign-in comes first, while you are at the keyboard: the device code expires after about 2 minutes.
$graphReady = $false
if (-not $SkipUsers) {
  Write-Host "`nMicrosoft Graph sign-in (users and licences). Open the address shown and enter the code within 2 minutes." -ForegroundColor Cyan
  try {
    Import-Module Microsoft.Graph.Users, Microsoft.Graph.Identity.DirectoryManagement -ErrorAction Stop
    $mgArgs = @{ Scopes = 'User.Read.All', 'Organization.Read.All', 'AuditLog.Read.All'; Environment = $ep.GraphEnv; NoWelcome = $true }
    if ($inCloudShell) { $mgArgs.UseDeviceAuthentication = $true }
    if ($TenantId) { $mgArgs.TenantId = $TenantId }
    Connect-MgGraph @mgArgs | Out-Null
    $graphReady = $true
  } catch {
    $warnings.Add("Microsoft Graph sign-in failed ($($_.Exception.Message)). users.csv was not created; re-run to try again.")
    Write-Host "    FAILED: $($_.Exception.Message)" -ForegroundColor Red
  }
}

# ---- 1. Capacities ----
Write-Host "`n[1/5] Capacities" -ForegroundColor Green
try { $caps = @((Invoke-ReadOnlyApi -Uri "$($ep.PowerBI)/v1.0/myorg/admin/capacities" -Token $pbiToken).value) }
catch { throw "The Power BI admin API refused the request ($($_.Exception.Message)). Sign in with an account that holds the Fabric Administrator (or Power BI Administrator / Global Administrator) role, in the tenant shown above." }
Write-Csv (ConvertTo-CapacityRows $caps) (Join-Path $out 'pbi-capacities.csv') @('Id', 'Name', 'Sku', 'Region', 'State', 'AdminCount', 'Admins')
$premium = @($caps | Where-Object { $_.sku -match '^P[1-5]$' })
Write-Host ("    Premium (P) capacities: {0}; Fabric (F): {1}" -f $premium.Count, @($caps | Where-Object { $_.sku -match '^F\d+$' }).Count)
if ($premium.Count -eq 0) { $warnings.Add('No Premium P-SKU capacity was found in this tenant.') }
if ($caps.Count -eq 0) { $warnings.Add('The admin capacities API returned nothing. If you expected capacities, the signed-in account may lack the Fabric Administrator role, or the token was refused; see the Power BI token line at the top.') }

# ---- 2. Workspaces ----
Write-Host "`n[2/5] Workspaces (with datasets, for gateway and large-model flags)" -ForegroundColor Green
$groups = New-Object System.Collections.Generic.List[object]
$base = "$($ep.PowerBI)/v1.0/myorg/admin/groups"
$filter = '&$filter=isOnDedicatedCapacity eq true'
$page = 1000; $skip = 0
while ($true) {
  $uri = "$base`?`$top=$page&`$skip=$skip&`$expand=datasets$filter"
  try { $resp = Invoke-ReadOnlyApi -Uri $uri -Token $pbiToken }
  catch {
    if ($filter) { Write-Host '    server-side filter not accepted; reading all workspaces and filtering here' -ForegroundColor DarkYellow; $filter = ''; $groups.Clear(); $skip = 0; continue }
    throw
  }
  $batch = @($resp.value)
  foreach ($g in $batch) { if ($g.isOnDedicatedCapacity) { $groups.Add($g) } }
  Write-Host ("    read {0:N0} workspaces so far" -f ($skip + $batch.Count))
  if ($batch.Count -lt $page) { break }
  $skip += $page
}

# Fabric items (best effort).
$fabricWs = @{}; $fabricKnown = $false
if (-not $SkipFabricItems) {
  if (-not $ep.Fabric) { $warnings.Add("Fabric items were not checked: no Fabric admin endpoint is configured.") }
  else {
    try {
      $fToken = Get-PlainToken -ResourceUrl $ep.Fabric
      $uri = "$($ep.Fabric)/v1/admin/items"; $n = 0
      while ($uri) {
        $r = Invoke-ReadOnlyApi -Uri $uri -Token $fToken
        foreach ($it in @($r.itemEntities) + @($r.value) | Where-Object { $_ }) {
          $n++
          if ($Script:PowerBiItemTypes -notcontains [string]$it.type -and $it.workspaceId) { $fabricWs[([string]$it.workspaceId).ToLower()] = 1 }
        }
        $uri = if ($r.continuationUri) { $r.continuationUri } elseif ($r.continuationToken) { "$($ep.Fabric)/v1/admin/items?continuationToken=$([uri]::EscapeDataString($r.continuationToken))" } else { $null }
      }
      $fabricKnown = $true
      Write-Host ("    Fabric admin API: {0:N0} items scanned; {1:N0} workspaces contain Fabric items" -f $n, $fabricWs.Count)
    } catch {
      $warnings.Add("Fabric items could not be listed ($($_.Exception.Message)). 'Has Fabric Items' is blank; check the Fabric admin portal for lakehouses and warehouses before migrating.")
      Write-Host "    Fabric items API unavailable: $($_.Exception.Message)" -ForegroundColor DarkYellow
    }
  }
}
Write-Csv (ConvertTo-WorkspaceRows $groups $caps $fabricWs $fabricKnown) (Join-Path $out 'pbi-workspaces.csv') @('Workspace', 'Id', 'Type', 'State', 'Capacity', 'Region', 'Has Fabric Items', 'Large Model', 'Gateway')

# ---- 3. Power BI activity ----
$activityFrom = $null; $activityTo = $null
if ($SkipActivity) {
  Write-Host "`n[3/5] Activity: skipped" -ForegroundColor Yellow
  $warnings.Add('Activity was skipped, so real viewers and creators are not in this export.')
  Write-Csv @() (Join-Path $out 'pbi-activity.csv') @('User', 'Capacity', 'Views', 'Creates', 'ActiveDays', 'LastActivity')
  Write-Csv @() (Join-Path $out 'pbi-workspace-activity.csv') @('Workspace', 'WorkspaceId', 'Capacity', 'Events', 'Views', 'Users', 'LastActivity')
} else {
  Write-Host "`n[3/5] Power BI activity, one UTC day at a time (this is the slow step)" -ForegroundColor Green
  $acc = $null
  $today = (Get-Date).ToUniversalTime().Date
  $failedDays = 0; $consecutive = 0
  for ($d = $ActivityDays; $d -ge 1; $d--) {
    $day = $today.AddDays(-$d)
    if (-not $activityFrom) { $activityFrom = $day.ToString('yyyy-MM-dd') }
    $activityTo = $day.ToString('yyyy-MM-dd')
    $s = $day.ToString("yyyy-MM-dd'T'00:00:00.000'Z'"); $e = $day.ToString("yyyy-MM-dd'T'23:59:59.999'Z'")
    $uri = "$($ep.PowerBI)/v1.0/myorg/admin/activityevents?startDateTime='$s'&endDateTime='$e'"
    $events = New-Object System.Collections.Generic.List[object]
    try {
      while ($uri) {
        $r = Invoke-ReadOnlyApi -Uri $uri -Token $pbiToken
        foreach ($ev in @($r.activityEventEntities)) { if ($ev) { $events.Add($ev) } }
        $uri = if ($r.continuationUri -and -not $r.lastResultSet) { $r.continuationUri } else { $null }
      }
      $acc = Merge-ActivitySummaries $acc (ConvertTo-ActivitySummaries $events $Script:ViewActivities $Script:CreateActivities)
      Write-Host ("    {0}: {1:N0} events" -f $day.ToString('yyyy-MM-dd'), $events.Count)
      $consecutive = 0
    } catch {
      $failedDays++; $consecutive++
      Write-Host ("    {0}: FAILED ({1})" -f $day.ToString('yyyy-MM-dd'), $_.Exception.Message) -ForegroundColor Red
      if ($consecutive -ge 3) { $warnings.Add("Activity export stopped after 3 failed days in a row (last: $($_.Exception.Message)). Power BI token: $(Get-TokenSummary $pbiToken). Results cover fewer days than requested."); break }
    }
  }
  if ($failedDays -gt 0) { $warnings.Add("$failedDays activity day(s) could not be read; counts for those days are missing.") }
  if (-not $acc) { $acc = [pscustomobject]@{ UserRows = @(); WorkspaceRows = @() } }
  Write-Csv $acc.UserRows (Join-Path $out 'pbi-activity.csv') @('User', 'Capacity', 'Views', 'Creates', 'ActiveDays', 'LastActivity')
  Write-Csv $acc.WorkspaceRows (Join-Path $out 'pbi-workspace-activity.csv') @('Workspace', 'WorkspaceId', 'Capacity', 'Events', 'Views', 'Users', 'LastActivity')
}

# ---- 4. Users and licences (Microsoft Graph) ----
if ($SkipUsers) {
  Write-Host "`n[4/5] Users and licences: skipped" -ForegroundColor Yellow
  $warnings.Add('Users and licences were skipped, so licence holdings are not in this export.')
} elseif (-not $graphReady) {
  Write-Host "`n[4/5] Users and licences: skipped (Graph sign-in did not complete)" -ForegroundColor Yellow
} else {
  Write-Host "`n[4/5] Users and licences (Microsoft Graph)" -ForegroundColor Green
  try {
    $skus = @(Get-MgSubscribedSku -All)
    $skuPart = @{}; foreach ($s in $skus) { $skuPart[[string]$s.SkuId] = $s.SkuPartNumber }
    Write-Csv ($skus | Where-Object { $_.AppliesTo -eq 'User' -and (($_.PrepaidUnits.Enabled) -gt 0 -or $_.ConsumedUnits -gt 0) } | ForEach-Object {
        [pscustomobject][ordered]@{ SkuPartNumber = $_.SkuPartNumber; Purchased = $_.PrepaidUnits.Enabled; Assigned = $_.ConsumedUnits } }) (Join-Path $out 'skus.csv') @('SkuPartNumber', 'Purchased', 'Assigned')
    $props = 'Id,UserPrincipalName,DisplayName,Department,JobTitle,AccountEnabled,UserType,AssignedLicenses'
    try { $users = @(Get-MgUser -All -Property "$props,SignInActivity" -PageSize 120) }
    catch { $warnings.Add('Last sign-in dates were not available (needs Entra ID P1 and the AuditLog.Read.All permission). Inactive accounts cannot be assessed.'); Write-Host '    sign-in activity unavailable; reading users without it' -ForegroundColor DarkYellow; $users = @(Get-MgUser -All -Property $props -PageSize 999) }
    Write-Csv (ConvertTo-UserRows $users $skuPart) (Join-Path $out 'users.csv') @('UserPrincipalName', 'DisplayName', 'Department', 'JobTitle', 'AccountEnabled', 'UserType', 'LastSignIn', 'Licenses')
  } catch {
    $warnings.Add("Users and licences could not be read ($($_.Exception.Message)). The export continues without users.csv.")
    Write-Host "    FAILED: $($_.Exception.Message)" -ForegroundColor Red
  }
}

# ---- 5. Info + zip ----
Write-Host "`n[5/5] Packaging" -ForegroundColor Green
$info = [ordered]@{
  generatedAt = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'); cloud = 'commercial'
  activityDays = if ($SkipActivity) { 0 } else { $ActivityDays }; activityFrom = $activityFrom; activityTo = $activityTo
  readOnly = $true; scriptVersion = '1.0'; warnings = @($warnings)
}
($info | ConvertTo-Json -Depth 4) | Set-Content -LiteralPath (Join-Path $out 'export-info.json') -Encoding UTF8
$zip = "$out.zip"
Compress-Archive -Path (Join-Path $out '*') -DestinationPath $zip -Force

Write-Host ''
Write-Host "Done in $([int]((Get-Date) - $started).TotalMinutes) min. Download this file (Cloud Shell: Manage files > Download):" -ForegroundColor Green
Write-Host "  $zip"
foreach ($w in $warnings) { Write-Host "  note: $w" -ForegroundColor Yellow }
Write-Host 'It contains user identities. After downloading, delete it:  Remove-Item -Recurse -Force' $out, $zip -ForegroundColor Yellow
