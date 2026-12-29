"""One person's activity inside one product: what they built, ran, opened or changed, and what went wrong.

Each view is shaped the same way so one page can draw all of them:
    {product, title, available, who, sources[{name, ok, note}], stats[{label, value, note}], problems[{kind, text, time, tone}],
     sections[{id, title, help, columns[{key, label, kind}], rows[]}], last, notes[]}
Column kinds: text, num, time, pill (reads row[key] and row[key + "_tone"]).
Pure functions over what the collectors stored. A source that was not collected is reported as missing, never shown as "no use".
"""
import re

import ppm_copilot
import ppm_dlp
import ppm_flowhistory

ROWS = 200
LICENCE = {
    "powerbi": re.compile(r"POWER_?BI|PBI|FABRIC", re.I),
    "dynamics": re.compile(r"DYN365|DYNAMICS", re.I),
    "copilot": re.compile(r"COPILOT", re.I),
}
SHARING_OP = re.compile(r"shar|link|permission|invite|admin|anonymous", re.I)
TITLES = {"powerplatform": "Power Platform", "powerbi": "Power BI & Fabric", "dynamics": "Dynamics 365", "sharepoint": "SharePoint",
          "copilot": "Microsoft Copilot", "m365": "Microsoft 365"}
ADMIN_WORKLOADS = {"Endpoint", "PublicEndpoint", "MicrosoftDefenderForEndpoint", "SecurityComplianceCenter", "ThreatIntelligence", "AzureActiveDirectory",
                   "PowerPlatformAdmin", "PowerPlatformAdminDlp", "PowerApps", "MicrosoftFlow", "PowerPlatform", "PowerBI", "CRM"}
ERROR_KIND = {"inactive-token": "the sign-in token expired from inactivity", "unauthorized": "the connection is no longer authorised", "other": "an unspecified error"}


def _low(s):
    return str(s or "").strip().lower()


PROBLEMS_HELP = {
    "powerplatform": "Things that stopped or broke what this person tried to do: suspended flows, flows or apps that break a DLP policy, connections in error, failed or blocked sign-ins to the Power Automate and Power Apps portals, and audit events with a failed or blocked result.",
    "powerbi": "Power BI activity that failed, from the Power BI activity log.",
    "dynamics": "Dynamics 365 audit events with a failed or blocked result.",
    "sharepoint": "SharePoint and OneDrive events with a failed or blocked result, such as access denied.",
    "copilot": "Copilot requests that were blocked or could not complete: prompts Copilot flagged, and files or sites it could not use because of a policy or permission. These appear only if Microsoft records them in the audit log.",
    "m365": "Microsoft 365 apps other than the ones with their own section: nothing is collected here that counts as an error.",
}


def _latest(*times):
    found = [t for t in times if t]
    return max(found) if found else None


def _col(key, label, kind="text"):
    return {"key": key, "label": label, "kind": kind}


def _sec(sid, title, columns, rows, help="", total=None):
    title = re.sub(r"\s*\(\d+\)$", "", title)  # the page shows the row count beside the title
    return {"id": sid, "title": title, "help": help, "columns": columns, "rows": rows[:ROWS], "total": len(rows) if total is None else total}


def _source(name, ok, note=""):
    return {"name": name, "ok": bool(ok), "note": note}


def _stat(label, value, note=""):
    return {"label": label, "value": value, "note": note}


def _who(upn, src):
    key = _low(upn)
    directory = src.get("directory") or {}
    uid, entry = next(((i, u) for i, u in directory.items() if _low(u.get("upn")) == key), (None, None))
    lic = next((u for u in (src.get("lic") or []) if _low(u.get("upn")) == key), None)
    if not entry and not lic:
        return None
    who = entry or lic
    return {"id": uid or (lic or {}).get("id"), "upn": who.get("upn", upn), "name": who.get("name", ""), "dept": who.get("dept", ""),
            "enabled": who.get("enabled", True), "skus": list((entry or {}).get("skus") or (lic or {}).get("skus") or []),
            "lastSignIn": (entry or lic or {}).get("last") or (entry or lic or {}).get("lastSignIn")}


def _problem(kind, text, time=None, tone="warn"):
    return {"kind": kind, "text": text, "time": time, "tone": tone}


def _sorted_problems(items):
    return sorted(items, key=lambda p: p["time"] or "", reverse=True)


def _ops_rows(bucket):
    return sorted(({"op": o, "count": v["count"], "last": v["last"]} for o, v in (bucket or {}).get("ops", {}).items()), key=lambda r: -r["count"])


def _recent_rows(bucket):
    return [{"time": e.get("time"), "op": e.get("op"), "object": e.get("object") or "", "result": (e.get("result") or "") + (f": {e['detail']}" if e.get("detail") else ""), "ip": e.get("ip") or ""}
            for e in (bucket or {}).get("recent", [])]


