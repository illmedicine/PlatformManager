"""Microsoft Purview sensitivity labels, as far as this tenant's own data shows them.

Four sources, each optional and each reported on its own: the label definitions (Microsoft Graph), the Microsoft 365 groups and Teams that carry a
label (Graph, `assignedLabels`), label events in the unified audit log, and label events and labelled items in the Power BI activity log.
Nothing here calls Microsoft: `Events`/`PbiLabels` fold events while a collector reads them, and `view` joins what the collectors kept.
A source that was not read is said to be missing, never shown as zero. Audit field names are read defensively and are unverified until checked
against live events (see knowledge/api-reference.md).
"""
import re

LABEL_OP_RE = re.compile(r"sensitivity.?label|miplabel", re.I)
KIND_WORDS = (("policymatched", "policy"), ("applied", "applied"), ("changed", "changed"), ("updated", "changed"), ("removed", "removed"), ("opened", "opened"))
SOURCES = ("manual", "automatic", "default", "recommended")
RECENT_KEEP = 200
PEOPLE_KEEP = 200


def op_kind(op):
    s = str(op or "").lower()
    for word, kind in KIND_WORDS:
        if word in s:
            return kind
    return "other"


def action_source(raw):
    s = str(raw or "").lower()
    for word, out in (("manual", "manual"), ("auto", "automatic"), ("default", "default"), ("recommend", "recommended"), ("user", "manual")):
        if word in s:
            return out
    return "unknown"


def _label_id(ev, data):
    for src, keys in ((data, ("SensitivityLabelId", "LabelId")), (ev, ("SensitivityLabelId", "LabelId"))):
        for k in keys:
            v = src.get(k)
            if v:
                return str(v).lower()
    return ""


def _zero():
    return {"applied": 0, "changed": 0, "removed": 0, "opened": 0, "policy": 0, "other": 0, "manual": 0, "automatic": 0, "default": 0, "recommended": 0, "unknown": 0}


class Events:
    """Label events in the unified audit log, kept per workload so a one-product pull can replace that product's share."""

    def __init__(self):
        self.w = {}
        self.recent = []

    def add(self, ev):
        op = str(ev.get("Operation") or "")
        if not LABEL_OP_RE.search(op):
            return False
        data = ev.get("SensitivityLabelEventData")
        data = data if isinstance(data, dict) else {}
        lid, kind = _label_id(ev, data), op_kind(op)
        src = action_source(data.get("ActionSourceDetail") or data.get("ActionSource") or data.get("LabelEventType"))
        who = str(ev.get("UserId") or "").lower()
        w = str(ev.get("Workload") or "?")
        rec = self.w.setdefault(w, {"events": 0, "ops": {}, "labels": {}, "days": {}, "people": {}, "failed": 0})
        rec["events"] += 1
        rec["ops"][op] = rec["ops"].get(op, 0) + 1
        lab = rec["labels"].setdefault(lid, _zero())
        lab[kind] += 1
        if kind in ("applied", "changed"):
            lab[src] += 1
        day = str(ev.get("CreationTime") or "")[:10]
        if day:
            rec["days"][day] = rec["days"].get(day, 0) + 1
        if "@" in who:
            rec["people"][who] = rec["people"].get(who, 0) + 1
        if str(ev.get("ResultStatus") or "").lower() in ("failed", "failure", "partiallysucceeded"):
            rec["failed"] += 1
        self.recent.append({"time": ev.get("CreationTime"), "workload": w, "operation": op, "kind": kind, "source": src, "user": who or str(ev.get("UserId") or ""),
                            "object": str(ev.get("ObjectId") or ev.get("SourceFileName") or "")[:300], "labelId": lid,
                            "oldLabelId": str(data.get("OldSensitivityLabelId") or "").lower(), "result": ev.get("ResultStatus") or ""})
        if len(self.recent) > RECENT_KEEP * 5:
            self.recent.sort(key=lambda r: r["time"] or "", reverse=True)
            del self.recent[RECENT_KEEP:]
        return True

    def result(self):
        self.recent.sort(key=lambda r: r["time"] or "", reverse=True)
        out = {}
        for w, rec in self.w.items():
            top = sorted(rec["people"].items(), key=lambda x: -x[1])[:PEOPLE_KEEP]
            out[w] = {**rec, "people": dict(top)}
        return {"byWorkload": out, "recent": self.recent[:RECENT_KEEP], "events": sum(r["events"] for r in self.w.values())}


