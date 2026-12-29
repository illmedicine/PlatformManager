"""Per-person activity detail, accumulated while the audit log and the Power BI activity log are read.

Both feeds are read once per sync; every event of interest is folded into a small bounded summary per person and product group,
so a profile can show what someone did (operations, the flows, apps, sites and reports they touched, anything that went wrong)
without keeping the raw events. Pure functions: field names are read defensively, because Microsoft's audit schema varies by event.

    detail[upn][group] = {total, last, ops{op: {count, last}}, objects{"kind|name": {...}}, problems[event], recent[event]}
"""
import json
import re

GROUPS = {
    "powerplatform": {"MicrosoftFlow", "PowerApps", "PowerPlatform", "PowerPlatformAdmin", "PowerPlatformAdminDlp"},
    "dynamics": {"CRM"},
    "sharepoint": {"SharePoint", "OneDrive"},
    "copilot": {"Copilot"},
}
WORKLOAD_GROUP = {w: g for g, ws in GROUPS.items() for w in ws}
CAPS = {"objects": 30, "problems": 15, "recent": 15, "fails": 15}
FAILED = {"failed", "failure", "false", "error", "blocked", "denied", "partiallysucceeded", "partially succeeded"}
PROBLEM_OP = re.compile(r"block|denied|violat|fail|suspend|throttl|quota|reject|error", re.I)


def group_of(workload):
    return WORKLOAD_GROUP.get(workload)


def is_problem(ev):
    return (str(ev.get("result") or "").strip().lower() in FAILED or bool(PROBLEM_OP.search(str(ev.get("op") or ""))) or bool(ev.get("detail")))


def _short(v, n=120):
    return (v if isinstance(v, str) else json.dumps(v, default=str))[:n]


def _copilot_failure(data):
    """(result, message) when a Copilot event records a blocked prompt or a resource Copilot could not use, else empty."""
    msgs = [m for m in (data.get("Messages") or []) if isinstance(m, dict)]
    if any(m.get("JailbreakDetected") for m in msgs):
        return "Blocked", "Copilot flagged the prompt as a jailbreak attempt"
    bad = [r for r in (data.get("AccessedResources") or []) if isinstance(r, dict) and str(r.get("Status") or "").strip().lower() in FAILED]
    if bad:
        what = bad[0].get("Name") or bad[0].get("SiteUrl") or bad[0].get("Type") or "a resource"
        why = bad[0].get("PolicyDetails") or bad[0].get("Status")
        return "Failed", f"Copilot could not use {_short(what, 80)}" + (f" ({_short(why)})" if why else "") + (f" and {len(bad) - 1} more" if len(bad) > 1 else "")
    return "", ""


def _first(ev, *names):
    for n in names:
        v = ev.get(n)
        if v not in (None, "", [], {}):
            return str(v)
    return ""


IMAGE_PLUGIN = re.compile(r"image.?generation", re.I)
FILE_TYPES = {"docx", "xlsx", "pptx", "pdf", "file", "onepart", "txt", "csv", "msg"}
USAGE_CAPS = {"days": 60, "models": 8, "threads": 5000, "artifacts": 5000, "meters": 10}

# An artifact is something Copilot produced (a file, page, visual or package), as Microsoft 365 Copilot groups what it creates.
# The audit log marks what Copilot did to a resource in AccessedResources[].Action; "create" style values count, "read" does not. Unverified against live events.
ARTIFACT_ACTION = re.compile(r"^(creat|generat|export|writ|wrote|produc)", re.I)
ARTIFACT_KIND = [(re.compile(r"^(html?|htm|webpage|app)$"), "HTML application"), (re.compile(r"^pdf$"), "PDF"), (re.compile(r"^(docx?|word)$"), "Word document"),
                 (re.compile(r"^(xlsx?|xlsm|csv|excel)$"), "Excel workbook"), (re.compile(r"^(pptx?|powerpoint)$"), "PowerPoint deck"),
                 (re.compile(r"^(png|jpe?g|gif|svg|webp|image|diagram)$"), "Image or diagram"), (re.compile(r"^(zip|7z|tar|gz)$"), "ZIP package")]
IMAGE_KIND = "Image or diagram"
METER_KEY = re.compile(r"token|credit|cost|billed|billing|consum", re.I)


def artifact_kind(res):
    """The category of a resource Copilot created, or None when the entry is not a creation (or not an identifiable file)."""
    if not isinstance(res, dict) or not ARTIFACT_ACTION.search(str(res.get("Action") or "").strip()):
        return None
    ext = str(res.get("Name") or "").rsplit(".", 1)[-1].lower() if "." in str(res.get("Name") or "") else ""
    for hint in (str(res.get("Type") or "").strip().lower(), ext):
        for rx, kind in ARTIFACT_KIND:
            if hint and rx.match(hint):
                return kind
    return "Other"


