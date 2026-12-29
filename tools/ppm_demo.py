"""Deterministic demo data so the UI works before any tenant is connected. Clearly labelled DEMO in the UI."""
import random
import zlib
from datetime import datetime, timedelta, timezone

import ppm_activity
import ppm_azure
import ppm_azureinv
import ppm_flowhistory
import ppm_guestauth
import ppm_labels
import ppm_spend
import ppm_tableau
import ppm_tags

CONNECTORS = ["shared_office365", "shared_sharepointonline", "shared_teams", "shared_sql", "shared_approvals",
              "shared_commondataserviceforapps", "shared_outlook", "shared_azureblob", "shared_servicebus",
              "shared_webcontents", "shared_excelonlinebusiness", "shared_powerbi"]
PREMIUM = {"shared_sql", "shared_azureblob", "shared_servicebus", "shared_webcontents", "shared_commondataserviceforapps"}
PEOPLE = ["Avery Chen", "Jordan Patel", "Morgan Reed", "Casey Alvarez", "Riley Johnson", "Taylor Brooks",
          "Quinn Harper", "Drew Simmons", "Skyler Nguyen", "Jamie Foster", "Cameron Ellis", "Reese Walker"]
DEPTS = ["Claims", "Finance", "IT", "Member Services", "Compliance", "Provider Network", "HR"]
FLOW_NAMES = ["Approve purchase request", "Claims intake to SharePoint", "Notify on failed EDI file", "Daily SLA report",
              "Onboard new hire", "Teams alert on outage", "Sync provider roster", "Archive closed cases",
              "Weekly licence reclaim", "Escalate stale tickets", "Copy attachments to blob", "Compliance attestation reminder"]
APP_NAMES = ["Provider Lookup", "Case Tracker", "Asset Check-out", "Visitor Log", "Shift Swap", "Policy Library",
             "Training Sign-up", "Incident Report"]


def _ts(rng, days_back):
    return (datetime.now(timezone.utc) - timedelta(days=rng.uniform(0, days_back))).strftime("%Y-%m-%dT%H:%M:%SZ")


# name, kind, AD-synced, dynamic, people in the group (of 6,400), chance a demo person is in it, licences, directory roles
GROUP_POOL = [
    ("SG-Domain-Users", "Security", True, False, 6390, 1.0, [], []),
    ("All Employees", "Unified", False, True, 6270, 1.0, [], []),
    ("SG-VPN-Users", "Security", True, False, 5760, 0.9, [], []),
    ("SG-Intune-Enrolled", "Security", True, False, 5440, 0.85, [], []),
    ("SG-M365-E5-Licensed", "Security", False, True, 2900, 0.5, ["SPE_E5"], []),
    ("SG-Claims-Staff", "Security", True, False, 320, 0.35, [], []),
    ("SG-Finance-Users", "Security", True, False, 260, 0.3, [], []),
    ("DL-Claims-Team", "Distribution", True, False, 128, 0.35, [], []),
    ("Teams - Operations", "Unified", False, False, 190, 0.25, [], []),
    ("DL-Compliance-Alerts", "Distribution", True, False, 26, 0.2, [], []),
    ("SG-Power-BI-Pro-Licensed", "Security", True, False, 140, 0.25, ["POWER_BI_PRO"], []),
    ("SG-Power-Platform-Makers", "Security", False, False, 19, 0.3, [], []),
    ("SG-Copilot-Pilot", "Security", False, False, 18, 0.2, [], []),
    ("SG-Dynamics-Sales-Users", "Security", True, False, 6, 0.15, [], []),
    ("SG-Claims-Auditors", "Security", True, False, 5, 0.2, [], []),
    ("SG-Entra-Global-Readers", "Security", False, False, 3, 0.1, [], ["Global Reader"]),
]
DEMO_TOTAL_USERS = 6400


def _gid(index, name):
    return "%08x-0000-4000-8000-%012x" % (zlib.crc32(name.encode()), index)


def groups_for(user_id):
    """Sample group memberships for one demo person: (all groups, ids that are direct memberships). Deterministic per person."""
    groups, direct = [], set()
    for i, (name, kind, synced, dynamic, _size, q, _lic, roles) in enumerate(GROUP_POOL):
        if random.Random(f"{user_id}|{name}").random() >= q:
            continue
        gid = _gid(i, name)
        groups.append({"id": gid, "displayName": name, "description": f"Demo group {name}", "mail": name.lower().replace(" ", "") + "@example.com" if kind != "Security" else "",
                       "groupTypes": (["Unified"] if kind == "Unified" else []) + (["DynamicMembership"] if dynamic else []),
                       "securityEnabled": kind == "Security", "mailEnabled": kind in ("Distribution", "Unified"), "onPremisesSyncEnabled": True if synced else None})
        if random.Random(f"{user_id}|{name}|direct").random() < 0.7:
            direct.add(gid)
    return groups, direct


def group_search(q):
    """Demo groups whose name contains `q`, in the shape the live group lookup returns."""
    q = (q or "").strip().lower()
    if len(q) < 2:
        return []
    return [{"id": _gid(i, g[0]), "name": g[0], "mail": g[0].lower().replace(" ", "") + "@example.com" if g[1] != "Security" else "",
             "kind": {"Security": "Security group", "Unified": "Microsoft 365 group", "Distribution": "Distribution list"}[g[1]], "synced": bool(g[2]), "description": f"Demo group {g[0]}"}
            for i, g in enumerate(GROUP_POOL) if q in g[0].lower()][:25]


def group_detail(gid, directory):
    """A demo group with up to 200 members from the demo directory, the way the live lookup reports it."""
    import ppm_groupfind
    i, g = next(((i, g) for i, g in enumerate(GROUP_POOL) if _gid(i, g[0]) == gid), (None, None))
    if g is None:
        raise ValueError("no such demo group")
    ids = sorted(group_members([gid], list(directory)).get(gid, ()))[:200]
    member = lambda uid: {"id": uid, "name": directory[uid]["name"], "address": directory[uid]["upn"], "mail": directory[uid]["upn"], "type": "Person", "enabled": directory[uid].get("enabled", True),  # noqa: E731
                          "guest": False, "dept": directory[uid].get("dept", ""), "title": directory[uid].get("title", "")}
    members = [member(u) for u in ids]
    mail_on = g[1] in ("Distribution", "Unified")
    props = {"id": gid, "displayName": g[0], "mail": g[0].lower().replace(" ", "") + "@example.com" if mail_on else "", "description": f"Demo group {g[0]}",
             "mailEnabled": mail_on, "securityEnabled": g[1] == "Security", "groupTypes": ["Unified"] if g[1] == "Unified" else [], "onPremisesSyncEnabled": True if g[2] else None,
             "allowExternalSenders": (i % 3 == 0) if mail_on else None}
    accepted = [{"id": m["id"], "name": m["name"], "address": m["address"], "mail": m["mail"], "type": "Person", "enabled": True, "guest": False, "dept": "", "title": ""} for m in members[:2]] if g[1] == "Distribution" and i % 2 == 1 else []
    return ppm_groupfind.shape(props, members, accepted, [], g[4], None, [])


def group_stats(group_ids):
    """Demo sizes, group-assigned licences and roles, keyed by group id."""
    by_id = {_gid(i, g[0]): g for i, g in enumerate(GROUP_POOL)}
    return {gid: {"size": by_id[gid][4], "licences": list(by_id[gid][6]), "roles": list(by_id[gid][7]), "errors": []} for gid in group_ids if gid in by_id}


