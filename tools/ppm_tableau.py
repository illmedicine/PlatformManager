"""Tableau as a read-only data source for the Fabric planner: who uses it, how many workbooks and data sources there are, and how big they are.

Every call is a GET to the Tableau REST API of one server or Tableau Cloud site (https only), after one sign-in with a personal access token.
Nothing is created, changed or deleted in Tableau, and what the token may read is decided by Tableau's own permissions: a token that belongs to a
site administrator sees every user and workbook, any other token sees less, and the page says how many it saw.

Stored: counts by site role, last-login ages, workbook and data source counts, sizes, per-project totals and the largest 25 workbooks (name, project,
size, views, last update). User names are kept only in the internal dataset `_tableau_users` (never served as a module) so people can be matched to Power BI.
Field names marked "unverified" follow Tableau's documentation and are not yet checked against this server.

Config "tableau": {"server": "https://tableau.example.com", "site": "" (the site's content URL; empty = Default), "apiVersion": "3.22", "inactiveDays": 90, "staleDays": 180}.
The token comes from the environment variables PPM_TABLEAU_PAT_NAME and PPM_TABLEAU_PAT_SECRET, which the start script fills from a DPAPI-encrypted file
(scripts\\Save-TableauCredential.ps1). They are never logged, stored in the config or returned by the API.
"""
import json
import logging
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

import ppm_http
from ppm_http import ApiError

log = logging.getLogger("ppm.tableau")

HOST_RE = re.compile(r"^https://[a-z0-9][a-z0-9.\-]{1,100}(:\d{2,5})?/?$", re.I)
SITE_RE = re.compile(r"^[A-Za-z0-9_\-]{0,80}$")
VER_RE = re.compile(r"^3\.\d{1,2}$")
PAGE = 1000
CREATOR_ROLES = {"creator", "siteadministratorcreator", "serveradministrator"}
PUBLISHER_ROLES = {"explorercanpublish", "siteadministratorexplorer"}  # can publish workbooks: the nearest Power BI role is a creator
VIEWER_ROLES = {"explorer", "viewer", "readonly"}


def settings(cfg, env=os.environ.get):
    """(server, site, version, token name, token secret, config) or an ApiError saying what is missing. The secret never leaves this tuple."""
    c = (cfg or {}).get("tableau") or {}
    server = str(c.get("server") or "").strip()
    if not HOST_RE.match(server):
        raise ApiError(400, 'Set tableau.server in the config to your Tableau server or Tableau Cloud address, such as "https://tableau.example.com".')
    site, ver = str(c.get("site") or "").strip(), str(c.get("apiVersion") or "3.22").strip()
    if not SITE_RE.match(site):
        raise ApiError(400, "tableau.site must be the site's content URL (letters, digits, - and _), or empty for the Default site.")
    if not VER_RE.match(ver):
        raise ApiError(400, 'tableau.apiVersion must look like "3.22".')
    name, secret = env("PPM_TABLEAU_PAT_NAME"), env("PPM_TABLEAU_PAT_SECRET")
    if not name or not secret:
        raise ApiError(400, "No Tableau personal access token is saved for the service. Run scripts\\Save-TableauCredential.ps1 as the account that runs Platform Manager, then restart it.")
    return server.rstrip("/"), site, ver, name, secret, c


class Client:
    """REST reads for one site. `fetch(method, url, headers, body)` -> (status, body bytes); replaced in tests."""

    def __init__(self, server, version, site, fetch=None):
        self.base, self.ver, self.site = f"{server}/api/{version}", site, ""
        self.token = ""
        self.fetch = fetch or self._fetch

    @staticmethod
    def _fetch(method, url, headers, body=None):
        status, data, _ = ppm_http.http(method, url, None, data=body, headers=headers, timeout=60, retries=2)
        return status, data

    def _call(self, method, path, body=None):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["X-Tableau-Auth"] = self.token
        status, data = self.fetch(method, f"{self.base}{path}", headers, body)
        try:
            return json.loads(data) if data else {}
        except ValueError:
            raise ApiError(502, "Tableau did not answer with data. The address may be wrong, or the server may not be Tableau.") from None

    def sign_in(self, name, secret, site):
        j = self._call("POST", "/auth/signin", {"credentials": {"personalAccessTokenName": name, "personalAccessTokenSecret": secret, "site": {"contentUrl": site}}})
        cred = (j or {}).get("credentials") or {}
        self.token, self.site = str(cred.get("token") or ""), str((cred.get("site") or {}).get("id") or "")
        if not self.token or not self.site:
            raise ApiError(401, "Tableau accepted the request but returned no sign-in token.")

    def sign_out(self):
        if self.token:
            try:
                self._call("POST", "/auth/signout", None)
            except ApiError:
                pass
            self.token = ""

    def server_info(self):
        try:
            return ((self._call("GET", "/serverinfo") or {}).get("serverInfo")) or {}
        except ApiError:
            return {}

    def paged(self, path, outer, inner, params=None, cap=50000):
        out, page = [], 1
        while len(out) < cap:
            q = urllib.parse.urlencode({**(params or {}), "pageSize": PAGE, "pageNumber": page})
            j = self._call("GET", f"/sites/{self.site}{path}?{q}")
            rows = ((j.get(outer) or {}).get(inner)) or []
            out += rows if isinstance(rows, list) else [rows]
            try:
                total = int((j.get("pagination") or {}).get("totalAvailable"))
            except (TypeError, ValueError):
                total = len(out)
            if not rows or len(out) >= total:
                break
            page += 1
        return out


