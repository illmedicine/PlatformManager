"""Risk and tuning review of groups: rule findings from facts, plus an AI read of the same facts.

The rules are deterministic and always run. The model only reads the facts and the rule findings (counts and settings, never member names) and
says, for each group, whether to keep it, tune it, remove it or have a person look, with the risk and concrete actions. Its answer is parsed and
bounded and never acted on. Microsoft Graph cannot say when a distribution list last received mail, so no finding ever claims a group is unused.
"""
import json
from datetime import datetime, timezone

import ppm_ai
import ppm_groupfind

LARGE, VERY_LARGE = 200, 500
SEVERITY = ("high", "medium", "low", "info")
VERDICTS = ("keep", "tune", "remove", "review")


def _age_days(ts):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(ts).replace("Z", "+00:00"))).days
    except (ValueError, TypeError):
        return None


def facts_from(props, counts, owners, stat=None):
    """The facts a review is made from. `counts` has total/people/guests/disabled/nestedGroups/senders (None when Graph would not say); `owners` is a list of {enabled}."""
    stat = stat or {}
    allow = props.get("allowExternalSenders")
    return {"id": props.get("id"), "name": props.get("displayName") or "", "kind": ppm_groupfind.kind(props), "mailEnabled": bool(props.get("mailEnabled")),
            "synced": bool(props.get("onPremisesSyncEnabled")), "members": counts.get("total"), "people": counts.get("people"), "guests": counts.get("guests"),
            "disabled": counts.get("disabled"), "nestedGroups": counts.get("nestedGroups"), "externalSenders": allow if isinstance(allow, bool) else None,
            "senderList": counts.get("senders"), "restrictedSenders": None if counts.get("senders") is None else bool(counts.get("senders")),
            "owners": None if owners is None else len(owners), "ownersDisabled": None if owners is None else sum(1 for o in owners if o.get("enabled") is False),
            "hiddenFromAddressLists": props.get("hideFromAddressLists"), "ageDays": _age_days(props.get("createdDateTime")), "hasDescription": bool(props.get("description")),
            "licences": list(stat.get("licences") or []), "roles": list(stat.get("roles") or [])}


def facts_from_detail(d, stat=None):
    """The same facts from a full lookup (the page already has the lists)."""
    m, s = d["members"], d["senders"]
    props = {"id": d["id"], "displayName": d["name"], "mailEnabled": d["kind"] in ("Distribution list", "Mail-enabled security group", "Microsoft 365 group"), "onPremisesSyncEnabled": d["synced"],
             "allowExternalSenders": d["external"]["allowed"], "hideFromAddressLists": d["hiddenFromAddressLists"], "createdDateTime": d["created"], "description": d["description"],
             "groupTypes": ["Unified"] if d["kind"] == "Microsoft 365 group" else [], "securityEnabled": "security" in d["kind"].lower()}
    counts = {"total": m["total"], "people": m["people"], "guests": m["guests"], "disabled": m["disabled"], "nestedGroups": m["groups"], "senders": len(s["accepted"]) if s.get("known", True) else None}
    return facts_from(props, counts, d.get("owners"), stat)