def _audit_problems(bucket, label):
    kind = lambda e: {"blocked": "Blocked", "denied": "Blocked", "failed": "Failed", "failure": "Failed"}.get(str(e.get("result") or "").lower(), "Flagged in the audit log")
    return [_problem(kind(e), f"{e.get('op')}{' on ' + e['object'] if e.get('object') else ''}"
                     f"{' - ' + e['result'] if e.get('result') else ''}{': ' + e['detail'] if e.get('detail') else ''} ({label})", e.get("time"), "warn") for e in (bucket or {}).get("problems", [])]


def _base(product, who, sources, stats, problems, sections, notes=None, last=None, observations=None):
    return {"product": product, "title": TITLES[product], "available": any(s["ok"] for s in sources), "who": who, "sources": sources, "stats": stats,
            "problems": _sorted_problems(problems), "problemsHelp": PROBLEMS_HELP[product], "observations": _sorted_problems(observations or []),
            "sections": [s for s in sections if s], "last": last, "notes": notes or []}


def _conn_name(c):
    return re.sub(r"^shared_", "", str(c or ""))


# ---------------------------------------------------------------- Power Platform

def _dlp_judge(platform):
    pols = []
    for d in (platform or {}).get("dlp") or []:
        if d.get("groups"):
            pols.append({**d, "lookup": {c: cls for cls, ids in d["groups"].items() for c in ids}})

    def classes(env_id, connector):
        return sorted({ppm_dlp.LABEL.get(ppm_dlp.classify(p, connector), "") for p in pols if ppm_dlp.applies(p, env_id) and ppm_dlp.classify(p, connector)} - {""})

    def violations(env_id, connectors):
        out = []
        for p in pols:
            if not ppm_dlp.applies(p, env_id):
                continue
            cls = {c: ppm_dlp.classify(p, c) for c in connectors}
            cls = {c: v for c, v in cls.items() if v}
            blocked = [c for c, v in cls.items() if v == "Blocked"]
            if blocked:
                out.append((p["name"], "uses a blocked connector", blocked))
            elif "Confidential" in cls.values() and "General" in cls.values():
                out.append((p["name"], "mixes Business and Non-business connectors", sorted(cls)))
        return out
    return classes, violations, bool(pols)