def meters(node, depth=0, out=None):
    """Numeric fields whose name says tokens, credits, cost or billing, summed by name. Empty when the event carries none (the usual case)."""
    out = {} if out is None else out
    if depth > 3:
        return out
    for k, v in (node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()):
        if isinstance(v, (dict, list)):
            meters(v, depth + 1, out)
        elif isinstance(k, str) and METER_KEY.search(k) and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 and len(out) < 20:
            out[k[:40]] = out.get(k[:40], 0) + v
    return out


def _copilot_usage(b, ev):
    """Count what a person did with Copilot. Only CopilotInteraction events are prompts; other Copilot events (for example items Outlook prioritised) are not use.

    Field names come from live events and are read defensively: Messages[].isPrompt, ThreadId, AISystemPlugin[].Id, AccessedResources[].Type or Name, ModelTransparencyDetails[].ModelName.
    """
    if ev.get("Operation") != "CopilotInteraction":
        return
    data = ev.get("CopilotEventData") if isinstance(ev.get("CopilotEventData"), dict) else {}
    u = b.setdefault("usage", {"interactions": 0, "prompts": 0, "responses": 0, "artifacts": {}, "webSearches": 0, "files": 0, "emails": 0, "teams": 0, "agentEvents": 0,
                               "days": {}, "models": {}, "meters": {}, "_threads": set(), "_artifacts": set()})
    u["interactions"] += 1
    for m in data.get("Messages") or []:
        if isinstance(m, dict) and m.get("isPrompt") is True:
            u["prompts"] += 1
        elif isinstance(m, dict) and m.get("isPrompt") is False:
            u["responses"] += 1
    thread = data.get("ThreadId") or data.get("ConversationId")
    if thread and (thread in u["_threads"] or len(u["_threads"]) < USAGE_CAPS["threads"]):
        u["_threads"].add(str(thread))
    day = str(ev.get("CreationTime") or "")[:10]
    if day:
        u["days"][day] = u["days"].get(day, 0) + 1
        if len(u["days"]) > USAGE_CAPS["days"]:
            del u["days"][min(u["days"])]
    if any(isinstance(p, dict) and IMAGE_PLUGIN.search(f"{p.get('Id', '')} {p.get('Name', '')}") for p in data.get("AISystemPlugin") or []):
        u["artifacts"][IMAGE_KIND] = u["artifacts"].get(IMAGE_KIND, 0) + 1  # an image has no resource id: each generation counts
    for k, v in {**meters(data), **(data.get("Meters") or {})}.items():
        if k in u["meters"] or len(u["meters"]) < USAGE_CAPS["meters"]:
            u["meters"][k] = u["meters"].get(k, 0) + v
    searched = False
    for r in data.get("AccessedResources") or []:
        if not isinstance(r, dict):
            continue
        made = artifact_kind(r)
        if made:  # the same file reported again by a later event is the same artifact
            ident = str(r.get("Id") or r.get("ID") or r.get("Name") or "")
            key = f"{made}|{ident}" if ident else None
            if key is None or (key not in u["_artifacts"] and len(u["_artifacts"]) < USAGE_CAPS["artifacts"]):
                u["artifacts"][made] = u["artifacts"].get(made, 0) + 1
                if key:
                    u["_artifacts"].add(key)
        kinds = {str(r.get("Type") or "").lower(), str(r.get("Name") or "").lower()}
        if "websearchquery" in kinds and not searched:
            u["webSearches"], searched = u["webSearches"] + 1, True
        if kinds & FILE_TYPES:
            u["files"] += 1
        if "emailmessage" in kinds:
            u["emails"] += 1
        if "teamsmessage" in kinds:
            u["teams"] += 1
    for m in data.get("ModelTransparencyDetails") or []:
        name = str(m.get("ModelName") or "")[:40] if isinstance(m, dict) else ""
        if name and (name in u["models"] or len(u["models"]) < USAGE_CAPS["models"]):
            u["models"][name] = u["models"].get(name, 0) + 1
    if ev.get("AgentName") or data.get("TargetAgentName"):
        u["agentEvents"] += 1


