"""Power BI gateways and their connections, read through the Fabric API (read only).

Shows how close each gateway cluster is to its limit of people and groups, who holds which role, and which connections are idle, duplicated,
owned by one person or by someone who has left. Pure functions: the collector in ppm_collect reads the API and passes what it read to build().
Verified on this tenant 2026-12-17: role assignments carry only a principal id and type (names come from Microsoft Graph), and the Power BI portal
states a limit of 100 people and groups per gateway cluster.
"""
import re
import urllib.parse
from datetime import datetime, timezone

PRINCIPAL_LIMIT = 100  # per gateway cluster, as the Power BI portal states it (override with modules.pbigateways.principalLimit)
WARN_PCT, RISK_PCT = 80, 90
IDLE_DAYS = (90, 180)
GATEWAY_ROLE_ORDER = ("Admin", "ConnectionCreatorWithResharing", "ConnectionCreator")
ROLE_LABEL = {"Admin": "Admin", "ConnectionCreator": "Connection creator", "ConnectionCreatorWithResharing": "Connection creator with resharing",
              "Owner": "Owner", "User": "User", "UserWithReshare": "User with resharing", "PendingOwner": "Pending owner"}
KIND_LABEL = {"OnPremisesGateway": "On-premises gateway", "OnPremisesGatewayPersonal": "Personal gateway", "VirtualNetworkGateway": "Virtual network gateway",
              "StreamingVirtualNetworkGateway": "Streaming virtual network gateway", "ShareableCloud": "Cloud", "PersonalCloud": "Personal cloud", "Automatic": "Automatic", "None": "Not bound"}

# code -> (label, tone, why). Tones are the pill tones the pages use: risk, warn, info.
FLAGS = {
    "owner-gone": ("Owner left", "risk", "An owner's account is disabled or no longer exists, so nobody active may be able to change its credentials."),
    "everyone": ("Whole organisation", "risk", "It is shared with every user in the tenant."),
    "never-used": ("Never used", "warn", "No use of its credentials is recorded. A candidate to delete once its owner confirms."),
    "idle-180": ("Idle 180+ days", "warn", "Its credentials were last used more than 180 days ago."),
    "idle-90": ("Idle 90+ days", "info", "Its credentials were last used more than 90 days ago."),
    "duplicate": ("Duplicate", "warn", "Another connection on the same gateway points at the same server and database."),
    "sole-owner": ("One owner", "warn", "One named person owns it and no group does: if they leave or are away, nobody else can change it."),
    "no-group": ("People only", "info", "Access is given to named people and no group, so every new team member has to be added by hand."),
    "not-bound": ("Bound to nothing", "info", "Power BI records no item (model, report, pipeline) using it."),
    "pending-owner": ("Owner pending", "info", "An owner has been named but has not yet taken over the credentials."),
    "personal": ("Personal gateway", "info", "It runs through a personal-mode gateway, which web editing cannot use."),
    "unread": ("Access not read", "info", "The app could not read who holds access to this connection, so nothing is said about it."),
}
SEVERITY = {"risk": 100, "warn": 10, "info": 1}


def _low(s):
    return str(s or "").strip().lower()


