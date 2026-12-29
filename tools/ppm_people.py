"""People and per-product usage, assembled from what each collector read about every user.

Four internal datasets, all keyed by lower-case UPN, sit beside the public module data (they are never served as modules):
    _directory      id -> {name, upn, enabled, dept, title, guest, skus, last*, ...}  every Entra user
    _usage_users    upn -> {label: {count, last}}           Power Apps / Power Automate portal sign-ins
    _audit_users    upn -> {workload: {count, last}}        Purview audit log, every Microsoft 365 app
    _pbi_users      upn -> {count, last}                    Power BI activity events
Dynamics sign-ins come from the sign-in index (live collector plus uploaded Entra logs).
Pure functions: the caller passes in whatever it has and a missing source is reported, never guessed.
"""

POWER_PLATFORM = {"PowerApps", "MicrosoftFlow", "PowerPlatform", "PowerPlatformAdmin", "PowerPlatformAdminDlp"}
# Audit workloads that are admin or security plumbing rather than something a person uses.
ADMIN_WORKLOADS = {"Endpoint", "PublicEndpoint", "MicrosoftDefenderForEndpoint", "SecurityComplianceCenter",
                   "ThreatIntelligence", "AzureActiveDirectory"}
MAX_ROWS = 20000
APP_COLUMNS = 10


def _low(s):
    return str(s or "").strip().lower()


def _latest(*times):
    found = [t for t in times if t]
    return max(found) if found else None


def product_of(workload):
    if workload in POWER_PLATFORM:
        return "Power Platform"
    if workload == "PowerBI":
        return "Power BI & Fabric"
    if workload == "CRM":
        return "Dynamics 365"
    if workload in ("SharePoint", "OneDrive"):
        return "SharePoint"
    if workload == "Copilot":
        return "Microsoft Copilot"
    return "Microsoft 365"


def _by_upn(directory):
    return {_low(u.get("upn")): u for u in (directory or {}).values() if u.get("upn")}


def tenant_counts(directory):
    """Headcounts of the whole Entra directory: every account, who holds any licence, and how many hold each one.

    `accounts` is every directory object (guests, service and room accounts and disabled users included), so it is
    not the licensed-user count. `licensed` is the people holding at least one assigned licence.
    """
    users = list((directory or {}).values())
    holders = [u for u in users if u.get("skus")]
    per = {}
    for u in holders:
        for s in u["skus"]:
            per[s] = per.get(s, 0) + 1
    member = [u for u in users if not u.get("guest")]
    return {
        "accounts": len(users),
        "employeesEstimate": sum(1 for u in member if u.get("enabled", True) and str(u.get("dept") or "").strip() and str(u.get("title") or "").strip()),
        "enabled": sum(1 for u in users if u.get("enabled", True)),
        "guests": len(users) - len(member),
        "licensed": len(holders),
        "licensedEnabledMembers": sum(1 for u in holders if u.get("enabled", True) and not u.get("guest")),
        "licensedDisabled": sum(1 for u in holders if not u.get("enabled", True)),
        "licensedGuests": sum(1 for u in holders if u.get("guest")),
        "unlicensedEnabledMembers": sum(1 for u in member if u.get("enabled", True) and not u.get("skus")),
        "bySku": [{"sku": k, "users": n} for k, n in sorted(per.items(), key=lambda kv: (-kv[1], kv[0]))],
    }


def search(directory, q, limit=15):
    """People whose name, UPN or mailbox address contains the text, enabled accounts first."""
    q = _low(q)
    if len(q) < 2:
        return []
    hits = []
    for u in (directory or {}).values():
        name, upn, mail = _low(u.get("name")), _low(u.get("upn")), _low(u.get("mail"))
        if q in name or q in upn or q in mail:
            hits.append((not (name.startswith(q) or upn.startswith(q) or mail.startswith(q)), not u.get("enabled", True), name, u))
    hits.sort(key=lambda h: h[:3])
    return [{"upn": u["upn"], "name": u.get("name", ""), "dept": u.get("dept", ""), "mail": u.get("mail", ""), "enabled": u.get("enabled", True)}
            for *_, u in hits[:limit]]


def _group_kind(g):
    if "Unified" in (g.get("groupTypes") or []):
        return "Microsoft 365 group"
    sec, mail = g.get("securityEnabled"), g.get("mailEnabled")
    return "Mail-enabled security" if sec and mail else "Security" if sec else "Distribution list" if mail else "Other"


