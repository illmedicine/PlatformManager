"""Read-mostly collectors for PowerPlatform Manager. Each collect_* returns a JSON-serialisable dict.

Only GET requests are made to Microsoft, except: Graph directoryObjects/getByIds (read, POST by design),
Azure Cost Management query (a read, POST by design), Management Activity API subscription start, and Data Lake snapshot writes (module 'datalake').
"""
import base64
import json
import logging
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from ppm_http import (ApiError, GUID_RE, HOSTS, SCOPES, dig, get_json, http, paged, post_json)
import ppm_activity
import ppm_azure
import ppm_azureinv
import ppm_flowhistory
import ppm_fabricitems
import ppm_gateways
import ppm_guestauth
import ppm_http
import ppm_labels
import ppm_pbisources
import ppm_signins
import ppm_snow
import ppm_spend
import ppm_tableau
import ppm_tags

log = logging.getLogger("ppm.collect")

PP_PLAN_RE = re.compile(r"(^|_)(FLOW|POWERAPPS|POWER_?AUTOMATE|POWER_?VIRTUAL|DYN365_CDS|CDS|DATAVERSE|RPA)(_|$|\d)", re.I)
MANAGER_EXPAND = "manager($select=id,displayName,userPrincipalName)"  # verified on this tenant 2026-12-01: works with signInActivity, page size 100
FREE_RE = re.compile(r"VIRAL|FREE|TRIAL|DEV", re.I)
STALE_APP_DAYS = 180

# Entra application IDs of the Power Platform portals (verify in your Entra sign-in logs).
DEFAULT_SIGNIN_APPS = [
    {"label": "Power Automate", "appId": "6204c1d1-4712-4c46-a7d9-3ed63d992682"},
    {"label": "Power Apps", "appId": "475226c6-020e-4fb2-8a90-7a972cbfc1d4"},
]


class Ctx:
    def __init__(self, auth, cfg, data=None, progress=None):
        self.auth = auth
        self.cfg = cfg
        self.data = data if data is not None else {}
        self.tenant_id = auth.tenant_id
        self.progress = progress or (lambda module, done, total, label: None)

    def tok(self, key):
        return self.auth.token(SCOPES[key])

    def mod(self, name):
        return self.cfg.get("modules", {}).get(name, {})


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def short_api(s):
    return (s or "").rsplit("/", 1)[-1]


# ---------------------------------------------------------------- platform

def _env(e):
    p = e.get("properties", {})
    linked = p.get("linkedEnvironmentMetadata") or {}
    return {
        "id": e.get("name"),
        "name": p.get("displayName") or e.get("name"),
        "type": p.get("environmentSku") or "",
        "region": e.get("location") or p.get("azureRegion") or "",
        "isDefault": bool(p.get("isDefault")),
        "state": dig(p, "states.management.id", ""),
        "created": p.get("createdTime"),
        "createdBy": dig(p, "createdBy.displayName") or dig(p, "createdBy.userPrincipalName") or "",
        "hasDataverse": bool(linked.get("instanceUrl")),
        "instanceUrl": linked.get("instanceUrl") or "",
        "version": linked.get("version") or "",
    }


def _flow(env, f):
    p = f.get("properties", {})
    refs = p.get("connectionReferences") or {}
    conns = sorted({short_api(dig(r, "id", "")) for r in refs.values() if isinstance(r, dict) and dig(r, "id")})
    trig = (dig(p, "definitionSummary.triggers") or [{}])[0] or {}
    return {
        "id": f.get("name"), "env": env["id"], "envName": env["name"],
        "name": p.get("displayName") or f.get("name"),
        "state": p.get("state") or "",
        "suspensionReason": p.get("flowSuspensionReason") or "",
        "ownerId": dig(p, "creator.userId") or "",
        "created": p.get("createdTime"), "modified": p.get("lastModifiedTime"),
        "trigger": trig.get("kind") or trig.get("type") or "",
        "connectors": conns,
        "premium": None,
        "managed": bool(p.get("isManaged")),
    }


def _app(env, a):
    p = a.get("properties", {})
    refs = p.get("connectionReferences") or {}
    conns = sorted({short_api(dig(r, "id", "")) for r in refs.values() if isinstance(r, dict) and dig(r, "id")})
    return {
        "id": a.get("name"), "env": env["id"], "envName": env["name"],
        "name": p.get("displayName") or a.get("name"),
        "type": p.get("appType") or "Canvas",
        "owner": dig(p, "owner.displayName") or "", "ownerUpn": dig(p, "owner.email") or dig(p, "owner.userPrincipalName") or "",
        "ownerId": dig(p, "owner.id") or "",
        "created": p.get("createdTime"), "modified": p.get("lastModifiedTime"),
        "plan": p.get("appPlanClassification") or "",
        "premium": bool(p.get("usesPremiumApi")),
        "sharedUsers": p.get("sharedUsersCount") or 0, "sharedGroups": p.get("sharedGroupsCount") or 0,
        "onPremGateway": bool(p.get("usesOnPremiseGateway")),
        "connectors": conns,
    }


def _conn(env, c):
    p = c.get("properties", {})
    statuses = p.get("statuses") or [{}]
    st = statuses[0] or {}
    status = st.get("status") or "Unknown"
    msg = dig(st, "error.message", "") or ""
    kind = ""
    if status == "Error":
        kind = "inactive-token" if ("AADSTS700082" in msg or "inactivity" in msg) else "unauthorized" if dig(st, "error.code") == "Unauthorized" else "other"
    return {
        "id": c.get("name"), "env": env["id"], "envName": env["name"],
        "connector": short_api(p.get("apiId")), "name": p.get("displayName") or "",
        "createdBy": dig(p, "createdBy.displayName") or "", "createdByUpn": dig(p, "createdBy.userPrincipalName") or "",
        "createdById": dig(p, "createdBy.id") or "",
        "created": p.get("createdTime"), "modified": p.get("lastModifiedTime"), "expires": p.get("expirationTime"),
        "status": status, "errorKind": kind,
    }


def _custom(env, c):
    p = c.get("properties", {})
    return {
        "id": c.get("name"), "env": env["id"], "envName": env["name"],
        "name": p.get("displayName") or c.get("name"),
        "createdBy": dig(p, "createdBy.displayName") or "", "createdByUpn": dig(p, "createdBy.userPrincipalName") or "",
        "created": p.get("createdTime"), "modified": p.get("changedTime"),
    }


def _dlp(item):
    p = item.get("properties") if isinstance(item.get("properties"), dict) else item
    groups = p.get("connectorGroups") or []
    by_class, members = {}, {}
    for g in groups:
        cls = g.get("classification", "?")
        ids = sorted({short_api(c.get("id") or c.get("name")) for c in (g.get("connectors") or []) if isinstance(c, dict)})
        by_class[cls] = len(ids)
        members[cls] = ids
    return {
        "id": item.get("name") or item.get("id"),
        "name": p.get("displayName") or item.get("name"),
        "scope": p.get("environmentType") or p.get("type") or "",
        "environments": len(p.get("environments") or []),
        "environmentIds": [e.get("name") for e in (p.get("environments") or []) if isinstance(e, dict) and e.get("name")],
        "default": p.get("defaultConnectorsClassification") or "General",
        "connectorsByClass": by_class,
        "groups": members,
        "createdBy": dig(p, "createdBy.displayName") or "",
        "modified": p.get("lastModifiedTime"),
    }


def directory(ctx):
    """All Entra users keyed by object ID, fetched once per sync (about 10 s for 16k users)."""
    d = ctx.data.get("_directory")
    if d is None:
        d = {}
        for u in paged(f"{HOSTS['graph']}/v1.0/users?$select=id,displayName,userPrincipalName,accountEnabled&$top=999", ctx.tok("graph")):
            d[u["id"]] = {"name": u.get("displayName", ""), "upn": u.get("userPrincipalName", ""), "enabled": u.get("accountEnabled") is not False}
        ctx.data["_directory"] = d
    return d


def resolve_owners(ctx, ids):
    """Map Entra object IDs to {name, upn, enabled}. IDs absent from the result no longer exist in Entra."""
    ids = sorted({i for i in ids if GUID_RE.match(i or "")})
    users = directory(ctx)
    out = {i: users[i] for i in ids if i in users}
    rest = [i for i in ids if i not in users]  # service principals and other directory objects
    tok = ctx.tok("graph")
    for i in range(0, len(rest), 500):
        j = post_json(f"{HOSTS['graph']}/v1.0/directoryObjects/getByIds", tok, {"ids": rest[i:i + 500]})
        for o in j.get("value", []):
            out[o["id"]] = {"name": o.get("displayName", ""), "upn": o.get("userPrincipalName", ""), "enabled": o.get("accountEnabled") is not False}
    return out


def _flow_detail(token, flow):
    url = (f"{HOSTS['flow']}/providers/Microsoft.ProcessSimple/scopes/admin/environments/{urllib.parse.quote(flow['env'])}"
           f"/flows/{urllib.parse.quote(flow['id'])}?api-version=2016-11-01")
    refs = dig(get_json(url, token), "properties.connectionReferences") or {}
    items = [r for r in refs.values() if isinstance(r, dict) and r.get("id")]
    flow["connectors"] = sorted({short_api(r["id"]) for r in items})
    flow["premium"] = any(str(r.get("tier", "")).lower() == "premium" for r in items)


def collect_platform(ctx):
    m = ctx.mod("platform")
    if not ctx.mod("licensing").get("enabled", True):
        ctx.data.pop("_directory", None)  # otherwise the licensing module refreshes it
    bap, pa, fl = ctx.tok("bap"), ctx.tok("powerapps"), ctx.tok("flow")
    envs = [_env(e) for e in paged(
        f"{HOSTS['bap']}/providers/Microsoft.BusinessAppPlatform/scopes/admin/environments?api-version=2020-10-01", bap)]
    warnings = []
    api = "api-version=2016-11-01"

    def work(env):
        out = {"flows": [], "apps": [], "connections": [], "customConnectors": [], "warn": []}
        eid = urllib.parse.quote(env["id"])
        jobs = (
            ("flows", f"{HOSTS['flow']}/providers/Microsoft.ProcessSimple/scopes/admin/environments/{eid}/v2/flows?{api}", fl, _flow),
            ("apps", f"{HOSTS['powerapps']}/providers/Microsoft.PowerApps/scopes/admin/environments/{eid}/apps?{api}", pa, _app),
            ("connections", f"{HOSTS['powerapps']}/providers/Microsoft.PowerApps/scopes/admin/environments/{eid}/connections?{api}", pa, _conn),
            ("customConnectors", f"{HOSTS['powerapps']}/providers/Microsoft.PowerApps/scopes/admin/environments/{eid}/apis?{api}"
             + "&" + urllib.parse.urlencode({"$filter": f"environment eq '{env['id']}' and isCustomApi eq 'True'"}), pa, _custom),
        )
        for key, url, tok, norm in jobs:
            t0 = time.time()
            # Solution-aware cloud flows (the ones Dataverse records runs for) are only listed when asked for; fall back to the plain list if the service rejects that.
            urls = [url + "&include=includeSolutionCloudFlows", url] if key == "flows" else [url]
            for i, u in enumerate(urls):
                try:
                    out[key] = [norm(env, x) for x in paged(u, tok)]
                    log.info("%s / %s: %d in %.1fs", env["name"], key, len(out[key]), time.time() - t0)
                    break
                except ApiError as e:
                    if i + 1 < len(urls):
                        continue
                    out["warn"].append(f"{env['name']} / {key}: {e}")
                    log.warning("%s / %s failed after %.1fs: %s", env["name"], key, time.time() - t0, e)
        return out

    flows, apps, conns, customs = [], [], [], []
    done = 0
    ctx.progress("platform", 0, len(envs), "environments scanned")
    with ThreadPoolExecutor(max_workers=max(1, int(m.get("parallel", 4)))) as ex:
        for fut in as_completed([ex.submit(work, e) for e in envs]):
            r = fut.result()
            flows += r["flows"]; apps += r["apps"]; conns += r["connections"]; customs += r["customConnectors"]
            warnings += r["warn"]
            done += 1
            ctx.progress("platform", done, len(envs), "environments scanned")

    # The flow list omits connector references; the per-flow detail call returns them with Microsoft's own tier.
    mode = m.get("flowDetails", "active")
    if mode != "off":
        targets = [f for f in flows if mode == "all" or f["state"] != "Stopped"]
        ctx.progress("platform", 0, len(targets), "flow details read")

        def one(f):
            try:
                _flow_detail(ctx.tok("flow"), f)
                return None
            except ApiError as e:
                return str(e)
        fails, first, n = 0, "", 0
        with ThreadPoolExecutor(max_workers=max(1, int(m.get("detailParallel", 8)))) as ex:
            for fut in as_completed([ex.submit(one, f) for f in targets]):
                err = fut.result()
                n += 1
                if err:
                    fails += 1
                    first = first or err
                if n % 25 == 0:
                    ctx.progress("platform", n, len(targets), "flow details read")
        if fails:
            warnings.append(f"{fails} of {len(targets)} flow detail calls failed (first: {first})")

    dlp = []
    try:
        dlp = [_dlp(x) for x in paged(f"{HOSTS['bap']}/providers/PowerPlatform.Governance/v1/policies", bap)]
    except ApiError as e:
        warnings.append(f"DLP policies: {e}")

    owners = {}
    try:
        owners = resolve_owners(ctx, [f["ownerId"] for f in flows] + [a["ownerId"] for a in apps])
    except ApiError as e:
        warnings.append(f"Owner lookup (Graph): {e}")
    resolved = bool(owners)
    for f in flows:
        o = owners.get(f["ownerId"])
        f["owner"] = o["name"] if o else ""
        f["ownerUpn"] = o["upn"] if o else ""
        f["ownerState"] = "unknown" if not resolved else ("active" if o and o["enabled"] else "disabled" if o else "missing")
    for a in apps:
        o = owners.get(a["ownerId"])
        a["ownerState"] = "unknown" if not resolved else ("active" if o and o["enabled"] else "disabled" if o else "missing")

    return {"environments": envs, "flows": flows, "apps": apps, "connections": conns,
            "customConnectors": customs, "dlp": dlp, "warnings": warnings,
            "counts": {"environments": len(envs), "flows": len(flows), "apps": len(apps), "connections": len(conns)}}