def group_members(group_ids, user_ids):
    """Demo members of each group among the demo directory."""
    wanted = set(group_ids)
    out = {g: set() for g in wanted}
    for uid in user_ids:
        for g in groups_for(uid)[0]:
            if g["id"] in wanted:
                out[g["id"]].add(uid)
    return out


def access_clients():
    """Sample 'who has opened the app' rows."""
    now = datetime.now(timezone.utc)
    rows = [("10.20.30.11", "DEMO-LAPTOP-01.example.test", 2, 0.1, 14, 380), ("10.20.30.12", "DEMO-LAPTOP-02.example.test", 5, 1.5, 6, 140),
            ("10.20.30.13", "", 1, 0.4, 2, 31)]
    f = "%Y-%m-%dT%H:%M:%SZ"
    return [{"ip": ip, "host": host, "firstSeen": (now - timedelta(days=d1)).strftime(f), "lastSeen": (now - timedelta(days=d2)).strftime(f),
             "visits": v, "requests": r} for ip, host, d1, d2, v, r in rows]


def _demo_capacity(rng, envs):
    raw = [{"name": e["id"], "properties": {"displayName": e["name"], "environmentSku": e["type"], "capacity": [
        {"capacityType": "Database", "actualConsumption": rng.randint(200, 90000), "capacityUnit": "MB"},
        {"capacityType": "File", "actualConsumption": rng.randint(50, 40000), "capacityUnit": "MB"},
        {"capacityType": "Log", "actualConsumption": rng.randint(0, 9000), "capacityUnit": "MB"}]}} for e in envs if e.get("hasDataverse")]
    rows = ppm_spend.capacity_rows(raw)
    totals = ppm_spend.capacity_totals(rows)
    mb = lambda gb: gb * 1024  # noqa: E731
    raw = {"licenseModelType": "StorageDriven", "capacitySummary": {"status": "Available", "statusMessage": "You have available capacity across all storage types."}, "tenantCapacities": [
        {"capacityType": k, "capacityUnits": "MB", "totalCapacity": mb(sum(p for _, p in parts)), "status": "Available",
         "consumption": {"actual": mb(round(totals[k.lower()] * 1.4)), "rated": mb(round(totals[k.lower()] * 1.5)), "actualUpdatedOn": "2026-12-06T14:18:33+00:00"},
         "capacityEntitlements": [{"capacitySubType": f"{k}{sub}", "totalCapacity": mb(gbs), "maxNextLifecycleDate": "2026-12-31T23:59:59+00:00",
                                   "licenses": [{"displayName": "Dynamics 365 Customer Service", "totalCapacity": mb(gbs), "paid": {"enabled": 400}}]} for sub, gbs in parts]}
        for k, parts in (("Database", [("Base", 30), ("Incremental", 250), ("AddOn", 100)]), ("File", [("Base", 40), ("Incremental", 900)]), ("Log", [("Base", 2), ("Incremental", 40)]))]}
    return {"environments": rows, "totals": totals, "tenant": ppm_spend.tenant_capacity(raw), "unit": "GB", "warnings": [], "counts": {"environments": totals["environments"], "reported": totals["reported"]}}


def _label_id(n):
    return f"5b3f0c1e-0000-4000-8000-{n:012d}"


def _demo_labels(rng, users):
    """Label definitions and labelled groups (the labels module), the label events the audit log and Power BI would carry, and who applied them."""
    L = _label_id
    defs = [
        {"id": L(1), "name": "Public", "parent": "", "sensitivity": 0, "isActive": True, "isAppliable": True, "hasProtection": False, "contentFormats": ["file", "email"], "tooltip": "Information cleared for release outside the company.", "color": "#2e7d32"},
        {"id": L(2), "name": "Private", "parent": "", "sensitivity": 1, "isActive": True, "isAppliable": True, "hasProtection": False, "contentFormats": ["file", "email"], "tooltip": "Internal information for employees and contractors.", "color": "#0067b1"},
        {"id": L(3), "name": "Sensitive", "parent": "", "sensitivity": 2, "isActive": True, "isAppliable": False, "hasProtection": False, "contentFormats": ["file", "email"], "tooltip": "", "color": "#c0271c"},
        {"id": L(4), "name": "PHI", "parent": "Sensitive", "sensitivity": 3, "isActive": True, "isAppliable": True, "hasProtection": True, "contentFormats": ["file", "email"], "tooltip": "Member health information.", "color": "#c0271c"},
        {"id": L(5), "name": "Finance", "parent": "Sensitive", "sensitivity": 3, "isActive": True, "isAppliable": True, "hasProtection": False, "contentFormats": ["file", "email", "schematizeddata"], "tooltip": "Financial results before release.", "color": "#f07d14"},
        {"id": L(6), "name": "Personal", "parent": "", "sensitivity": 1, "isActive": False, "isAppliable": True, "hasProtection": False, "contentFormats": ["file"], "tooltip": "", "color": ""},
    ]
    by = {L(1): {"name": "Public", "groups": 41, "teams": 22, "public": 38}, L(2): {"name": "Private", "groups": 205, "teams": 150, "public": 12}, L(5): {"name": "Sensitive / Finance", "groups": 36, "teams": 20, "public": 0}, L(4): {"name": "Sensitive / PHI", "groups": 14, "teams": 9, "public": 0}}
    labeled = sum(g["groups"] for g in by.values())
    names = ["Claims Operations", "Provider Network", "Finance Close", "Member Services", "Compliance Review", "HR Partners", "IT Change Board", "Case Tracker"]
    groups = {"state": "ok", "total": 640, "teams": 410, "labeled": labeled, "teamsLabeled": sum(g["teams"] for g in by.values()), "publicUnlabeled": 74, "byLabel": by, "capped": False,
              "labeledSample": [{"name": n, "kind": "Team", "visibility": "Private", "label": "Private"} for n in names[:5]],
              "unlabeledSample": [{"name": n + " (project)", "kind": rng.choice(["Team", "Microsoft 365 group"]), "visibility": rng.choice(["Public", "Private"])} for n in names]}
    out = {"definitions": {"state": "ok", "labels": defs}, "groups": groups, "asOf": _ts(rng, 1), "warnings": [], "counts": {"labels": len(defs), "groups": groups["total"], "labelledGroups": labeled}}
    ev = ppm_labels.Events()
    ops = [("FileSensitivityLabelApplied", "SharePoint", 0.45), ("FileSensitivityLabelChanged", "SharePoint", 0.1), ("FileSensitivityLabelApplied", "OneDrive", 0.2), ("SensitivityLabelApplied", "Exchange", 0.15),
           ("FileSensitivityLabelRemoved", "SharePoint", 0.05), ("SiteSensitivityLabelApplied", "SharePoint", 0.03), ("SensitivityLabeledFileOpened", "SharePoint", 0.02)]
    weights = {L(1): 12, L(2): 50, L(5): 22, L(4): 9}
    for _ in range(420):
        op, w, _p = rng.choices(ops, weights=[o[2] for o in ops])[0]
        lid = rng.choices(list(weights), weights=list(weights.values()))[0]
        who = rng.choice(users)["upn"]
        ev.add({"Operation": op, "Workload": w, "UserId": who, "CreationTime": _ts(rng, 3), "ResultStatus": "Succeeded" if rng.random() > 0.03 else "Failed",
                "ObjectId": f"https://example.sharepoint.com/sites/{rng.choice(['Claims', 'Finance', 'HR'])}/Shared Documents/{rng.choice(['Forecast', 'Roster', 'Brief', 'Minutes'])} {rng.randint(1, 40)}.docx",
                "SensitivityLabelEventData": {"SensitivityLabelId": lid, "OldSensitivityLabelId": L(1) if op.endswith("Changed") else "",
                                              "ActionSourceDetail": rng.choices(["Manual", "Automatic", "Default"], weights=[80, 8, 12])[0]}})
    pbi = ppm_labels.PbiLabels()
    for i in range(160):
        lid = rng.choices(list(weights), weights=list(weights.values()))[0]
        pbi.add({"Activity": "ViewReport", "ArtifactId": f"rpt-{rng.randint(1, 60)}", "ArtifactName": "Report", "UserId": rng.choice(users)["upn"], "CreationTime": _ts(rng, 3), "SensitivityLabelId": lid})
    for _ in range(6):
        pbi.add({"Activity": rng.choice(["SensitivityLabelApplied", "SensitivityLabelChanged"]), "ArtifactId": f"rpt-{rng.randint(1, 60)}", "ArtifactName": rng.choice(["Claims KPIs", "Finance Close"]),
                 "UserId": rng.choice(users)["upn"], "CreationTime": _ts(rng, 3), "SensitivityLabelId": rng.choice(list(weights)), "SensitivityLabelEventData": {"ActionSourceDetail": "Manual"}})
    return out, ev.result(), pbi.result()


