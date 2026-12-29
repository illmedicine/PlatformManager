"""Copilot usage for one person, and how it compares with their peers.

Reads the per-person `usage` summaries that ppm_activity folds out of CopilotInteraction audit events. Pure functions: nothing here calls Microsoft.
Peers are people in the same department who used Copilot in the same audit period (the whole organisation when the department is too small to compare).
Only aggregates are ever shown or sent to a model: no other person's figures, name or address leave this module.
"""
import re
from datetime import date

LICENCE = re.compile(r"COPILOT", re.I)
MIN_PEERS = 5  # a department with fewer active Copilot users than this is compared with the whole organisation

# key, label, whether a value of 0 is a real "not used" (shown as a share of peers who use it)
METRICS = [
    ("prompts", "Prompts entered", True),
    ("chats", "Chats (conversations)", True),
    ("promptsPerChat", "Prompts per chat", False),
    ("activeDays", "Days with Copilot use", True),
    ("interactions", "Copilot interactions", True),
    ("apps", "Copilot apps used", True),
    ("artifacts", "Artifacts generated", True),
    ("webSearches", "Web searches", True),
]

APP_LABEL = {
    "Office": "Microsoft 365 Copilot app (web or desktop)", "BizChat": "Microsoft 365 Copilot Chat", "Edge": "Copilot in Edge", "Outlook": "Outlook",
    "OutlookSidepane": "Outlook side pane", "Word": "Word", "Excel": "Excel", "PowerPoint": "PowerPoint", "Teams": "Teams", "SharePoint": "SharePoint",
    "OneNote": "OneNote", "Loop": "Loop", "PowerBI": "Power BI", "Power BI": "Power BI", "cowork": "Copilot Cowork", "ThirdPartyCopilot": "Third-party copilot",
}


def app_label(host):
    host = str(host or "")
    return "Security Copilot" if host.startswith("SecurityCopilot") else APP_LABEL.get(host, host or "Copilot")


LIST_PRICE = 30  # USD per user per month, Microsoft's list price; your organization's agreement price goes in pricing.copilotMonthly


def price(pricing):
    """(monthly price of one Copilot licence, where the figure came from)."""
    p = pricing or {}
    if isinstance(p.get("copilotMonthly"), (int, float)):
        return p["copilotMonthly"], "pricing.copilotMonthly"
    for sku, v in (p.get("skus") or {}).items():
        if LICENCE.search(str(sku)) and isinstance(v, (int, float)):
            return v, f"pricing.skus.{sku}"
    return LIST_PRICE, "Microsoft list price (an assumption: set pricing.copilotMonthly to your agreement price)"


def spend(pricing, licensed, idle):
    """Licence spend for the people who hold Copilot, and the part nobody is using. Whole-licence cost only: Microsoft does not report cost per prompt."""
    each, source = price(pricing)
    return {"currency": (pricing or {}).get("currency", "USD"), "pricePerLicence": each, "priceSource": source, "licensed": licensed, "idle": idle,
            "monthly": round(each * licensed), "annual": round(each * licensed * 12), "idleMonthly": round(each * idle), "idleAnnual": round(each * idle * 12)}


def organisation(detail):
    """Artifacts and any reported consumption across everyone with Copilot use: {people, makers, artifacts, kinds, meters, recorded}. `recorded` is false when no bucket carries artifacts yet."""
    kinds, meters, makers, people, recorded = {}, {}, 0, 0, False
    for groups in (detail or {}).values():
        b = (groups or {}).get("copilot")
        m = usage(b)
        if not m or not m["interactions"]:
            continue
        people += 1
        recorded = recorded or (b.get("v") or 0) >= 3
        makers += 1 if m["artifacts"] else 0
        for k, n in m["artifactKinds"].items():
            kinds[k] = kinds.get(k, 0) + n
        for k, n in m["meters"].items():
            meters[k] = meters.get(k, 0) + n
    return {"people": people, "makers": makers, "artifacts": sum(kinds.values()), "kinds": kinds, "meters": meters, "recorded": recorded}