def powerplatform(upn, src):
    who = _who(upn, src)
    if not who:
        return None
    key, uid = _low(upn), who["id"]
    plat, usage, fail = src.get("platform"), src.get("usage"), src.get("usage_fail")
    detail = src.get("audit_detail")
    bucket = ((detail or {}).get(key) or {}).get("powerplatform")
    runs = src.get("flowruns")
    sources = [_source("Flows, apps and connections", plat, "Platform inventory"), _source("Portal sign-ins", usage is not None, "Entra sign-in logs"),
               _source("Audit log detail", detail is not None, "Purview audit log"), _source("Flow run history", runs is not None, "Power Automate service (all flows) and Dataverse")]
    mine = lambda x: _low(x.get("ownerUpn")) == key or bool(uid and x.get("ownerId") == uid)
    flows = [f for f in (plat or {}).get("flows", []) if mine(f)]
    apps = [a for a in (plat or {}).get("apps", []) if mine(a)]
    conns = [c for c in (plat or {}).get("connections", []) if _low(c.get("createdByUpn")) == key or bool(uid and c.get("createdById") == uid)]
    customs = [c for c in (plat or {}).get("customConnectors", []) if _low(c.get("createdByUpn")) == key]
    classes, violations, has_dlp = _dlp_judge(plat)
    problems = []

    flow_rows = []
    for f in sorted(flows, key=lambda x: x.get("modified") or "", reverse=True):
        ri = (runs or {}).get(_low(f["id"])) or {}
        nfail = ppm_flowhistory.failures(ri)
        flow_rows.append({"name": f["name"], "env": f["envName"], "state": f["state"], "state_tone": "risk" if f["state"] == "Suspended" else "warn" if f["state"] == "Stopped" else "ok",
                          "trigger": f.get("trigger") or "", "connectors": ", ".join(_conn_name(c) for c in f.get("connectors", [])),
                          "premium": "Premium" if f.get("premium") else "", "runs": ri.get("runs"), "failed": (f"{nfail}+" if ri.get("failed28Capped") else nfail), "lastFailed": ri.get("lastFailed"),
                          "modified": f.get("modified"), "created": f.get("created")})
        if f["state"] == "Suspended":
            problems.append(_problem("Suspended flow", f"Flow \"{f['name']}\" in {f['envName']} is suspended: {f.get('suspensionReason') or 'no reason given'}.", f.get("modified"), "risk"))
        for pol, why, bad in violations(f["env"], f.get("connectors", [])):
            problems.append(_problem("Breaks a DLP policy", f"Flow \"{f['name']}\" in {f['envName']} {why} ({', '.join(_conn_name(c) for c in bad)}) under the policy {pol}.", f.get("modified"), "risk"))
        if nfail:
            of = f" of {ri['runs']} runs in the last 7 days" if ri.get("runs") and ri.get("failed28") is None else ""
            problems.append(_problem("Failed runs", f"Flow \"{f['name']}\": {nfail}{'+' if ri.get('failed28Capped') else ''} failed run(s){of}" + (f"; latest error: {ri['lastError'].rstrip('.')}" if ri.get("lastError") else "") + ".", ri.get("lastFailed"), "warn"))

    app_rows = []
    for a in sorted(apps, key=lambda x: x.get("modified") or "", reverse=True):
        app_rows.append({"name": a["name"], "env": a["envName"], "type": a.get("type") or "", "plan": "Premium" if a.get("premium") else a.get("plan") or "",
                         "shared": (a.get("sharedUsers") or 0) + (a.get("sharedGroups") or 0), "connectors": ", ".join(_conn_name(c) for c in a.get("connectors", [])),
                         "modified": a.get("modified"), "created": a.get("created")})
        for pol, why, bad in violations(a["env"], a.get("connectors", [])):
            problems.append(_problem("Breaks a DLP policy", f"App \"{a['name']}\" in {a['envName']} {why} ({', '.join(_conn_name(c) for c in bad)}) under the policy {pol}.", a.get("modified"), "risk"))

    conn_rows = []
    for c in sorted(conns, key=lambda x: x.get("modified") or x.get("created") or "", reverse=True):
        bad = c.get("status") == "Error"
        conn_rows.append({"connector": _conn_name(c["connector"]), "env": c["envName"], "status": c.get("status") or "", "status_tone": "risk" if bad else "ok",
                          "problem": ERROR_KIND.get(c.get("errorKind"), "") if bad else "", "created": c.get("created"), "modified": c.get("modified")})
        if bad:
            problems.append(_problem("Connection in error", f"The {_conn_name(c['connector'])} connection in {c['envName']} is in error: {ERROR_KIND.get(c.get('errorKind'), 'an unspecified error')}.", c.get("modified") or c.get("created"), "warn"))

    used = {}
    for kind, items in (("flows", flows), ("apps", apps), ("connections", conns)):
        for x in items:
            names = x.get("connectors", []) if kind != "connections" else [x["connector"]]
            for c in names:
                u = used.setdefault(c, {"connector": _conn_name(c), "flows": 0, "apps": 0, "connections": 0, "dlp": set()})
                u[kind] += 1
                u["dlp"].update(classes(x["env"], c))
    connector_rows = [{**u, "dlp": ", ".join(sorted(u["dlp"])) if u["dlp"] else ("Unlisted" if has_dlp else "")} for u in sorted(used.values(), key=lambda z: -(z["flows"] + z["apps"] + z["connections"]))]

    portal = (usage or {}).get(key) or {}
    portal_rows = [{"app": a, "count": v.get("count"), "last": v.get("last")} for a, v in sorted(portal.items(), key=lambda kv: kv[1].get("last") or "", reverse=True)]
    fail_rows = [{"time": r.get("time"), "app": r.get("app"), "code": r.get("code"), "reason": r.get("reason") or r.get("detail") or "", "ca": r.get("ca") or "", "ip": r.get("ip") or ""}
                 for r in (fail or {}).get(key, [])]
    for r in fail_rows:
        problems.append(_problem("Sign-in failed or interrupted", f"Sign-in to {r['app']}: error {r['code']}" + (f" - {r['reason']}" if r["reason"] else "") + (f" (Conditional Access: {r['ca']})" if r["ca"] not in ("", "notApplied") else "") + ".", r["time"], "risk"))
    problems += _audit_problems(bucket, "Power Platform")

    objects = sorted((bucket or {}).get("objects", {}).values(), key=lambda o: o.get("last") or "", reverse=True)
    object_rows = [{"kind": o["kind"], "object": o["object"], "op": o["op"], "count": o["count"], "env": o.get("env", ""), "connectors": o.get("connectors", ""), "last": o["last"]} for o in objects]

    sections = [
        _sec("flows", f"Cloud flows they own ({len(flow_rows)})", [_col("name", "Flow"), _col("env", "Environment"), _col("state", "State", "pill"), _col("trigger", "Trigger"),
             _col("connectors", "Connectors"), _col("premium", "Tier"), _col("runs", "Runs (7 d)", "num"), _col("failed", "Failed runs (28 d)", "num"), _col("lastFailed", "Last failure", "time"), _col("modified", "Last changed", "time"), _col("created", "Created", "time")],
             flow_rows, "Owner is the person who created the flow. Failed runs come from the Power Automate service (28 days kept); run counts need the Dataverse module and cover solution flows only.") if flow_rows else None,
        _sec("apps", f"Apps they own ({len(app_rows)})", [_col("name", "App"), _col("env", "Environment"), _col("type", "Type"), _col("plan", "Plan"), _col("shared", "Shared with", "num"),
             _col("connectors", "Connectors"), _col("modified", "Last changed", "time"), _col("created", "Created", "time")], app_rows) if app_rows else None,
        _sec("connections", f"Connections they created ({len(conn_rows)})", [_col("connector", "Connector"), _col("env", "Environment"), _col("status", "Status", "pill"), _col("problem", "Problem"),
             _col("created", "Created", "time"), _col("modified", "Last changed", "time")], conn_rows) if conn_rows else None,
        _sec("customs", f"Custom connectors ({len(customs)})", [_col("name", "Connector"), _col("env", "Environment"), _col("created", "Created", "time"), _col("modified", "Last changed", "time")],
             [{"name": c["name"], "env": c["envName"], "created": c.get("created"), "modified": c.get("modified")} for c in customs]) if customs else None,
        _sec("connectors", f"Connectors in use ({len(connector_rows)})", [_col("connector", "Connector"), _col("flows", "Flows", "num"), _col("apps", "Apps", "num"), _col("connections", "Connections", "num"),
             _col("dlp", "DLP classification")], connector_rows, "Across everything they own. The classification comes from the DLP policies that cover each environment.") if connector_rows else None,
        _sec("portal", "Power Automate and Power Apps sign-ins", [_col("app", "Portal"), _col("count", "Sign-ins", "num"), _col("last", "Last sign-in", "time")], portal_rows) if portal_rows else None,
        _sec("failedsignins", f"Failed or interrupted sign-ins ({len(fail_rows)})", [_col("time", "When", "time"), _col("app", "Portal"), _col("code", "Error code"), _col("reason", "Reason"),
             _col("ca", "Conditional Access"), _col("ip", "IP address")], fail_rows, "Includes prompts such as multi-factor authentication being required, not only blocks.") if fail_rows else None,
        _sec("touched", "Flows and apps they created, edited or ran (audit log)", [_col("kind", "Kind"), _col("object", "Name"), _col("op", "Latest operation"), _col("count", "Events", "num"),
             _col("env", "Environment"), _col("connectors", "Connectors"), _col("last", "Latest", "time")], object_rows) if object_rows else None,
        _sec("ops", "Operations (audit log)", [_col("op", "Operation"), _col("count", "Events", "num"), _col("last", "Latest", "time")], _ops_rows(bucket)) if bucket else None,
        _sec("recent", "Recent events (audit log)", [_col("time", "When", "time"), _col("op", "Operation"), _col("object", "Object"), _col("result", "Result"), _col("ip", "IP address")], _recent_rows(bucket)) if bucket else None,
    ]
    last = _latest(max((v.get("last") or "" for v in portal.values()), default=None), (bucket or {}).get("last"), *(f.get("modified") for f in flows),
                   *(a.get("modified") for a in apps), *(c.get("created") for c in conns))
    stats = [_stat("Flows", len(flows), f"{sum(1 for f in flows if f['state'] == 'Started')} on"), _stat("Apps", len(apps)), _stat("Connections", len(conns)), _stat("Connectors in use", len(connector_rows)),
             _stat("Things that went wrong", len(problems)), _stat("Portal sign-ins", sum(v.get("count") or 0 for v in portal.values()), "Entra sign-in logs" if usage is not None else "not collected"),
             _stat("Audit events", (bucket or {}).get("total", 0) if detail is not None else "-", "Purview" if detail is not None else "not collected")]
    notes = []
    if detail is None:
        notes.append("What this person created, edited and ran, and anything flagged as failed or blocked in the audit log, appears after the next sync of the purview module.")
    elif not bucket:
        notes.append("No Power Platform events for this person in the audit period. The audit log covers only the days it was read for (see Data sources).")
    if not has_dlp and plat:
        notes.append("No DLP policy details are available, so connector classifications and violations are not shown.")
    if runs is None:
        notes.append("Failed flow runs come from the flowhistory module; until it has run, only suspended flows, DLP breaks, connection errors, failed sign-ins and audit-flagged events are listed.")
    return _base("powerplatform", who, sources, stats, problems, sections, notes, last)