def summarize(group, ev):
    """One event reduced to what a profile shows: time, operation, what it touched, the result, and a few extras."""
    ok = ev.get("IsSuccess")
    result = _first(ev, "ResultStatus") or ("" if ok is None else "Succeeded" if ok else "Failed")
    out = {"time": ev.get("CreationTime"), "op": _first(ev, "Operation", "Activity") or "?", "result": result,
           "ip": _first(ev, "ClientIP", "ClientIPAddress"), "object": "", "kind": ""}
    workload = ev.get("Workload")
    if group == "powerplatform":
        out["kind"] = "Flow" if workload == "MicrosoftFlow" else "App" if workload == "PowerApps" else "Admin"
        out["object"] = _first(ev, "FlowDisplayName", "AppName", "ObjectId")
        out["env"] = _first(ev, "EnvironmentName", "EnvironmentDisplayName")
        out["connectors"] = _first(ev, "FlowConnectorNames")
    elif group == "dynamics":
        out["kind"] = "Dynamics 365"
        out["object"] = _first(ev, "EntityName", "InstanceUrl", "ObjectId")
    elif group == "sharepoint":
        out["kind"] = "OneDrive" if workload == "OneDrive" else "SharePoint"
        out["object"] = _first(ev, "SiteUrl", "ObjectId")
        out["file"] = _first(ev, "SourceFileName")
    elif group == "copilot":
        data = ev.get("CopilotEventData") if isinstance(ev.get("CopilotEventData"), dict) else {}
        out["kind"] = "Copilot"
        out["object"] = str(data.get("AppHost") or ev.get("AppIdentity") or "Copilot")
        failed, why = _copilot_failure(data)
        if failed:
            out["result"], out["detail"] = failed, why
    elif group == "powerbi":
        out["kind"] = _first(ev, "ArtifactKind", "ObjectType") or ("Report" if ev.get("ReportName") else "Dataset" if ev.get("DatasetName")
                                                                    else "Dashboard" if ev.get("DashboardName") else "")
        out["object"] = _first(ev, "ItemName", "ReportName", "DashboardName", "DatasetName", "ObjectDisplayName", "ArtifactName")
        out["workspace"] = _first(ev, "WorkSpaceName", "WorkspaceName")
        out["capacity"] = _first(ev, "CapacityName")
    message = _first(ev, "ErrorMessage", "ErrorCode", "FailureReason", "ErrorDescription")
    if message and not out.get("detail"):
        out["detail"] = message[:300]
        out["result"] = out["result"] or "Failed"
    return out


def _newest(items, cap, key="time"):
    items.sort(key=lambda r: r.get(key) or "", reverse=True)
    del items[cap:]


def add(store, upn, group, ev, caps=CAPS):
    """Fold one raw event into store[upn][group]."""
    s = summarize(group, ev)
    b = store.setdefault(upn, {}).setdefault(group, {"total": 0, "last": None, "ops": {}, "objects": {}, "problems": [], "recent": []})
    b["total"] += 1
    if group == "copilot":
        b["v"] = 3  # 2: usage summaries; 3: artifacts and consumption meters. An older bucket lacks them
        _copilot_usage(b, ev)
    t = s["time"]
    if t and (not b["last"] or t > b["last"]):
        b["last"] = t
    o = b["ops"].setdefault(s["op"], {"count": 0, "last": None})
    o["count"] += 1
    if t and (not o["last"] or t > o["last"]):
        o["last"] = t
    if s["object"]:
        k = f"{s['kind']}|{s['object']}"
        ob = b["objects"].get(k)
        if not ob:
            ob = b["objects"][k] = {"kind": s["kind"], "object": s["object"], "count": 0, "last": None, "op": s["op"]}
        ob["count"] += 1
        if t and (not ob["last"] or t > ob["last"]):
            ob["last"], ob["op"] = t, s["op"]
        for extra in ("env", "connectors", "workspace", "capacity", "file"):
            if s.get(extra):
                ob[extra] = s[extra]
        if len(b["objects"]) > caps["objects"] * 2:
            keep = sorted(b["objects"].items(), key=lambda kv: kv[1]["last"] or "", reverse=True)[:caps["objects"]]
            b["objects"] = dict(keep)
    if is_problem(s):
        b["problems"].append(s)
        if len(b["problems"]) > caps["problems"] * 2:
            _newest(b["problems"], caps["problems"])
    b["recent"].append(s)
    if len(b["recent"]) > caps["recent"] * 2:
        _newest(b["recent"], caps["recent"])


def finish(store, caps=CAPS):
    """Trim every bucket to its final size once the feed has been read."""
    for groups in store.values():
        for b in groups.values():
            _newest(b["problems"], caps["problems"])
            _newest(b["recent"], caps["recent"])
            if len(b["objects"]) > caps["objects"]:
                b["objects"] = dict(sorted(b["objects"].items(), key=lambda kv: kv[1]["last"] or "", reverse=True)[:caps["objects"]])
            u = b.get("usage")
            if u and "_threads" in u:
                u["threads"] = len(u.pop("_threads"))  # the thread ids are only needed to count distinct chats
                u.pop("_artifacts", None)  # and the file ids only to count each artifact once
    return store


def failed_signin(s, label):
    """A failed or interrupted portal sign-in as a short record, or None when it succeeded."""
    st = s.get("status") or {}
    code = st.get("errorCode")
    if code in (None, 0, "0"):
        return None
    return {"time": s.get("createdDateTime"), "app": label, "code": code, "reason": st.get("failureReason") or "",
            "detail": st.get("additionalDetails") or "", "ca": s.get("conditionalAccessStatus") or "", "ip": s.get("ipAddress") or ""}


def add_fail(store, upn, rec, cap=CAPS["fails"]):
    lst = store.setdefault(upn, [])
    lst.append(rec)
    if len(lst) > cap * 2:
        _newest(lst, cap)


def finish_fails(store, cap=CAPS["fails"]):
    for lst in store.values():
        _newest(lst, cap)
    return store