def _parse(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def idle_days(ts, now):
    t = _parse(ts)
    return None if t is None else max(0, (now - t).days)


def clean_path(p):
    """A connection's server or address with anything that could carry a secret removed: a web address loses its user, query and fragment; key=value secrets are masked."""
    s = str(p or "").strip()
    if re.match(r"^https?://", s, re.I):
        u = urllib.parse.urlsplit(s)
        s = f"{u.scheme}://{u.hostname or ''}{u.path}"
    s = re.sub(r"(?i)\b(password|pwd|secret|token|key|sig)\s*=\s*[^;&]*", r"\1=***", s)
    return s[:300]


def normalize_gateway(raw):
    gid = _low(raw.get("id"))
    if not gid:
        return None
    t = raw.get("type") or ""
    return {"id": gid, "name": str(raw.get("displayName") or ("Personal gateway" if t == "OnPremisesPersonal" else gid[:8]))[:160], "type": t,
            "version": str(raw.get("version") or ""), "members": raw.get("numberOfMemberGateways"), "loadBalancing": raw.get("loadBalancingSetting") or ""}


def normalize_connection(raw):
    cid = _low(raw.get("id"))
    if not cid:
        return None
    cd, cr, rec = raw.get("connectionDetails") or {}, raw.get("credentialDetails") or {}, raw.get("connectionRecency") or {}
    return {"id": cid, "name": str(raw.get("displayName") or "")[:160], "gatewayId": _low(raw.get("gatewayId")), "kind": raw.get("connectivityType") or "",
            "type": str(cd.get("type") or ""), "path": clean_path(cd.get("path")), "credential": cr.get("credentialType") or "", "sso": cr.get("singleSignOnType") or "",
            "privacy": raw.get("privacyLevel") or "", "created": rec.get("createdDateTime"), "lastBound": rec.get("lastBoundDateTime"), "lastUsed": rec.get("lastCredentialUsedDateTime")}


def normalize_assignments(rows):
    out = []
    for r in rows or []:
        p = r.get("principal") or {}
        pid = _low(p.get("id") or r.get("id"))
        if pid:
            out.append({"id": pid, "type": p.get("type") or "User", "role": r.get("role") or "", "display": str(p.get("displayName") or "")[:160],
                        "upn": str((p.get("userDetails") or {}).get("userPrincipalName") or "")[:160]})
    return out


def principal_ids(*assignment_maps):
    """Every user, group and service principal id the assignments name, for one Microsoft Graph lookup."""
    ids = set()
    for m in assignment_maps:
        for rows in m.values():
            for a in rows or []:
                if a["type"] in ("User", "Group", "ServicePrincipal"):
                    ids.add(a["id"])
    return sorted(ids)


def _who(a, names):
    n = names.get(a["id"])
    if a["type"] == "EntireTenant":
        return {"id": a["id"], "type": a["type"], "name": a["display"] or "Everyone in the organisation", "upn": "", "enabled": True, "gone": False}
    if n is None and not a["display"]:
        return {"id": a["id"], "type": a["type"], "name": "Removed or unreadable", "upn": a["upn"], "enabled": False, "gone": True}
    return {"id": a["id"], "type": a["type"], "name": (n or {}).get("name") or a["display"] or a["id"][:8], "upn": (n or {}).get("upn") or a["upn"],
            "enabled": (n or {}).get("enabled", True), "gone": False}


def _dup_key(c):
    return (c["gatewayId"], _low(c["type"]), re.sub(r"\s+", "", _low(c["path"]))) if c["path"] else None


def build(gateways, gw_assign, connections, conn_assign, names, asof, warnings=(), limit=PRINCIPAL_LIMIT, now=None):
    """The page's data: per gateway the people-and-groups count against the limit and the roles held; per connection who owns and uses it and what stands out."""
    now = now or datetime.now(timezone.utc)
    gname = {g["id"]: g["name"] for g in gateways}
    dups = {}
    for c in connections:
        k = _dup_key(c)
        if k:
            dups.setdefault(k, []).append(c["id"])
    dup_of = {cid: len(ids) for ids in dups.values() if len(ids) > 1 for cid in ids}

    conn_rows = []
    for c in connections:
        rows = conn_assign.get(c["id"])
        read = rows is not None
        who = [dict(_who(a, names), role=a["role"]) for a in (rows or [])]
        owners = [w for w in who if w["role"] in ("Owner", "PendingOwner")]
        people = [w for w in who if w["type"] == "User" and w["role"] not in ("Owner", "PendingOwner")]
        groups = [w for w in who if w["type"] == "Group"]
        flags = []
        days = idle_days(c["lastUsed"], now)
        if read:
            if any(w["gone"] or not w["enabled"] for w in owners if w["type"] == "User"):
                flags.append("owner-gone")
            if any(w["type"] == "EntireTenant" for w in who):
                flags.append("everyone")
        if c["lastUsed"] is None:
            flags.append("never-used")
        elif days is not None and days >= IDLE_DAYS[1]:
            flags.append("idle-180")
        elif days is not None and days >= IDLE_DAYS[0]:
            flags.append("idle-90")
        if c["id"] in dup_of:
            flags.append("duplicate")
        if read:
            real = [w for w in owners if w["role"] == "Owner"]
            if len(real) == 1 and real[0]["type"] == "User" and not groups:
                flags.append("sole-owner")
            if who and all(w["type"] == "User" for w in who):
                flags.append("no-group")
            if any(w["role"] == "PendingOwner" for w in who):
                flags.append("pending-owner")
        else:
            flags.append("unread")
        if c["lastBound"] is None:
            flags.append("not-bound")
        if c["kind"] == "OnPremisesGatewayPersonal":
            flags.append("personal")
        conn_rows.append({**c, "gateway": gname.get(c["gatewayId"]) or KIND_LABEL.get(c["kind"]) or "Not in the gateway list", "kindLabel": KIND_LABEL.get(c["kind"], c["kind"]),
                          "idleDays": days, "assignmentsRead": read, "owners": [{k: o[k] for k in ("name", "upn", "type", "enabled", "gone", "role")} for o in owners],
                          "people": len(people), "groups": len(groups), "holders": len(who), "duplicateOf": dup_of.get(c["id"], 0),
                          "access": [{k: w[k] for k in ("name", "upn", "type", "role", "enabled")} for w in who], "flags": flags,
                          "score": sum(SEVERITY[FLAGS[f][1]] for f in flags)})
    conn_rows.sort(key=lambda r: (-r["score"], r["name"].lower()))

    gw_rows, findings = [], []
    for g in gateways:
        rows = gw_assign.get(g["id"])
        read = rows is not None
        who = [dict(_who(a, names), role=a["role"]) for a in (rows or [])]
        roles = {r: sum(1 for w in who if w["role"] == r) for r in GATEWAY_ROLE_ORDER}
        n = len(who)
        pct = round(100 * n / limit) if read and limit else None
        band = "risk" if pct is not None and pct >= RISK_PCT else "warn" if pct is not None and pct >= WARN_PCT else "ok"
        mine = [c for c in conn_rows if c["gatewayId"] == g["id"]]
        people = sum(1 for w in who if w["type"] == "User")
        grp = sum(1 for w in who if w["type"] == "Group")
        row = {**g, "typeLabel": {"OnPremises": "On-premises gateway", "OnPremisesPersonal": "Personal gateway", "VirtualNetwork": "Virtual network gateway"}.get(g["type"], g["type"]),
               "assignmentsRead": read, "principals": n if read else None, "limit": limit, "free": limit - n if read else None, "pct": pct, "band": band if read else "info",
               "roles": roles, "people": people, "groups": grp, "servicePrincipals": sum(1 for w in who if w["type"] == "ServicePrincipal"),
               "everyone": any(w["type"] == "EntireTenant" for w in who), "disabledPeople": sum(1 for w in who if w["type"] == "User" and (w["gone"] or not w["enabled"])),
               "connections": len(mine), "neverUsed": sum(1 for c in mine if "never-used" in c["flags"]), "idle180": sum(1 for c in mine if "idle-180" in c["flags"]),
               "duplicates": sum(1 for c in mine if "duplicate" in c["flags"]), "soleOwner": sum(1 for c in mine if "sole-owner" in c["flags"]),
               "noGroup": sum(1 for c in mine if "no-group" in c["flags"]), "ownerGone": sum(1 for c in mine if "owner-gone" in c["flags"]),
               "access": sorted(({k: w[k] for k in ("name", "upn", "type", "role", "enabled")} for w in who),
                                key=lambda w: (GATEWAY_ROLE_ORDER.index(w["role"]) if w["role"] in GATEWAY_ROLE_ORDER else 9, w["type"] != "Group", w["name"].lower()))}
        gw_rows.append(row)
        if read and band != "ok":
            findings.append({"tone": band, "text": f"{g['name']} holds {n} of {limit} people and groups ({pct}%), so {limit - n} more can be added before it is full. {people} are named people and {grp} are groups."})
        if read and people and people > 3 * max(grp, 1):
            findings.append({"tone": "info", "text": f"On {g['name']}, {people} of {n} holders are named people. Giving a team's access to one group instead would free that many places."})
    gw_rows.sort(key=lambda r: (-(r["pct"] or 0), r["name"].lower()))

    count = lambda f: sum(1 for c in conn_rows if f in c["flags"])  # noqa: E731
    totals = {"gateways": len(gw_rows), "principals": sum(g["principals"] or 0 for g in gw_rows), "people": sum(g["people"] for g in gw_rows), "groups": sum(g["groups"] for g in gw_rows),
              "connections": len(conn_rows), "neverUsed": count("never-used"), "idle180": count("idle-180"), "duplicateConnections": count("duplicate"),
              "duplicateSets": sum(1 for v in dups.values() if len(v) > 1), "soleOwner": count("sole-owner"), "noGroup": count("no-group"), "ownerGone": count("owner-gone"),
              "everyone": count("everyone"), "unread": count("unread"), "withFlags": sum(1 for c in conn_rows if c["flags"]), "fullest": gw_rows[0]["pct"] if gw_rows else None}
    return {"asOf": asof, "limit": limit, "totals": totals, "gateways": gw_rows, "connections": conn_rows, "findings": findings,
            "flagInfo": {k: {"label": v[0], "tone": v[1], "why": v[2]} for k, v in FLAGS.items()}, "roleLabel": ROLE_LABEL,
            "warnings": list(warnings), "counts": {"gateways": len(gw_rows), "principals": totals["principals"], "connections": len(conn_rows)}}
