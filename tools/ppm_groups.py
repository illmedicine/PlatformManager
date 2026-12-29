"""Reads one person's group memberships against how widely each group is held.

Most people share a baseline of default groups; a minority hold outlying groups that carry Microsoft 365 licences, admin
roles or application access. Pure functions: the caller passes in group sizes, group-assigned licences and roles, and member lists
that it read from Graph (or from demo data). Anything it could not read stays unknown and is reported, never guessed.
"""
import re

DEFAULT_PCT = 50      # a group held by at least this share of all users is a default one
SHARED_MIN = 20       # a group of this many people or more is a shared team group
CLOSE_PCT = 75        # share at least this much of someone's non-default groups to count as close
MEMBER_READ_CAP = 3000  # groups bigger than this are not read member by member
PEER_LIMIT = 25

TIERS = [
    ("access", "Grants licences, admin roles or Microsoft 365 app access", True,
     "These groups assign a licence, grant a directory role, or have a name that points at a Microsoft application."),
    ("small", f"Outlying groups (fewer than {SHARED_MIN} people)", True,
     "Small groups with no sign of what they grant. These are the ones that set this person apart."),
    ("shared", f"Shared by {SHARED_MIN} or more people", False,
     "Team or department groups: common, but not held by most people."),
    ("default", "Default groups most people have", False,
     f"Held by {DEFAULT_PCT}% or more of all users: the baseline everyone gets."),
    ("unknown", "Size not available", False, "The size of these groups could not be read, so they are not classified."),
]

# What a group name suggests it opens up. Matched on whole words and phrases, so "Bipolar" never counts as Power BI.
HINTS = [
    ("Admin or elevated rights", ["admin", "admins", "administrator", "administrators", "owner", "owners", "privileged", "pim", "helpdesk", "elevated", "root"]),
    ("Microsoft 365 licence", ["e1", "e3", "e5", "f1", "f3", "g3", "g5", "a3", "a5", "m365", "o365", "office 365", "microsoft 365", "licence", "license",
                               "licensed", "licensing", "business premium", "ems"]),
    ("Copilot", ["copilot"]),
    ("Power Platform", ["power apps", "powerapps", "power automate", "flow", "power platform", "dataverse", "power pages", "maker", "makers"]),
    ("Power BI", ["power bi", "powerbi", "pbi", "fabric"]),
    ("Dynamics 365", ["dynamics", "d365", "crm"]),
    ("SharePoint, Exchange or OneDrive", ["sharepoint", "spo", "onedrive", "exchange", "exo", "mailbox", "shared mailbox"]),
    ("Visio, Project or Planner", ["visio", "project online", "project plan", "planner"]),
    ("Security and compliance tools", ["intune", "defender", "purview", "entra", "mfa", "conditional access", "sentinel", "dlp", "ediscovery", "information protection"]),
]


def hints_for(name):
    """Labels of what the group name suggests, e.g. ['Power Platform'], from whole words in the name."""
    norm = " " + " ".join(re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(name or "")).lower())) + " "
    return [label for label, words in HINTS if any(f" {w} " in norm for w in words)]


def tier_of(size, pct, licences, roles, hints):
    if licences or roles:
        return "access"
    if size is None:
        return "access" if hints else "unknown"
    if pct is not None and pct >= DEFAULT_PCT:
        return "default"
    if hints:
        return "access"
    return "shared" if size >= SHARED_MIN else "small"


def classify(items, stats, total_users):
    """Add size, share of all users, what the group grants and which tier it falls in to every group row (in place)."""
    for it in items:
        s = (stats or {}).get(it["id"]) or {}
        size = s.get("size")
        licences, roles = list(s.get("licences") or []), list(s.get("roles") or [])
        it["size"] = size
        it["pct"] = round(min(100.0, 100.0 * size / total_users), 1) if size is not None and total_users else None
        it["licences"], it["roles"], it["hints"] = licences, roles, hints_for(it["name"])
        it["tier"] = tier_of(size, it["pct"], licences, roles, it["hints"])
        it["flags"] = ([f"Assigns licence {l}" for l in licences] + [f"Grants role {r}" for r in roles] + [f"Name suggests {h}" for h in it["hints"]]
                       + ([f"Shared by {size:,} people"] if size is not None and size >= SHARED_MIN and it["tier"] in ("shared", "access") else [])
                       + ([f"Only {size:,} people"] if size is not None and size < SHARED_MIN else [])
                       + (["Most people have this"] if it["tier"] == "default" else []))
    order = {k: i for i, (k, *_r) in enumerate(TIERS)}
    items.sort(key=lambda i: (order[i["tier"]], i["size"] if i["size"] is not None else 10 ** 9, i["name"].lower()))
    return items