# ---------------------------------------------------------------- licensing

def plan_tier(plan_names):
    if any(FREE_RE.search(n) for n in plan_names):
        return "Free / trial"
    if all("O365" in n or "M365" in n for n in plan_names):
        return "Microsoft 365 included"
    return "Premium / add-on"


def collect_licensing(ctx):
    m = ctx.mod("licensing")
    g, tok = HOSTS["graph"], ctx.tok("graph")
    skus_raw = list(paged(f"{g}/v1.0/subscribedSkus", tok))
    all_sku = {s["skuId"]: s.get("skuPartNumber", s["skuId"]) for s in skus_raw}  # every licence, not only Power Platform ones
    skus, plan_index, sku_pp, sku_name = [], {}, {}, {}
    for s in skus_raw:
        pp = [p for p in s.get("servicePlans", []) if PP_PLAN_RE.search(p.get("servicePlanName", ""))]
        if not pp:
            continue
        for p in pp:
            plan_index[p["servicePlanId"]] = p["servicePlanName"]
        sku_pp[s["skuId"]] = {p["servicePlanId"] for p in pp}
        sku_name[s["skuId"]] = s["skuPartNumber"]
        skus.append({"skuId": s["skuId"], "sku": s["skuPartNumber"], "purchased": dig(s, "prepaidUnits.enabled", 0),
                     "suspended": dig(s, "prepaidUnits.suspended", 0), "warning": dig(s, "prepaidUnits.warning", 0),
                     "assigned": s.get("consumedUnits", 0), "plans": sorted(p["servicePlanName"] for p in pp)})

    base = "id,displayName,userPrincipalName,mail,department,jobTitle,accountEnabled,userType,assignedLicenses"
    # signInActivity needs AuditLog.Read.All and Entra ID P1; the manager expand needs only User.Read.All but caps a page at 100 users. Each is dropped if Graph refuses it.
    sign_in, with_mgr, users_it = True, True, None
    for sign_in, with_mgr in ((True, True), (True, False), (False, True)):
        sel = base + (",signInActivity" if sign_in else "") + (f"&$expand={MANAGER_EXPAND}" if with_mgr else "")
        try:
            get_json(f"{g}/v1.0/users?$select={sel}&$top=1", tok)  # probe permission
        except ApiError:
            continue
        users_it = paged(f"{g}/v1.0/users?$select={sel}&$top={100 if with_mgr else 999}", tok)
        break
    if users_it is None:
        sign_in, with_mgr = False, False
        users_it = paged(f"{g}/v1.0/users?$select={base}&$top=999", tok)

    users, total = [], 0
    everyone = {}  # every Entra user, so a missing account can be told apart from an unlicensed one
    cutoff = now() - timedelta(days=int(m.get("inactiveDays", 90)))
    for u in users_it:
        total += 1
        if total % 500 == 0:
            ctx.progress("licensing", total, 0, "users read")
        # Latest of interactive, non-interactive and last-successful: an account used only through
        # background clients would otherwise look idle.
        si = u.get("signInActivity") or {}
        last_int, last_non, last_ok = si.get("lastSignInDateTime"), si.get("lastNonInteractiveSignInDateTime"), si.get("lastSuccessfulSignInDateTime")
        last = max([x for x in (last_int, last_non, last_ok) if x], default=None)
        boss = u.get("manager") or {}
        everyone[u["id"]] = {"name": u.get("displayName", ""), "upn": u.get("userPrincipalName", ""), "mail": u.get("mail") or "",
                             "enabled": u.get("accountEnabled") is not False, "dept": u.get("department") or "",
                             "title": u.get("jobTitle") or "", "guest": u.get("userType") == "Guest",
                             "mgr": boss.get("id") or "", "mgrName": boss.get("displayName") or "",
                             "skus": sorted({all_sku.get(a["skuId"], a["skuId"]) for a in u.get("assignedLicenses", [])}),
                             "last": last, "lastInteractive": last_int, "lastNonInteractive": last_non, "lastSuccessful": last_ok}
        plans, skus_u = set(), set()
        for lic in u.get("assignedLicenses", []):
            sid = lic["skuId"]
            for pid in sku_pp.get(sid, ()):
                if pid not in (lic.get("disabledPlans") or []):
                    plans.add(plan_index[pid]); skus_u.add(sku_name[sid])
        if not plans:
            continue
        users.append({
            "id": u["id"], "name": u.get("displayName", ""), "upn": u.get("userPrincipalName", ""),
            "dept": u.get("department") or "", "title": u.get("jobTitle") or "", "manager": boss.get("displayName") or "",
            "enabled": u.get("accountEnabled", True), "guest": u.get("userType") == "Guest",
            "flow": any("FLOW" in p or "AUTOMATE" in p.upper() for p in plans),
            "apps": any("POWERAPPS" in p for p in plans),
            "tier": plan_tier(sorted(plans)), "plans": sorted(plans), "skus": sorted(skus_u),
            "lastSignIn": last, "lastInteractive": last_int, "lastNonInteractive": last_non,
            "lastSuccessful": last_ok,
            "inactive": bool(sign_in and (not last or last < iso(cutoff))),
        })
    ctx.data["_directory"] = everyone
    ctx.data["_managers_read"] = with_mgr
    ctx.data["_sku_names"] = all_sku
    return {"skus": skus, "users": users, "signInActivity": sign_in, "totalUsers": total,
            "counts": {"skus": len(skus), "licensedUsers": len(users), "inactive": sum(u["inactive"] for u in users)}}


# ---------------------------------------------------------------- usage (Entra sign-ins)

GROUP_FIELDS = "id,displayName,description,mail,groupTypes,securityEnabled,mailEnabled,onPremisesSyncEnabled"


def user_groups(ctx, user_id):
    """Every group one person belongs to, nested ones included, and which of them are direct memberships.

    Read on demand for one person, not collected for everyone. Needs Graph GroupMember.Read.All or Directory.Read.All.
    Both calls are unverified on this tenant.
    """
    if not GUID_RE.match(str(user_id)):
        raise ApiError(400, "That is not a valid user id.")
    g, tok = HOSTS["graph"], ctx.tok("graph")

    def read(rel):
        return list(paged(f"{g}/v1.0/users/{user_id}/{rel}/microsoft.graph.group?$select={GROUP_FIELDS}&$top=999", tok, limit=5000))
    direct = {x["id"] for x in read("memberOf")}
    return read("transitiveMemberOf"), direct


def _group_stat(ctx, gid):
    """Size, group-assigned licences and directory roles of one group; a part that cannot be read stays None and its error is kept.

    The count needs ConsistencyLevel: eventual; licences need Group.Read.All; roles need RoleManagement.Read.Directory. All unverified here.
    """
    g, tok = HOSTS["graph"], ctx.tok("graph")
    sku = (ctx.data.get("_sku_names") or {})
    out = {"size": None, "licences": [], "roles": [], "errors": []}
    try:
        _, body, _ = http("GET", f"{g}/v1.0/groups/{gid}/members/microsoft.graph.user/$count", tok, headers={"Accept": "text/plain", "ConsistencyLevel": "eventual"})
        out["size"] = int(body.decode().strip())
    except (ApiError, ValueError) as e:
        out["errors"].append(f"size: {e}")
    assignable = False
    try:
        info = get_json(f"{g}/v1.0/groups/{gid}?$select=id,assignedLicenses,isAssignableToRole", tok)
        out["licences"] = sorted({sku.get(a.get("skuId"), a.get("skuId")) for a in info.get("assignedLicenses") or []})
        assignable = bool(info.get("isAssignableToRole"))
    except ApiError as e:
        out["errors"].append(f"licences: {e}")
    if assignable:
        _group_roles(ctx, gid, out)
    return out


def _group_roles(ctx, gid, out):
    """Fill in the directory roles a role-assignable group holds (only those can hold one)."""
    g, tok = HOSTS["graph"], ctx.tok("graph")
    try:
        q = urllib.parse.urlencode({"$filter": f"principalId eq '{gid}'", "$expand": "roleDefinition($select=displayName)"})
        out["roles"] = sorted({dig(a, "roleDefinition.displayName") or a.get("roleDefinitionId", "") for a in paged(f"{g}/v1.0/roleManagement/directory/roleAssignments?{q}", tok, limit=50)})
    except ApiError as e:
        out["errors"].append(f"roles: {e}")


BATCH_GROUPS = 10  # two calls per group, and Graph takes 20 calls in one batch


def _group_stats_batch(ctx, part):
    """Stats for up to BATCH_GROUPS groups in one Graph $batch call. A group the batch could not answer is read the slow way, so an error reads as it always did."""
    g, tok = HOSTS["graph"], ctx.tok("graph")
    sku = (ctx.data.get("_sku_names") or {})
    reqs = []
    for k, gid in enumerate(part):
        reqs.append({"id": f"c{k}", "method": "GET", "url": f"/groups/{gid}/members/microsoft.graph.user/$count", "headers": {"ConsistencyLevel": "eventual"}})
        reqs.append({"id": f"i{k}", "method": "GET", "url": f"/groups/{gid}?$select=id,assignedLicenses,isAssignableToRole"})
    try:
        _, body, _ = http("POST", f"{g}/v1.0/$batch", tok, data={"requests": reqs}, retries=2)
        got = {r["id"]: r for r in json.loads(body).get("responses", [])}
    except (ApiError, ValueError, TypeError):
        got = {}
    out = {}
    for k, gid in enumerate(part):
        c, i = got.get(f"c{k}") or {}, got.get(f"i{k}") or {}
        if c.get("status") != 200 or i.get("status") != 200 or not isinstance(i.get("body"), dict):
            out[gid] = _group_stat(ctx, gid)
            continue
        try:
            st = {"size": int(c["body"]), "licences": sorted({sku.get(a.get("skuId"), a.get("skuId")) for a in i["body"].get("assignedLicenses") or []}), "roles": [], "errors": []}
        except (TypeError, ValueError):
            out[gid] = _group_stat(ctx, gid)
            continue
        if i["body"].get("isAssignableToRole"):
            _group_roles(ctx, gid, st)
        out[gid] = st
    return out


