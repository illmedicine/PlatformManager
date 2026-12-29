"""Usage, cost and savings analytics derived from collected data. Pure functions: no network access.

Prices are assumptions (USD per month) and must be confirmed against your organization's agreement; edit `pricing` in config.
"""
from datetime import datetime, timezone

DEFAULT_PRICING = {
    "currency": "USD",
    "skus": {"POWER_AUTOMATE_PREMIUM": 15, "POWERAPPS_PER_USER": 20, "FLOW_PER_USER": 15, "POWERAPPS_PREMIUM": 20},
    "defaultPremiumUser": 15,
    "emptyEnvironmentMonthly": 0,
}
# Approximate list of premium connectors; verify against Microsoft's current connector reference.
PREMIUM_CONNECTORS = {
    "shared_sql", "shared_commondataserviceforapps", "shared_commondataservice", "shared_servicebus", "shared_azureblob",
    "shared_documentdb", "shared_webcontents", "shared_salesforce", "shared_sap", "shared_azureeventgrid",
    "shared_kusto", "shared_azuretables", "shared_azurequeues", "shared_http",
}
INACTIVE_FLOW_DAYS = 90


def _age(ts):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(ts.replace("Z", "+00:00"))).days
    except (ValueError, AttributeError):
        return None


def _price(user, pricing):
    skus = pricing.get("skus", {})
    p = sum(skus.get(s, 0) for s in user.get("skus", []))
    return p or pricing.get("defaultPremiumUser", 0)