# ---------------------------------------------------------------- Power BI & Fabric

def powerbi(upn, src):
    who = _who(upn, src)
    if not who:
        return None
    key = _low(upn)
    pbi, detail = src.get("pbi"), src.get("pbi_detail")
    bucket = ((detail or {}).get(key) or {}).get("powerbi")
    days = src.get("pbi_days")
    licences = [s for s in who["skus"] if LICENCE["powerbi"].search(s)]
    sources = [_source("Power BI activity log", pbi is not None, "Power BI admin API"), _source("Activity detail", detail is not None, "Power BI admin API")]
    problems = _audit_problems(bucket, "Power BI")
    observations = []
    rec = (pbi or {}).get(key) or {}
    if licences and pbi is not None and not rec:
        observations.append(_problem("Licensed, no activity", f"Holds {', '.join(licences)} but has no Power BI activity in the last {days or 'collected'} days.", None, "info"))
    objects = sorted((bucket or {}).get("objects", {}).values(), key=lambda o: o.get("last") or "", reverse=True)
    sections = [
        _sec("items", f"Reports, datasets and items they used ({len(objects)})", [_col("kind", "Kind"), _col("object", "Name"), _col("workspace", "Workspace"), _col("op", "Latest activity"),
             _col("count", "Events", "num"), _col("last", "Latest", "time")],
             [{"kind": o["kind"], "object": o["object"], "workspace": o.get("workspace", ""), "op": o["op"], "count": o["count"], "last": o["last"]} for o in objects]) if objects else None,
        _sec("ops", "Activity by type", [_col("op", "Activity"), _col("count", "Events", "num"), _col("last", "Latest", "time")], _ops_rows(bucket)) if bucket else None,
        _sec("recent", "Recent activity", [_col("time", "When", "time"), _col("op", "Activity"), _col("object", "Item"), _col("result", "Result"), _col("ip", "IP address")], _recent_rows(bucket)) if bucket else None,
    ]
    stats = [_stat("Activity events", rec.get("count", 0) if pbi is not None else "-", f"last {days} days" if days else ""), _stat("Items used", len(objects)),
             _stat("Things that went wrong", len(problems)), _stat("Power BI licences", len(licences), ", ".join(licences))]
    notes = ["Workspace membership and role are not collected: the admin API lists them one workspace at a time."]
    if pbi is None:
        notes.insert(0, "Power BI activity has not been collected yet (the powerbi module is off, has not synced, or is waiting on admin access).")
    elif detail is None:
        notes.insert(0, "Which items this person used appears after the next sync of the powerbi module.")
    return _base("powerbi", who, sources, stats, problems, sections, notes, rec.get("last"), observations)