def merge(old, new, workloads):
    """Replace the pulled workloads' label events in `old` with those in `new`; everything else stays."""
    ws = set(workloads)
    old = old or {"byWorkload": {}, "recent": [], "events": 0}
    keep = {w: r for w, r in old["byWorkload"].items() if w not in ws}
    keep.update({w: r for w, r in new["byWorkload"].items() if w in ws})
    recent = [r for r in old["recent"] if r["workload"] not in ws] + [r for r in new["recent"] if r["workload"] in ws]
    recent.sort(key=lambda r: r["time"] or "", reverse=True)
    return {"byWorkload": keep, "recent": recent[:RECENT_KEEP], "events": sum(r["events"] for r in keep.values())}


class PbiLabels:
    """Power BI activity events that carry a label: which labels are on the items people touched, and label changes."""

    ITEMS_KEEP = 5000

    def __init__(self):
        self.by = {}
        self.recent = []
        self.events = 0

    def add(self, ev):
        activity = str(ev.get("Activity") or ev.get("Operation") or "")
        data = ev.get("SensitivityLabelEventData")
        data = data if isinstance(data, dict) else {}
        lid = _label_id(ev, data)
        change = bool(LABEL_OP_RE.search(activity))
        if not lid and not change:
            return
        self.events += 1
        rec = self.by.setdefault(lid, {"events": 0, "items": set(), "applied": 0, "changed": 0, "removed": 0})
        rec["events"] += 1
        item = str(ev.get("ArtifactId") or ev.get("ItemName") or ev.get("ArtifactName") or "")
        if item and len(rec["items"]) < self.ITEMS_KEEP:
            rec["items"].add(item)
        if change:
            kind = op_kind(activity)
            if kind in ("applied", "changed", "removed"):
                rec[kind] += 1
            self.recent.append({"time": ev.get("CreationTime"), "workload": "PowerBI", "operation": activity, "kind": kind, "source": action_source(data.get("ActionSourceDetail") or data.get("ActionSource")),
                                "user": str(ev.get("UserId") or "").lower(), "object": str(ev.get("ArtifactName") or ev.get("ItemName") or "")[:300], "labelId": lid, "oldLabelId": str(data.get("OldSensitivityLabelId") or "").lower(), "result": ""})

    def result(self):
        self.recent.sort(key=lambda r: r["time"] or "", reverse=True)
        return {"events": self.events, "byLabel": {k: {**v, "items": len(v["items"])} for k, v in self.by.items()}, "recent": self.recent[:100]}


# ---------------------------------------------------------------- the view

def _pct(a, b):
    return round(100.0 * a / b, 1) if b else 0.0


def _display(d):
    return f"{d['parent']} / {d['name']}" if d.get("parent") else d.get("name") or ""