def group_stats(ctx, group_ids):
    """{group id: stats} for several groups, read in batches in parallel. Ids that are not GUIDs are skipped."""
    ids = [i for i in group_ids if GUID_RE.match(str(i))]
    parts = [ids[n:n + BATCH_GROUPS] for n in range(0, len(ids), BATCH_GROUPS)]
    out = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for got in pool.map(lambda part: _group_stats_batch(ctx, part), parts):
            out.update(got)
    return out


def group_members(ctx, group_ids, cap=3000):
    """{group id: set of user ids} (nested members included, capped), read in parallel. A group that cannot be read is left out."""
    g, tok = HOSTS["graph"], ctx.tok("graph")

    def one(gid):
        try:
            return gid, {m["id"] for m in paged(f"{g}/v1.0/groups/{gid}/transitiveMembers/microsoft.graph.user?$select=id&$top=999", tok, limit=cap)}
        except ApiError:
            return gid, None
    ids = [i for i in group_ids if GUID_RE.match(str(i))]
    with ThreadPoolExecutor(max_workers=12) as pool:
        return {gid: m for gid, m in pool.map(one, ids) if m is not None}


def collect_usage(ctx):
    m = ctx.mod("usage")
    days = max(1, min(int(m.get("days", 14)), 30))
    cap = int(m.get("maxSignIns", 50000))
    apps = m.get("signInApps") or DEFAULT_SIGNIN_APPS
    label = {a["appId"]: a["label"] for a in apps}
    flt = f"createdDateTime ge {iso(now() - timedelta(days=days))} and (" + " or ".join(
        f"appId eq '{a['appId']}'" for a in apps if GUID_RE.match(a["appId"])) + ")"
    url = f"{HOSTS['graph']}/v1.0/auditLogs/signIns?" + urllib.parse.urlencode({"$filter": flt, "$top": 1000})
    per_day, per_user, n = {}, {}, 0
    by_user = {}  # every person, not just the top 100: upn -> {app: {count, last}}
    failed = {}  # upn -> the latest failed or interrupted sign-ins: someone blocked from reaching the portal
    for s in paged(url, ctx.tok("graph"), limit=cap, timeout=240):
        n += 1
        if n % 500 == 0:
            ctx.progress("usage", n, cap, "sign-ins read (max)")
        lab = label.get(s.get("appId"), s.get("appDisplayName", "Other"))
        d = (s.get("createdDateTime") or "")[:10]
        per_day.setdefault(d, {})[lab] = per_day.get(d, {}).get(lab, 0) + 1
        u = per_user.setdefault(s.get("userPrincipalName", "?"), {"upn": s.get("userPrincipalName", "?"),
                                                                 "name": s.get("userDisplayName", ""), "total": 0})
        u[lab] = u.get(lab, 0) + 1
        u["total"] += 1
        rec = by_user.setdefault(str(s.get("userPrincipalName", "?")).lower(), {}).setdefault(lab, {"count": 0, "last": None})
        rec["count"] += 1
        t = s.get("createdDateTime")
        if t and (not rec["last"] or t > rec["last"]):
            rec["last"] = t
        bad = ppm_activity.failed_signin(s, lab)
        if bad:
            ppm_activity.add_fail(failed, str(s.get("userPrincipalName", "?")).lower(), bad)
    ctx.data["_usage_users"] = by_user
    ctx.data["_usage_fail"] = ppm_activity.finish_fails(failed)
    top = sorted(per_user.values(), key=lambda x: -x["total"])[:100]
    return {"days": days, "labels": [a["label"] for a in apps], "signIns": n, "truncated": n >= cap,
            "uniqueUsers": len(per_user),
            "perDay": [dict(date=d, **per_day[d]) for d in sorted(per_day)], "topUsers": top,
            "counts": {"signIns": n, "uniqueUsers": len(per_user)}}


# ---------------------------------------------------------------- Power BI

def _token_summary(tok):
    """What an access token says about itself (audience and app roles), never the token. Empty when it cannot be read."""
    try:
        part = str(tok).split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return ""
    roles = claims.get("roles") or []
    return f" (the token is for {claims.get('aud')} and carries app roles: {', '.join(roles) if roles else 'none'})"


def _pbi_estate(base, tok, caps):
    """Item counts per capacity for shared (non-personal) workspaces, for the Fabric planner. Counts only, no names.

    Returns (estate or None, warning or None). `PremiumFiles` is the large semantic model storage format, which
    survives a same-region move to Fabric but must be recreated in a cross-region one.
    """
    q = {"$top": 5000, "$filter": "state eq 'Active' and type eq 'Workspace'", "$expand": "reports,dashboards,datasets,dataflows"}
    try:
        rows = get_json(f"{base}/groups?" + urllib.parse.urlencode(q), tok).get("value", [])
    except ApiError as e:
        return None, f"Workspace contents could not be counted for the Fabric planner ({e})."
    by_id = {c["id"]: c for c in caps if c.get("id")}
    out = {}
    for w in rows:
        cap = by_id.get(w.get("capacityId")) if w.get("isOnDedicatedCapacity") else None
        key = cap["id"] if cap else "shared"
        e = out.setdefault(key, {"capacityId": cap["id"] if cap else None, "name": cap.get("name") if cap else "Shared (Pro)",
                                 "sku": cap.get("sku") if cap else None, "region": cap.get("region") if cap else None,
                                 "workspaces": 0, "reports": 0, "paginated": 0, "dashboards": 0, "models": 0, "largeModels": 0, "dataflows": 0})
        reports, models = w.get("reports") or [], w.get("datasets") or []
        e["workspaces"] += 1
        e["reports"] += len(reports)
        e["paginated"] += sum(1 for r in reports if r.get("reportType") == "PaginatedReport")
        e["dashboards"] += len(w.get("dashboards") or [])
        e["models"] += len(models)
        e["largeModels"] += sum(1 for d in models if d.get("targetStorageMode") == "PremiumFiles")
        e["dataflows"] += len(w.get("dataflows") or [])
    warn = "Workspace contents were counted from the first 5,000 workspaces only." if len(rows) >= 5000 else None
    return sorted(out.values(), key=lambda e: (e["capacityId"] is None, -e["workspaces"])), warn


def _fabric_pages(url, tok, key, limit):
    """Every entity under `key` from a Fabric admin list, following continuationUri; (entities, cut short)."""
    out, pages = [], 0
    while url and pages < limit:
        j = get_json(url, tok)
        pages += 1
        out += j.get(key) or []
        url = j.get("continuationUri") if j.get("continuationToken") else None
    return out, bool(url)


def _fabric_items(ctx, caps, m):
    """Items on each capacity from the Fabric admin API (GET /v1/admin/items?capacityId=, verified on this tenant 2026-12-09), and the workspace names for the Fabric ones.

    Needs the same Fabric tenant setting as the Power BI admin API (service principals may use read-only admin APIs). Returns (capacities or None, warnings).
    A capacity that cannot be read is listed as not read, never as empty.
    """
    tok, base, limit = ctx.tok("fabric"), f"{HOSTS['fabric']}/v1/admin", max(1, int(m.get("fabricMaxPages", 150)))
    per_cap, names, cut, warnings = {}, {}, set(), []
    for c in caps:
        cid = str(c.get("id") or "").lower()
        if not cid or ppm_fabricitems.kind_of(c.get("sku")) == "ppu":
            continue
        try:
            items, short = _fabric_pages(f"{base}/items?capacityId={cid}", tok, "itemEntities", limit)
            ci = ppm_fabricitems.CapacityItems()
            ci.add(items)
            if ci.fabric:
                for w in _fabric_pages(f"{base}/workspaces?capacityId={cid}", tok, "workspaces", limit)[0]:
                    names[str(w.get("id") or "").lower()] = str(w.get("name") or "")[:160]
            per_cap[cid] = ci
            if short:
                cut.add(cid)
                warnings.append(f"{c.get('name') or cid}: the item list stopped after {limit} pages, so its counts are partial.")
        except ApiError as e:
            warnings.append(f"Fabric items on {c.get('name') or cid} were not read ({e}).")
            if e.status in (401, 403):
                warnings.append("The Fabric admin API refused the app: check the Fabric tenant settings that let service principals use Fabric and read-only admin APIs.")
                break
    if not per_cap:
        return None, warnings
    return ppm_fabricitems.build(caps, per_cap, names, cut), warnings


def collect_pbisources(ctx):
    """The data sources behind every Power BI model in shared workspaces (GET /admin/datasets/{id}/datasources, verified on this tenant 2026-12-09).

    That call is throttled hard (a few hundred an hour, then HTTP 429 with a wait of about an hour), so a run reads at most modules.pbisources.maxCalls datasets
    (never-read ones first, then the oldest), stops at the first 429, and keeps what it has read in its own result so the next sync carries on from there.
    The tenant scanner (workspaces/getInfo) returns no data source detail here: the 'enhance admin APIs responses with detailed metadata' setting is off.
    """
    m = ctx.mod("pbisources")
    tok, base = ctx.tok("powerbi"), f"{HOSTS['powerbi']}/v1.0/myorg/admin"
    limit = max(1, min(int(m.get("maxCalls", 240)), 1000))
    internal = tuple(str(d).lower() for d in (m.get("internalDomains") or ppm_pbisources.INTERNAL))
    cap_names = {str(c.get("id") or "").lower(): c.get("displayName") or "" for c in paged(f"{base}/capacities", tok)}
    wsmeta = {}
    for skip in range(0, 100000, 5000):
        page = get_json(f"{base}/groups?" + urllib.parse.urlencode({"$top": 5000, "$skip": skip, "$filter": "state eq 'Active' and type eq 'Workspace'"}), tok).get("value", [])
        for w in page:
            dedicated = w.get("isOnDedicatedCapacity") and w.get("capacityId")
            wsmeta[str(w.get("id") or "").lower()] = {"name": w.get("name") or "", "capacity": cap_names.get(str(w.get("capacityId") or "").lower()) or "Dedicated" if dedicated else ""}
        if len(page) < 5000:
            break
    datasets = []
    for skip in range(0, 100000, 5000):
        page = get_json(f"{base}/datasets?" + urllib.parse.urlencode({"$top": 5000, "$skip": skip}), tok).get("value", [])
        for d in page:
            wid = str(d.get("workspaceId") or "").lower()
            if wid in wsmeta and d.get("id"):
                datasets.append({"id": d["id"], "w": wid, "shared": not wsmeta[wid]["capacity"]})
        if len(page) < 5000:
            break
    prev = ctx.data.get("pbisources") or {}
    ids = {d["id"] for d in datasets}
    done = {k: v for k, v in (prev.get("done") or {}).items() if k in ids}
    sources = dict(prev.get("known") or {})
    todo = ppm_pbisources.pick_next(datasets, done, limit, time.time())
    warnings, throttled = [], None
    ctx.progress("pbisources", 0, len(todo), "datasets read")
    for i, d in enumerate(todo):
        try:
            rows = get_json(f"{base}/datasets/{d['id']}/datasources", tok).get("value", [])
        except ApiError as e:
            if e.status == 429:
                wait = ppm_pbisources.retry_seconds(e) or 3600
                throttled = iso(now() + timedelta(seconds=wait))
                break
            done[d["id"]] = {"ts": time.time(), "w": d["w"], "k": [], "e": str(e)[:120]}
            continue
        keys = []
        for raw in rows:
            n = ppm_pbisources.normalize(raw, internal)
            if n:
                sources[n["key"]] = {k: v for k, v in n.items()}
                keys.append(n["key"])
        done[d["id"]] = {"ts": time.time(), "w": d["w"], "k": sorted(set(keys)), "e": ""}
        ctx.progress("pbisources", i + 1, len(todo), "datasets read")
    out = ppm_pbisources.build(sources, done, datasets, wsmeta, iso(now()), throttled)
    left = out["progress"]["datasets"] - out["progress"]["read"]
    if left:
        warnings.append(f"{out['progress']['read']:,} of {out['progress']['datasets']:,} datasets read so far; Power BI limits this call, so the rest is read on the next syncs" + (f" (it asked to wait until {throttled})" if throttled else "") + ".")
    out["warnings"] = warnings
    return out