def groups_view(groups, direct_ids, limit=500):
    """Group memberships as rows: Active Directory (synced) groups first, then by name."""
    items = [{"id": g.get("id"), "name": g.get("displayName") or "(no name)", "description": g.get("description") or "", "mail": g.get("mail") or "",
              "kind": _group_kind(g), "source": "Active Directory (synced)" if g.get("onPremisesSyncEnabled") else "Cloud",
              "dynamic": "DynamicMembership" in (g.get("groupTypes") or []), "direct": g.get("id") in direct_ids} for g in groups]
    items.sort(key=lambda i: (i["source"] != "Active Directory (synced)", i["name"].lower()))
    return {"available": True, "total": len(items), "adSynced": sum(i["source"].startswith("Active") for i in items),
            "truncated": len(items) > limit, "items": items[:limit]}


def _sign_in(entry, lic):
    src = entry if entry and ("last" in entry or "lastSuccessful" in entry) else (lic or {})
    last = src.get("last") if "last" in src else src.get("lastSignIn")
    return {"last": last, "interactive": src.get("lastInteractive"), "nonInteractive": src.get("lastNonInteractive"),
            "successful": src.get("lastSuccessful")}


def profile(upn, directory, lic_users, usage_users, audit_users, pbi_users, signin_index):
    """One person: identity, every licence assigned, and the latest trace per application from each source."""
    key = _low(upn)
    entry = _by_upn(directory).get(key)
    lic = next((u for u in (lic_users or []) if _low(u.get("upn")) == key), None)
    if not entry and not lic:
        return None
    who = entry or lic
    uid = next((i for i, u in (directory or {}).items() if _low(u.get("upn")) == key), None) or (lic or {}).get("id")
    out = {
        "id": uid, "upn": who.get("upn", upn), "mail": who.get("mail", ""), "name": who.get("name", ""), "dept": who.get("dept", ""), "title": who.get("title", ""),
        "manager": who.get("mgrName") or who.get("manager") or "",
        "enabled": who.get("enabled", True), "guest": bool(who.get("guest")),
        "licences": list((entry or {}).get("skus") or (lic or {}).get("skus") or []),
        "powerPlatform": {"tier": lic["tier"], "plans": lic.get("plans", []), "flow": lic.get("flow"), "apps": lic.get("apps")} if lic else None,
        "signIn": _sign_in(entry, lic),
        "sources": {"directory": directory is not None and bool(directory), "usage": usage_users is not None,
                    "audit": audit_users is not None, "powerbi": pbi_users is not None, "dynamics": bool(signin_index)},
        "usage": [],
    }
    use = out["usage"]
    for label, v in ((usage_users or {}).get(key) or {}).items():
        use.append({"product": "Power Platform", "app": label, "last": v.get("last"), "count": v.get("count"), "source": "Entra sign-in logs"})
    d = ((signin_index or {}).get("dynamics") or {}).get("users", {}).get(key)
    if d:
        use.append({"product": "Dynamics 365", "app": "Dynamics 365 sign-in", "last": d.get("last"), "count": d.get("count"),
                    "source": (signin_index["dynamics"].get("source") or "Entra sign-in logs")})
    for workload, v in ((audit_users or {}).get(key) or {}).items():
        use.append({"product": product_of(workload), "app": workload, "last": v.get("last"), "count": v.get("count"), "source": "Purview audit log"})
    p = (pbi_users or {}).get(key)
    if p:
        use.append({"product": "Power BI & Fabric", "app": "Power BI activity", "last": p.get("last"), "count": p.get("count"), "source": "Power BI activity log"})
    use.sort(key=lambda r: r.get("last") or "", reverse=True)
    return out


def _row(upn, entry, lic=None):
    who = entry or lic or {}
    return {"upn": upn, "name": who.get("name", ""), "dept": who.get("dept", ""), "manager": who.get("mgrName") or who.get("manager") or "", "enabled": who.get("enabled", True),
            "licences": list((entry or {}).get("skus") or (lic or {}).get("skus") or []),
            "lastSignIn": _sign_in(entry, lic)["last"], "apps": {}, "last": None}


def _finish(rows, apps, product, source, extra=None):
    for r in rows:
        r["last"] = _latest(*(a.get("last") for a in r["apps"].values()))
    rows.sort(key=lambda r: (r["last"] or "", r["name"]), reverse=True)
    out = {"available": True, "product": product, "apps": apps, "source": source, "total": len(rows), "rows": rows[:MAX_ROWS]}
    out.update(extra or {})
    return out


def _unavailable(product, reason):
    return {"available": False, "product": product, "reason": reason, "apps": [], "rows": []}