def _when(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _mb(v):
    try:
        return max(0.0, float(v))
    except (TypeError, ValueError):
        return 0.0


def group_of(role):
    r = str(role or "").lower()
    if r in CREATOR_ROLES:
        return "creators"
    if r in PUBLISHER_ROLES:
        return "publishers"
    if r in VIEWER_ROLES:
        return "viewers"
    return None  # unlicensed or unknown: no licence to move


def summarise(users, workbooks, views, datasources, now=None, inactive_days=90, stale_days=180):
    """Planning figures from raw Tableau REST rows. Returns (module data without server details, {lower-case user name: group}). Pure."""
    now = now or datetime.now(timezone.utc)
    cut_login, cut_stale = now - timedelta(days=inactive_days), now - timedelta(days=stale_days)
    by_role, groups, active, never, names = {}, {"creators": 0, "publishers": 0, "viewers": 0}, {"creators": 0, "publishers": 0, "viewers": 0}, 0, {}
    for u in users:
        role = str(u.get("siteRole") or "Unknown")
        by_role[role] = by_role.get(role, 0) + 1
        g = group_of(role)
        if not g:
            continue
        groups[g] += 1
        t = _when(u.get("lastLogin"))
        if t is None:
            never += 1
        elif t >= cut_login:
            active[g] += 1
            if u.get("name"):
                names[str(u["name"]).strip().lower()] = g
    seen = {}
    for v in views:
        wid = str((v.get("workbook") or {}).get("id") or "")
        if wid:
            seen[wid] = seen.get(wid, 0) + int(_mb((v.get("usage") or {}).get("totalViewCount")))
    wbs, projects = [], {}
    for w in workbooks:
        size, n = _mb(w.get("size")), seen.get(str(w.get("id")), 0)
        upd = _when(w.get("updatedAt"))
        live = n > 0 or (upd is not None and upd >= cut_stale)
        proj = str((w.get("project") or {}).get("name") or "(no project)")
        wbs.append({"name": str(w.get("name") or "")[:120], "project": proj[:80], "sizeMb": round(size, 1), "views": n, "updated": str(w.get("updatedAt") or "")[:10], "active": live})
        p = projects.setdefault(proj[:80], {"project": proj[:80], "workbooks": 0, "active": 0, "sizeMb": 0.0})
        p["workbooks"] += 1
        p["active"] += live
        p["sizeMb"] += size
    act = [w for w in wbs if w["active"]]
    ds_ext = sum(1 for d in datasources if d.get("hasExtracts") in (True, "true", "True"))
    types = {}
    for d in datasources:
        t = str(d.get("type") or "unknown")
        types[t] = types.get(t, 0) + 1
    data = {"users": {"total": len(users), "licensed": sum(groups.values()), "unlicensed": len(users) - sum(groups.values()), "byRole": [{"role": k, "count": v} for k, v in sorted(by_role.items(), key=lambda x: -x[1])],
                      **groups, "active": active, "inactive": sum(groups.values()) - sum(active.values()) - never, "neverSignedIn": never, "inactiveDays": inactive_days},
            "workbooks": {"total": len(wbs), "active": len(act), "unused": len(wbs) - len(act), "sizeMb": round(sum(w["sizeMb"] for w in wbs), 1), "activeSizeMb": round(sum(w["sizeMb"] for w in act), 1),
                          "largestMb": max((w["sizeMb"] for w in wbs), default=0), "staleDays": stale_days,
                          "byProject": [{**p, "sizeMb": round(p["sizeMb"], 1)} for p in sorted(projects.values(), key=lambda x: -x["sizeMb"])[:15]],
                          "top": sorted(wbs, key=lambda w: -w["sizeMb"])[:25]},
            "datasources": {"total": len(datasources), "withExtracts": ds_ext, "byType": [{"type": k, "count": v} for k, v in sorted(types.items(), key=lambda x: -x[1])[:10]]}}
    return data, names


def collect(ctx):
    """Tableau users, workbooks, views (for use) and data sources. Needs a personal access token; a site administrator's token sees the whole site."""
    server, site, ver, name, secret, c = settings(ctx.cfg)
    cl = Client(server, ver, site)
    warnings = []
    cl.sign_in(name, secret, site)
    try:
        info = cl.server_info()
        ctx.progress("tableau", 0, 4, "parts read")
        users = cl.paged("/users", "users", "user")
        ctx.progress("tableau", 1, 4, "parts read")
        workbooks = cl.paged("/workbooks", "workbooks", "workbook", cap=int(c.get("maxWorkbooks", 50000)))
        ctx.progress("tableau", 2, 4, "parts read")
        try:
            views = cl.paged("/views", "views", "view", {"includeUsageStatistics": "true"}, cap=int(c.get("maxViews", 200000)))
        except ApiError as e:
            views = []
            warnings.append(f"View usage could not be read ({e}), so a workbook counts as in use only if it was updated recently.")
        ctx.progress("tableau", 3, 4, "parts read")
        try:
            datasources = cl.paged("/datasources", "datasources", "datasource")
        except ApiError as e:
            datasources = []
            warnings.append(f"Data sources could not be read ({e}).")
    finally:
        cl.sign_out()
    data, names = summarise(users, workbooks, views, datasources, inactive_days=int(c.get("inactiveDays", 90)), stale_days=int(c.get("staleDays", 180)))
    if not users:
        warnings.append("No users were returned: the token may not belong to a site administrator, so Tableau shows it only itself.")
    ctx.data["_tableau_users"] = names
    host = urllib.parse.urlsplit(server).netloc
    return {"server": host, "site": site or "Default", "restApi": ver, "productVersion": info.get("productVersion", {}).get("value") if isinstance(info.get("productVersion"), dict) else info.get("productVersion"),
            **data, "warnings": warnings,
            "counts": {"users": data["users"]["total"], "workbooks": data["workbooks"]["total"], "dataSources": data["datasources"]["total"]}}


def demo(rng, people):
    """The same shape as `collect`, built through the same `summarise` from invented rows (some Tableau names are Power BI people's addresses)."""
    roles = ["Creator"] * 6 + ["ExplorerCanPublish"] * 14 + ["Explorer"] * 40 + ["Viewer"] * 260 + ["Unlicensed"] * 12
    now = datetime.now(timezone.utc)
    users = []
    for i, role in enumerate(roles):
        who = people[i]["upn"] if i < len(people) and role != "Unlicensed" else f"tableau.user{i}@example.com"
        users.append({"id": f"u{i}", "name": who, "siteRole": role, "lastLogin": (now - timedelta(days=rng.choice([1, 3, 9, 20, 45, 80, 120, 300]))).strftime("%Y-%m-%dT%H:%M:%SZ") if rng.random() > 0.08 else None})
    projects = ["Claims", "Finance", "Provider Network", "Member Services", "Compliance", "Executive"]
    workbooks, views = [], []
    for i in range(420):
        wid = f"w{i}"
        workbooks.append({"id": wid, "name": f"{rng.choice(['Claims', 'Spend', 'Network', 'Quality', 'Utilisation', 'Churn'])} dashboard {i}", "size": round(rng.choice([2, 5, 12, 40, 120, 600, 2400]) * rng.uniform(0.5, 1.5), 1),
                          "updatedAt": (now - timedelta(days=rng.randint(1, 900))).strftime("%Y-%m-%dT%H:%M:%SZ"), "project": {"name": rng.choice(projects)}})
        if rng.random() < 0.55:
            views.append({"workbook": {"id": wid}, "usage": {"totalViewCount": str(rng.randint(1, 4000))}})
    datasources = [{"type": rng.choice(["sqlserver", "snowflake", "excel-direct", "hyper", "oracle", "db2"]), "hasExtracts": "true" if rng.random() < 0.6 else "false"} for _ in range(150)]
    data, names = summarise(users, workbooks, views, datasources, now)
    return {"server": "tableau.example.com", "site": "Default", "restApi": "3.22", "productVersion": "2026.1", **data, "warnings": [],
            "counts": {"users": data["users"]["total"], "workbooks": data["workbooks"]["total"], "dataSources": data["datasources"]["total"]}}, names
