#!/usr/bin/env python3
"""Creates a separate Entra app registration just for the Microsoft code sign-in (device code flow), so people Windows refuses can sign in.

The device code flow is a public-client flow: Entra refuses it (AADSTS7000218) for an app that is only a confidential client with a secret, such as the main Platform Manager app.
Instead of weakening that app, this makes a second one that can do nothing except sign a person in: no secret, no API permissions, single tenant.

    python tools/provision_signin_app.py --tenant <tenant-guid>                 # shows what it would do
    python tools/provision_signin_app.py --tenant <tenant-guid> --apply --write-config

Sign in with a device code as an admin who can create app registrations (Application Administrator or Cloud Application Administrator).
"""
import argparse
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ppm_http import ApiError, GUID_RE, get_json, post_json  # noqa: E402
from provision_entra_app import GRAPH, ROOT, device_login, say  # noqa: E402

NAME = "Platform Manager sign-in"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cfg_path = os.path.join(ROOT, "config", "powerplatform.json")
    ap.add_argument("--tenant", help="tenant id (default: tenant.tenantId in config/powerplatform.json)")
    ap.add_argument("--apply", action="store_true", help="create the app (without it nothing is written)")
    ap.add_argument("--write-config", action="store_true", help='also set sso.codeClientId in config/powerplatform.json (a backup is kept)')
    a = ap.parse_args()
    cfg = {}
    if os.path.exists(cfg_path):
        with open(cfg_path, encoding="utf-8-sig") as fh:
            cfg = json.load(fh)
    tenant = a.tenant or (cfg.get("tenant") or {}).get("tenantId", "")
    if not GUID_RE.match(tenant or ""):
        raise SystemExit("Give --tenant as a GUID (or set tenant.tenantId in config/powerplatform.json).")

    token = device_login(tenant)
    found = get_json(f"{GRAPH}/applications?$filter=displayName eq '{NAME}'&$select=id,appId,isFallbackPublicClient", token).get("value", [])
    if found:
        app = found[0]
        say(f"{NAME} already exists: {app['appId']} (public client flows: {app.get('isFallbackPublicClient')}).")
    else:
        say(f"Would create the app registration '{NAME}': this tenant only, public client, no secret, no API permissions.")
        if not a.apply:
            say("\nNothing was written. Run again with --apply to create it.")
            return
        app = post_json(f"{GRAPH}/applications", token, {"displayName": NAME, "signInAudience": "AzureADMyOrg", "isFallbackPublicClient": True})
        say(f"Created the app registration: {app['appId']}")
    sps = get_json(f"{GRAPH}/servicePrincipals?$filter=appId eq '{app['appId']}'&$select=id", token).get("value", [])
    if not sps and a.apply:
        for attempt in range(6):  # a new app can take a few seconds to replicate
            try:
                post_json(f"{GRAPH}/servicePrincipals", token, {"appId": app["appId"]})
                say("Created its enterprise application, so people in this tenant can sign in to it.")
                break
            except ApiError as e:
                if attempt == 5 or e.status not in (400, 404):
                    raise
                time.sleep(3)
    if not a.apply:
        say("\nNothing was written. Run again with --apply to create the enterprise application.")
        return
    say(f'\nAdd this to the "sso" section of config/powerplatform.json, then restart Platform Manager:\n    "codeClientId": "{app["appId"]}"')
    if a.write_config:
        shutil.copy2(cfg_path, cfg_path + ".bak-codeclient")
        cfg.setdefault("sso", {})["codeClientId"] = app["appId"]
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        say("Wrote it to config/powerplatform.json (the old file is kept as powerplatform.json.bak-codeclient). Restart Platform Manager.")


if __name__ == "__main__":
    main()