def view(data, tags=None):
    """The Purview sensitivity labels page: one row per label that any source knows, the containers and files they sit on, recent activity, and plain findings."""
    lab = data.get("labels") or {}
    audit = ((data.get("purview") or {}).get("audit")) or {}
    events = audit.get("labelEvents")
    pbi = (data.get("powerbi") or {}).get("labelUse")
    dfn, grp = lab.get("definitions") or {}, lab.get("groups") or {}
    defs = {d["id"]: d for d in dfn.get("labels") or []}
    ev_w = (events or {}).get("byWorkload") or {}

    ev_by, wl = {}, []
    for w, rec in ev_w.items():
        tot = _zero()
        for lid, c in rec["labels"].items():
            ev_by.setdefault(lid, _zero())
            for k, v in c.items():
                ev_by[lid][k] += v
                tot[k] += v
        wl.append({"workload": w, "events": rec["events"], "failed": rec.get("failed", 0), **{k: tot[k] for k in ("applied", "changed", "removed", "manual", "automatic")}})
    wl.sort(key=lambda x: -x["events"])
    pbi_by = (pbi or {}).get("byLabel") or {}
    g_by = grp.get("byLabel") or {}
    ids = set(defs) | set(g_by) | {i for i in ev_by if i} | {i for i in pbi_by if i}
    names = {i: _display(d) for i, d in defs.items()}
    for i, g in g_by.items():
        names.setdefault(i, g.get("name") or "")
    rows = []
    for i in sorted(ids, key=lambda x: (names.get(x) or "~" + x).lower()):
        d, e, g, p = defs.get(i) or {}, ev_by.get(i) or _zero(), g_by.get(i) or {}, pbi_by.get(i) or {}
        rows.append({"id": i, "name": names.get(i) or f"Unknown label {i[:8]}", "defined": bool(d), "parent": d.get("parent") or "", "sensitivity": d.get("sensitivity"), "active": d.get("isActive", None),
                     "appliable": d.get("isAppliable", None), "protected": d.get("hasProtection", None), "formats": d.get("contentFormats") or [], "tooltip": d.get("tooltip") or "", "color": d.get("color") or "",
                     "groups": g.get("groups", 0), "teams": g.get("teams", 0), "powerBiItems": p.get("items", 0), "powerBiEvents": p.get("events", 0),
                     "applied": e["applied"] + p.get("applied", 0), "changed": e["changed"] + p.get("changed", 0), "removed": e["removed"] + p.get("removed", 0),
                     "manual": e["manual"], "automatic": e["automatic"], "opened": e["opened"]})
    nm = lambda i: names.get(i) or (f"Unknown label {i[:8]}" if i else "(no label id in the event)")  # noqa: E731
    recent = sorted(((events or {}).get("recent") or []) + ((pbi or {}).get("recent") or []), key=lambda r: r["time"] or "", reverse=True)[:100]
    recent = [{**r, "label": nm(r["labelId"]), "oldLabel": nm(r["oldLabelId"]) if r.get("oldLabelId") else ""} for r in recent]

    tot = _zero()
    for r in ev_by.values():
        for k, v in r.items():
            tot[k] += v
    for i, p in pbi_by.items():
        for k in ("applied", "changed", "removed"):
            tot[k] += p.get(k, 0)
    people = {}
    for rec in ev_w.values():
        for u, n in rec["people"].items():
            people[u] = people.get(u, 0) + n

    cont = None
    if grp.get("state") == "ok":
        total, labeled = grp.get("total", 0), grp.get("labeled", 0)
        cont = {"total": total, "teams": grp.get("teams", 0), "labeled": labeled, "unlabeled": total - labeled, "labeledPct": _pct(labeled, total), "teamsLabeled": grp.get("teamsLabeled", 0),
                "publicUnlabeled": grp.get("publicUnlabeled", 0), "byLabel": [{"id": i, "name": nm(i), "groups": g["groups"], "teams": g["teams"], "public": g.get("public", 0)} for i, g in sorted(g_by.items(), key=lambda x: -x[1]["groups"])],
                "unlabeledSample": grp.get("unlabeledSample") or [], "labeledSample": grp.get("labeledSample") or []}

    def src(sid, name, state, detail, rows_=None):
        return {"id": sid, "name": name, "state": state, "detail": detail, "rows": rows_}
    sources = [
        src("definitions", "Label definitions (Microsoft Graph)", dfn.get("state") or "missing",
            dfn.get("error") or ("" if dfn.get("state") else "The labels module has not collected yet."), len(defs) if dfn.get("state") == "ok" else None),
        src("groups", "Labelled Microsoft 365 groups and Teams (Microsoft Graph)", grp.get("state") or "missing",
            grp.get("error") or ("" if grp.get("state") else "The labels module has not collected yet."), grp.get("total") if grp.get("state") == "ok" else None),
        src("audit", "Label events in the audit log (Purview)", "ok" if events is not None else "missing",
            "" if events is not None else "The Purview module has not read label events yet: they fill in at the next full sync of the Purview module.", (events or {}).get("events") if events is not None else None),
        src("powerbi", "Labelled items in Power BI activity", "ok" if pbi is not None else "missing",
            "" if pbi is not None else "The Power BI module has not read label fields yet: they fill in at the next sync of the Power BI module.", (pbi or {}).get("events") if pbi is not None else None),
    ]

    finds = []
    add = lambda level, text: finds.append({"level": level, "text": text})  # noqa: E731
    for s in sources[:2]:
        if s["state"] == "error":
            add("warn", f"{s['name']} could not be read: {s['detail']}")
    if defs:
        encrypting = [names[i] for i, d in defs.items() if d.get("hasProtection")]
        if encrypting:
            add("warn", f"{len(encrypting)} of {len(defs)} defined labels apply encryption ({', '.join(encrypting[:4])}{', ...' if len(encrypting) > 4 else ''}). A classification-only pilot should not publish these.")
        if events is not None:
            unused = [names[i] for i, d in defs.items() if d.get("isAppliable", True) and d.get("isActive", True) and not (ev_by.get(i, _zero())["applied"] or ev_by.get(i, _zero())["changed"] or pbi_by.get(i) or g_by.get(i))]
            if unused:
                add("info", f"{len(unused)} appliable label(s) show no use in the audit window, Power BI activity or group labels: {', '.join(unused[:5])}{', ...' if len(unused) > 5 else ''}.")
    stray = [i for i in ids if i not in defs and defs]
    if stray:
        add("warn", f"{len(stray)} label id(s) appear in activity or on groups but not in the label definitions: the label was deleted, or the definitions are not readable for it.")
    if cont:
        if cont["total"]:
            add("good" if cont["labeledPct"] >= 90 else "warn" if cont["labeledPct"] >= 50 else "risk", f"{cont['labeled']:,} of {cont['total']:,} Microsoft 365 groups and Teams carry a label ({cont['labeledPct']}%); {cont['unlabeled']:,} have none.")
        file_events = sum(r["events"] for w, r in ev_w.items() if w in ("SharePoint", "OneDrive"))
        if cont["labeled"] and events is not None:
            add("info", f"Container labels do not label the files inside: {cont['labeled']:,} containers are labelled, and the audit window shows {file_events:,} label events in SharePoint and OneDrive.")
    if events is not None and (tot["manual"] + tot["automatic"] + tot["default"] + tot["recommended"]):
        auto = tot["automatic"] + tot["default"]
        add("info", f"In the audit window, {tot['manual']:,} label applications or changes were manual, {tot['automatic']:,} automatic, {tot['default']:,} by default policy and {tot['recommended']:,} recommended.")
        if tot["manual"] and not auto:
            add("info", "Only manual labelling was seen: no automatic or default-label policy fired in this window.")
    if events is not None and not events.get("events"):
        add("info", "The audit log shows no label events in the window read. Either nobody labelled anything, or the log does not carry label events for these workloads; the audit window is short (see Data sources).")
    if tags and tags.get("dataResources"):
        add("info", f"Azure resource tags are a separate mechanism: {tags['classified']:,} of {tags['dataResources']:,} data resources carry the classification tag. A label named like a tag value does not enforce the tag, or the other way round.")

    protected = sum(1 for d in defs.values() if d.get("hasProtection"))
    return {"asOf": lab.get("asOf"), "sources": sources, "labels": rows, "workloads": wl, "recent": recent, "containers": cont, "findings": finds,
            "totals": {"defined": len(defs), "appliable": sum(1 for d in defs.values() if d.get("isAppliable", True)), "protected": protected, "seen": len(ids), "applied": tot["applied"], "changed": tot["changed"], "removed": tot["removed"],
                       "manual": tot["manual"], "automatic": tot["automatic"], "default": tot["default"], "recommended": tot["recommended"], "people": len(people), "auditEvents": (events or {}).get("events"), "powerBiLabelled": (pbi or {}).get("events")},
            "people": [{"user": u, "events": n} for u, n in sorted(people.items(), key=lambda x: -x[1])[:15]]}