def collect_pbigateways(ctx):
    """Gateways, who holds a role on each, their connections and who holds a role on each (Fabric API GETs, verified 2026-12-17).

    The API returns only what the app's security group holds a role on: Admin on a gateway lists every connection on it. A gateway or connection it cannot read is
    reported as not read, never as empty. The API allows 50 calls a minute, so the per-connection reads are paced (modules.pbigateways.paceSeconds).
    """
    m = ctx.mod("pbigateways")
    tok, base = ctx.tok("fabric"), f"{HOSTS['fabric']}/v1"
    pages, pace, cap = max(1, int(m.get("maxPages", 50))), max(0.0, float(m.get("paceSeconds", 1.3))), max(1, int(m.get("maxConnections", 3000)))
    warnings = []
    raw_gw, short = _fabric_pages(f"{base}/gateways", tok, "value", pages)
    gateways = [g for g in (ppm_gateways.normalize_gateway(r) for r in raw_gw) if g]
    if not gateways:
        warnings.append("The app holds no role on any gateway, so none is listed. Give its security group a role on each gateway to be read (Manage connections and gateways, the gateway, Manage users).")
    raw_conn, short_c = _fabric_pages(f"{base}/connections", tok, "value", pages)
    connections = [c for c in (ppm_gateways.normalize_connection(r) for r in raw_conn) if c]
    if short or short_c:
        warnings.append(f"A list stopped after {pages} pages, so it is partial.")
    if len(connections) > cap:
        warnings.append(f"Only the first {cap:,} of {len(connections):,} connections had their access read.")
    gw_assign, conn_assign = {}, {}
    total = len(gateways) + min(len(connections), cap)
    ctx.progress("pbigateways", 0, total, "reads")
    for i, g in enumerate(gateways):
        try:
            gw_assign[g["id"]] = ppm_gateways.normalize_assignments(_fabric_pages(f"{base}/gateways/{g['id']}/roleAssignments", tok, "value", pages)[0])
        except ApiError as e:
            gw_assign[g["id"]] = None
            warnings.append(f"Who holds a role on {g['name']} was not read ({e}).")
        ppm_http.SLEEP(pace)
        ctx.progress("pbigateways", i + 1, total, "reads")
    for i, c in enumerate(connections[:cap]):
        try:
            conn_assign[c["id"]] = ppm_gateways.normalize_assignments(_fabric_pages(f"{base}/connections/{c['id']}/roleAssignments", tok, "value", pages)[0])
        except ApiError as e:
            conn_assign[c["id"]] = None
            if e.status in (401, 403) and not any(w.startswith("Who holds access to some") for w in warnings):
                warnings.append("Who holds access to some connections was not read: the app is not an Admin of the gateway they are on.")
        ppm_http.SLEEP(pace)
        if i % 10 == 9:
            ctx.progress("pbigateways", len(gateways) + i + 1, total, "reads")
    names = resolve_owners(ctx, ppm_gateways.principal_ids(gw_assign, conn_assign))
    return ppm_gateways.build(gateways, gw_assign, connections, conn_assign, names, iso(now()), warnings, limit=max(1, int(m.get("principalLimit", ppm_gateways.PRINCIPAL_LIMIT))))


def collect_powerbi(ctx):
    m = ctx.mod("powerbi")
    tok, base = ctx.tok("powerbi"), f"{HOSTS['powerbi']}/v1.0/myorg/admin"
    try:
        caps = [{"id": c.get("id"), "name": c.get("displayName"), "sku": c.get("sku"), "state": c.get("state"),
                 "region": c.get("region")} for c in paged(f"{base}/capacities", tok)]
    except ApiError as e:
        if e.status == 401:
            raise ApiError(401, f"{e}{_token_summary(tok)}") from None
        raise
    ws = []
    for skip in range(0, 100000, 5000):  # this API pages with $skip, not a next link
        page = get_json(f"{base}/groups?" + urllib.parse.urlencode(
            {"$top": 5000, "$skip": skip, "$filter": "state eq 'Active'"}), tok).get("value", [])
        ws.extend(page)
        if len(page) < 5000:
            break
    by_type = {}
    for w in ws:
        by_type[w.get("type", "?")] = by_type.get(w.get("type", "?"), 0) + 1
    estate, estate_warn = _pbi_estate(base, tok, caps)
    fabric, fabric_warn = _fabric_items(ctx, caps, m)
    acts, per_day, total = {}, [], 0
    by_user = {}  # upn -> {count, last}
    detail = {}  # upn -> {"powerbi": what they opened, built or refreshed, and what failed}
    label_use = ppm_labels.PbiLabels()
    pages, keys = 0, set()
    for back in range(int(m.get("activityDays", 3)) - 1, -1, -1):
        day = (now() - timedelta(days=back)).date()
        url = (f"{base}/activityevents?startDateTime='{day}T00:00:00.000Z'&endDateTime='{day}T23:59:59.999Z'")
        n = 0
        while url:
            j = get_json(url, tok)
            pages += 1
            keys.update(j.keys())
            for ev in j.get("activityEventEntities", []):
                acts[ev.get("Activity", "?")] = acts.get(ev.get("Activity", "?"), 0) + 1
                n += 1
                uid = str(ev.get("UserId") or "").lower()
                if "@" in uid:
                    rec = by_user.setdefault(uid, {"count": 0, "last": None})
                    rec["count"] += 1
                    t = ev.get("CreationTime")
                    if t and (not rec["last"] or t > rec["last"]):
                        rec["last"] = t
                    ppm_activity.add(detail, uid, "powerbi", {**ev, "Operation": ev.get("Activity")})
                label_use.add(ev)
            url = j.get("continuationUri") if j.get("continuationToken") else None
        per_day.append({"date": str(day), "count": n}); total += n
    ctx.data["_pbi_users"] = by_user
    ctx.data["_pbi_detail"] = ppm_activity.finish(detail)
    warnings = []
    if not total:
        warnings.append(f"The activity events API returned no events for {len(per_day)} days ({pages} pages, fields seen: {', '.join(sorted(keys)) or 'none'}), so who used Power BI is not shown.")
    if len(ws) >= 100000:
        warnings.append("The workspace list stopped at the 100,000 limit, so workspace counts by type are partial.")
    if estate_warn:
        warnings.append(estate_warn)
    warnings += list(dict.fromkeys(fabric_warn))
    return {"capacities": caps, "workspaces": len(ws), "workspacesByType": by_type, "activities": total, "warnings": warnings,
            "estate": estate, "fabric": fabric, "labelUse": label_use.result(),
            "byActivity": sorted(({"activity": k, "count": v} for k, v in acts.items()), key=lambda x: -x["count"])[:30],
            "perDay": per_day, "counts": {"capacities": len(caps), "workspaces": len(ws), "activities": total}}


# ---------------------------------------------------------------- Purview

AUDIT_TYPES = ("Audit.General", "Audit.Exchange", "Audit.SharePoint")
AUDIT_TYPES_ALLOWED = AUDIT_TYPES + ("Audit.AzureActiveDirectory",)


def _feed(ctx):
    """(base URL, publisher query) of this tenant's Management Activity feed."""
    tenant = ctx.tenant_id
    return f"{HOSTS['o365']}/api/v1.0/{tenant}/activity/feed", urllib.parse.urlencode({"PublisherIdentifier": tenant})


def _ensure_feed(ctx, base, pub, types):
    tok = ctx.tok("o365")
    subs = get_json(f"{base}/subscriptions/list?{pub}", tok)
    started = {s.get("contentType") for s in subs if str(s.get("status")).lower() == "enabled"}
    for ct in types:
        if ct not in started:
            http("POST", f"{base}/subscriptions/start?contentType={ct}&{pub}", tok, data=b"", headers={"Content-Length": "0"})


def _list_blobs(ctx, base, pub, ct, days, limit=None, on_found=None):
    """Blob addresses of one content type for the last `days` days, newest first. Stops after the day that brings the list to `limit`:
    a busy tenant has thousands of blobs a day, so older days would only be listed to be thrown away."""
    out, hold = [], ppm_http.Hold()
    for back in range(max(1, min(days, 7))):
        day = (now() - timedelta(days=back)).date()
        url, chunk = f"{base}/subscriptions/content?contentType={ct}&{pub}&startTime={day}T00:00:00&endTime={day}T23:59:59", []
        while url:
            _, body, hdr = http("GET", url, ctx.tok("o365"), retries=8, hold=hold)
            chunk += [i["contentUri"] for i in json.loads(body or "[]") if str(i.get("contentUri", "")).startswith(HOSTS["o365"] + "/")]
            url = hdr.get("NextPageUri")
            if on_found:
                on_found(len(out) + len(chunk))
        out += reversed(chunk)
        if limit and len(out) >= limit:
            break
    return out


def _read_blobs(ctx, uris, workers, on_event, on_progress):
    """Read blobs in parallel, a bounded batch at a time so memory stays flat, and give every event to `on_event` on this thread.

    Microsoft answers HTTP 429 when blobs are read too fast: ppm_http waits as long as Retry-After says and tries again (8 times), and the
    workers share one cool-down so a throttled blob slows all of them instead of all of them retrying into the same limit.
    A blob that still cannot be read is counted and skipped, so one throttled blob no longer stops the whole read.
    Returns (blobs lost, first error)."""
    hold = ppm_http.Hold()

    def one(uri):
        try:
            return get_json(uri, ctx.tok("o365"), timeout=15, retries=8, hold=hold, compress=True)
        except ApiError as e:
            return e
        except (ValueError, EOFError, OSError, ppm_http.HttpException) as e:  # a blob that arrives broken is lost, not fatal to the other thousands
            return ApiError(0, f"blob unreadable ({type(e).__name__})")
    lost, first, done = 0, "", 0
    workers = min(max(1, workers), 8)  # most blobs read in about a second, but some hang until the gateway gives up after 60 s: the short timeout drops them early and more workers hide the wait
    step = workers * 4
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for i in range(0, len(uris), step):
            for res in ex.map(one, uris[i:i + step]):
                done += 1
                if isinstance(res, ApiError):
                    lost, first = lost + 1, first or str(res)
                else:
                    for ev in res:
                        on_event(ev)
                on_progress(done, len(uris))
    return lost, first


# One-time pulls: a product that lives inside the audit feed is read on its own, deeper than the all-products sweep, and merged in.
PULLS = {
    "copilot": {"label": "Microsoft Copilot", "types": ["Audit.General"], "workloads": ["Copilot"]},
    "sharepoint": {"label": "SharePoint and OneDrive", "types": ["Audit.SharePoint"], "workloads": ["SharePoint", "OneDrive"]},
}


