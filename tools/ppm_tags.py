"""Azure resource tags and the classification tag, from what the azuretags collector read.

`build` turns the raw subscriptions, resource groups and resources into: every tag key in use, how many Azure SQL, storage and data lake resources carry the
classification tag (Classification = public | private | sensitive by default) and which do not, values that are not in the standard, tags that look like secrets
(the value is never stored), and the resource groups that carry a classification the resources inside lack. Pure functions: nothing here calls Microsoft.
A tag is only a label on the Azure resource: it does not classify the data inside, encrypt anything or restrict access.
"""
import re

DEFAULT_KEY = "Classification"
DEFAULT_VALUES = ("public", "private", "sensitive")
KEY_RE = re.compile(r"classif|sensitiv|confidential|data[-_ .]?(level|tier|class)", re.I)
# Resource type prefix (lower case) -> group. The first prefix that matches wins.
DATA_GROUPS = (
    ("sql", "Azure SQL", ("microsoft.sql/", "microsoft.dbforpostgresql/", "microsoft.dbformysql/", "microsoft.dbformariadb/")),
    ("storage", "Storage and Data Lake", ("microsoft.storage/storageaccounts", "microsoft.datalakestore/", "microsoft.datalakeanalytics/")),
    ("other", "Other data services", ("microsoft.documentdb/", "microsoft.synapse/", "microsoft.kusto/", "microsoft.databricks/", "microsoft.datafactory/", "microsoft.purview/", "microsoft.fabric/")),
)
SECRET_KEY_RE = re.compile(r"(^|[-_ .])(password|passwd|pwd|secret|token|api[-_ ]?key|access[-_ ]?key|account[-_ ]?key|sas|connection[-_ ]?string|credential)s?($|[-_ .])", re.I)
SECRET_VAL_RE = re.compile(r"(accountkey=|sharedaccesssignature|[?&]sig=|password=|pwd=|-----BEGIN|^eyJ[\w-]{20,}\.|^[A-Za-z0-9+/]{40,}={0,2}$|^[0-9a-fA-F]{32,}$)", re.I)
PLAIN = {"true", "false", "none", "n/a", "na", "yes", "no", "null", "required", "not required"}
ROWS_KEEP = 5000


def secret_suspect(key, value):
    v = str(value or "").strip()
    if not v:
        return False
    if SECRET_VAL_RE.search(v):
        return True
    return bool(SECRET_KEY_RE.search(str(key or ""))) and len(v) >= 6 and v.lower() not in PLAIN


def group_of(rtype):
    t = str(rtype or "").lower()
    for gid, label, prefixes in DATA_GROUPS:
        if t.startswith(prefixes):
            return gid
    return None


def _norm(tags):
    return {str(k): str(v if v is not None else "") for k, v in (tags or {}).items()}


class _Keys:
    """Case-insensitive tag key tally: Azure treats tag names as case-insensitive, so Owner and owner are one key."""

    def __init__(self):
        self.k = {}

    def add(self, where, key, value, hidden):
        e = self.k.setdefault(key.lower(), {"spell": {}, "resources": 0, "groups": 0, "subscriptions": 0, "values": {}, "hidden": 0})
        e["spell"][key] = e["spell"].get(key, 0) + 1
        e[where] += 1
        if hidden:
            e["hidden"] += 1
        else:
            v = value.strip()
            cur = e["values"].setdefault(v.lower(), [v, 0])
            cur[1] += 1

    def rows(self, std_key, extra):
        out = []
        for low, e in self.k.items():
            vals = sorted(e["values"].values(), key=lambda x: -x[1])
            out.append({"key": max(e["spell"], key=e["spell"].get), "resources": e["resources"], "groups": e["groups"], "subscriptions": e["subscriptions"], "distinctValues": len(vals), "hiddenValues": e["hidden"],
                        "values": [{"value": v[0][:60], "count": v[1]} for v in vals[:12]],
                        "isClassification": low == std_key.lower() or bool(KEY_RE.search(low)) or low in extra})
        return sorted(out, key=lambda r: (-r["resources"], r["key"].lower()))