def analyze(data, pricing=None):
    pricing = {**DEFAULT_PRICING, **(pricing or {})}
    p, lic = data.get("platform"), data.get("licensing")
    if not p:
        return None
    flows, apps, conns, envs = p["flows"], p["apps"], p["connections"], p["environments"]
    users = {u["id"]: u for u in (lic or {}).get("users", [])}
    premium = lambda cs: [c for c in cs if c in PREMIUM_CONNECTORS]  # noqa: E731
    is_prem = lambda x: x["premium"] if x.get("premium") is not None else bool(premium(x["connectors"]))  # noqa: E731
    dept_of = lambda oid: (users.get(oid) or {}).get("dept") or "Unknown"  # noqa: E731

    recs = []

    def add(rid, title, detail, severity, confidence, items, savings=0, page=None):
        if items:
            recs.append({"id": rid, "title": title, "detail": detail, "severity": severity, "confidence": confidence,
                         "savingsMonthly": round(savings), "count": len(items), "items": items[:50], "page": page})

    if lic and lic.get("signInActivity"):
        prem_inactive = [u for u in users.values() if u["tier"].startswith("Premium") and u["inactive"]]
        add("reclaim-inactive-premium", "Reclaim Premium licences from inactive users",
            "Premium / add-on seat holders with no sign-in in the inactivity window. Confirm with the user's manager, then unassign.",
            "high", "high", [{"name": u["name"], "env": u["dept"], "info": f"{', '.join(u['skus'])}; last sign-in {u['lastSignIn'] or 'never'}"} for u in prem_inactive],
            sum(_price(u, pricing) for u in prem_inactive), "licensing")
        prem_disabled = [u for u in users.values() if u["tier"].startswith("Premium") and not u["enabled"] and not u["inactive"]]
        add("reclaim-disabled-premium", "Reclaim Premium licences from disabled accounts", "Disabled accounts still holding a paid seat.",
            "high", "high", [{"name": u["name"], "env": u["dept"], "info": ", ".join(u["skus"])} for u in prem_disabled],
            sum(_price(u, pricing) for u in prem_disabled), "licensing")

    owners_premium = {f["ownerId"] for f in flows if is_prem(f)} | {a["ownerId"] for a in apps if is_prem(a)}
    idle_prem = [u for u in users.values() if u["tier"].startswith("Premium") and u["enabled"] and not u["inactive"] and u["id"] not in owners_premium]
    add("premium-no-premium-workload", "Premium seats whose owner has no premium workload",
        "Active users on a Premium plan who own no flows or apps using premium connectors. They may still run shared premium apps, so verify before downgrading.",
        "medium", "low", [{"name": u["name"], "env": u["dept"], "info": ", ".join(u["skus"])} for u in idle_prem],
        sum(_price(u, pricing) for u in idle_prem), "licensing")

    gap = [f for f in flows if is_prem(f) and users.get(f["ownerId"]) and not users[f["ownerId"]]["tier"].startswith("Premium")]
    add("licence-gap", "Flows using premium connectors without a Premium licence",
        "Compliance and suspension risk, and a possible true-up cost. Either license the owner or move the flow to a service account with the right plan.",
        "high", "medium", [{"name": f["name"], "env": f["envName"], "info": f"{f['owner'] or f['ownerUpn']}: {', '.join(premium(f['connectors']) or f['connectors'][:3])}"} for f in gap],
        0, "flows")

    used_by_env = {}
    for x in flows + apps:
        used_by_env.setdefault(x["env"], set()).update(x["connectors"])
    unused = [c for c in conns if c["connector"] not in used_by_env.get(c["env"], set())]
    add("unused-connections", "Connections not used by any flow or app in their environment",
        "Cleanup candidates. Connections carry the creator's credentials, so unused ones are also a security exposure.",
        "low", "medium", [{"name": c["connector"].replace("shared_", ""), "env": c["envName"], "info": c["createdBy"]} for c in unused], 0, "connections")

    count_env = {e["id"]: 0 for e in envs}
    for x in flows + apps + conns:
        count_env[x["env"]] = count_env.get(x["env"], 0) + 1
    empty = [e for e in envs if not e["isDefault"] and count_env.get(e["id"], 0) == 0]
    add("empty-environments", "Environments with no flows, apps or connections",
        "Dataverse-enabled environments consume capacity. Confirm they are unused (maker portal, owner) and then delete or back up and delete.",
        "medium", "medium", [{"name": e["name"], "env": e["type"], "info": f"created {e['created'] or '?'} by {e['createdBy']}"} for e in empty],
        pricing.get("emptyEnvironmentMonthly", 0) * len(empty), "environments")

    dormant = [f for f in flows if f["state"] == "Stopped" and (_age(f["modified"]) or 0) >= INACTIVE_FLOW_DAYS]
    add("dormant-flows", f"Flows stopped for {INACTIVE_FLOW_DAYS}+ days", "Retire or archive; each one is still an asset to govern and may hold live connections.",
        "low", "high", [{"name": f["name"], "env": f["envName"], "info": f"{_age(f['modified'])} days"} for f in dormant], 0, "flows")

    # ---- rollups
    dept = {}
    for f in flows:
        d = dept.setdefault(dept_of(f["ownerId"]), {"department": dept_of(f["ownerId"]), "flows": 0, "apps": 0, "premiumFlows": 0, "suspended": 0, "licensedUsers": 0, "inactiveLicences": 0})
        d["flows"] += 1
        d["premiumFlows"] += bool(is_prem(f))
        d["suspended"] += f["state"] == "Suspended"
    for a in apps:
        d = dept.setdefault(dept_of(a["ownerId"]), {"department": dept_of(a["ownerId"]), "flows": 0, "apps": 0, "premiumFlows": 0, "suspended": 0, "licensedUsers": 0, "inactiveLicences": 0})
        d["apps"] += 1
    for u in users.values():
        d = dept.setdefault(u["dept"] or "Unknown", {"department": u["dept"] or "Unknown", "flows": 0, "apps": 0, "premiumFlows": 0, "suspended": 0, "licensedUsers": 0, "inactiveLicences": 0})
        d["licensedUsers"] += 1
        d["inactiveLicences"] += bool(u["inactive"])
    owners = {}
    for x, kind in [(f, "flows") for f in flows] + [(a, "apps") for a in apps]:
        o = owners.setdefault(x["ownerId"], {"owner": x.get("owner") or x.get("ownerUpn") or x["ownerId"], "department": dept_of(x["ownerId"]), "flows": 0, "apps": 0, "state": x.get("ownerState", "unknown")})
        o[kind] += 1
    conn_use = {}
    for x, kind in [(f, "flows") for f in flows] + [(a, "apps") for a in apps]:
        for c in x["connectors"]:
            u = conn_use.setdefault(c, {"connector": c, "flows": 0, "apps": 0, "premium": c in PREMIUM_CONNECTORS})
            u[kind] += 1
    monthly = sum(r["savingsMonthly"] for r in recs)
    return {
        "currency": pricing["currency"], "pricingNote": "Prices are assumptions; edit pricing in config/powerplatform.json.",
        "savingsMonthly": monthly, "savingsAnnual": monthly * 12,
        "recommendations": sorted(recs, key=lambda r: (-r["savingsMonthly"], {"high": 0, "medium": 1, "low": 2}[r["severity"]])),
        "byDepartment": sorted(dept.values(), key=lambda d: -(d["flows"] + d["apps"])),
        "byOwner": sorted(owners.values(), key=lambda o: -(o["flows"] + o["apps"]))[:50],
        "byConnector": sorted(conn_use.values(), key=lambda c: -(c["flows"] + c["apps"])),
        "totals": {"environments": len(envs), "flows": len(flows), "apps": len(apps), "connections": len(conns), "licensedUsers": len(users)},
    }


def ai_payload(analytics, include_personal=False):
    """Aggregated facts sent to the model. Names of people are excluded unless explicitly enabled."""
    out = {
        "currency": analytics["currency"], "totals": analytics["totals"], "estimatedSavingsMonthly": analytics["savingsMonthly"],
        "byDepartment": analytics["byDepartment"][:15], "byConnector": analytics["byConnector"][:20],
        "recommendations": [{k: r[k] for k in ("id", "title", "severity", "confidence", "savingsMonthly", "count")} for r in analytics["recommendations"]],
    }
    if include_personal:
        out["topOwners"] = analytics["byOwner"][:10]
    return out