def pull_audit(ctx, source):
    """Read the audit feed for one product only: every blob in the window (up to `modules.purview.pull.maxBlobs`), keeping just that product's events."""
    spec = PULLS.get(source)
    if not spec:
        raise ApiError(400, "Choose one of: " + ", ".join(PULLS))
    pm = ctx.mod("purview").get("pull") or {}
    days, cap, workers = max(1, min(int(pm.get("days", 7)), 7)), max(1, int(pm.get("maxBlobs", 6000))), int(pm.get("parallel", 6))
    wanted = set(spec["workloads"])
    base, pub = _feed(ctx)
    _ensure_feed(ctx, base, pub, spec["types"])
    lists = {ct: _list_blobs(ctx, base, pub, ct, days, cap, lambda found: ctx.progress(f"pull:{source}", found, 0, "audit blobs listed so far")) for ct in spec["types"]}
    listed, planned = sum(len(u) for u in lists.values()), sum(min(len(u), cap) for u in lists.values())
    seen, users, ops, person, detail, recent, per_day = {}, {}, {}, {}, {}, [], {}
    per_day_w = {}
    label_ev = ppm_labels.Events()

    def handle(ev):
        w = ev.get("Workload")
        if w not in wanted:
            return
        label_ev.add(ev)
        uid = str(ev.get("UserId", "?"))
        seen[w] = seen.get(w, 0) + 1
        users.setdefault(w, set()).add(uid.lower())
        ops[(w, ev.get("Operation", "?"))] = ops.get((w, ev.get("Operation", "?")), 0) + 1
        t = ev.get("CreationTime")
        per_day[(t or "")[:10]] = per_day.get((t or "")[:10], 0) + 1
        day_w = per_day_w.setdefault(w, {})
        day_w[(t or "")[:10]] = day_w.get((t or "")[:10], 0) + 1
        if "@" in uid:
            rec = person.setdefault(uid.lower(), {}).setdefault(w, {"count": 0, "last": None})
            rec["count"] += 1
            if t and (not rec["last"] or t > rec["last"]):
                rec["last"] = t
            ppm_activity.add(detail, uid.lower(), ppm_activity.group_of(w), ev)
        recent.append({"time": t, "workload": w, "operation": ev.get("Operation"), "user": uid, "object": ev.get("ObjectId") or "",
                       "ip": ev.get("ClientIP") or "", "result": ev.get("ResultStatus") or ""})
        if len(recent) > 1000:
            recent.sort(key=lambda r: r["time"] or "", reverse=True)
            del recent[200:]

    read, lost, first, truncated, throttled0 = 0, 0, "", False, ppm_http.STATS["throttled"]
    label = f"{spec['label']}: audit blobs read"
    ctx.progress(f"pull:{source}", 0, planned, label)
    for ct, uris in lists.items():
        chosen = uris[:cap]
        truncated = truncated or len(uris) > cap
        bad, why = _read_blobs(ctx, chosen, workers, handle, lambda d, total, b=read: ctx.progress(f"pull:{source}", b + d, planned, label))
        lost, first, read = lost + bad, first or why, read + len(chosen)
    recent.sort(key=lambda r: r["time"] or "", reverse=True)
    return {"source": source, "label": spec["label"], "workloads": sorted(wanted), "days": days, "listed": listed, "read": read, "truncated": truncated,
            "failed": lost, "firstError": first, "throttled": ppm_http.STATS["throttled"] - throttled0, "events": sum(seen.values()),
            "byWorkload": [{"workload": w, "events": c, "users": len(users.get(w, ()))} for w, c in sorted(seen.items(), key=lambda x: -x[1])],
            "byOperation": [{"workload": k[0], "operation": k[1], "count": v} for k, v in sorted(ops.items(), key=lambda x: -x[1])[:300]],
            "perDay": [{"date": d, "count": c} for d, c in sorted(per_day.items())],
            "perDayByWorkload": {w: [{"date": d, "count": c} for d, c in sorted(days.items())] for w, days in per_day_w.items()}, "recent": recent[:100], "person": person, "detail": ppm_activity.finish(detail),
            "labelEvents": label_ev.result()}


def _audit_feed(ctx, m):
    """Unified audit feed. Audit.General carries Teams, Copilot, Power Platform, Dynamics, Forms, Planner and more;
    Exchange and SharePoint/OneDrive have their own content types. An empty `workloads` list keeps every workload."""
    base, pub = _feed(ctx)
    types = [t for t in (m.get("contentTypes") or AUDIT_TYPES) if t in AUDIT_TYPES_ALLOWED]
    _ensure_feed(ctx, base, pub, types)
    wanted = set(m.get("workloads") or [])
    seen, by_op, per_day, per_user, users_by_w, recent = {}, {}, {}, {}, {}, []
    per_day_w, last_w = {}, {}  # workload -> {day: events}, and workload -> newest event time: the latest-activity panels read these
    by_person = {}  # upn -> {workload: {count, last}}: the latest trace of each person in each app
    detail = {}  # upn -> {group: what they did and what went wrong} for Power Platform, Dynamics, SharePoint and Copilot
    max_blobs, days, workers = int(m.get("maxBlobs", 300)), int(m.get("auditDays", 3)), int(m.get("parallel", 4))
    label_ev = ppm_labels.Events()

    def handle(ev):
        w = ev.get("Workload", "?")
        uid = ev.get("UserId", "?")
        label_ev.add(ev)  # every workload: a label can be applied anywhere, whatever `workloads` keeps for the other figures
        seen[w] = seen.get(w, 0) + 1
        users_by_w.setdefault(w, set()).add(uid)
        if "@" in str(uid):
            rec = by_person.setdefault(str(uid).lower(), {}).setdefault(w, {"count": 0, "last": None})
            rec["count"] += 1
            t = ev.get("CreationTime")
            if t and (not rec["last"] or t > rec["last"]):
                rec["last"] = t
            grp = ppm_activity.group_of(w)
            if grp:
                ppm_activity.add(detail, str(uid).lower(), grp, ev)
        if wanted and w not in wanted:
            return
        key = (w, ev.get("Operation", "?"))
        by_op[key] = by_op.get(key, 0) + 1
        d = (ev.get("CreationTime") or "")[:10]
        per_day[d] = per_day.get(d, 0) + 1
        day_w = per_day_w.setdefault(w, {})
        day_w[d] = day_w.get(d, 0) + 1
        if ev.get("CreationTime") and str(ev["CreationTime"]) > last_w.get(w, ""):
            last_w[w] = str(ev["CreationTime"])
        per_user[uid] = per_user.get(uid, 0) + 1
        recent.append({"time": ev.get("CreationTime"), "workload": w, "operation": ev.get("Operation"),
                       "user": uid, "object": ev.get("ObjectId") or "", "ip": ev.get("ClientIP") or "",
                       "result": ev.get("ResultStatus") or ""})
        if len(recent) > 2000:  # keep memory flat: only the newest rows are shown
            recent.sort(key=lambda r: r["time"] or "", reverse=True)
            del recent[400:]

    # Each content type gets its own blob budget so Exchange and SharePoint are not starved by Audit.General.
    # Newest blobs first: when the budget runs out it is the oldest hours that are left out, not the latest.
    lists = {ct: _list_blobs(ctx, base, pub, ct, days, max_blobs) for ct in types}
    planned = sum(min(len(u), max_blobs) for u in lists.values())
    listed = sum(len(u) for u in lists.values())
    blobs, truncated, failed, first_error, throttled0 = 0, False, 0, "", ppm_http.STATS["throttled"]
    for ct, uris in lists.items():
        chosen = uris[:max_blobs]
        truncated = truncated or len(uris) > max_blobs
        lost, why = _read_blobs(ctx, chosen, workers, handle, lambda d, total, b=blobs: ctx.progress("purview", b + d, planned, "audit blobs read"))
        failed, first_error = failed + lost, first_error or why
        blobs += len(chosen)
    recent.sort(key=lambda r: r["time"] or "", reverse=True)
    ctx.data["_audit_users"] = by_person
    ctx.data["_audit_detail"] = ppm_activity.finish(detail)
    return {"events": sum(by_op.values()), "blobs": blobs, "truncated": truncated, "listed": listed, "failed": failed, "firstError": first_error,
            "throttled": ppm_http.STATS["throttled"] - throttled0, "contentTypes": types, "workloadsSeen": seen,
            "byWorkload": sorted(({"workload": w, "events": c, "users": len(users_by_w.get(w, ()))} for w, c in seen.items()),
                                 key=lambda x: -x["events"]),
            "byOperation": sorted(({"workload": k[0], "operation": k[1], "count": v} for k, v in by_op.items()),
                                  key=lambda x: -x["count"])[:300],
            "perDay": [{"date": d, "count": per_day[d]} for d in sorted(per_day)],
            "perDayByWorkload": {w: [{"date": d, "count": c} for d, c in sorted(days.items())] for w, days in per_day_w.items()}, "lastByWorkload": last_w,
            "topUsers": sorted(({"user": k, "count": v} for k, v in per_user.items()), key=lambda x: -x["count"])[:50],
            "recent": recent[:200], "labelEvents": label_ev.result()}


def _data_map(ctx, account):
    if not re.match(r"^[a-zA-Z0-9-]{3,63}$", account):
        raise ApiError(0, "dataMapAccount is not a valid Purview account name")
    url = f"https://{account}.purview.azure.com/datamap/api/search/query?api-version=2023-09-01"
    j = post_json(url, ctx.tok("purview"), {"keywords": "*", "limit": 1,
                                             "facets": [{"facet": "assetType", "count": 30}]})
    facets = (j.get("@search.facets") or {}).get("assetType") or []
    return {"account": account, "assets": j.get("@search.count"),
            "byAssetType": [{"type": f.get("value"), "count": f.get("count")} for f in facets]}


def collect_purview(ctx):
    m = ctx.mod("purview")
    out, errs = {"audit": None, "dataMap": None}, []
    try:
        out["audit"] = _audit_feed(ctx, m)
        a = out["audit"]
        if a["failed"]:
            errs.append(f"{a['failed']} of {a['blobs']} audit blobs could not be read ({a['firstError']}); Microsoft throttled {a['throttled']} requests. Counts are lower than the real totals.")
    except ApiError as e:
        errs.append(f"Audit feed: {e}")
    if m.get("dataMapAccount"):
        try:
            out["dataMap"] = _data_map(ctx, m["dataMapAccount"])
        except ApiError as e:
            errs.append(f"Data Map: {e}")
    if errs and not out["audit"] and not out["dataMap"]:
        raise ApiError(0, "; ".join(errs))
    out["warnings"] = errs
    out["counts"] = {"auditEvents": (out["audit"] or {}).get("events", 0), "assets": (out["dataMap"] or {}).get("assets") or 0}
    return out


# ---------------------------------------------------------------- Dataverse flow runs

def _dataverse_flow_names(base, tok, cap):
    """Dataverse workflow row id -> (display name, other ids that identify the same flow). Run rows carry the Dataverse row id; the flow inventory uses the Power Automate id."""
    for cols in ("workflowid,name,resourceid,workflowidunique", "workflowid,name,resourceid"):
        url = f"{base}/api/data/v9.2/workflows?" + urllib.parse.urlencode({"$select": cols, "$filter": "category eq 5"})
        try:
            out = {}
            for w in paged(url, tok, limit=cap, headers={"Prefer": "odata.maxpagesize=5000"}):
                alias = [str(w[k]).lower() for k in ("resourceid", "workflowidunique") if w.get(k)]
                out[str(w.get("workflowid") or "").lower()] = (w.get("name") or "", alias)
            return out
        except ApiError:
            continue
    raise ApiError(0, "the workflow table could not be read")


