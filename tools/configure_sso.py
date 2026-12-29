#!/usr/bin/env python3
"""Sets up Microsoft Entra single sign-on for Platform Manager on the app registration it already uses. Commercial cloud, Python stdlib only.

    python tools/configure_sso.py --public-url https://platform.example.com:8780            # shows what would change
    python tools/configure_sso.py --public-url https://platform.example.com:8780 --apply    # makes the changes

What it does, and nothing else:
  1. adds <public-url>/auth/callback as a Web redirect address on the app registration (existing ones are kept);
  2. defines three app roles on it, Admin, Contracts and User, unless they exist already (existing roles are kept);
  3. with --admin-group / --contracts-group / --user-group (a group name or object id, repeatable), assigns that group to the role
     (assigning groups to an application needs Microsoft Entra ID P1 or P2);
  4. with --require-assignment, turns on "Assignment required" so only people with a role can get past the Microsoft sign-in at all.
It never reads or changes the client secret, and prints the "sso" section to paste into config/powerplatform.json.

Sign in with a device code as an administrator who may edit app registrations (Application Administrator or Cloud Application Administrator).
"""
import argparse
import json
import os
import sys
import urllib.parse
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ppm_http import GUID_RE, ApiError, get_json, http, post_json  # noqa: E402
from provision_entra_app import GRAPH, device_login, say  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROLES = [("Admin", "admin", "Full read access to every page and data source, and every action the configuration allows."),
         ("Contracts", "contracts", "The renewal and contracts area, the AI Builder and the personal overview."),
         ("User", "user", "The AI Builder and the personal overview.")]
BASE_SCOPE = "https://graph.microsoft.com/Application.ReadWrite.All https://graph.microsoft.com/AppRoleAssignment.ReadWrite.All"


def redirect_for(public_url):
    u = urllib.parse.urlsplit(public_url.strip())
    if u.scheme not in ("https", "http") or not u.hostname or u.path not in ("", "/") or u.query or u.fragment:
        raise SystemExit('--public-url must be the address people open, such as "https://platform.example.com:8780" (no path).')
    if u.scheme == "http" and u.hostname not in ("localhost", "127.0.0.1"):
        raise SystemExit("Microsoft Entra only accepts http redirect addresses for localhost. Serve the site over https and use an https address.")
    return public_url.strip().rstrip("/") + "/auth/callback"


def plan_redirects(existing, wanted):
    """(full list, True when it changes). Existing addresses are kept; the wanted one is added once, compared without case."""
    have = list(existing or [])
    if wanted.lower() in (u.lower() for u in have):
        return have, False
    return have + [wanted], True


def plan_roles(existing):
    """(full list, names added). Existing app roles are kept untouched, and a role that exists is not made a second time."""
    roles = [dict(r) for r in (existing or [])]
    have = {r.get("value") for r in roles}
    added = []
    for value, _key, text in ROLES:
        if value not in have:
            roles.append({"id": str(uuid.uuid4()), "value": value, "displayName": value, "description": text, "isEnabled": True, "allowedMemberTypes": ["User"]})
            added.append(value)
    return roles, added


def find_group(token, ref):
    if GUID_RE.match(ref):
        return get_json(f"{GRAPH}/groups/{ref}?$select=id,displayName", token)
    q = urllib.parse.quote(f"displayName eq '{ref.replace(chr(39), chr(39) * 2)}'")
    found = get_json(f"{GRAPH}/groups?$filter={q}&$select=id,displayName", token).get("value", [])
    if len(found) != 1:
        raise SystemExit(f"Group '{ref}': {'no group' if not found else 'more than one group'} has that name. Use its object id instead.")
    return found[0]