# ---------------------------------------------------------------- Dynamics 365

def dynamics(upn, src):
    who = _who(upn, src)
    if not who:
        return None
    key = _low(upn)
    dyn = ((src.get("signins") or {}).get("dynamics") or {})
    sign = (dyn.get("users") or {}).get(key)
    detail = src.get("audit_detail")
    bucket = ((detail or {}).get(key) or {}).get("dynamics")
    licences = [s for s in who["skus"] if LICENCE["dynamics"].search(s)]
    sources = [_source("Dynamics 365 sign-ins", bool(dyn), dyn.get("source") or "Entra sign-in logs"), _source("Audit log detail", detail is not None, "Purview audit log")]
    problems = _audit_problems(bucket, "Dynamics 365")
    observations = []
    if licences and dyn and not sign and not bucket:
        observations.append(_problem("Licensed, no activity", f"Holds {', '.join(licences)} but no Dynamics 365 sign-in or audit event was seen.", None, "info"))
    objects = sorted((bucket or {}).get("objects", {}).values(), key=lambda o: o.get("last") or "", reverse=True)
    sections = [
        _sec("signin", "Dynamics 365 sign-ins", [_col("last", "Last sign-in", "time"), _col("count", "Sign-ins", "num"), _col("app", "Client app")],
             [{"last": sign.get("last"), "count": sign.get("count"), "app": sign.get("app") or ""}]) if sign else None,
        _sec("objects", "Records and environments they touched", [_col("object", "Name"), _col("op", "Latest operation"), _col("count", "Events", "num"), _col("last", "Latest", "time")],
             [{"object": o["object"], "op": o["op"], "count": o["count"], "last": o["last"]} for o in objects]) if objects else None,
        _sec("ops", "Operations (audit log)", [_col("op", "Operation"), _col("count", "Events", "num"), _col("last", "Latest", "time")], _ops_rows(bucket)) if bucket else None,
        _sec("recent", "Recent events (audit log)", [_col("time", "When", "time"), _col("op", "Operation"), _col("object", "Object"), _col("result", "Result"), _col("ip", "IP address")], _recent_rows(bucket)) if bucket else None,
    ]
    stats = [_stat("Sign-ins", (sign or {}).get("count", 0) if dyn else "-", dyn.get("source") or ""), _stat("Audit events", (bucket or {}).get("total", 0) if detail is not None else "-"),
             _stat("Things that went wrong", len(problems)), _stat("Dynamics licences", len(licences), ", ".join(licences))]
    notes = [] if dyn or detail is not None else ["No Dynamics 365 sign-ins or audit events have been collected yet."]
    return _base("dynamics", who, sources, stats, problems, sections, notes, _latest((sign or {}).get("last"), (bucket or {}).get("last")), observations)