def collect_dataverse(ctx):
    """Experimental: reads the Dataverse 'flowrun' table (solution-aware cloud flows, ~28 day retention)."""
    m = ctx.mod("dataverse")
    envs = {e["id"]: e for e in ctx.data.get("platform", {}).get("environments", []) if e["instanceUrl"]}
    chosen = [envs[i] for i in (m.get("environments") or []) if i in envs] or list(envs.values())[:5]
    since = iso(now() - timedelta(days=int(m.get("days", 7))))
    cap, per_env, warnings = int(m.get("maxRuns", 20000)), [], []
    per_day, recent_runs = {}, []  # the latest-activity panel: runs and failures per day, and the newest runs
    run_index = {}  # lower-case flow id -> runs, failures and the latest error, for the person view
    for env in chosen:
        base = env["instanceUrl"].rstrip("/")
        if not base.startswith("https://") or not re.search(r"\.crm\d*\.dynamics\.com$", base):
            warnings.append(f"{env['name']}: unexpected Dataverse URL")
            continue
        tok = ctx.auth.token(base + "/.default")
        counts, per_flow, n = {}, {}, 0
        env_index = {}  # Dataverse flow id -> run counts for this environment
        env_recent = []
        try:
            url = f"{base}/api/data/v9.2/flowruns?" + urllib.parse.urlencode({"$filter": f"starttime ge {since}"})
            for r in paged(url, tok, limit=cap, headers={"Prefer": "odata.maxpagesize=5000"}):
                n += 1
                st = r.get("status") or "Unknown"
                counts[st] = counts.get(st, 0) + 1
                fid = r.get("workflowid") or r.get("_workflow_value") or r.get("cloudflowid") or "?"
                f = per_flow.setdefault(fid, {"flowId": fid, "name": r.get("name") or fid, "runs": 0, "failed": 0})
                f["runs"] += 1
                f["failed"] += st.lower() == "failed"
                ri = env_index.setdefault(str(fid).lower(), {"runs": 0, "failed": 0, "lastRun": None, "lastFailed": None, "lastError": ""})
                ri["runs"] += 1
                started = r.get("starttime")
                if started:
                    day = per_day.setdefault(started[:10], {"runs": 0, "failed": 0})
                    day["runs"] += 1
                    day["failed"] += st.lower() == "failed"
                    env_recent.append({"time": started, "end": r.get("endtime"), "status": st, "fid": str(fid).lower(), "name": r.get("name") or "",
                                       "error": str(r.get("errormessage") or r.get("errorcode") or "")[:200] if st.lower() == "failed" else ""})
                    if len(env_recent) > 600:
                        env_recent.sort(key=lambda x: x["time"], reverse=True)
                        del env_recent[100:]
                if started and (not ri["lastRun"] or started > ri["lastRun"]):
                    ri["lastRun"] = started
                if st.lower() == "failed":
                    ri["failed"] += 1
                    if started and (not ri["lastFailed"] or started > ri["lastFailed"]):
                        ri["lastFailed"] = started
                        ri["lastError"] = str(r.get("errormessage") or r.get("errorcode") or "")[:300]
        except ApiError as e:
            warnings.append(f"{env['name']}: {e}")
            continue
        try:
            names = _dataverse_flow_names(base, tok, cap)
        except ApiError as e:
            names = {}
            warnings.append(f"{env['name']}: flow names and ids not read, so runs cannot be matched to flows ({e})")
        for fid, f in per_flow.items():
            nm, alias = names.get(str(fid).lower(), ("", []))
            f["name"] = nm or f["name"]
            f["flowId"] = alias[0] if alias else fid
            f["otherIds"] = alias[1:]
        env_recent.sort(key=lambda x: x["time"], reverse=True)
        for rr in env_recent[:100]:
            rr["name"] = names.get(rr["fid"], ("", []))[0] or rr["name"]
            rr["env"] = env["name"]
            try:
                a, b = (datetime.strptime(x[:19], "%Y-%m-%dT%H:%M:%S") for x in (rr["time"], rr.pop("end") or ""))
                rr["took"] = f"{int((b - a).total_seconds())} s"
            except (ValueError, TypeError):
                rr["took"] = ""
        recent_runs.extend(env_recent[:100])
        for fid, ri in env_index.items():
            run_index.setdefault(fid, ri)
            for a in names.get(fid, ("", []))[1]:
                run_index.setdefault(a, ri)
        inv = {str(x.get("id", "")).lower() for x in ctx.data.get("platform", {}).get("flows", [])}
        matched = sum(1 for fid in env_index if ({fid} | set(names.get(fid, ("", []))[1])) & inv)
        per_env.append({"env": env["id"], "envName": env["name"], "runs": n, "byStatus": counts, "flowsWithRuns": len(env_index), "matchedToInventory": matched,
                        "topFlows": sorted(per_flow.values(), key=lambda x: -x["runs"])[:50]})
    if not per_env and warnings:
        raise ApiError(0, warnings[0])
    ctx.data["_flowruns"] = run_index
    recent_runs.sort(key=lambda x: x["time"], reverse=True)
    return {"days": int(m.get("days", 7)), "environments": per_env, "warnings": warnings,
            "perDay": [{"date": d, **v} for d, v in sorted(per_day.items())], "recent": [{k: v for k, v in r.items() if k != "fid"} for r in recent_runs[:40]],
            "counts": {"runs": sum(e["runs"] for e in per_env), "environments": len(per_env)}}


# ---------------------------------------------------------------- Power Automate service run history

_FAILED_FILTER = urllib.parse.quote("status eq 'Failed'")


def collect_flowhistory(ctx):
    """Failed runs for every Started or Suspended flow, from the Power Automate service (28 days kept).

    Dataverse records runs only for solution-aware flows, so it left most flows with no failures shown. This reads the admin run list of each flow:
    one call for its Failed runs and, when it has any, one for its newest runs. A flow that never failed costs one call.
    """
    m = ctx.mod("flowhistory")
    flows = (ctx.data.get("platform") or {}).get("flows") or []
    if not flows:
        raise ApiError(0, "the platform module has not read any flows yet")
    fh = ppm_flowhistory
    states = set(m.get("states") or ["Started", "Suspended"])
    days = max(1, min(int(m.get("days", fh.RETENTION_DAYS)), fh.RETENTION_DAYS))
    since, cap = iso(now() - timedelta(days=days)), int(m.get("failedCap", fh.FAILED_CAP))
    targets = [f for f in flows if f.get("state") in states]

    def one(f):
        url = (f"{HOSTS['flow']}/providers/Microsoft.ProcessSimple/scopes/admin/environments/{urllib.parse.quote(f['env'])}"
               f"/flows/{urllib.parse.quote(f['id'])}/runs?api-version=2016-11-01")
        tok = ctx.tok("flow")
        failed = get_json(f"{url}&$filter={_FAILED_FILTER}&$top={cap}", tok).get("value") or []
        sample = (get_json(f"{url}&$top={fh.SAMPLE}", tok).get("value") or []) if failed else None
        return fh.summarize(failed, sample, since, cap)

    history, errors, first, n = {}, 0, "", 0
    ctx.progress("flowhistory", 0, len(targets), "flows read")

    def safe(f):
        try:
            return f, one(f), None
        except ApiError as e:
            return f, None, str(e)
    with ThreadPoolExecutor(max_workers=max(1, int(m.get("parallel", 8)))) as ex:
        for fut in as_completed([ex.submit(safe, f) for f in targets]):
            f, s, err = fut.result()
            n += 1
            if err:
                errors += 1
                first = first or err
            elif s is not None:
                history[str(f["id"]).lower()] = s
            if n % 25 == 0:
                ctx.progress("flowhistory", n, len(targets), "flows read")
    if targets and errors == len(targets):
        raise ApiError(0, f"no flow's run history could be read (first: {first})")
    for f in flows:
        fh.apply_to_flow(f, history.get(str(f["id"]).lower()))
    ctx.data["_flowhistory"] = history
    failing = [s for s in history.values() if s["failed"]]
    warnings = [f"{errors} of {len(targets)} flows could not be read (first: {first})"] if errors else []
    return {"days": days, "checked": len(history), "skipped": len(flows) - len(targets), "failing": len(failing), "warnings": warnings,
            "counts": {"flows checked": len(history), "flows with failed runs": len(failing)}}


# ---------------------------------------------------------------- Data Lake (ADLS Gen2) history