def usage_table(product, directory, lic_users, usage_users, audit_users, pbi_users, signin_index):
    """One row per person with the latest use of each application of one product."""
    idx = _by_upn(directory)
    if product == "powerplatform":
        if not lic_users and not usage_users:
            return _unavailable(product, "Licensing and sign-in data have not been collected yet.")
        rows = {}
        for u in lic_users or []:
            k = _low(u.get("upn"))
            r = rows[k] = _row(u["upn"], idx.get(k), u)
            r["licences"], r["tier"] = list(u.get("skus") or []), u.get("tier", "")
        for k, apps in (usage_users or {}).items():
            r = rows.get(k) or rows.setdefault(k, _row(k, idx.get(k)))
            r["apps"] = dict(apps)
        labels = sorted({lab for r in rows.values() for lab in r["apps"]})
        out = _finish(list(rows.values()), labels, product, "Entra sign-in logs and licence data")
        out["note"] = None if usage_users is not None else "Portal sign-ins have not been collected yet, so only licence data and last sign-in are shown."
        return out
    if product == "m365":
        if audit_users is None:
            return _unavailable(product, "The audit log (Purview) has not been collected yet.")
        counts = {}
        for apps in audit_users.values():
            for w in apps:
                if product_of(w) == "Microsoft 365" and w not in ADMIN_WORKLOADS:
                    counts[w] = counts.get(w, 0) + 1
        cols = [w for w, _ in sorted(counts.items(), key=lambda x: -x[1])[:APP_COLUMNS]]
        rows = {}
        for k, entry in idx.items():
            if entry.get("skus"):
                rows[k] = _row(entry["upn"], entry)
        for k, apps in audit_users.items():
            mine = {w: v for w, v in apps.items() if w in cols}
            if not mine and k not in rows:
                continue
            r = rows.get(k) or rows.setdefault(k, _row(k, idx.get(k)))
            r["apps"] = mine
        return _finish(list(rows.values()), cols, product, "Purview audit log and Entra")
    if product in ("sharepoint", "copilot"):
        if audit_users is None:
            return _unavailable(product, "The audit log (Purview) has not been collected yet.")
        workloads = {"sharepoint": ["SharePoint", "OneDrive"], "copilot": ["Copilot"]}[product]
        rows = {}
        for k, entry in idx.items():  # everyone who holds a licence, so licensed people with no activity show up
            if entry.get("skus") and (product == "sharepoint" or any("copilot" in s.lower() for s in entry["skus"])):
                rows[k] = _row(entry["upn"], entry)
        for k, apps in audit_users.items():
            mine = {w: v for w, v in apps.items() if w in workloads}
            if not mine:
                continue
            r = rows.get(k) or rows.setdefault(k, _row(k, idx.get(k)))
            r["apps"] = mine
        note = "Listed: people holding a Microsoft Copilot licence, and anyone with Copilot activity. No activity next to a licence is a licence in use by no one." if product == "copilot" else None
        return _finish(list(rows.values()), workloads if product == "sharepoint" else ["Copilot"], product, "Purview audit log and Entra", {"note": note})
    if product == "powerbi":
        if pbi_users is None:
            return _unavailable(product, "Power BI activity has not been collected yet (the powerbi module is off or has not synced).")
        rows = []
        for k, v in pbi_users.items():
            r = _row(k, idx.get(k))
            r["apps"] = {"Power BI activity": {"count": v.get("count"), "last": v.get("last")}}
            rows.append(r)
        return _finish(rows, ["Power BI activity"], product, "Power BI activity log")
    if product == "dynamics":
        dyn = ((signin_index or {}).get("dynamics") or {})
        crm = {k: v["CRM"] for k, v in (audit_users or {}).items() if "CRM" in v}
        if not dyn and not crm:
            return _unavailable(product, "No Dynamics 365 sign-ins or audit events have been collected yet.")
        rows = {}
        for k, v in (dyn.get("users") or {}).items():
            r = rows.setdefault(k, _row(k, idx.get(k)))
            r["apps"]["Dynamics 365 sign-in"] = {"count": v.get("count"), "last": v.get("last")}
        for k, v in crm.items():
            r = rows.setdefault(k, _row(k, idx.get(k)))
            r["apps"]["Dynamics 365 audit"] = {"count": v.get("count"), "last": v.get("last")}
        return _finish(list(rows.values()), ["Dynamics 365 sign-in", "Dynamics 365 audit"], product, dyn.get("source") or "Entra sign-in logs")
    raise ValueError("Unknown product.")