# ---------------------------------------------------------------- SharePoint

def sharepoint(upn, src):
    who = _who(upn, src)
    if not who:
        return None
    key = _low(upn)
    detail, audit = src.get("audit_detail"), src.get("audit")
    bucket = ((detail or {}).get(key) or {}).get("sharepoint")
    sources = [_source("SharePoint and OneDrive audit events", detail is not None, "Purview audit log (Audit.SharePoint feed)")]
    problems = _audit_problems(bucket, "SharePoint")
    objects = sorted((bucket or {}).get("objects", {}).values(), key=lambda o: o.get("last") or "", reverse=True)
    sharing = [r for r in _ops_rows(bucket) if SHARING_OP.search(r["op"])]
    sections = [
        _sec("sites", f"Sites and OneDrives they worked in ({len(objects)})", [_col("kind", "Where"), _col("object", "Site"), _col("op", "Latest operation"), _col("count", "Events", "num"),
             _col("last", "Latest", "time")], [{"kind": o["kind"], "object": o["object"], "op": o["op"], "count": o["count"], "last": o["last"]} for o in objects]) if objects else None,
        _sec("ops", "Operations", [_col("op", "Operation"), _col("count", "Events", "num"), _col("last", "Latest", "time")], _ops_rows(bucket)) if bucket else None,
        _sec("sharing", "Sharing and permission changes", [_col("op", "Operation"), _col("count", "Events", "num"), _col("last", "Latest", "time")], sharing,
             "Operations about links, sharing, invitations and site administrators.") if sharing else None,
        _sec("recent", "Recent events", [_col("time", "When", "time"), _col("op", "Operation"), _col("object", "Site"), _col("result", "Result"), _col("ip", "IP address")], _recent_rows(bucket)) if bucket else None,
    ]
    stats = [_stat("Events", (bucket or {}).get("total", 0) if detail is not None else "-", "SharePoint and OneDrive"), _stat("Sites", len(objects)),
             _stat("Sharing changes", sum(r["count"] for r in sharing)), _stat("Things that went wrong", len(problems))]
    notes = []
    if detail is None:
        notes.append("SharePoint and OneDrive activity appears after the next sync of the purview module. Microsoft can take up to 12 hours to start the Audit.SharePoint feed.")
    elif not bucket:
        notes.append("No SharePoint or OneDrive events for this person in the audit period.")
    return _base("sharepoint", who, sources, stats, problems, sections, notes, (bucket or {}).get("last"))


# ---------------------------------------------------------------- Microsoft Copilot