def build(resources, groups, subs, opts=None):
    """resources: [{id,name,type,rg,sub,location,tags}], groups: [{name,sub,tags}], subs: [{id,name,state,tags,error}]. Returns the page's figures."""
    o = opts or {}
    std_key = str(o.get("standardKey") or DEFAULT_KEY).strip()
    std_vals = [str(v).strip().lower() for v in (o.get("standardValues") or DEFAULT_VALUES) if str(v).strip()]
    extra = {str(k).strip().lower() for k in (o.get("classificationKeys") or []) if str(k).strip()}
    is_class = lambda k: k.lower() == std_key.lower() or bool(KEY_RE.search(k)) or k.lower() in extra  # noqa: E731
    sub_name = {s["id"]: s.get("name") or s["id"] for s in subs}
    rg_tags = {(g["sub"], g["name"].lower()): _norm(g.get("tags")) for g in groups}
    keys, suspects, types, sub_stats = _Keys(), [], {}, {s["id"]: {"resources": 0, "tagged": 0, "groups": 0} for s in subs}
    secret_seen = set()

    def tally(where, tags, who):
        for k, v in tags.items():
            bad = secret_suspect(k, v)
            keys.add(where, k, v, bad)
            if bad and (who["scope"], who["name"], k) not in secret_seen and len(suspects) < 300:
                secret_seen.add((who["scope"], who["name"], k))
                suspects.append({**who, "key": k})

    for s in subs:
        tally("subscriptions", _norm(s.get("tags")), {"scope": "subscription", "name": s.get("name") or s["id"], "type": "", "rg": "", "sub": s.get("name") or s["id"]})
    for g in groups:
        sub_stats.setdefault(g["sub"], {"resources": 0, "tagged": 0, "groups": 0})["groups"] += 1
        tally("groups", _norm(g.get("tags")), {"scope": "resourceGroup", "name": g["name"], "type": "microsoft.resources/resourcegroups", "rg": g["name"], "sub": sub_name.get(g["sub"], g["sub"])})

    stat = {gid: {"group": gid, "label": label, "total": 0, "classified": 0, "badValue": 0, "otherKey": 0, "missing": 0, "groupHas": 0} for gid, label, _ in DATA_GROUPS}
    by_value, rows = {}, []
    for r in resources:
        tags = _norm(r.get("tags"))
        t = str(r.get("type") or "").lower()
        ty = types.setdefault(t, {"type": t, "total": 0, "tagged": 0})
        ty["total"] += 1
        ss = sub_stats.setdefault(r["sub"], {"resources": 0, "tagged": 0, "groups": 0})
        ss["resources"] += 1
        if tags:
            ty["tagged"] += 1
            ss["tagged"] += 1
        tally("resources", tags, {"scope": "resource", "name": r.get("name") or "", "type": t, "rg": r.get("rg") or "", "sub": sub_name.get(r["sub"], r["sub"])})
        gid = group_of(t)
        if gid is None or (t == "microsoft.sql/servers/databases" and str(r.get("name") or "").lower().endswith("/master")):
            continue
        low = {k.lower(): (k, v) for k, v in tags.items()}
        st = stat[gid]
        st["total"] += 1
        rg = rg_tags.get((r["sub"], str(r.get("rg") or "").lower()), {})
        rg_has = any(is_class(k) for k in rg)
        state, key, val = "missing", "", ""
        if std_key.lower() in low:
            key, val = low[std_key.lower()]
            state = "classified" if val.strip().lower() in std_vals else "badValue"
        else:
            other = next((kv for k, kv in low.items() if is_class(k)), None)
            if other:
                state, key, val = "otherKey", other[0], other[1]
        if state == "missing" and rg_has:
            st["groupHas"] += 1
        st[state] += 1
        shown = "[hidden]" if secret_suspect(key, val) else val.strip()[:60]
        if state in ("classified", "badValue"):
            vv = by_value.setdefault(val.strip().lower()[:60] if shown != "[hidden]" else "[hidden]", {"value": shown, "standard": val.strip().lower() in std_vals, "resources": 0})
            vv["resources"] += 1
        if len(rows) < ROWS_KEEP or state != "classified":
            rows.append({"name": r.get("name") or "", "type": t, "group": gid, "rg": r.get("rg") or "", "sub": sub_name.get(r["sub"], r["sub"]), "location": r.get("location") or "", "state": state,
                         "key": key, "value": shown, "groupHas": state == "missing" and rg_has})
    rows.sort(key=lambda x: (x["state"] == "classified", x["type"], x["name"].lower()))
    total, tagged = len(resources), sum(1 for r in resources if r.get("tags"))
    data_total = sum(s["total"] for s in stat.values())
    classified = sum(s["classified"] for s in stat.values())
    subs_out = [{"id": s["id"], "name": s.get("name") or s["id"], "state": s.get("state") or "", "error": s.get("error") or "", "note": s.get("note") or "", "tags": len(_norm(s.get("tags"))), **sub_stats.get(s["id"], {"resources": 0, "tagged": 0, "groups": 0})} for s in subs]
    return {"standard": {"key": std_key, "values": std_vals}, "subscriptions": subs_out,
            "totals": {"resources": total, "tagged": tagged, "untagged": total - tagged, "resourceGroups": len(groups), "resourceGroupsTagged": sum(1 for g in groups if g.get("tags")), "keys": len(keys.k),
                       "dataResources": data_total, "classified": classified, "classifiedPct": round(100.0 * classified / data_total, 1) if data_total else 0.0},
            "keys": keys.rows(std_key, extra)[:300], "groups": list(stat.values()),
            "values": sorted(by_value.values(), key=lambda x: (not x["standard"], -x["resources"])), "dataResources": rows,
            "types": sorted(types.values(), key=lambda x: -x["total"])[:40], "secretSuspects": suspects}


def view(data):
    """The Azure resource tags page: the collected figures beside the Purview label names, so a shared name is not mistaken for a shared mechanism."""
    tg = data.get("azuretags")
    if not tg:
        return None
    labels = ((data.get("labels") or {}).get("definitions") or {}).get("labels") or []
    cross = []
    for v in tg["standard"]["values"]:
        tag_n = sum(x["resources"] for x in tg["values"] if x["value"].strip().lower() == v)
        same = [d["name"] for d in labels if d["name"].strip().lower() == v or (d.get("parent") or "").strip().lower() == v]
        cross.append({"value": v, "tagged": tag_n, "labels": same})
    return {**tg, "crosswalk": cross, "labelsKnown": bool(labels)}