def _demo_pbisources():
    """A handful of data sources behind demo models, run through the same builder as the live collector."""
    import ppm_pbisources as PS
    raw = [("Sql", {"server": "dbsrv01.corp.example.com", "database": "claims"}), ("Sql", {"server": "sql-prod-eastus.database.windows.net", "database": "gl"}),
           ("DB2", {"server": "db2prod01.corp.example.com:50000", "database": "CLAIMS"}), ("Oracle", {"server": "ora01.corp.example.com", "database": "FIN"}),
           ("File", {"path": "\\\\fileserver\\share\\finance\\exports"}), ("SharePointList", {"url": "https://contoso.sharepoint.com/sites/ops/"}),
           ("ODBC", {"connectionString": "DSN=MAINFRAME;UID=svc;PWD=secret"}), ("Web", {"url": "https://api.example.com/v1/data?key=abc"})]
    sources, done, datasets = {}, {}, []
    for i in range(24):
        did = f"d{i}"
        datasets.append({"id": did, "w": "w1" if i % 2 else "w2", "shared": False})
        keys = []
        for t, cd in raw[i % len(raw):][:2]:
            n = PS.normalize({"datasourceType": t, "connectionDetails": cd, "gatewayId": "g1" if t in ("Sql", "DB2", "Oracle", "File") else None})
            sources[n["key"]] = n
            keys.append(n["key"])
        done[did] = {"ts": 0, "w": "w1" if i % 2 else "w2", "k": keys, "e": ""}
    return PS.build(sources, done, datasets, {"w1": {"name": "Claims", "capacity": "Premium P1"}, "w2": {"name": "Finance", "capacity": ""}}, "2026-12-09T00:00:00Z")