def copilot(upn, src):
    who = _who(upn, src)
    if not who:
        return None
    key = _low(upn)
    detail = src.get("audit_detail")
    bucket = ((detail or {}).get(key) or {}).get("copilot")
    licences = [s for s in who["skus"] if LICENCE["copilot"].search(s)]
    sources = [_source("Copilot audit events", detail is not None, "Purview audit log"), _source("Licences", bool(src.get("directory")), "Entra directory")]
    problems = _audit_problems(bucket, "Copilot")
    observations = []
    if licences and detail is not None and not bucket:
        observations.append(_problem("Licensed, no use seen", "Holds a Microsoft 365 Copilot licence but no Copilot interaction was seen in the audit period.", None, "warn"))
    if not licences and bucket:
        observations.append(_problem("Used without a licence", "Copilot interactions were seen but no Copilot licence is assigned to this account.", bucket.get("last"), "info"))
    objects = sorted((bucket or {}).get("objects", {}).values(), key=lambda o: o.get("last") or "", reverse=True)
    mine = ppm_copilot.usage(bucket)
    cmp_mine = ppm_copilot.comparable(bucket)  # an imported history is compared over the same days as peers
    comp = ppm_copilot.compare(detail, src.get("directory"), upn, cmp_mine) if cmp_mine else None
    for kind, text, tone in ppm_copilot.insights(cmp_mine, comp):
        observations.append(_problem(kind, text, None, tone))
    total = sum(o["count"] for o in objects) or 1
    pct = lambda v: f"{v}%" if v is not None else ""
    fmt = lambda v: "-" if v is None else str(v)
    compare_rows = [{"metric": r["label"], "value": fmt(r["value"]), "median": fmt(r["median"]), "top": fmt(r["top"]), "percentile": f"ahead of {r['percentile']}%", "share": pct(r["share"])}
                    for r in (comp or {}).get("rows", [])]
    other = ([{"signal": "Files Copilot used", "count": mine["files"]}, {"signal": "Emails Copilot used", "count": mine["emails"]}, {"signal": "Teams messages Copilot used", "count": mine["teams"]},
              {"signal": "Agent interactions", "count": mine["agentEvents"]}] + [{"signal": f"Model: {n}", "count": c} for n, c in sorted(mine["models"].items(), key=lambda kv: -kv[1])]) if mine else []
    sections = [
        _sec("compare", "How this compares with peers", [_col("metric", "Measure"), _col("value", "This person"), _col("median", "Peer median"), _col("top", "Top quarter"), _col("percentile", "Standing"), _col("share", "Peers using it")],
             compare_rows, help=_compare_help(comp)) if compare_rows else None,
        _sec("apps", "Copilot by app", [_col("app", "App"), _col("count", "Interactions", "num"), _col("share", "Share"), _col("last", "Latest", "time")],
             [{"app": ppm_copilot.app_label(o["object"]), "count": o["count"], "share": f"{round(100 * o['count'] / total)}%", "last": o["last"]} for o in objects],
             help="The audit log names the app but not whether it was the web or desktop version of the Microsoft 365 Copilot app.") if objects else None,
        _sec("artifacts", "Artifacts Copilot generated", [_col("kind", "Kind"), _col("count", "Artifacts", "num")],
             [{"kind": k, "count": n} for k, n in sorted(mine["artifactKinds"].items(), key=lambda kv: -kv[1])],
             help="Files, pages, visuals and packages Copilot reported creating, counted once each. Copilot's own artifact list can be longer: the audit log records only what it marks as created.") if mine and mine["artifacts"] else None,
        _sec("meters", "Consumption Microsoft reported", [_col("meter", "Measure"), _col("count", "Total", "num")],
             [{"meter": k, "count": round(v, 2)} for k, v in sorted(mine["meters"].items())],
             help="Fields in the audit events whose names mention tokens, credits, cost or billing, added up for the period.") if mine and mine["meters"] else None,
        _sec("days", "Activity by day", [_col("day", "Day"), _col("count", "Interactions", "num")], [{"day": d, "count": c} for d, c in sorted(mine["days"].items(), reverse=True)]) if mine and mine["days"] else None,
        _sec("other", "What Copilot used and which models answered", [_col("signal", "Signal"), _col("count", "Count", "num")], [r for r in other if r["count"]]) if any(r["count"] for r in other) else None,
        _sec("recent", "Recent interactions", [_col("time", "When", "time"), _col("op", "Operation"), _col("object", "App"), _col("result", "Result")], _recent_rows(bucket)) if bucket else None,
    ]
    per = (comp or {}).get("window")
    window_note = f"{per['from']} to {per['to']}" + (f" ({per['days']} days)" if per.get("days") else "") if per else ""
    imp = (bucket or {}).get("imported")
    if imp:
        window_note = f"{imp['from']} to {imp['to']} (imported)"
    if mine:
        each, price_src = ppm_copilot.price(src.get("pricing"))
        cur = (src.get("pricing") or {}).get("currency", "USD")
        usd = lambda v: f"${v:g}" if cur == "USD" else f"{cur} {v:g}"  # noqa: E731
        per_prompt = ppm_copilot.cost_per_prompt(each, mine["prompts"], ((comp or {}).get("window") or {}).get("days")) if licences else None
        spend_stats = ([_stat("Licence cost", f"{usd(each)} a month", price_src), _stat("Licence cost per prompt", usd(per_prompt), "licence cost over the audit period divided by prompts")]
                       if per_prompt else [_stat("Licence cost", f"{usd(each)} a month", price_src)] if licences else [])
        stats = [_stat("Copilot licence", "Yes" if licences else "No", ", ".join(licences)), _stat("Prompts entered", mine["prompts"], window_note), _stat("Chats", mine["chats"], f"{fmt(mine['promptsPerChat'])} prompts per chat" if mine["promptsPerChat"] else ""),
                 _stat("Days with use", mine["activeDays"], f"{fmt(mine['interactionsPerActiveDay'])} interactions a day" if mine["interactionsPerActiveDay"] else ""), _stat("Artifacts generated", mine["artifacts"] if (bucket or {}).get("v", 0) >= 3 else "-"),
                 _stat("Apps used", len(objects)), _stat("Web searches", mine["webSearches"]), *spend_stats, _stat("Things that went wrong", len(problems))]
    else:
        stats = [_stat("Copilot licence", "Yes" if licences else "No", ", ".join(licences)), _stat("Interactions", (bucket or {}).get("total", 0) if detail is not None else "-"),
                 _stat("Apps used", len(objects)), _stat("Things that went wrong", len(problems))]
    notes = ["Counts come from the Purview audit log for the period shown, so they describe recent use, not lifetime use. A prompt is a message you typed; a chat is one Copilot conversation thread.",
             "Microsoft does not report tokens or Copilot credits per person in the audit log, so spend is the licence price, not a measure of use. Tokens or credits appear above only if the audit events carry them."]
    if detail is None:
        notes.insert(0, "Copilot activity appears after the next sync of the purview module.")
    elif imp:
        notes.insert(0, f"These figures come from a Purview audit export covering {imp['from']} to {imp['to']}, imported on {str(imp['imported'])[:10]}. "
                        "The live feed only reaches back 7 days, so the peer comparison uses this person's figures for the same days as their peers.")
        sh = ((bucket or {}).get("peerWindow") or {}).get("shifted")
        if sh:
            notes.insert(1, f"The export ends on {sh['to']}, before the days peers were read for ({sh['peerFrom']} to {sh['peerTo']}). The peer comparison therefore sets this person's last {sh['days']} days "
                            f"({sh['from']} to {sh['to']}) against their peers' {sh['days']} days: the dates differ, so treat it as indicative. Import a newer export to compare the same days.")
    elif bucket and not bucket.get("v"):
        notes.insert(0, "Prompts, chats, artifacts and the peer comparison appear after the next Copilot read: this data was collected before they were recorded.")
    elif bucket and not mine:
        notes.insert(0, "No prompts were seen for this person in the audit period, only background Copilot events, so there is nothing to compare.")
    elif mine and not comp:
        notes.insert(0, "No peer comparison yet: no one else with Copilot use was found in the audit period.")
    if bucket and 0 < (bucket.get("v") or 0) < 3 and not imp:
        notes.append("Artifacts generated appear after the next Copilot read: this data was collected before they were recorded.")
    return _base("copilot", who, sources, stats, problems, sections, notes, (bucket or {}).get("last"), observations)