def snippet(public_url, assigned):
    groups = {key: [g["id"] for g in assigned.get(key, [])] for _v, key, _t in ROLES}
    return json.dumps({"sso": {"enabled": True, "publicUrl": public_url.rstrip("/"), "defaultRole": "user",
                               "roles": {key: {"appRole": value, "users": [], "groups": groups[key]} for value, key, _t in ROLES}}}, indent=2)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--public-url", required=True, help="the address people open, e.g. https://platform.example.com:8780")
    ap.add_argument("--tenant", help="tenant id (default: tenant.tenantId in config/powerplatform.json)")
    ap.add_argument("--client-id", help="application (client) id (default: tenant.clientId in config/powerplatform.json)")
    ap.add_argument("--admin-group", action="append", default=[], help="group name or object id to give the Admin role")
    ap.add_argument("--contracts-group", action="append", default=[], help="group name or object id to give the Contracts role")
    ap.add_argument("--user-group", action="append", default=[], help="group name or object id to give the User role")
    ap.add_argument("--require-assignment", action="store_true", help='turn on "Assignment required" for the enterprise application')
    ap.add_argument("--apply", action="store_true", help="make the changes (without it nothing is written)")
    a = ap.parse_args()

    cfg = {}
    try:
        with open(os.path.join(ROOT, "config", "powerplatform.json"), encoding="utf-8-sig") as f:
            cfg = (json.load(f).get("tenant") or {})
    except (OSError, ValueError):
        pass
    tenant, client = a.tenant or cfg.get("tenantId", ""), a.client_id or cfg.get("clientId", "")
    if not GUID_RE.match(tenant) or not GUID_RE.match(client):
        raise SystemExit("Pass --tenant and --client-id (GUIDs), or fill in the tenant section of config/powerplatform.json.")
    redirect = redirect_for(a.public_url)
    wants_groups = any((a.admin_group, a.contracts_group, a.user_group))
    needs_lookup = any(not GUID_RE.match(g) for g in a.admin_group + a.contracts_group + a.user_group)

    token = device_login(tenant, BASE_SCOPE + (" https://graph.microsoft.com/Group.Read.All" if needs_lookup else ""))
    apps = get_json(f"{GRAPH}/applications?$filter=appId eq '{client}'&$select=id,displayName,web,appRoles", token).get("value", [])
    if not apps:
        raise SystemExit(f"No app registration with id {client} in this tenant.")
    app = apps[0]
    sps = get_json(f"{GRAPH}/servicePrincipals?$filter=appId eq '{client}'&$select=id,appRoleAssignmentRequired,appRoles", token).get("value", [])
    if not sps:
        raise SystemExit("The app has no enterprise application (service principal) in this tenant.")
    sp = sps[0]
    say(f"App registration: {app['displayName']} ({client})")

    redirects, redirect_changes = plan_redirects((app.get("web") or {}).get("redirectUris"), redirect)
    roles, added = plan_roles(app.get("appRoles"))
    say(f"  redirect address {redirect}: " + ("will be added" if redirect_changes else "already there"))
    say(f"  app roles: " + (f"will add {', '.join(added)}" if added else "Admin, Contracts and User already exist"))
    say(f"  assignment required: " + ("will be turned on" if a.require_assignment and not sp.get("appRoleAssignmentRequired") else "unchanged"))
    if not a.apply:
        say("\nNothing was written. Run again with --apply to make these changes.")
    else:
        if redirect_changes:
            http("PATCH", f"{GRAPH}/applications/{app['id']}", token, data={"web": {"redirectUris": redirects}})
        if added:
            http("PATCH", f"{GRAPH}/applications/{app['id']}", token, data={"appRoles": roles})
        if a.require_assignment and not sp.get("appRoleAssignmentRequired"):
            http("PATCH", f"{GRAPH}/servicePrincipals/{sp['id']}", token, data={"appRoleAssignmentRequired": True})

    assigned = {}
    if wants_groups:
        sp_roles = {r["value"]: r["id"] for r in get_json(f"{GRAPH}/servicePrincipals/{sp['id']}?$select=appRoles", token).get("appRoles", []) if r.get("value")}
        for value, key, _t in ROLES:
            for ref in {"admin": a.admin_group, "contracts": a.contracts_group, "user": a.user_group}[key]:
                group = find_group(token, ref)
                assigned.setdefault(key, []).append(group)
                if not a.apply:
                    say(f"  group {group['displayName']} would get the {value} role")
                elif value not in sp_roles:
                    say(f"  group {group['displayName']}: the {value} role is not on the enterprise application yet, so it cannot be assigned; run again in a minute.")
                else:
                    try:
                        post_json(f"{GRAPH}/servicePrincipals/{sp['id']}/appRoleAssignedTo", token, {"principalId": group["id"], "resourceId": sp["id"], "appRoleId": sp_roles[value]})
                        say(f"  group {group['displayName']} now has the {value} role")
                    except ApiError as e:
                        say(f"  group {group['displayName']}: {e} (already assigned, or this tenant has no Entra ID P1/P2)")

    say("\nAdd this to config/powerplatform.json (keep your own address under admin.users so you cannot lock yourself out), then restart the service:\n")
    say(snippet(a.public_url, assigned))
    say('\nAlso add a "tls" section with certFile and keyFile (PEM), or put an HTTPS reverse proxy in front: Entra only accepts https redirect addresses.')


if __name__ == "__main__":
    main()