def cost_per_prompt(each, prompts, days):
    """Licence cost spread over the prompts entered in the audit period (a licence costs the same however much it is used)."""
    return round(each * days / 30.4 / prompts, 2) if each and prompts and days else None


def usage(bucket):
    """Flat metrics from one person's Copilot bucket, or None when it carries no usage summary (collected before this existed)."""
    u = (bucket or {}).get("usage")
    if not u:
        return None
    days = u.get("days") or {}
    threads = u.get("threads") or 0
    prompts = u.get("prompts") or 0
    kinds = {k: n for k, n in (u.get("artifacts") if isinstance(u.get("artifacts"), dict) else {}).items() if n}
    return {"interactions": u.get("interactions", 0), "prompts": prompts, "responses": u.get("responses", 0), "chats": threads,
            "promptsPerChat": round(prompts / threads, 1) if threads and prompts else None,
            "activeDays": len(days), "interactionsPerActiveDay": round(u.get("interactions", 0) / len(days), 1) if days else None,
            "apps": len(bucket.get("objects") or {}), "artifacts": sum(kinds.values()), "artifactKinds": kinds, "meters": dict(u.get("meters") or {}),
            "webSearches": u.get("webSearches", 0),
            "files": u.get("files", 0), "emails": u.get("emails", 0), "teams": u.get("teams", 0), "agentEvents": u.get("agentEvents", 0),
            "models": dict(u.get("models") or {}), "days": dict(days), "first": min(days) if days else None, "last": max(days) if days else None}


def comparable(bucket):
    """The metrics to set against peers: for an imported history, the person's figures for just the days peers were read for; otherwise all of their usage."""
    pw = (bucket or {}).get("peerWindow")
    return usage({"usage": pw.get("usage"), "objects": pw.get("objects")}) if pw is not None else usage(bucket)