def findings(f):
    """Deterministic findings for one group: [{id, severity, title, detail, action}], worst first."""
    out = []

    def add(fid, sev, title, detail, action):
        out.append({"id": fid, "severity": sev, "title": title, "detail": detail, "action": action})
    n = f.get("members")
    n = n if isinstance(n, int) else None
    mail = f.get("mailEnabled")
    if f.get("roles"):
        add("roles", "high", "Grants directory roles", f"Everyone in it holds {', '.join(f['roles'])}.", "Keep it as small as possible, review every member and put changes behind approval.")
    if mail and f.get("externalSenders") is True and f.get("restrictedSenders") is False:
        add("external", "high" if (n or 0) >= LARGE else "medium", "People outside the company can email it",
            f"Outside senders are allowed and nobody is singled out as the only allowed senders{f' across {n:,} members' if n else ''}: a route for phishing and spam into the company.",
            "Switch off outside senders, or list the few senders who may post.")
    elif mail and (f.get("externalSenders") is None or f.get("restrictedSenders") is None):
        add("senders-unknown", "low", "Who may send to it cannot be read here", "Microsoft only gives the outside-sender setting and the allowed-senders list to a signed-in administrator, so this review cannot say how open the list is.",
            "Run the Exchange check on the group's page (RequireSenderAuthenticationEnabled and AcceptMessagesOnlyFrom).")
    if mail and f.get("restrictedSenders") is False and n is not None and n >= VERY_LARGE:
        add("open-large", "medium", "Anyone can email a very large list", f"No sender list limits who may post to its {n:,} members: reply-all storms and spoofed mail reach everyone.",
            "Restrict who may send, or require moderation.")
    if f.get("guests"):
        add("guests", "high" if f.get("roles") else "medium", "Guest accounts are members", f"{f['guests']:,} member(s) are guests from outside the company.", "Confirm each guest still needs it, and remove the rest.")
    if f.get("disabled"):
        share = f["disabled"] / n if n else 0
        add("disabled", "medium" if share >= 0.1 else "low", "Disabled accounts are still members", f"{f['disabled']:,} disabled account(s){f' ({share:.0%} of the group)' if n else ''}.", "Remove disabled accounts from the group.")
    if f.get("owners") == 0 and not f.get("synced") and f.get("kind") in ("Microsoft 365 group", "Security group", "Mail-enabled security group"):
        add("no-owner", "medium", "Nobody owns it", "Without an owner nobody is accountable for its membership.", "Name an owner, or retire the group.")
    elif f.get("owners") and f.get("ownersDisabled") == f.get("owners"):
        add("owners-disabled", "medium", "Every owner is disabled", "Its owners can no longer manage it.", "Assign a current owner.")
    if n == 0 and not f.get("nestedGroups"):
        add("empty", "medium", "It has no members", "An empty group serves no one and may still be referenced by a policy or a mail rule.", "Check what refers to it, then remove it.")
    elif n == 1 and mail and f.get("kind") == "Distribution list":
        add("single", "low", "A distribution list with one member", "One address does not need a list.", "Replace it with a forwarding rule or the person's own address.")
    if (f.get("nestedGroups") or 0) >= 3:
        add("nested", "low", "Many nested groups", f"It contains {f['nestedGroups']} other groups, so who really has access is hard to see.", "Flatten the structure or document it.")
    if f.get("licences"):
        add("licences", "info", "It assigns licences", f"Members get {', '.join(f['licences'])}.", "Removing members or the group also removes those licences: check first.")
    if not f.get("hasDescription"):
        add("no-description", "low", "No description", "Its purpose is not written down.", "Add a description so a later review can tell what it is for.")
    if f.get("synced"):
        add("synced", "info", "Managed in on-premises Active Directory", "Changes made in the cloud are overwritten by the next sync.", "Make any change in Active Directory.")
    if n is not None and f.get("kind") in ("Distribution list", "Mail-enabled security group") and (n == 0 or (f.get("ageDays") or 0) > 1095 and n <= 5):
        add("usage-unknown", "info", "Use cannot be seen from here", "Graph does not report when a distribution list last received mail.", "Run an Exchange message trace for the address before removing it.")
    order = {s: i for i, s in enumerate(SEVERITY)}
    return sorted(out, key=lambda x: order[x["severity"]])


def risk_of(fs):
    for s in ("high", "medium", "low"):
        if any(x["severity"] == s for x in fs):
            return s
    return "none"


def rule_verdict(f, fs):
    ids = {x["id"] for x in fs}
    if ids & {"empty", "single"} and not f.get("licences") and not f.get("roles"):
        return "remove"
    if any(x["severity"] in ("high", "medium") for x in fs):
        return "tune"
    return "keep"


def row(f):
    fs = findings(f)
    return {"id": f["id"], "name": f["name"], "kind": f["kind"], "facts": f, "findings": fs, "risk": risk_of(fs), "ruleVerdict": rule_verdict(f, fs)}


def review(provider, rows):
    """The model's read of the facts and findings of up to ten groups: {provider, summary, groups: [{id, verdict, risk, why, actions}]}. Bounded, never acted on."""
    payload = {"groups": [{**{k: v for k, v in r["facts"].items()}, "findings": [{"id": x["id"], "severity": x["severity"], "title": x["title"]} for x in r["findings"]]} for r in rows]}
    out = ppm_ai._loads(provider.complete(ppm_ai.GROUP_SYSTEM, json.dumps(payload)))
    ids = {r["id"] for r in rows}
    groups = []
    for g in (out.get("groups") if isinstance(out.get("groups"), list) else []):
        if not isinstance(g, dict) or g.get("id") not in ids:
            continue
        acts = g.get("actions") if isinstance(g.get("actions"), list) else []
        groups.append({"id": g["id"], "verdict": g.get("verdict") if g.get("verdict") in VERDICTS else "review", "risk": g.get("risk") if g.get("risk") in ("high", "medium", "low") else "medium",
                       "why": str(g.get("why", ""))[:600], "actions": [str(a)[:300] for a in acts[:3] if isinstance(a, (str, int, float))]})
    return {"provider": provider.name, "summary": str(out.get("summary", ""))[:1200], "groups": groups}