def _compare_help(comp):
    if not comp:
        return ""
    group = f"the {comp['activePeers']} people in the same department who used Copilot" if comp["scope"] == "department" else f"the {comp['activePeers']} other people who used Copilot"
    quiet = f" {comp['inactivePeers']} more hold a licence and were not seen using it." if comp["inactivePeers"] else ""
    return f"Compared with {group} in the same audit period; other people's figures are never shown, only the median and top quarter.{quiet}"


# ---------------------------------------------------------------- Microsoft 365 (everything else)

def m365(upn, src):
    who = _who(upn, src)
    if not who:
        return None
    key = _low(upn)
    audit = src.get("audit")
    mine = {w: v for w, v in ((audit or {}).get(key) or {}).items() if w not in ADMIN_WORKLOADS}
    sources = [_source("Audit log", audit is not None, "Purview audit log"), _source("Sign-ins", bool(who["lastSignIn"]), "Entra directory")]
    rows = sorted(({"app": w, "count": v.get("count"), "last": v.get("last")} for w, v in mine.items()), key=lambda r: r["last"] or "", reverse=True)
    problems, observations = [], []
    if audit is not None and not rows and who["skus"]:
        observations.append(_problem("Licensed, no activity", "Has licences but no activity in any Microsoft 365 app in the audit period.", None, "info"))
    sections = [_sec("apps", "Activity by app", [_col("app", "App"), _col("count", "Events", "num"), _col("last", "Latest", "time")], rows)] if rows else []
    stats = [_stat("Apps used", len(rows)), _stat("Events", sum(r["count"] or 0 for r in rows)), _stat("Licences", len(who["skus"]))]
    notes = [] if audit is not None else ["The audit log has not been collected yet."]
    return _base("m365", who, sources, stats, problems, sections, notes, _latest(who["lastSignIn"], *(r["last"] for r in rows)), observations)


VIEWS = {"powerplatform": powerplatform, "powerbi": powerbi, "dynamics": dynamics, "sharepoint": sharepoint, "copilot": copilot, "m365": m365}


def view(product, upn, src):
    """The full view of one product for one person, or None when the person is not in the directory."""
    if product not in VIEWS:
        raise ValueError("Unknown product.")
    return VIEWS[product](upn, src)


def summary(v, top=4):
    """The same view without its tables: headline numbers and the first few problems, for the overview."""
    return {"product": v["product"], "title": v["title"], "available": v["available"], "stats": v["stats"], "last": v["last"], "sources": v["sources"],
            "problems": v["problems"][:top], "problemCount": len(v["problems"]), "problemsHelp": v["problemsHelp"], "observations": v["observations"], "notes": v["notes"][:2],
            "tables": [{"id": s["id"], "title": s["title"], "total": s["total"]} for s in v["sections"]]}


def summaries(upn, src):
    out = {}
    for product in ("powerplatform", "powerbi", "dynamics", "sharepoint", "copilot"):
        v = VIEWS[product](upn, src)
        if v:
            out[product] = summary(v)
    return out
