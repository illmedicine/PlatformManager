"""Generates reviewable PowerShell remediation scripts. This app never executes them.

Items are chosen server-side from collected data (the client only picks the action, environments and new owner), identifiers
are validated before inclusion, and the data is embedded as single-line ASCII JSON in a literal here-string.
"""
import json
import re
from datetime import datetime, timezone

GUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
ENV_ID = re.compile(r"^[A-Za-z0-9-]{1,100}$")
ITEM_ID = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
CONNECTOR = re.compile(r"^[a-z0-9_]{1,100}$")
MAX_ITEMS = 2000
KINDS = {
    "orphaned-flows": {"label": "Add a new owner to flows whose owner is disabled or missing", "needsOwner": True},
    "orphaned-apps": {"label": "Reassign apps whose owner is disabled or missing", "needsOwner": True},
    "stale-connections": {"label": "Delete stale connections (sign-in expired after 90+ days of inactivity)", "needsOwner": False},
}


def select(platform, kind, env_ids=None):
    envs = set(env_ids or [])
    ok_env = (lambda e: e in envs) if envs else (lambda e: True)
    if kind == "orphaned-flows":
        return [{"id": f["id"], "env": f["env"], "name": f["name"], "envName": f["envName"], "info": f"owner {f['ownerState']}"}
                for f in platform["flows"] if f["ownerState"] in ("disabled", "missing") and ok_env(f["env"])]
    if kind == "orphaned-apps":
        return [{"id": a["id"], "env": a["env"], "name": a["name"], "envName": a["envName"], "info": f"owner {a['ownerState']}"}
                for a in platform["apps"] if a["ownerState"] in ("disabled", "missing") and ok_env(a["env"])]
    if kind == "stale-connections":
        return [{"id": c["id"], "env": c["env"], "name": c["connector"], "envName": c["envName"], "connector": c["connector"], "info": c["createdBy"]}
                for c in platform["connections"] if c.get("errorKind") == "inactive-token" and ok_env(c["env"])]
    raise ValueError("unknown kind")


def summary(platform):
    out = {}
    for kind, meta in KINDS.items():
        items = select(platform, kind)
        by_env = {}
        for i in items:
            by_env[i["envName"]] = by_env.get(i["envName"], 0) + 1
        out[kind] = {"label": meta["label"], "needsOwner": meta["needsOwner"], "count": len(items),
                     "byEnvironment": sorted(({"env": k, "count": v} for k, v in by_env.items()), key=lambda z: -z["count"])[:15]}
    return out


def _valid(kind, i):
    if not (ENV_ID.match(i["env"] or "") and ITEM_ID.match(i["id"] or "")):
        return False
    return bool(CONNECTOR.match(i.get("connector", ""))) if kind == "stale-connections" else True


_ACTIONS = {
    "orphaned-flows": ("Add the new owner as an editor",
                       "Set-AdminFlowOwnerRole -EnvironmentName $i.env -FlowName $i.id -RoleName CanEdit -PrincipalType User -PrincipalObjectId $NewOwnerObjectId"),
    "orphaned-apps": ("Set the new owner",
                      "Set-AdminPowerAppOwner -AppName $i.id -EnvironmentName $i.env -AppOwner $NewOwnerObjectId"),
    "stale-connections": ("Delete the connection",
                          "Remove-AdminPowerAppConnection -ConnectionName $i.id -ConnectorName $i.connector -EnvironmentName $i.env"),
}


def build(platform, kind, env_ids=None, new_owner=None):
    if kind not in KINDS:
        raise ValueError("unknown action")
    if KINDS[kind]["needsOwner"] and not GUID.match(new_owner or ""):
        raise ValueError("Choose the new owner (a valid Entra object ID).")
    picked = select(platform, kind, env_ids)
    items = [i for i in picked if _valid(kind, i)]
    skipped = len(picked) - len(items)
    if len(items) > MAX_ITEMS:
        raise ValueError(f"{len(items)} items selected; narrow the environment filter to {MAX_ITEMS} or fewer.")
    if not items:
        raise ValueError("Nothing matches.")
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    action, command = _ACTIONS[kind]
    data = json.dumps([{k: v for k, v in i.items() if k != "info"} for i in items], separators=(",", ":"), ensure_ascii=True)
    owner_line = f"[ValidatePattern('^[0-9a-fA-F]{{8}}-([0-9a-fA-F]{{4}}-){{3}}[0-9a-fA-F]{{12}}$')][string]$NewOwnerObjectId = '{new_owner}',\n    " if KINDS[kind]["needsOwner"] else ""
    script = f"""<#
.SYNOPSIS
  PowerPlatform Manager remediation: {KINDS[kind]['label']}.
.DESCRIPTION
  Generated {now.strftime('%Y-%m-%d %H:%M UTC')} for {len(items)} item(s){f' ({skipped} skipped: unusual identifiers)' if skipped else ''}.
  REVIEW THE ITEM LIST BELOW. Nothing runs until you run this file.
    1. Preview:  .\\{kind}-{stamp}.ps1 -WhatIf
    2. Run:      .\\{kind}-{stamp}.ps1            (prompts for each item; add -Confirm:$false to skip prompts after review)
  Requires Microsoft.PowerApps.Administration.PowerShell and a Power Platform administrator sign-in.
  A CSV log of every item and result is written to -LogPath.
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param(
    {owner_line}[string]$LogPath = (Join-Path $env:TEMP 'ppm-{kind}-{stamp}.csv')
)
$ErrorActionPreference = 'Stop'

$items = @'
{data}
'@ | ConvertFrom-Json

if (-not (Get-Module -ListAvailable Microsoft.PowerApps.Administration.PowerShell)) {{
    throw 'Install-Module Microsoft.PowerApps.Administration.PowerShell -Scope CurrentUser'
}}
Add-PowerAppsAccount -Endpoint prod | Out-Null

$log = New-Object System.Collections.Generic.List[object]
foreach ($i in $items) {{
    $label = '{{0}} [{{1}}]' -f $i.name, $i.envName
    if ($PSCmdlet.ShouldProcess($label, '{action}')) {{
        try {{
            {command} | Out-Null
            $log.Add([pscustomobject]@{{ Item = $label; Id = $i.id; Environment = $i.env; Result = 'OK'; Error = '' }})
        }} catch {{
            Write-Warning ('{{0}}: {{1}}' -f $label, $_.Exception.Message)
            $log.Add([pscustomobject]@{{ Item = $label; Id = $i.id; Environment = $i.env; Result = 'FAILED'; Error = $_.Exception.Message }})
        }}
    }} else {{
        $log.Add([pscustomobject]@{{ Item = $label; Id = $i.id; Environment = $i.env; Result = 'WhatIf/Skipped'; Error = '' }})
    }}
}}
$log | Export-Csv -Path $LogPath -NoTypeInformation
$log | Group-Object Result | ForEach-Object {{ '{{0}}: {{1}}' -f $_.Name, $_.Count }}
Write-Host "Log: $LogPath"
"""
    return {"filename": f"{kind}-{stamp}.ps1", "script": script, "count": len(items), "skipped": skipped,
            "preview": items[:100]}