def categories(items):
    return [{"key": k, "title": t, "open": o, "help": h, "count": sum(i["tier"] == k for i in items)} for k, t, o, h in TIERS]


def peers(person_id, groups, members, directory, close_pct=CLOSE_PCT, limit=PEER_LIMIT):
    """People who hold the same non-default groups as this person, or most of them.

    groups   [{id, name}] the groups to compare on (everything that is not a default group)
    members  group id -> set of user ids, for the groups whose members could be read
    """
    read = [g for g in groups if g["id"] in members]
    if not read:
        return {"compared": 0, "skipped": [g["name"] for g in groups], "exact": [], "close": [], "exactTotal": 0, "closeTotal": 0}
    shared = {}
    for g in read:
        for uid in members[g["id"]]:
            if uid != person_id:
                shared.setdefault(uid, set()).add(g["id"])
    names = {g["id"]: g["name"] for g in read}
    exact, close = [], []
    for uid, got in shared.items():
        pct = 100.0 * len(got) / len(read)
        if pct < close_pct:
            continue
        u = (directory or {}).get(uid) or {}
        row = {"id": uid, "name": u.get("name") or uid, "upn": u.get("upn") or "", "dept": u.get("dept") or "", "enabled": u.get("enabled", True),
               "shared": len(got), "of": len(read), "missing": sorted(names[g] for g in names if g not in got)}
        (exact if len(got) == len(read) else close).append(row)
    exact.sort(key=lambda r: r["name"].lower())
    close.sort(key=lambda r: (-r["shared"], r["name"].lower()))
    return {"compared": len(read), "skipped": [g["name"] for g in groups if g["id"] not in members],
            "exact": exact[:limit], "close": close[:limit], "exactTotal": len(exact), "closeTotal": len(close)}


def _names(items, n=4):
    shown = [i["name"] for i in items[:n]]
    return ", ".join(shown) + (f" and {len(items) - n} more" if len(items) > n else "")


def insights(items, peer):
    """Plain statements about what stands out in this person's groups."""
    by = {k: [i for i in items if i["tier"] == k] for k, *_r in TIERS}
    out = []
    if by["default"]:
        out.append({"kind": "info", "text": f"{len(by['default'])} of {len(items)} groups are defaults that {DEFAULT_PCT}% or more of all users hold."})
    lic = [i for i in items if i["licences"]]
    if lic:
        out.append({"kind": "warn", "text": "Licences come through groups: " + "; ".join(f"{i['name']} ({', '.join(i['licences'])})" for i in lic[:4]) + "."})
    roles = [i for i in items if i["roles"]]
    if roles:
        out.append({"kind": "risk", "text": "Directory roles come through groups: " + "; ".join(f"{i['name']} ({', '.join(i['roles'])})" for i in roles[:4]) + "."})
    named = [i for i in by["access"] if i["hints"] and not i["licences"] and not i["roles"]]
    if named:
        out.append({"kind": "warn", "text": "Group names that point at application access: " + "; ".join(f"{i['name']} ({', '.join(i['hints'])})" for i in named[:5]) + "."})
    if by["small"]:
        out.append({"kind": "warn", "text": f"{len(by['small'])} outlying group{'s' if len(by['small']) != 1 else ''} with fewer than {SHARED_MIN} people: {_names(by['small'])}."})
    if by["shared"]:
        out.append({"kind": "info", "text": f"{len(by['shared'])} group{'s are' if len(by['shared']) != 1 else ' is'} shared by {SHARED_MIN} or more people: {_names(by['shared'])}."})
    if by["unknown"]:
        out.append({"kind": "", "text": f"{len(by['unknown'])} group sizes could not be read, so they are not classified."})
    if peer and peer["compared"]:
        e, c = peer["exactTotal"], peer["closeTotal"]
        out.append({"kind": "info", "text": f"{e:,} {'person has' if e == 1 else 'people have'} the same access across the {peer['compared']} non-default groups compared"
                                            f" and {c:,} {'person has' if c == 1 else 'people have'} close to it ({CLOSE_PCT}% or more)."})
    return out