def _percentile(values, p):
    """The p-th percentile (0-100) of a non-empty list, by linear interpolation."""
    v = sorted(values)
    if len(v) == 1:
        return v[0]
    k = (len(v) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _rank(values, mine):
    """Where `mine` sits among `values`, as a percentage: ties count half."""
    return round(100 * (sum(1 for x in values if x < mine) + 0.5 * sum(1 for x in values if x == mine)) / len(values))


def _round(x):
    return None if x is None else round(x, 1) if x % 1 else int(x)


def window(everyone):
    """The audit period the figures cover: the first and last day any Copilot use was seen."""
    firsts = [m["first"] for m in everyone.values() if m.get("first")]
    lasts = [m["last"] for m in everyone.values() if m.get("last")]
    if not firsts:
        return None
    a, b = min(firsts), max(lasts)
    try:
        n = (date.fromisoformat(b) - date.fromisoformat(a)).days + 1
    except ValueError:
        n = None
    return {"from": a, "to": b, "days": n}


def cohort(detail, directory):
    """({upn: metrics} for everyone with Copilot use, {upn: directory entry}); `detail` is keyed by lower-case address."""
    entries = {str(u.get("upn") or "").lower(): u for u in (directory or {}).values() if u.get("upn")}
    everyone = {}
    for upn, groups in (detail or {}).items():
        m = usage((groups or {}).get("copilot"))
        if m and m["interactions"] > 0:
            everyone[upn] = m
    return everyone, entries


def compare(detail, directory, upn, mine=None):
    """How one person's use compares with their peers, or None when there is nothing to compare.

    {scope: "department"|"organisation", dept, activePeers, licensedPeers, inactivePeers, window, rows[{key, label, value, median, top, percentile, share}]}
    percentile: the share of peers this person is ahead of; share: the percentage of peers who use the feature at all.
    """
    key = str(upn or "").lower()
    everyone, entries = cohort(detail, directory)
    mine = mine or everyone.get(key)
    if not mine or not mine["interactions"]:
        return None
    me = entries.get(key) or {}
    dept = str(me.get("dept") or "").strip()
    others = {u: m for u, m in everyone.items() if u != key}
    same = {u: m for u, m in others.items() if dept and str((entries.get(u) or {}).get("dept") or "").strip().lower() == dept.lower()}
    scope, peers = ("department", same) if len(same) >= MIN_PEERS else ("organisation", others)
    if not peers:
        return None
    licensed = {u for u, e in entries.items() if u != key and any(LICENCE.search(s) for s in e.get("skus") or [])
                and (scope == "organisation" or str(e.get("dept") or "").strip().lower() == dept.lower())}
    rows = []
    for k, label, zero_ok in METRICS:
        mv = mine.get(k)
        pool = [m[k] for m in peers.values() if m.get(k) is not None]
        if mv is None or not pool:
            continue
        rows.append({"key": k, "label": label, "value": _round(mv), "median": _round(_percentile(pool, 50)), "top": _round(_percentile(pool, 75)),
                     "percentile": _rank(pool, mv), "share": round(100 * sum(1 for x in pool if x > 0) / len(pool)) if zero_ok else None})
    return {"scope": scope, "dept": dept, "activePeers": len(peers), "licensedPeers": len(licensed), "inactivePeers": len(licensed - set(everyone)),
            "window": window({**others, key: mine}), "rows": rows}


def insights(mine, comp):
    """Plain statements read off the comparison, each a (kind, text, tone). They only restate numbers: no model is involved."""
    if not mine or not comp:
        return []
    rows = {r["key"]: r for r in comp["rows"]}
    who = "peers in the same department" if comp["scope"] == "department" else "other Copilot users"
    out = []
    p = rows.get("prompts")
    if p:
        if p["percentile"] >= 90:
            out.append(("Heavy user", f"Entered more prompts ({p['value']}) than {p['percentile']}% of {who}; the median is {p['median']}.", "ok"))
        elif p["percentile"] <= 25:
            out.append(("Light use", f"Entered {p['value']} prompts, fewer than most {who} (median {p['median']}).", "info"))
    a = rows.get("apps")
    if a and a["value"] < a["median"]:
        out.append(("Narrow use", f"Uses Copilot in {a['value']} app{'s' if a['value'] != 1 else ''}; the median among {who} is {a['median']}.", "info"))
    i = rows.get("artifacts")
    if i and i["value"] == 0 and (i["share"] or 0) >= 20:
        out.append(("Artifacts", f"No artifacts generated; {i['share']}% of {who} have generated at least one (a file, page, visual or package).", "info"))
    w = rows.get("webSearches")
    if w and w["value"] == 0 and (w["share"] or 0) >= 30:
        out.append(("Web search", f"Has not used Copilot's web search; {w['share']}% of {who} have.", "info"))
    d = rows.get("promptsPerChat")
    if d and d["value"] > d["top"] and d["value"] > 2:
        out.append(("Deep chats", f"Averages {d['value']} prompts per chat, in the top quarter of {who} (median {d['median']}).", "ok"))
    elif d and d["value"] <= 1.2 and (rows.get("chats") or {}).get("value", 0) >= 5:
        out.append(("One-shot prompts", f"Mostly one prompt per chat ({d['value']}); follow-up prompts usually give better results.", "info"))
    days = rows.get("activeDays")
    if days and days["percentile"] >= 75:
        out.append(("Regular use", f"Used Copilot on {days['value']} days, more days than {days['percentile']}% of {who}.", "ok"))
    return out


def facts(mine, comp, include_dept=False):
    """What is sent to a model: this person's numbers next to their peers' medians. No name, address or other person's data."""
    if not mine or not comp:
        return None
    out = {"peerGroup": {"scope": comp["scope"], "activePeers": comp["activePeers"], "licensedPeers": comp["licensedPeers"], "inactivePeers": comp["inactivePeers"]},
           "auditPeriod": comp["window"], "metrics": [{k: r[k] for k in ("label", "value", "median", "top", "percentile", "share")} for r in comp["rows"]],
           "other": {"files": mine["files"], "emails": mine["emails"], "teamsMessages": mine["teams"], "agentInteractions": mine["agentEvents"], "models": mine["models"],
                     "artifactKinds": mine["artifactKinds"]}}
    if include_dept and comp.get("dept"):
        out["peerGroup"]["department"] = comp["dept"]
    return out