_ACCT = re.compile(r"^[a-z0-9]{3,24}$")
_FS = re.compile(r"^[a-z0-9-]{3,63}$")
_PATH = re.compile(r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$")
_DFS_VER = {"x-ms-version": "2023-11-03"}


def collect_datalake(ctx):
    m = ctx.mod("datalake")
    acct, fs, path = m.get("account", ""), m.get("filesystem", "powerplatform"), m.get("path", "snapshots")
    if not (_ACCT.match(acct) and _FS.match(fs) and _PATH.match(path)):
        raise ApiError(0, "datalake account/filesystem/path are missing or invalid")
    host = f"https://{acct}.{HOSTS['dfs_suffix']}/{fs}"
    tok = ctx.tok("storage")
    summary = ctx.data.get("_summary")
    written = None
    if summary:
        t = now()
        name = f"{path}/{t:%Y/%m/%d}/summary-{t:%H%M%S}.json"
        body = json.dumps(summary).encode()
        http("PUT", f"{host}/{name}?resource=file", tok, headers=_DFS_VER, data=b"")
        http("PATCH", f"{host}/{name}?action=append&position=0", tok, data=body, headers=_DFS_VER)
        http("PATCH", f"{host}/{name}?action=flush&position={len(body)}", tok, data=b"", headers=_DFS_VER)
        written = name
    listing = get_json(f"{host}?resource=filesystem&recursive=true&directory={path}&maxResults=2000", tok, headers=_DFS_VER)
    files = sorted((p["name"] for p in listing.get("paths", []) if p["name"].endswith(".json")))
    latest_per_day = {}
    for n in files:
        latest_per_day[n.rsplit("/", 1)[0]] = n
    trend = []
    for n in list(latest_per_day.values())[-30:]:
        try:
            trend.append(get_json(f"{host}/{n}", tok, headers=_DFS_VER))
        except ApiError:
            continue
    return {"account": acct, "filesystem": fs, "path": path, "files": len(files), "lastWrite": written, "trend": trend,
            "counts": {"files": len(files)}}


# ---------------------------------------------------------------- per-user product sign-ins

def _slices(start, end, hours):
    """Consecutive (from, to) windows covering start..end, each `hours` long."""
    s = start
    while s < end:
        e = min(s + timedelta(hours=hours), end)
        yield s, e
        s = e


def collect_productusage(ctx):
    """Last successful sign-in per user to a product's resource (Dynamics 365 uses the Dataverse resource).

    Interactive and non-interactive sign-ins are both read because both count as activity. Entra keeps sign-in logs
    for 30 days, so this shows recent use only. Filtering on resourceId and signInEventTypes is unverified.

    The window is read in short time slices rather than as one long page chain: Graph expires a paging token after a few
    minutes (HTTP 410 "Skip token has expired"), which used to abort a pass part-way and made the total swing between runs.
    A slice that hits that is read again from its first page; one that still fails is skipped and reported.
    """
    m = ctx.mod("productusage")
    days = max(1, min(int(m.get("days", 30)), 30))
    cap = int(m.get("maxSignIns", 200000))
    hours = max(1, min(int(m.get("sliceHours", 12)), 720))
    keys = [k for k in (m.get("products") or list(ppm_signins.PRODUCTS)) if k in ppm_signins.PRODUCTS]
    index, warnings, n, capped = {}, [], 0, 0
    end = now()
    windows = list(_slices(end - timedelta(days=days), end, hours))
    steps, done = len(keys) * 2 * len(windows), 0
    for key in keys:
        rid = ppm_signins.PRODUCTS[key]["resourceIds"][0]
        # v1.0 returns interactive sign-ins only and has no signInEventTypes property (HTTP 400 seen on this tenant),
        # so the non-interactive pass uses the beta endpoint.
        for kind, version, extra in (("interactive", "v1.0", ""),
                                     ("non-interactive", "beta", " and signInEventTypes/any(t: t eq 'nonInteractiveUser')")):
            skipped, last_err = 0, None
            for i, (a, b) in enumerate(windows):
                done += 1
                if n >= cap:
                    capped += 1
                    continue
                flt = f"createdDateTime ge {iso(a)} and createdDateTime lt {iso(b)} and resourceId eq '{rid}'{extra}"
                url = f"{HOSTS['graph']}/{version}/auditLogs/signIns?" + urllib.parse.urlencode({
                    "$filter": flt, "$top": 1000, "$select": "createdDateTime,userPrincipalName,appDisplayName,status"})
                rows = None
                for attempt in range(3):
                    try:
                        rows = [s for s in paged(url, ctx.tok("graph"), timeout=240) if dig(s, "status.errorCode", 0) == 0]
                        break
                    except ApiError as e:
                        last_err = e
                        if e.status != 410:  # only an expired paging token is worth reading the slice again
                            break
                if rows is None:
                    skipped += 1
                    if last_err.status in (400, 401, 403):  # the same error would repeat on every slice
                        skipped += len(windows) - i - 1
                        done += len(windows) - i - 1
                        break
                    continue
                for s in rows:
                    n += 1
                    ppm_signins.add_event(index, key, s.get("userPrincipalName"), s.get("createdDateTime"), s.get("appDisplayName") or "")
                ctx.progress("productusage", done, steps, f"time slices read ({n:,} sign-ins)")
            if skipped:
                warnings.append(f"{ppm_signins.PRODUCTS[key]['label']} {kind} sign-ins: {skipped} of {len(windows)} time slices could not be read ({last_err}).")
    if capped:  # reaching the limit on the very last slice leaves nothing unread, so only skipped slices are worth a warning
        warnings.append(f"Stopped at the {cap:,} sign-in limit (maxSignIns): {capped} time slices were not read, so the newest sign-ins are missing.")
    ppm_signins.finish(index, "Microsoft Graph sign-in logs")
    return {"products": index, "days": days, "warnings": warnings,
            "counts": {"signIns": n, "users": sum(len(p["users"]) for p in index.values())}}


SCOPE_RE = re.compile(r"^(subscriptions|providers)/[\w\-:.]+(/[\w\-:.]+)*$")


def collect_guestauth(ctx):
    """Guests refused by a conditional access sign-in frequency check (errors 70043 and 70044), folded into counts per person, day, app and home organisation.

    Beta endpoint: v1.0 has no userType to filter on (HTTP 400 seen on this tenant) and no non-interactive events. Verified 2026-12-02: `userType eq 'guest'` with the
    error code and, for 70043, `signInEventTypes/any(t: t eq 'nonInteractiveUser')` returns rows in a few seconds when the window is a day or less. Read in short slices
    (a paging token expires after a few minutes) and in parallel; a slice that still fails is skipped and reported.
    """
    m = ctx.mod("guestauth")
    days = max(1, min(int(m.get("days", 14)), 30))
    cap = int(m.get("maxEvents", 250000))
    hours = max(1, min(int(m.get("sliceHours", 6)), 24))
    end = now()
    start = end - timedelta(days=days)
    jobs = [(a, b, code, extra) for a, b in _slices(start, end, hours)
            for code, extra in ((70043, " and signInEventTypes/any(t: t eq 'nonInteractiveUser')"), (70044, " and signInEventTypes/any(t: t eq 'interactiveUser')"))]
    acc, warnings, done, failed, first_err = ppm_guestauth.Acc(), [], 0, 0, None

    def read(job):
        a, b, code, extra = job
        flt = f"createdDateTime ge {iso(a)} and createdDateTime lt {iso(b)} and userType eq 'guest' and status/errorCode eq {code}{extra}"
        url = f"{HOSTS['graph']}/beta/auditLogs/signIns?" + urllib.parse.urlencode({"$filter": flt, "$top": 1000, "$select": ppm_guestauth.FIELDS})
        err = None
        for _ in range(3):
            try:
                return [ppm_guestauth.slim(s) for s in paged(url, ctx.tok("graph"), timeout=240)], None
            except ApiError as e:
                err = e
                if e.status != 410:
                    break
        return None, err
    ctx.progress("guestauth", 0, len(jobs), "time slices read")
    with ThreadPoolExecutor(max_workers=max(1, int(m.get("parallel", 3)))) as ex:
        for fut in as_completed([ex.submit(read, j) for j in jobs]):
            rows, err = fut.result()
            done += 1
            if err:
                failed += 1
                first_err = first_err or err
            elif acc.n < cap:
                for ev in rows:
                    acc.add(ev)
            if done % 5 == 0:
                ctx.progress("guestauth", done, len(jobs), f"time slices read ({acc.n:,} sign-ins)")
    if failed == len(jobs):
        raise first_err
    if failed:
        warnings.append(f"{failed} of {len(jobs)} time slices could not be read ({first_err}).")
    if acc.n >= cap:
        warnings.append(f"Stopped adding at the {cap:,} event limit (maxEvents): the totals are a lower bound.")
    out = ppm_guestauth.finish(acc, days, iso(start), iso(end))
    out["warnings"] = warnings
    return out


def _cost_post(url, tok, body, waits=(30, 60, 90, 120)):
    """Cost Management throttles hard (429 with a long Retry-After); wait it out a few times before giving up on the scope."""
    for w in waits + (None,):
        try:
            return post_json(url, tok, body)
        except ApiError as e:
            if e.status != 429 or w is None:
                raise
            ppm_http.SLEEP(w)


def collect_costmgmt(ctx):
    """What Power Platform and Copilot pay-as-you-go cost in Azure, from Cost Management (read-only; the query is a POST by design).

    Reads each scope in modules.costmgmt.scopes, or every enabled subscription the app can see. Needs Cost Management Reader on the scope.
    Unverified against this tenant: which ServiceName and MeterCategory values the Power Platform meters use, so the lines are picked by a
    pattern (modules.costmgmt.match) and the Copilot Studio credits are the cost divided by the per-credit rate.
    """
    m = ctx.mod("costmgmt")
    days = max(1, min(int(m.get("days", 90)), 365))
    tok = ctx.tok("arm")
    names, warnings = {}, []
    labels = {str(k).strip().strip("/"): str(v)[:40] for k, v in (m.get("labels") or {}).items()}
    scopes = [str(s).strip().strip("/") for s in (m.get("scopes") or []) if str(s).strip()]
    bad = [s for s in scopes if not SCOPE_RE.match(s)]
    if bad:
        raise ApiError(400, f"modules.costmgmt.scopes has an entry that is not a scope path: {bad[0]}")
    if not scopes:
        for s in paged(f"{HOSTS['arm']}/subscriptions?api-version=2022-12-01", tok):
            if s.get("subscriptionId") and s.get("state", "Enabled") == "Enabled":
                scopes.append(f"subscriptions/{s['subscriptionId']}")
                names[scopes[-1]] = s.get("displayName") or ""
    if not scopes:
        raise ApiError(404, "The app can see no Azure subscription. Give it Cost Management Reader on one, or list a scope in modules.costmgmt.scopes.")
    end = now()
    body = {"type": "Usage", "timeframe": "Custom", "timePeriod": {"from": (end - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z"), "to": iso(end)},
            "dataset": {"granularity": "Monthly", "aggregation": {"totalCost": {"name": "PreTaxCost", "function": "Sum"}},
                        "grouping": [{"type": "Dimension", "name": "ServiceName"}, {"type": "Dimension", "name": "MeterCategory"}]}}
    rows, read, first_err = [], [], None
    ctx.progress("costmgmt", 0, len(scopes), "scopes read")
    for i, scope in enumerate(scopes):
        url, got, pages = f"{HOSTS['arm']}/{scope}/providers/Microsoft.CostManagement/query?api-version=2023-11-01", [], 0
        try:
            while url and pages < 20:
                j = _cost_post(url, tok, body)
                got += ppm_spend.parse_query(j)
                url, pages = dig(j, "properties.nextLink"), pages + 1
            rows += got
            read.append({"scope": scope, "name": names.get(scope, ""), "label": labels.get(scope, ""), "rows": len(got), "cost": round(sum(float(ppm_spend._first(r, ppm_spend.COST_COLS) or 0) for r in got), 2)})
        except ApiError as e:
            first_err = first_err or e
            read.append({"scope": scope, "name": names.get(scope, ""), "label": labels.get(scope, ""), "rows": 0, "cost": 0, "error": str(e)[:200]})
            warnings.append(f"{scope}: {e}")
        ctx.progress("costmgmt", i + 1, len(scopes), "scopes read")
    if first_err and len(warnings) == len(scopes):
        raise first_err
    s = ppm_spend.summarize(rows, m.get("match") or ppm_spend.DEFAULT_MATCH, float((ctx.cfg.get("pricing") or {}).get("copilotCreditUsd", ppm_spend.CREDIT_USD)))
    return {**s, "days": days, "scopes": read, "warnings": warnings,
            "counts": {"scopes": len(read) - len(warnings), "lines": len(s["lines"]), "powerPlatformAndCopilotCost": s["matched"]}}


def collect_capacity(ctx):
    """Dataverse storage used by each environment (database, file, log), from the Power Platform admin API.

    `$expand=properties.capacity` and its fields were verified on this tenant 2026-12-07. The tenant entitlement (what Microsoft grants against what is used)
    comes from api.powerplatform.com/licensing/tenantCapacity, also verified 2026-12-07; if it is refused the per-environment figures still show.
    Copilot Studio credits are not in either response.
    """
    envs = list(paged(f"{HOSTS['bap']}/providers/Microsoft.BusinessAppPlatform/scopes/admin/environments?api-version=2020-10-01&$expand=properties.capacity", ctx.tok("bap")))
    rows = ppm_spend.capacity_rows(envs)
    totals = ppm_spend.capacity_totals(rows)
    warnings = [] if totals["reported"] else ["No environment returned capacity figures: the $expand=properties.capacity request may not be supported for this account."]
    tenant = None
    try:
        tenant = ppm_spend.tenant_capacity(get_json(f"{HOSTS['ppapi']}/licensing/tenantCapacity?api-version=2022-03-01-preview", ctx.tok("ppapi")))
    except ApiError as e:
        warnings.append(f"Tenant entitlement not read: {e}")
    counts = {"environments": totals["environments"], "reported": totals["reported"]}
    for t in (tenant or {}).get("types", []):
        counts[f"entitled_{t['type']}_gb"] = t["entitled"]
    return {"environments": rows, "totals": totals, "tenant": tenant, "unit": "GB", "warnings": warnings, "counts": counts}


LABEL_DEF_URLS = ("/beta/security/informationProtection/sensitivityLabels", "/v1.0/security/informationProtection/sensitivityLabels")


def _label_definitions(ctx):
    """The organisation's sensitivity labels. The beta endpoint and its field names are from Microsoft's documentation (application permission InformationProtectionPolicy.Read.All); not yet seen answering for this tenant."""
    tok, last = ctx.tok("graph"), None
    for path in LABEL_DEF_URLS:
        try:
            items = list(paged(f"{HOSTS['graph']}{path}", tok))
        except ApiError as e:
            last = e
            if e.status in (404, 400):
                continue
            raise
        by_id = {str(i.get("id") or "").lower(): i for i in items}
        out = []
        for i in items:
            par = i.get("parent") or {}
            out.append({"id": str(i.get("id") or "").lower(), "name": str(i.get("name") or "")[:120], "tooltip": str(i.get("tooltip") or "")[:300], "color": str(i.get("color") or "")[:20],
                        "sensitivity": i.get("sensitivity"), "isActive": i.get("isActive"), "isAppliable": i.get("isAppliable"), "hasProtection": i.get("hasProtection"),
                        "contentFormats": [str(x) for x in (i.get("contentFormats") or [])][:10],
                        "parent": str(par.get("name") or (by_id.get(str(par.get("id") or "").lower()) or {}).get("name") or "")[:120]})
        return out
    raise last or ApiError(404, "The label list endpoint answered nothing.")


def _labelled_groups(ctx, m):
    """Microsoft 365 groups and Teams (the containers a label can be set on) and the label each carries. Security groups cannot carry a label."""
    url = f"{HOSTS['graph']}/v1.0/groups?" + urllib.parse.urlencode({"$select": "id,displayName,assignedLabels,groupTypes,resourceProvisioningOptions,visibility", "$filter": "groupTypes/any(c:c eq 'Unified')", "$top": 999})
    cap = max(1, int(m.get("maxGroups", 200000)))
    total = teams = labeled = teams_labeled = public_unlabeled = 0
    by, lab_s, un_pub, un_priv = {}, [], [], []
    for g in paged(url, ctx.tok("graph"), limit=cap, headers={"ConsistencyLevel": "eventual"}):
        total += 1
        team = "Team" in (g.get("resourceProvisioningOptions") or [])
        public = str(g.get("visibility") or "").lower() == "public"
        teams += team
        labs = [x for x in (g.get("assignedLabels") or []) if isinstance(x, dict) and x.get("labelId")]
        row = {"name": str(g.get("displayName") or "")[:120], "kind": "Team" if team else "Microsoft 365 group", "visibility": g.get("visibility") or ""}
        if labs:
            labeled += 1
            teams_labeled += team
            for x in labs:
                e = by.setdefault(str(x["labelId"]).lower(), {"name": str(x.get("displayName") or "")[:120], "groups": 0, "teams": 0, "public": 0})
                e["groups"] += 1
                e["teams"] += team
                e["public"] += public
            if len(lab_s) < 200:
                lab_s.append({**row, "label": str(labs[0].get("displayName") or "")[:120]})
        else:
            public_unlabeled += public
            keep = un_pub if public else un_priv
            if len(keep) < 150:
                keep.append(row)
    return {"state": "ok", "total": total, "teams": teams, "labeled": labeled, "teamsLabeled": teams_labeled, "publicUnlabeled": public_unlabeled, "byLabel": by,
            "labeledSample": lab_s, "unlabeledSample": un_pub + un_priv, "capped": total >= cap}


def collect_labels(ctx):
    """Purview sensitivity labels: the label definitions and the Microsoft 365 groups and Teams that carry one (both Microsoft Graph, read only).

    Needs InformationProtectionPolicy.Read.All for the definitions and Group.Read.All (or Directory.Read.All) for the groups. Each part is reported on its own:
    one that fails is shown as failed with its reason, and the page still shows the rest. Label events come from the Purview and Power BI modules.
    """
    m = ctx.mod("labels")
    out, warnings, first = {"definitions": {"state": "error", "labels": []}, "groups": {"state": "error"}, "asOf": iso(now())}, [], None
    try:
        out["definitions"] = {"state": "ok", "labels": _label_definitions(ctx)}
    except ApiError as e:
        first = first or e
        hint = " The app needs the InformationProtectionPolicy.Read.All application permission (admin consent)." if e.status in (401, 403) else ""
        out["definitions"]["error"] = (str(e) + hint)[:400]
        warnings.append(f"Label definitions: {e}.{hint}")
    ctx.progress("labels", 1, 2, "parts read")
    try:
        out["groups"] = _labelled_groups(ctx, m)
        if out["groups"]["capped"]:
            warnings.append(f"The group list stopped at {out['groups']['total']:,} groups (modules.labels.maxGroups).")
    except ApiError as e:
        first = first or e
        out["groups"]["error"] = str(e)[:300]
        warnings.append(f"Groups: {e}")
    if out["definitions"]["state"] == "error" and out["groups"]["state"] == "error":
        raise first
    out["warnings"] = warnings
    out["counts"] = {"labels": len(out["definitions"]["labels"]), "groups": out["groups"].get("total", 0), "labelledGroups": out["groups"].get("labeled", 0)}
    return out


def collect_azuretags(ctx):
    """Azure resource tags on every subscription the app can read (read only): subscription, resource group and resource tags, and how many data resources carry the classification tag.

    Needs the Reader role on each subscription. List subscriptions in modules.azuretags.subscriptions, or the app reads every enabled subscription it can see.
    A tag value that looks like a secret is counted but never stored. Standard: modules.azuretags.standardKey / standardValues (default Classification = public | private | sensitive).
    """
    m = ctx.mod("azuretags")
    tok = ctx.tok("arm")
    listed = [str(s).strip() for s in (m.get("subscriptions") or []) if str(s).strip()]
    bad = [s for s in listed if not GUID_RE.match(s)]
    if bad:
        raise ApiError(400, f"modules.azuretags.subscriptions has an entry that is not a subscription id: {bad[0]}")
    subs = []
    for s in paged(f"{HOSTS['arm']}/subscriptions?api-version=2022-12-01", tok):
        sid = str(s.get("subscriptionId") or "").lower()
        if sid and (sid in [x.lower() for x in listed] if listed else s.get("state", "Enabled") == "Enabled"):
            subs.append({"id": sid, "name": s.get("displayName") or "", "state": s.get("state") or "", "tags": s.get("tags") or {}})
    if not subs:
        raise ApiError(404, "The app can see no Azure subscription. Give it the Reader role on one, or list it in modules.azuretags.subscriptions.")
    cap = max(1, int(m.get("maxResources", 150000)))
    resources, groups, warnings, first = [], [], [], None
    ctx.progress("azuretags", 0, len(subs), "subscriptions read")
    for i, s in enumerate(subs):
        base = f"{HOSTS['arm']}/subscriptions/{s['id']}"
        g0, r0 = len(groups), len(resources)
        try:
            for g in paged(f"{base}/resourcegroups?api-version=2021-04-01", tok):
                groups.append({"sub": s["id"], "name": str(g.get("name") or ""), "tags": g.get("tags") or {}})
            for r in paged(f"{base}/resources?api-version=2021-04-01", tok, limit=cap - len(resources)):
                m_id = re.search(r"/resourcegroups/([^/]+)/", str(r.get("id") or ""), re.I)
                resources.append({"sub": s["id"], "name": str(r.get("name") or ""), "type": str(r.get("type") or ""), "rg": m_id.group(1) if m_id else "", "location": r.get("location") or "", "tags": r.get("tags") or {}})
            if (len(groups), len(resources)) == (g0, r0):  # Azure answers an empty list, not an error, to a caller who may not read the subscription's resources
                raise ApiError(403, "no resource groups or resources were returned (the app can see the subscription but probably has no Reader role on it)")
            if len(groups) > g0 and len(resources) == r0:
                s["note"] = "Resource groups were read but no resources: the app can list resource groups but probably lacks the Reader role that lists resources."
                warnings.append(f"{s['name'] or s['id']}: {s['note']}")
        except ApiError as e:
            first = first or e
            s["error"] = str(e)[:300]
            warnings.append(f"{s['name'] or s['id']}: {e}")
        if len(resources) >= cap:
            warnings.append(f"Stopped at {cap:,} resources (modules.azuretags.maxResources); later subscriptions are not read.")
            break
        ctx.progress("azuretags", i + 1, len(subs), "subscriptions read")
    if first and all(s.get("error") for s in subs):
        raise ApiError(first.status, f"{first}. The app needs the Reader role on the subscription.")
    out = ppm_tags.build(resources, groups, subs, m)
    out["warnings"] = warnings
    out["asOf"] = iso(now())
    out["counts"] = {"subscriptions": sum(1 for s in subs if not s.get("error")), "resources": out["totals"]["resources"], "dataResources": out["totals"]["dataResources"], "classified": out["totals"]["classified"]}
    return out


def collect_azure(ctx):
    """Azure overview per subscription (read only): resource groups with their tags, Advisor recommendations and daily cost by resource group and service.

    Each part is read on its own and a part the app may not read is reported against the subscription, so the page still shows the rest. Needs Reader for the
    resource groups and Advisor, and Cost Management Reader for cost. List subscriptions in modules.azure.subscriptions, or every enabled one the app can see is read.
    Unverified: the ResourceGroupName cost dimension and the Advisor field names other than category (from Microsoft's reference, not yet seen on this tenant).
    """
    m = ctx.mod("azure")
    tok = ctx.tok("arm")
    listed = [str(s).strip().lower() for s in (m.get("subscriptions") or []) if str(s).strip()]
    bad = [s for s in listed if not GUID_RE.match(s)]
    if bad:
        raise ApiError(400, f"modules.azure.subscriptions has an entry that is not a subscription id: {bad[0]}")
    days = max(7, min(int(m.get("days", 90)), 365))
    subs = []
    for s in paged(f"{HOSTS['arm']}/subscriptions?api-version=2022-12-01", tok):
        sid = str(s.get("subscriptionId") or "").lower()
        if sid and (sid in listed if listed else s.get("state", "Enabled") == "Enabled"):
            subs.append({"id": sid, "name": s.get("displayName") or "", "state": s.get("state") or "", "errors": {}})
    if not subs:
        raise ApiError(404, "The app can see no Azure subscription. Give it the Reader role on one, or list it in modules.azure.subscriptions.")
    end = now()
    body = {"type": "Usage", "timeframe": "Custom", "timePeriod": {"from": (end - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z"), "to": iso(end)},
            "dataset": {"granularity": "Daily", "aggregation": {"totalCost": {"name": "PreTaxCost", "function": "Sum"}},
                        "grouping": [{"type": "Dimension", "name": "ResourceGroupName"}, {"type": "Dimension", "name": "ServiceName"}]}}
    groups, advisor, agg, warnings, parts_ok = [], [], ppm_azure.CostAgg(), [], 0
    cap = max(1, int(m.get("maxAdvisor", 5000)))
    ctx.progress("azure", 0, len(subs), "subscriptions read")
    for i, s in enumerate(subs):
        base = f"{HOSTS['arm']}/subscriptions/{s['id']}"
        try:
            for g in paged(f"{base}/resourcegroups?api-version=2021-04-01", tok):
                groups.append({"sub": s["id"], "name": str(g.get("name") or ""), "location": g.get("location") or "", "tags": g.get("tags") or {}})
            parts_ok += 1
        except ApiError as e:
            s["errors"]["resource groups"] = str(e)[:300]
        try:
            for a in paged(f"{base}/providers/Microsoft.Advisor/recommendations?api-version=2023-01-01", tok, limit=max(1, cap - len(advisor))):
                advisor.append(ppm_azure.advisor_item(a, s["id"]))
            parts_ok += 1
        except ApiError as e:
            s["errors"]["Advisor"] = str(e)[:300]
        url, pages = f"{base}/providers/Microsoft.CostManagement/query?api-version=2023-11-01", 0
        try:
            while url and pages < 40:
                j = _cost_post(url, tok, body)
                agg.add(ppm_spend.parse_query(j), s["id"])
                url, pages = dig(j, "properties.nextLink"), pages + 1
            parts_ok += 1
            if url:
                warnings.append(f"{s['name'] or s['id']}: cost stopped after {pages} pages; the figures are partial.")
        except ApiError as e:
            s["errors"]["cost"] = str(e)[:300]
        for part, why in s["errors"].items():
            warnings.append(f"{s['name'] or s['id']}: {part} not read ({why})")
        ctx.progress("azure", i + 1, len(subs), "subscriptions read")
    if not parts_ok:
        raise ApiError(403, "No part of any subscription could be read. The app needs the Reader role (and Cost Management Reader for cost) on the subscription.")
    counts = None
    try:
        inv = _azure_inventory(tok, [s["id"] for s in subs], int(m.get("maxResourcesPerSubscription", ppm_azureinv.ROWS_KEEP)))
        ctx.data["_azure_inventory"] = inv.result()
        counts = {sid: len(v["resources"]) for sid, v in ctx.data["_azure_inventory"].items()}
        for s in subs:
            counts.setdefault(s["id"], 0)
            if not counts[s["id"]] and any(g["sub"] == s["id"] for g in groups):
                warnings.append(f"{s['name'] or s['id']}: no resources were listed. Its resource groups may be empty, or the app lacks the Reader role that lists resources.")
            if inv.dropped.get(s["id"]):
                warnings.append(f"{s['name'] or s['id']}: {inv.dropped[s['id']]:,} resources beyond the first {inv.cap:,} are not shown in the visualizer.")
    except ApiError as e:
        warnings.append(f"Resources were not listed ({e}).")
    return ppm_azure.build(subs, groups, advisor, agg.result(), days, warnings, counts) | {"asOf": iso(now())}


def _azure_inventory(tok, sub_ids, cap):
    """Every resource in the subscriptions through Azure Resource Graph (a read-only query, sent as a POST by design), with the ids their settings name, to draw links."""
    inv = ppm_azureinv.Inventory(cap)
    body = {"subscriptions": sub_ids, "query": "Resources | project id, name, type, location, resourceGroup, subscriptionId, kind, sku, tags, properties, managedBy",
            "options": {"$top": 1000, "resultFormat": "objectArray"}}
    for _ in range(100):
        j = post_json(f"{HOSTS['arm']}/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01", tok, body)
        for r in j.get("data") or []:
            inv.add(r)
        skip = j.get("$skipToken")
        if not skip:
            break
        body["options"]["$skipToken"] = skip
    return inv


COLLECTORS = {
    "platform": collect_platform,
    "capacity": collect_capacity,
    "costmgmt": collect_costmgmt,
    "servicenow": lambda ctx: ppm_snow.collect(ctx),
    "tableau": lambda ctx: ppm_tableau.collect(ctx),
    "licensing": collect_licensing,
    "usage": collect_usage,
    "productusage": collect_productusage,
    "guestauth": collect_guestauth,
    "powerbi": collect_powerbi,
    "pbisources": collect_pbisources,
    "pbigateways": collect_pbigateways,
    "purview": collect_purview,
    "labels": collect_labels,
    "azuretags": collect_azuretags,
    "azure": collect_azure,
    "dataverse": collect_dataverse,
    "flowhistory": collect_flowhistory,
    "datalake": collect_datalake,
}
