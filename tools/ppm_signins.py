"""Product sign-in evidence: who signed in to a product's service, and when.

Entra sign-in logs record which resource a person signed in to. For a licence that has no usage report of
its own, such as Dynamics 365, a successful sign-in to its resource (Dataverse) is the nearest proof of use.
Interactive and non-interactive sign-ins both count as activity.

Two sources feed the same index: Entra sign-in log exports uploaded as .csv/.xlsx, and the optional
`productusage` collector. Pure functions; the caller supplies ingested sheets or collector output.
"""
import os
import re
from datetime import datetime, timezone

# key -> label, resource ids and a name pattern for exports that carry the resource name only.
PRODUCTS = {
    "dynamics": {
        "label": "Dynamics 365 / Dataverse",
        "resourceIds": ("00000007-0000-0000-c000-000000000000",),
        "namePattern": re.compile(r"dataverse|dynamics|common data service", re.I),
    },
}

# Columns kept from an uploaded log. Entra exports carry 44; the rest only bloat the stored copy.
KEEP = ("date (utc)", "user", "username", "application", "resource", "resource id", "status", "client app")

WINDOW_FULL = 28  # days a log must span before "no sign-in" counts as meaningful


def _norm(s):
    return str(s or "").strip().lower()


def is_signin_log(columns):
    low = {_norm(c) for c in columns}
    return {"date (utc)", "username", "resource"} <= low


def compact(columns, rows):
    """Reduce an uploaded sign-in log to the columns this module reads."""
    keep = [i for i, c in enumerate(columns) if _norm(c) in KEEP]
    return [columns[i].strip() for i in keep], [[r[i] if i < len(r) else "" for i in keep] for r in rows]


def _parse(ts):
    try:
        t = datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def product_for(resource_id, resource_name):
    rid, name = _norm(resource_id), str(resource_name or "")
    for key, p in PRODUCTS.items():
        if rid in p["resourceIds"] or p["namePattern"].search(name):
            return key
    return None


def empty():
    return {}


def add_event(index, key, upn, when, app=""):
    """Fold one successful sign-in into the index."""
    t = when if isinstance(when, datetime) else _parse(when)
    upn = _norm(upn)
    if not t or not upn or not key:
        return
    p = index.setdefault(key, {"label": PRODUCTS[key]["label"], "users": {}, "from": None, "to": None, "events": 0})
    u = p["users"].setdefault(upn, {"last": None, "count": 0, "app": ""})
    u["count"] += 1
    if not u["last"] or _iso(t) > u["last"]:
        u["last"], u["app"] = _iso(t), app or u["app"]
    p["events"] += 1
    p["from"] = _iso(t) if not p["from"] or _iso(t) < p["from"] else p["from"]
    p["to"] = _iso(t) if not p["to"] or _iso(t) > p["to"] else p["to"]


def finish(index, source):
    """Add the covered window and source label once every event is in."""
    for p in index.values():
        a, b = _parse(p["from"]), _parse(p["to"])
        p["windowDays"] = max(1, (b - a).days + 1) if a and b else 0
        p["source"] = source
    return index


def from_sheet(sheet, index=None):
    """Fold an uploaded sign-in log sheet into an index."""
    index = index if index is not None else {}
    col = {_norm(c): i for i, c in enumerate(sheet.get("columns", []))}
    need = [col.get(k) for k in ("date (utc)", "username", "resource")]
    if None in need:
        return index
    i_when, i_upn, i_res = need
    i_rid, i_app, i_st = col.get("resource id"), col.get("application"), col.get("status")
    for r in sheet.get("rows", []):
        if i_st is not None and _norm(r[i_st] if i_st < len(r) else "") not in ("success", ""):
            continue
        key = product_for(r[i_rid] if i_rid is not None and i_rid < len(r) else "", r[i_res] if i_res < len(r) else "")
        if key:
            add_event(index, key, r[i_upn] if i_upn < len(r) else "", r[i_when] if i_when < len(r) else "",
                      r[i_app] if i_app is not None and i_app < len(r) else "")
    return index


def merge(*indexes):
    """Combine indexes from several sources. The window is the span of everything merged."""
    out = {}
    for ix in indexes:
        for key, p in (ix or {}).items():
            o = out.setdefault(key, {"label": p["label"], "users": {}, "from": p["from"], "to": p["to"], "events": 0, "sources": []})
            o["from"] = min(x for x in (o["from"], p["from"]) if x)
            o["to"] = max(x for x in (o["to"], p["to"]) if x)
            o["events"] += p.get("events", 0)
            o["sources"].append(p.get("source", ""))
            for upn, u in p["users"].items():
                m = o["users"].setdefault(upn, {"last": u["last"], "count": 0, "app": u.get("app", "")})
                m["count"] += u["count"]
                if u["last"] and (not m["last"] or u["last"] > m["last"]):
                    m["last"], m["app"] = u["last"], u.get("app", "")
    for o in out.values():
        a, b = _parse(o["from"]), _parse(o["to"])
        o["windowDays"] = max(1, (b - a).days + 1) if a and b else 0
        o["source"] = ", ".join(s for s in o["sources"] if s)
    return out


_cache = {"key": None, "index": {}}


def from_uploads(data_dir, load_all):
    """Index of every uploaded sign-in log. Re-read only when the uploads change."""
    folder = os.path.join(data_dir, "uploads")
    try:
        key = tuple(sorted((e.name, e.stat().st_mtime_ns) for e in os.scandir(folder) if e.name.endswith(".json")))
    except OSError:
        key = ()
    if _cache["key"] == key:
        return _cache["index"]
    parts = []
    for ds in load_all(data_dir):
        ix = {}
        for sheet in ds.get("sheets", {}).values():
            if sheet.get("profile") == "signin-log":
                from_sheet(sheet, ix)
        if ix:
            parts.append(finish(ix, ds.get("name", "upload")))
    _cache.update(key=key, index=merge(*parts))
    return _cache["index"]


def summarise(index):
    """What the page shows about each source: how many people, which dates."""
    return [{"product": k, "label": p["label"], "users": len(p["users"]), "events": p.get("events", 0),
             "from": (p["from"] or "")[:10], "to": (p["to"] or "")[:10], "windowDays": p["windowDays"],
             "source": p.get("source", "")} for k, p in (index or {}).items()]