def _demo_gateways():
    """Two gateways and a spread of connections, run through the same builder as the live collector. Every name is made up."""
    import ppm_gateways as PG
    r = random.Random(11)
    people = [f"p{i:03d}" for i in range(1, 80)]
    names = {pid: {"name": f"Person {i}", "upn": f"person{i}@example.com", "enabled": i % 17 != 0} for i, pid in enumerate(people, 1)}
    groups = {"g-claims": "Claims reporting team", "g-finance": "Finance analytics team", "g-admins": "Power BI platform admins"}
    names.update({gid: {"name": nm, "upn": "", "enabled": True} for gid, nm in groups.items()})
    gws = [PG.normalize_gateway({"id": "gw-prod", "displayName": "Contoso Production Gateway", "type": "OnPremises", "version": "3000.318.11", "numberOfMemberGateways": 2, "loadBalancingSetting": "DistributeEvenly"}),
           PG.normalize_gateway({"id": "gw-qual", "displayName": "Contoso Qualification Gateway", "type": "OnPremises", "version": "3000.318.11", "numberOfMemberGateways": 1, "loadBalancingSetting": "Failover"})]
    asg = lambda pid, typ, role: {"id": pid, "principal": {"id": pid, "type": typ}, "role": role}  # noqa: E731
    gw_assign = {"gw-prod": PG.normalize_assignments([asg("g-admins", "Group", "Admin")] + [asg(p, "User", "ConnectionCreator") for p in people[:79]] + [asg("g-claims", "Group", "ConnectionCreator")]),
                 "gw-qual": PG.normalize_assignments([asg("g-admins", "Group", "Admin")] + [asg(p, "User", "ConnectionCreator") for p in people[20:46]])}
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    day = lambda d: None if d is None else (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    kinds = [("SQL", "sqlprod01.corp.example.com;claims"), ("SQL", "sqlprod02.corp.example.com;finance"), ("SQL", "db2host01.corp.example.com, 50000;CLAIMS"), ("SharePoint", "https://contoso.sharepoint.com/sites/ops"),
             ("File", "\\\\fileserver\\share\\finance"), ("Oracle", "ora01.corp.example.com;FIN")]
    conns, conn_assign = [], {}
    for i in range(1, 41):
        t, p = kinds[i % len(kinds)]
        gid = "gw-prod" if i % 4 else "gw-qual"
        cid = f"c{i:03d}"
        used = None if i % 9 == 0 else r.choice([1, 3, 12, 40, 95, 200, 330])
        conns.append(PG.normalize_connection({"id": cid, "displayName": f"{t} {p.split(';')[-1].split('/')[-1][:14]} {i}", "gatewayId": gid, "connectivityType": "OnPremisesGateway",
                                               "connectionDetails": {"type": t, "path": p if i % 10 in (0, 5) else f"{p}_{i}"}, "privacyLevel": "Organizational", "credentialDetails": {"credentialType": "Windows", "singleSignOnType": "None"},
                                               "connectionRecency": {"createdDateTime": day(500), "lastBoundDateTime": None if i % 11 == 0 else day(5), "lastCredentialUsedDateTime": day(used)}}))
        owner = people[(i * 3) % len(people)]
        rows = [asg(owner, "User", "Owner")]
        if i % 3 == 0:
            rows.append(asg("g-claims" if i % 2 else "g-finance", "Group", "User"))
        elif i % 3 == 1:
            rows += [asg(people[(i * 5 + k) % len(people)], "User", "User") for k in range(1, 4)]
        conn_assign[cid] = PG.normalize_assignments(rows)
    return PG.build(gws, gw_assign, conns, conn_assign, names, "2026-12-17T14:00:00Z", [], now=now)


def _demo_fabric(caps):
    """A trial capacity with a small sample environment, run through the same builder the live collector uses."""
    import ppm_fabricitems
    names = {"w-dev": "ws-dev-01", "w-test": "ws-test-01", "w-prod": "ws-prod-01"}
    trial, p1 = ppm_fabricitems.CapacityItems(), ppm_fabricitems.CapacityItems()
    kinds = [("Lakehouse", "lh_landing"), ("Warehouse", "wh_curated"), ("Notebook", "nb_gen_azsql"), ("DataPipeline", "pl_azsql"), ("Eventhouse", "eh_realtime"), ("SemanticModel", "sm_claims"), ("Report", "rpt_claims")]
    trial.add([{"type": t, "name": n, "workspaceId": w, "lastUpdatedDate": "2026-12-03T19:22:31"} for w in names for t, n in kinds])
    p1.add([{"type": "Report", "name": f"r{i}", "workspaceId": "w-old"} for i in range(30)] + [{"type": "SemanticModel", "name": f"m{i}", "workspaceId": "w-old"} for i in range(20)])
    return ppm_fabricitems.build(caps, {"cap1": p1, "cap2": trial}, names)


def _demo_tags(rng):
    """Subscriptions, resource groups and resources with tags, run through the same builder the live collector uses."""
    subs = [{"id": "11111111-1111-4111-8111-111111111111", "name": "Production", "state": "Enabled", "tags": {"CostCenter": "4410"}},
            {"id": "22222222-2222-4222-8222-222222222222", "name": "Analytics", "state": "Enabled", "tags": {}}]
    groups, resources = [], []
    plan = [("rg-claims-data", 0, "sensitive"), ("rg-finance-data", 0, "private"), ("rg-public-site", 0, "public"), ("rg-analytics-lake", 1, ""), ("rg-sandbox", 1, "")]
    for name, si, cls in plan:
        groups.append({"sub": subs[si]["id"], "name": name, "tags": ({"Classification": cls} if cls else {"Owner": "platform"})})
    kinds = [("microsoft.sql/servers", "sql", 0.9), ("microsoft.sql/servers/databases", "sqldb", 0.85), ("microsoft.storage/storageaccounts", "st", 0.7), ("microsoft.datalakestore/accounts", "adl", 0.6),
             ("microsoft.web/sites", "app", 0.3), ("microsoft.keyvault/vaults", "kv", 0.4), ("microsoft.network/virtualnetworks", "vnet", 0.2), ("microsoft.compute/virtualmachines", "vm", 0.5)]
    n = 0
    for gi, (rg, si, cls) in enumerate(plan):
        for rtype, short, p_tag in kinds:
            for _ in range(rng.randint(1, 4)):
                n += 1
                tags = {}
                if rng.random() < p_tag:
                    tags["Owner"] = rng.choice(["claims", "finance", "platform", "analytics"])
                    if rtype.split("/")[0] in ("microsoft.sql", "microsoft.storage", "microsoft.datalakestore") and rng.random() < 0.65:
                        r = rng.random()
                        tags[rng.choice(["Classification"] * 6 + ["classification", "DataClassification"])] = cls or rng.choice(["public", "private", "sensitive"]) if r < 0.8 else rng.choice(["Confidential", "Internal", "restricted"])
                    if rng.random() < 0.02:
                        tags["db-password"] = "P@ssw0rd-do-not-keep"
                resources.append({"sub": subs[si]["id"], "name": f"{short}-{rg.split('-', 1)[1]}-{n}" + ("/appdb" if rtype.endswith("databases") else ""), "type": rtype, "rg": rg, "location": rng.choice(["eastus2", "centralus"]), "tags": tags})
    out = ppm_tags.build(resources, groups, subs, {})
    out["warnings"], out["asOf"] = [], _ts(rng, 1)
    out["counts"] = {"subscriptions": len(subs), "resources": out["totals"]["resources"], "dataResources": out["totals"]["dataResources"], "classified": out["totals"]["classified"]}
    return out


def _demo_azure(rng):
    """Subscriptions, resource groups, Advisor findings and 90 days of cost, run through the builder the live collector uses."""
    subs = [{"id": "11111111-1111-4111-8111-111111111111", "name": "Production", "state": "Enabled", "errors": {}},
            {"id": "22222222-2222-4222-8222-222222222222", "name": "Analytics", "state": "Enabled", "errors": {}}]
    plan = [("rg-claims-data", 0, "eastus2", 41), ("rg-finance-data", 0, "eastus2", 23), ("rg-public-site", 0, "centralus", 9), ("rg-analytics-lake", 1, "eastus2", 64), ("rg-sandbox", 1, "centralus", 4)]
    services = ["Virtual Machines", "Storage", "Azure SQL Database", "Microsoft Fabric", "Azure App Service", "Bandwidth"]
    groups = [{"sub": subs[si]["id"], "name": name, "location": loc, "tags": ({"Owner": "platform", "CostCenter": "4410"} if i % 2 == 0 else {})} for i, (name, si, loc, _) in enumerate(plan)]
    agg, today = ppm_azure.CostAgg(), datetime.now(timezone.utc).date()
    for name, si, _, base in plan:
        for back in range(90):
            d = today - timedelta(days=back + 1)
            growth = 1.35 if name == "rg-analytics-lake" and back < 30 else 1.0
            rows = [{"PreTaxCost": round(base * rng.uniform(0.5, 1.4) * growth, 2), "UsageDate": int(d.strftime("%Y%m%d")), "ResourceGroupName": name, "ServiceName": svc, "Currency": "USD"}
                    for svc in rng.sample(services, 3)]
            agg.add(rows, subs[si]["id"])
    advisor = []
    kinds = [("Cost", "Medium", "Virtual machines", "Right-size or shut down underutilized virtual machines"), ("Security", "High", "Storage accounts", "Storage accounts should restrict network access"),
             ("HighAvailability", "Medium", "Azure SQL databases", "Enable zone redundancy for the database"), ("Security", "Medium", "Key vaults", "Key vaults should have purge protection enabled"),
             ("OperationalExcellence", "Low", "App services", "Update the app service runtime to a supported version")]
    for i in range(18):
        cat, imp, typ, problem = kinds[i % len(kinds)]
        name, si, _, _ = plan[i % len(plan)]
        advisor.append({"sub": subs[si]["id"], "category": cat, "impact": imp, "type": typ, "name": f"{typ.split()[0].lower()}-{name.split('-', 1)[1]}-{i}", "rg": name, "problem": problem,
                        "solution": "See the recommendation in the Azure portal.", "updated": today.isoformat()})
    inv = ppm_azureinv.Inventory()

    def add(si, rg, ns_type, name, props=None, sku="", managed_by=None):
        rid = f"/subscriptions/{subs[si]['id']}/resourceGroups/{rg}/providers/{ns_type}/{name}"
        inv.add({"id": rid, "name": name, "type": ns_type.lower(), "location": "eastus2", "resourceGroup": rg, "subscriptionId": subs[si]["id"], "properties": props or {}, "sku": {"name": sku} if sku else None, "tags": {}, "managedBy": managed_by})
        return rid
    groups.append({"sub": subs[0]["id"], "name": "rg-fabric-sandbox", "location": "eastus2", "tags": {"Purpose": "FabricMigrationSandbox"}})
    for name, si, _, _ in plan:
        short = name.split("-", 1)[1]
        vnet = add(si, name, "Microsoft.Network/virtualNetworks", f"vnet-{short}")
        nic = add(si, name, "Microsoft.Network/networkInterfaces", f"nic-{short}", {"ipConfigurations": [{"properties": {"subnet": {"id": vnet + "/subnets/default"}}}]})
        vm = add(si, name, "Microsoft.Compute/virtualMachines", f"vm-{short}", {"networkProfile": {"networkInterfaces": [{"id": nic}]}}, "Standard_D2s_v5")
        add(si, name, "Microsoft.Compute/disks", f"disk-{short}", {}, "Premium_LRS", managed_by=vm)
        add(si, name, "Microsoft.Storage/storageAccounts", f"st{short.replace('-', '')}", {}, "Standard_LRS")
        add(si, name, "Microsoft.KeyVault/vaults", f"kv-{short}", {}, "standard")
    st = add(0, "rg-fabric-sandbox", "Microsoft.Storage/storageAccounts", "stfabricsandbox", {}, "Standard_LRS")
    add(0, "rg-fabric-sandbox", "Microsoft.EventGrid/systemTopics", "evgt-fabricsandbox", {"source": st, "topicType": "Microsoft.Storage.StorageAccounts"})
    add(0, "rg-fabric-sandbox", "Microsoft.KeyVault/vaults", "kv-fabricsandbox", {}, "standard")
    add(0, "rg-fabric-sandbox", "Microsoft.OperationalInsights/workspaces", "law-fabricsandbox", {})
    add(0, "rg-fabric-sandbox", "Microsoft.Fabric/capacities", "fabcapdemo", {"state": "Paused"}, "F2")
    result = inv.result()
    out = ppm_azure.build(subs, groups, advisor, agg.result(), 90, [], {sid: len(v["resources"]) for sid, v in result.items()})
    out["asOf"] = _ts(rng, 1)
    return out, result


def _demo_costs(rng):
    months = [(datetime.now(timezone.utc) - timedelta(days=30 * i)).strftime("%Y-%m-01T00:00:00") for i in (2, 1, 0)]
    meters = [("Power Platform", "Copilot Studio", 5200), ("Power Platform", "Power Automate", 900), ("Power Platform", "Dataverse", 1400), ("Power Platform", "Power Apps", 650),
              ("Azure OpenAI", "Azure OpenAI", 800), ("Virtual Machines", "Virtual Machines", 7400)]
    rows = [{"PreTaxCost": round(base * rng.uniform(0.8, 1.2), 2), "BillingMonth": m, "ServiceName": svc, "MeterCategory": cat, "Currency": "USD"} for m in months for svc, cat, base in meters]
    s = ppm_spend.summarize(rows, ppm_spend.DEFAULT_MATCH, ppm_spend.CREDIT_USD)
    return {**s, "days": 90, "scopes": [{"scope": "subscriptions/00000000-0000-0000-0000-000000000000", "name": "Demo subscription", "rows": len(rows), "cost": s["total"]}],
            "warnings": [], "counts": {"scopes": 1, "lines": len(s["lines"]), "powerPlatformAndCopilotCost": s["matched"]}}


def _demo_snow(rng):
    import ppm_snow
    now = datetime.now(timezone.utc)
    f = "%Y-%m-%d %H:%M:%S"
    cats = ["Software", "Access", "Licensing", "Inquiry", "Network"]
    svcs = ["Microsoft 365", "Power Platform", "SharePoint Online", "Teams", "Power BI"]
    texts = ["Power Automate flow stopped running", "Need a Power BI licence", "Copilot not showing in Teams", "Access to SharePoint site", "Password reset", "Outlook mailbox full", "Power Apps canvas app error"]
    tickets = {}
    for table, label, n in (("incident", "Incidents", 220), ("sc_req_item", "Requested items", 140), ("change_request", "Changes", 40)):
        rows, tx = [], {}
        for i in range(n):
            opened = now - timedelta(days=rng.uniform(0, 100))
            done = rng.random() < 0.82
            resolved = opened + timedelta(days=rng.uniform(0.1, 12)) if done else None
            if resolved and resolved > now:
                resolved = now
            num = f"{table[:3].upper()}{1000000 + i}"
            rows.append({"number": num, "state": "Resolved" if resolved else "In progress", "priority": rng.choice(["1 - Critical", "2 - High", "3 - Moderate", "3 - Moderate", "4 - Low"]), "opened": opened.strftime(f),
                         "resolved": resolved.strftime(f) if resolved else "", "category": rng.choice(cats), "group": rng.choice(["Collaboration Support", "Power Platform Support"]), "service": rng.choice(svcs)})
            tx[num] = rng.choice(texts)
        s = ppm_snow.summarize(rows, now, 90, tx)
        s.update(label=label, table=table, rowsRead=len(rows), capped=False)
        tickets[table] = s
    tables = [{"table": t, "label": l, "state": "readable", "rows": rng.randint(50, 9000)} for t, l in ppm_snow.PROBE[:8]] + [
        {"table": "ast_contract", "label": "Contracts (Contract Management)", "state": "readable", "rows": 4}, {"table": "alm_license", "label": "Software licences", "state": "no access", "detail": ""},
        {"table": "cmdb_software_product_model", "label": "Software product models", "state": "not available", "detail": ""}]
    cand = ppm_snow.register_candidates(
        [{"sys_id": "c1", "number": "CNTR0001001", "short_description": "Tailspin Backup service (DEMO)", "vendor": "Tailspin Backup", "starts": "2025-01-01", "ends": "2027-12-31", "state": "Active", "payment_amount": "210000"},
         {"sys_id": "c2", "number": "CNTR0001002", "short_description": "Litware Ticketing add-on (DEMO)", "vendor": "Litware", "starts": "2026-03-01", "ends": "2027-02-28", "state": "Active", "payment_amount": "54000"}],
        [{"sys_id": "v1", "name": "Tailspin Backup", "website": ""}, {"sys_id": "v2", "name": "Litware", "website": ""}])
    return {"instance": "demo.service-now.com", "me": {"name": "Avery Chen", "department": "IT", "title": "Support analyst"}, "groups": ["Collaboration Support", "Power Platform Support"],
            "tables": tables, "days": 90, "tickets": tickets, "candidates": cand, "warnings": [],
            "counts": {"tablesReadable": 9, "groups": 2, "openTickets": sum(t["open"] for t in tickets.values()), "contracts": 2, "vendors": 2}}


def generate():
    rng = random.Random(42)
    envs = [
        {"id": "Default-demo", "name": "Your organization (default)", "type": "Default", "region": "unitedstates", "isDefault": True,
         "state": "Ready", "created": _ts(rng, 900), "createdBy": "SYSTEM", "hasDataverse": True, "instanceUrl": "", "version": "9.2"},
        {"id": "env-prod", "name": "Operations - Prod", "type": "Production", "region": "unitedstates", "isDefault": False,
         "state": "Ready", "created": _ts(rng, 600), "createdBy": "Avery Chen", "hasDataverse": True, "instanceUrl": "", "version": "9.2"},
        {"id": "env-test", "name": "Operations - Test", "type": "Sandbox", "region": "unitedstates", "isDefault": False,
         "state": "Ready", "created": _ts(rng, 400), "createdBy": "Avery Chen", "hasDataverse": True, "instanceUrl": "", "version": "9.2"},
        {"id": "env-dev", "name": "Jordan Patel's Developer", "type": "Developer", "region": "unitedstates", "isDefault": False,
         "state": "Ready", "created": _ts(rng, 200), "createdBy": "Jordan Patel", "hasDataverse": False, "instanceUrl": "", "version": ""},
    ]
    users = []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i, n in enumerate(PEOPLE * 3):
        name = n if i < len(PEOPLE) else f"{n.split()[0]} {chr(65 + i % 26)}. {n.split()[1]}"
        upn = name.lower().replace(" ", ".").replace("..", ".") + "@example.com"
        tier = rng.choice(["Microsoft 365 included"] * 5 + ["Premium / add-on"] * 2 + ["Free / trial"])
        last = None if rng.random() < 0.15 else _ts(rng, 160)
        users.append({
            "id": "%08x-0000-4000-8000-%012x" % (i, i), "name": name, "upn": upn, "dept": rng.choice(DEPTS), "title": "", "enabled": rng.random() > 0.06,
            "guest": False, "flow": True, "apps": rng.random() > 0.3, "tier": tier,
            "plans": ["FLOW_O365_P2"] if tier.startswith("Micro") else ["FLOW_PER_USER"] if tier.startswith("Prem") else ["FLOW_P2_VIRAL"],
            "skus": ["ENTERPRISEPACK"] if tier.startswith("Micro") else ["POWER_AUTOMATE_PREMIUM"] if tier.startswith("Prem") else ["FLOW_FREE"],
            "lastSignIn": last, "inactive": last is None or last < cutoff,
        })
    flows, apps, conns = [], [], []
    owners = [u for u in users[:12]]
    for i in range(48):
        env = rng.choice(envs)
        o = rng.choice(owners)
        st = rng.choices(["Started", "Stopped", "Suspended"], [70, 20, 10])[0]
        flows.append({
            "id": f"f{i}", "env": env["id"], "envName": env["name"], "name": f"{rng.choice(FLOW_NAMES)} #{i + 1}", "state": st,
            "suspensionReason": "ConnectionNotAuthorized" if st == "Suspended" else "", "ownerId": o["id"], "owner": o["name"],
            "ownerUpn": o["upn"], "ownerState": "active" if o["enabled"] else rng.choice(["disabled", "missing"]),
            "created": _ts(rng, 700), "modified": _ts(rng, 400), "trigger": rng.choice(["Button", "Request", "Recurrence", "ApiConnection"]),
            "connectors": sorted(rng.sample(CONNECTORS, rng.randint(1, 4))), "managed": rng.random() < 0.3})
        flows[-1]["premium"] = bool(set(flows[-1]["connectors"]) & PREMIUM)
    for i in range(24):
        env = rng.choice(envs)
        o = rng.choice(owners)
        apps.append({"id": f"a{i}", "env": env["id"], "envName": env["name"], "name": f"{rng.choice(APP_NAMES)} v{rng.randint(1, 4)}",
                     "type": "Canvas", "owner": o["name"], "ownerUpn": o["upn"], "ownerId": o["id"],
                     "ownerState": "active" if o["enabled"] else "disabled", "created": _ts(rng, 800), "modified": _ts(rng, 500),
                     "plan": rng.choice(["Standard", "Standard", "Premium"]), "connectors": sorted(rng.sample(CONNECTORS, rng.randint(1, 3)))})
        apps[-1]["premium"] = apps[-1]["plan"] == "Premium"
        apps[-1]["sharedUsers"], apps[-1]["sharedGroups"], apps[-1]["onPremGateway"] = rng.randint(0, 120), rng.randint(0, 4), False
    for i in range(70):
        env = rng.choice(envs)
        o = rng.choice(owners)
        conns.append({"id": f"c{i}", "env": env["id"], "envName": env["name"], "connector": rng.choice(CONNECTORS),
                      "name": o["upn"], "createdBy": o["name"], "createdByUpn": o["upn"], "created": _ts(rng, 500),
                      "status": rng.choices(["Connected", "Error"], [88, 12])[0]})
        conns[-1]["errorKind"] = rng.choice(["inactive-token", "inactive-token", "unauthorized"]) if conns[-1]["status"] == "Error" else ""
    platform = {
        "environments": envs, "flows": flows, "apps": apps, "connections": conns,
        "customConnectors": [{"id": "cc1", "env": "env-prod", "envName": "Operations - Prod", "name": "Provider Directory API",
                              "createdBy": "Avery Chen", "created": _ts(rng, 300), "modified": _ts(rng, 60)}],
        "dlp": [{"id": "d1", "name": "Tenant baseline", "scope": "ExceptEnvironments", "environments": 1, "environmentIds": ["env-dev"], "default": "General",
                 "connectorsByClass": {"Confidential": 5, "General": 4, "Blocked": 2},
                 "groups": {"Confidential": ["shared_office365", "shared_sharepointonline", "shared_teams", "shared_sql", "shared_approvals"],
                            "General": ["shared_outlook", "shared_excelonlinebusiness", "shared_powerbi", "shared_azureblob"],
                            "Blocked": ["shared_servicebus", "shared_webcontents"]},
                 "createdBy": "Admin", "modified": _ts(rng, 120)},
                {"id": "d2", "name": "Default env restrictions", "scope": "OnlyEnvironments", "environments": 1, "environmentIds": ["Default-demo"], "default": "Blocked",
                 "connectorsByClass": {"Confidential": 2, "General": 3, "Blocked": 0},
                 "groups": {"Confidential": ["shared_sharepointonline", "shared_office365"], "General": ["shared_teams", "shared_outlook", "shared_approvals"], "Blocked": []},
                 "createdBy": "Admin", "modified": _ts(rng, 30)}],
        "warnings": [], "counts": {"environments": len(envs), "flows": len(flows), "apps": len(apps), "connections": len(conns)}}
    skus = [
        {"skuId": "s1", "sku": "ENTERPRISEPACK", "purchased": 6200, "suspended": 0, "warning": 0, "assigned": 5873, "plans": ["FLOW_O365_P2", "POWERAPPS_O365_P2"]},
        {"skuId": "s2", "sku": "POWER_AUTOMATE_PREMIUM", "purchased": 150, "suspended": 0, "warning": 0, "assigned": 97, "plans": ["FLOW_PER_USER"]},
        {"skuId": "s3", "sku": "FLOW_FREE", "purchased": 10000, "suspended": 0, "warning": 0, "assigned": 412, "plans": ["FLOW_P2_VIRAL"]}]
    licensing = {"skus": skus, "users": users, "signInActivity": True, "totalUsers": 6400,
                 "counts": {"skus": 3, "licensedUsers": len(users), "inactive": sum(u["inactive"] for u in users)}}
    per_day = []
    for d in range(13, -1, -1):
        day = (datetime.now(timezone.utc) - timedelta(days=d)).strftime("%Y-%m-%d")
        per_day.append({"date": day, "Power Automate": rng.randint(40, 120), "Power Apps": rng.randint(60, 180)})
    top = []
    for u in users[:25]:
        a, b = rng.randint(0, 60), rng.randint(0, 90)
        top.append({"upn": u["upn"], "name": u["name"], "Power Automate": a, "Power Apps": b, "total": a + b})
    top.sort(key=lambda x: -x["total"])
    usage = {"days": 14, "labels": ["Power Automate", "Power Apps"], "signIns": sum(t["total"] for t in top), "truncated": False,
             "uniqueUsers": len(top), "perDay": per_day, "topUsers": top,
             "counts": {"signIns": sum(t["total"] for t in top), "uniqueUsers": len(top)}}
    powerbi = {"capacities": [{"id": "cap1", "name": "Premium P1", "sku": "P1", "state": "Active", "region": "East US 2"},
                                {"id": "cap2", "name": "Trial-demo", "sku": "FTL64", "state": "Active", "region": "East US 2"}],
               "workspaces": 312, "workspacesByType": {"Workspace": 280, "PersonalGroup": 32}, "activities": 5400,
               "byActivity": [{"activity": "ViewReport", "count": 4100}, {"activity": "RefreshDataset", "count": 900}, {"activity": "ExportReport", "count": 400}],
               "perDay": [{"date": p["date"], "count": rng.randint(1500, 2000)} for p in per_day[-3:]],
               "estate": [{"capacityId": "cap1", "name": "Premium P1", "sku": "P1", "region": "East US 2", "workspaces": 150, "reports": 1900,
                           "paginated": 120, "dashboards": 140, "models": 1500, "largeModels": 90, "dataflows": 50},
                          {"capacityId": None, "name": "Shared (Pro)", "sku": None, "region": None, "workspaces": 130, "reports": 800,
                           "paginated": 4, "dashboards": 60, "models": 650, "largeModels": 0, "dataflows": 20}],
               "counts": {"capacities": 2, "workspaces": 312, "activities": 5400}}
    powerbi["fabric"] = _demo_fabric(powerbi["capacities"])
    ops = [("MicrosoftFlow", "CreateFlow", 40), ("MicrosoftFlow", "EditFlow", 160), ("MicrosoftFlow", "EditFlowPermission", 22),
           ("PowerApps", "LaunchPowerApp", 910), ("PowerApps", "CreateApp", 12), ("PowerPlatformAdminDlp", "UpdateDlpPolicy", 2),
           ("MicrosoftTeams", "MessageSent", 5200), ("MicrosoftTeams", "MeetingParticipantDetail", 1800),
           ("Exchange", "Send", 8400), ("Exchange", "MailItemsAccessed", 12100), ("SharePoint", "FileAccessed", 9300),
           ("OneDrive", "FileModified", 4100), ("Copilot", "CopilotInteraction", 1030), ("CRM", "ViewRecord", 6800)]
    by_w = {}
    for w, _, c in ops:
        by_w[w] = by_w.get(w, 0) + c
    activity_users = [u["upn"] for u in users]
    purview = {"audit": {"events": sum(o[2] for o in ops), "blobs": 120, "truncated": False,
                         "contentTypes": ["Audit.General", "Audit.Exchange", "Audit.SharePoint"], "workloadsSeen": by_w,
                         "byWorkload": sorted(({"workload": w, "events": c, "users": min(len(activity_users), max(3, c // 40))} for w, c in by_w.items()),
                                              key=lambda x: -x["events"]),
                         "byOperation": [{"workload": w, "operation": o, "count": c} for w, o, c in sorted(ops, key=lambda x: -x[2])],
                         "perDay": [{"date": p["date"], "count": rng.randint(200, 500)} for p in per_day[-3:]],
                         "topUsers": [{"user": u["upn"], "count": rng.randint(5, 80)} for u in users[:10]],
                         "recent": [{"time": _ts(rng, 2), "workload": (w := rng.choice(["MicrosoftTeams", "Exchange", "SharePoint", "OneDrive", "Copilot", "MicrosoftFlow"])),
                                     "operation": {"MicrosoftTeams": "MessageSent", "Exchange": "Send", "SharePoint": "FileAccessed", "OneDrive": "FileModified",
                                                   "Copilot": "CopilotInteraction", "MicrosoftFlow": "EditFlow"}[w], "user": rng.choice(users)["upn"],
                                     "object": "item-demo", "ip": "10.0.0.5", "result": "Succeeded"} for _ in range(15)]},
               "dataMap": {"account": "demo-purview", "assets": 18450, "byAssetType": [{"type": "Power BI Report", "count": 1220}, {"type": "Power BI Dataset", "count": 980}]},
               "warnings": [], "counts": {"auditEvents": sum(o[2] for o in ops), "assets": 18450}}
    labels_mod, label_events, label_use = _demo_labels(rng, users)
    tableau_mod, tableau_names = ppm_tableau.demo(rng, users)
    purview["audit"]["labelEvents"] = label_events
    powerbi["labelUse"] = label_use
    dataverse = {"days": 7, "environments": [{"env": "env-prod", "envName": "Operations - Prod", "runs": 3120,
                 "byStatus": {"Succeeded": 2980, "Failed": 120, "Cancelled": 20},
                 "topFlows": [{"flowId": f["id"], "name": f["name"], "runs": rng.randint(20, 500), "failed": rng.randint(0, 20)} for f in flows[:10]]}],
                 "warnings": [], "counts": {"runs": 3120, "environments": 1}}
    dyn_users = {u["upn"]: {"last": _ts(rng, 20), "count": rng.randint(3, 60), "app": rng.choice(["Dynamics 365", "Power Apps", "Office 365"])}
                 for u in users[:9]}
    productusage = {"days": 30, "warnings": [], "products": {"dynamics": {
        "label": "Dynamics 365", "users": dyn_users, "from": _ts(rng, 30), "to": _ts(rng, 1), "events": sum(v["count"] for v in dyn_users.values()),
        "windowDays": 30, "source": "Demo data"}},
        "counts": {"signIns": sum(v["count"] for v in dyn_users.values()), "users": len(dyn_users)}}
    # Internal per-person datasets (never served as modules), keyed like the live collectors key them.
    extra_skus = ["SPE_E5", "ENTERPRISEPACK", "O365_BUSINESS_PREMIUM", "POWER_BI_PRO", "Microsoft_365_Copilot", "VISIOCLIENT", "DYN365_ENTERPRISE_SALES"]
    directory = {}
    leads = users[:6]  # six people lead the rest, and the first of them reports to the second: enough of a tree to try "who reports to ..."
    for n, u in enumerate(users):
        mine = sorted(set(u["skus"]) | set(rng.sample(extra_skus, rng.randint(1, 3))))
        boss = leads[1] if n == 0 else leads[(n - 1) % 6] if n >= 6 else leads[0]
        title = rng.choice(["Analyst", "Manager", "Specialist", "Director"])
        directory[u["id"]] = {"name": u["name"], "upn": u["upn"], "mail": u["upn"], "enabled": u["enabled"], "dept": u["dept"], "title": "Director" if n < 6 else title,
                              "mgr": boss["id"] if boss["id"] != u["id"] else "", "mgrName": boss["name"] if boss["id"] != u["id"] else "",
                              "guest": False, "skus": mine, "last": u["lastSignIn"], "lastInteractive": u["lastSignIn"],
                              "lastNonInteractive": u["lastSignIn"], "lastSuccessful": u["lastSignIn"]}
        u["manager"] = directory[u["id"]]["mgrName"]
    usage_users = {t["upn"].lower(): {lab: {"count": t[lab], "last": _ts(rng, 14)} for lab in ("Power Automate", "Power Apps") if t[lab]} for t in top}
    audit_users = {}
    for u in users:
        if rng.random() < 0.25:
            continue  # signed in to nothing in the audit window: the people a licence review cares about
        audit_users[u["upn"].lower()] = {w: {"count": rng.randint(1, 400), "last": _ts(rng, 3)}
                                         for w in rng.sample(["MicrosoftTeams", "Exchange", "SharePoint", "OneDrive", "Copilot", "MicrosoftForms", "Planner", "CRM", "PowerApps"], rng.randint(1, 5))}
    pbi_users = {u["upn"].lower(): {"count": rng.randint(1, 120), "last": _ts(rng, 3)} for u in users[:14]}
    # Per-person detail: what each person did in each product, with a few things that went wrong.
    names_by_upn = {}
    for f in flows:
        names_by_upn.setdefault(f["ownerUpn"].lower(), []).append(f)
    audit_detail, pbi_detail, usage_fail, flowruns = {}, {}, {}, {}
    sites = ["https://example.sharepoint.com/sites/Claims", "https://example.sharepoint.com/sites/Finance", "https://example-my.sharepoint.com/personal/me"]
    for upn, workloads in audit_users.items():
        for w, v in workloads.items():
            group = ppm_activity.group_of(w)
            if not group:
                continue
            for _ in range(min(v["count"], 40 if group == "copilot" else 6)):
                ev = {"CreationTime": _ts(rng, 10 if group == "copilot" else 3), "Workload": w, "ClientIP": "10.0.0." + str(rng.randint(2, 200)), "ResultStatus": "Succeeded"}
                if group == "powerplatform":
                    mine = names_by_upn.get(upn) or flows[:3]
                    f = rng.choice(mine)
                    ev.update(Operation=rng.choice(["CreateFlow", "EditFlow", "EditFlow", "LaunchPowerApp"] if w == "MicrosoftFlow" else ["LaunchPowerApp", "CreateApp", "EditApp"]),
                              FlowDisplayName=f["name"] if w == "MicrosoftFlow" else "", AppName="" if w == "MicrosoftFlow" else rng.choice(APP_NAMES),
                              EnvironmentName=f["envName"], FlowConnectorNames=", ".join(c.replace("shared_", "") for c in f["connectors"]))
                    if rng.random() < 0.12:
                        ev.update(Operation="FlowSaveBlockedByDlp", ResultStatus="Failed")
                elif group == "sharepoint":
                    ev.update(Operation=rng.choice(["FileAccessed", "FileModified", "FileUploaded", "SharingSet", "FileAccessed"]), SiteUrl=rng.choice(sites))
                elif group == "copilot":
                    data = {"AppHost": rng.choice(["Office", "Edge", "Word", "Teams", "Outlook", "Excel", "OutlookSidepane"]), "ThreadId": f"19:{upn}:{rng.randint(1, 12)}",
                            "Messages": [{"Id": "p", "isPrompt": True}, {"Id": "r", "isPrompt": False}], "AccessedResources": [],
                            "ModelTransparencyDetails": [{"ModelProviderName": "OpenAI", "ModelName": rng.choice(["gpt-55-medium", "gpt-56-medium"])}]}
                    if rng.random() < 0.08:
                        data["AISystemPlugin"] = [{"Id": "Microsoft.Copilot.ImageGeneration", "Name": "Image generation"}]
                    if rng.random() < 0.15:
                        data["AccessedResources"].append({"Type": "WebSearchQuery", "Name": "WebSearchQuery"})
                    if rng.random() < 0.12:
                        made = rng.choice(["Claims dashboard.html", "Quarterly brief.pdf", "Policy summary.docx", "Forecast model.xlsx", "Source bundle.zip"])
                        data["AccessedResources"].append({"Type": made.rsplit(".", 1)[-1], "Name": f"{made} {rng.randint(1, 9)}", "Action": "create"})
                    if rng.random() < 0.3:
                        data["AccessedResources"].append({"Type": rng.choice(["docx", "xlsx", "EmailMessage", "TeamsMessage"]), "Name": "Demo item"})
                    ev.update(Operation="CopilotInteraction", CopilotEventData=data)
                    if rng.random() < 0.05:
                        data["AccessedResources"].append({"Name": "Finance Q3 forecast.xlsx", "Status": "failure", "PolicyDetails": "Blocked by a sensitivity label policy"})
                else:
                    ev.update(Operation=rng.choice(["ViewRecord", "UpdateRecord", "CreateRecord"]), EntityName=rng.choice(["account", "contact", "opportunity", "incident"]))
                ppm_activity.add(audit_detail, upn, group, ev)
    ppm_activity.finish(audit_detail)
    for upn, v in pbi_users.items():
        for _ in range(min(v["count"], 8)):
            ev = {"CreationTime": _ts(rng, 3), "Operation": rng.choice(["ViewReport", "ViewReport", "ExportReport", "RefreshDataset", "CreateReport"]),
                  "ReportName": rng.choice(["Claims KPIs", "Provider Network", "Finance Close", "SLA Tracker"]), "WorkSpaceName": rng.choice(["Claims", "Finance", "Operations"]),
                  "IsSuccess": rng.random() > 0.1}
            ppm_activity.add(pbi_detail, upn, "powerbi", ev)
    ppm_activity.finish(pbi_detail)
    for u in users[:6]:
        ppm_activity.add_fail(usage_fail, u["upn"].lower(), {"time": _ts(rng, 10), "app": "Power Automate", "code": 53003, "reason": "Access has been blocked by Conditional Access policies.",
                                                            "detail": "", "ca": "failure", "ip": "10.0.0.77"})
    for f in flows[:20]:
        r = rng.randint(5, 80)
        flowruns[f["id"].lower()] = {"runs": r, "failed": rng.randint(0, 6), "lastRun": _ts(rng, 2), "lastFailed": _ts(rng, 3), "lastError": "ActionFailed: The connection is not authorized."}
    flowhistory = {}
    for f in flows:
        if f["state"] == "Stopped":
            ppm_flowhistory.apply_to_flow(f, None)
            continue
        bad = rng.random() < 0.18
        s = {"failed": rng.randint(1, 12) if bad else 0, "failedCapped": False, "lastFailed": _ts(rng, 20) if bad else None,
             "lastError": "ActionFailed: An action failed. No dependent actions succeeded." if bad else "", "runsSampled": 40 if bad else None, "lastRun": _ts(rng, 3) if bad else None}
        flowhistory[f["id"].lower()] = s
        ppm_flowhistory.apply_to_flow(f, s)
    failing = sum(1 for s in flowhistory.values() if s["failed"])
    flowhistory_mod = {"days": 28, "checked": len(flowhistory), "skipped": len(flows) - len(flowhistory), "failing": failing, "warnings": [],
                       "counts": {"flows checked": len(flowhistory), "flows with failed runs": failing}}
    return {"platform": platform, "licensing": licensing, "usage": usage, "powerbi": powerbi, "purview": purview,
            "dataverse": dataverse, "flowhistory": flowhistory_mod, "productusage": productusage, "guestauth": ppm_guestauth.demo(), "capacity": _demo_capacity(rng, platform["environments"]), "costmgmt": _demo_costs(rng), "servicenow": _demo_snow(rng),
            "labels": labels_mod, "azuretags": _demo_tags(rng), **dict(zip(("azure", "_azure_inventory"), _demo_azure(rng))), "pbisources": _demo_pbisources(), "pbigateways": _demo_gateways(), "tableau": tableau_mod, "_tableau_users": tableau_names,
            "_directory": directory, "_managers_read": True, "_usage_users": usage_users, "_audit_users": audit_users, "_pbi_users": pbi_users,
            "_audit_detail": audit_detail, "_pbi_detail": pbi_detail, "_usage_fail": usage_fail, "_flowruns": flowruns, "_flowhistory": flowhistory}
