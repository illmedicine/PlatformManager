#!/usr/bin/env python3
"""Creates the PowerPlatform Manager Entra app registration and grants read-only API permissions (commercial cloud).

Python equivalent of scripts/Initialize-EntraApp.ps1 that needs no PowerShell modules (those load slowly and prompt
for publisher trust when installed on a network share). Sign in with a device code as an admin who can create app
registrations and grant consent.

    python tools/provision_entra_app.py --tenant <tenant-guid> [--secret-months 6]

The secret is never printed or placed on a command line: it is DPAPI-encrypted for the current Windows user.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ppm_http import ApiError, GUID_RE, LOGIN, get_json, http, post_json  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_CLI_CLIENT = "14d82eec-204b-4c2f-b7e8-296a70dab67e"  # Microsoft Graph Command Line Tools (public client)
RESOURCES = [
    ("Microsoft Graph", "00000003-0000-0000-c000-000000000000",
     ["User.Read.All", "Organization.Read.All", "AuditLog.Read.All", "Directory.Read.All", "Reports.Read.All"]),
    ("Power BI Service", "00000009-0000-0000-c000-000000000000", ["Tenant.Read.All"]),
    ("Office 365 Management APIs", "c5393580-f805-4401-95e8-94b4e7d6aaf0", ["ActivityFeed.Read"]),
]


def say(msg):
    print(msg, flush=True)


def device_login(tenant, scope=None):
    import urllib.parse
    scope = scope or "https://graph.microsoft.com/Application.ReadWrite.All https://graph.microsoft.com/AppRoleAssignment.ReadWrite.All"
    form = lambda d: urllib.parse.urlencode(d)  # noqa: E731
    hdr = {"Content-Type": "application/x-www-form-urlencoded"}
    _, body, _ = http("POST", f"{LOGIN}/{tenant}/oauth2/v2.0/devicecode", data=form({"client_id": GRAPH_CLI_CLIENT, "scope": scope}), headers=hdr)
    dc = json.loads(body)
    say(f"\nOpen {dc['verification_uri']} and enter code:  {dc['user_code']}\n")
    deadline, interval = time.time() + int(dc["expires_in"]), int(dc.get("interval", 5))
    while time.time() < deadline:
        time.sleep(interval)
        try:
            _, body, _ = http("POST", f"{LOGIN}/{tenant}/oauth2/v2.0/token", headers=hdr, data=form({
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code", "client_id": GRAPH_CLI_CLIENT, "device_code": dc["device_code"]}))
            return json.loads(body)["access_token"]
        except ApiError as e:
            if "authorization_pending" in str(e):
                continue
            if "slow_down" in str(e):
                interval += 5
                continue
            raise
    raise SystemExit("Sign-in code expired.")


def save_secret_file(secret):
    """Linux and macOS: no DPAPI, so keep the secret in a file only this user can read, as an environment file to load before starting the server."""
    d = os.path.join(os.path.expanduser("~"), ".config", "PowerPlatformManager")
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, "ppm.env")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"PPM_CLIENT_SECRET='{secret}'\n")
    return path


def save_secret_dpapi(secret):
    if os.name != "nt":
        return save_secret_file(secret)
    d = os.path.join(os.environ["LOCALAPPDATA"], "PowerPlatformManager")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "client-secret.dat")
    ps = ("$s=[Console]::In.ReadLine(); ConvertTo-SecureString $s -AsPlainText -Force | ConvertFrom-SecureString | "
          f"Set-Content -Path '{path}'")
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], input=secret + "\n", text=True, check=True)
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--name", default="PowerPlatform Manager")
    ap.add_argument("--secret-months", type=int, default=6)
    a = ap.parse_args()
    if not GUID_RE.match(a.tenant):
        raise SystemExit("--tenant must be a GUID")

    tok = device_login(a.tenant)
    access, grants = [], []
    for name, app_id, roles in RESOURCES:
        sps = get_json(f"{GRAPH}/servicePrincipals?$filter=appId eq '{app_id}'&$select=id,appRoles", tok).get("value", [])
        if not sps:
            say(f"WARNING: {name} not found in this tenant; skipped.")
            continue
        by_name = {r["value"]: r["id"] for r in sps[0]["appRoles"] if "Application" in r.get("allowedMemberTypes", [])}
        ids = []
        for r in roles:
            if r in by_name:
                ids.append(by_name[r])
            else:
                say(f"WARNING: role {r} not found on {name}.")
        access.append({"resourceAppId": app_id, "resourceAccess": [{"id": i, "type": "Role"} for i in ids]})
        grants.append((name, sps[0]["id"], ids))

    app = post_json(f"{GRAPH}/applications", tok, {"displayName": a.name, "signInAudience": "AzureADMyOrg", "requiredResourceAccess": access})
    say(f"Created app registration {a.name}: {app['appId']}")
    sp = post_json(f"{GRAPH}/servicePrincipals", tok, {"appId": app["appId"]})
    for name, res_id, ids in grants:
        for i in ids:
            for attempt in range(6):  # new service principals can take a few seconds to replicate
                try:
                    post_json(f"{GRAPH}/servicePrincipals/{sp['id']}/appRoleAssignments", tok,
                              {"principalId": sp["id"], "resourceId": res_id, "appRoleId": i})
                    break
                except ApiError as e:
                    if attempt == 5 or e.status not in (400, 404):
                        raise
                    time.sleep(3)
        say(f"Granted {len(ids)} permission(s) on {name}")

    end = (datetime.now(timezone.utc) + timedelta(days=30 * a.secret_months)).strftime("%Y-%m-%dT%H:%M:%SZ")
    pw = post_json(f"{GRAPH}/applications/{app['id']}/addPassword", tok, {"passwordCredential": {"displayName": "PowerPlatform Manager", "endDateTime": end}})
    say(f"Secret saved ({'DPAPI, this Windows user only' if os.name == 'nt' else 'file readable only by you; load it with: set -a; . <file>; set +a'}): {save_secret_dpapi(pw['secretText'])}")

    cfg_path = os.path.join(ROOT, "config", "powerplatform.json")
    if not os.path.exists(cfg_path):
        with open(os.path.join(ROOT, "config", "powerplatform.example.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["tenant"]["tenantId"], cfg["tenant"]["clientId"] = a.tenant, app["appId"]
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        say(f"Wrote {cfg_path}")
    say(f"\nClient ID: {app['appId']}\nSecret expires: {end}")
    say("Next: register the app as a Power Platform management app (scripts/Register-ManagementApp.ps1).")


if __name__ == "__main__":
    main()
