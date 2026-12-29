"""Decision insights: what the licence decisions in a renewal workbook say about spend.

Reads only the workbook's own columns (decision, who decided, stage, usage evidence, cost), so it works
without a live sync. Each insight is a named set of rows; the same tags drive the drill-down on the
Validate screen, so a tile and the rows behind it can never disagree.

Pure functions: the caller supplies an ingested sheet.
"""
from ppm_reconcile import (ACTIVE, IDLE, UNKNOWN, _get, _norm, classify_decision, resolve_columns, usage_state)

GOOD, BAD, WARN, INFO = "good", "bad", "warn", "info"
UP, DOWN, FLAT = "up", "down", "flat"

# id -> (tone, trend, title)
INSIGHTS = {
    "removed-idle": (GOOD, UP, "Removed with verified no use"),
    "kept-active": (GOOD, UP, "Kept and backed by recent use"),
    "kept-human-idle": (BAD, DOWN, "Kept by a person despite no use"),
    "kept-system-idle": (WARN, DOWN, "Kept by a system rule despite no use"),
    "open-idle": (BAD, DOWN, "Still undecided with no use"),
    "removed-active": (WARN, DOWN, "Removed but still in use"),
    "kept-unknown": (INFO, FLAT, "Kept with no usage evidence"),
}

NON_PERSON = ("service", "automation", "device", "room", "shared", "resource")
# A warning-level insight this large is treated as high risk too.
HIGH_COST = 100_000


def _is_system(source, decided_by):
    return _norm(source).startswith("system") or _norm(decided_by).startswith("microsoft renewal")


def tag_row(row, idx, idle_days=365):
    """Facts about one decision row, and which insight (if any) it belongs to."""
    decision = classify_decision(_get(row, idx, "decision"))
    state, days, label = usage_state(_get(row, idx, "usage_text"), _get(row, idx, "days_since"), idle_days)
    try:
        cost = float(_get(row, idx, "cost") or 0)
    except (TypeError, ValueError):
        cost = 0.0
    acct = _norm(_get(row, idx, "account_type"))
    system = _is_system(_get(row, idx, "source"), _get(row, idx, "decided_by"))
    final = _norm(_get(row, idx, "stage")).startswith("finalized")
    # Service, room and shared accounts legitimately never sign in, so idle is not evidence against them.
    non_person = any(w in acct for w in NON_PERSON)
    tag = None
    if decision == "Remove":
        tag = "removed-idle" if state == IDLE else "removed-active" if state == ACTIVE else None
    elif decision == "Keep":
        if state == IDLE and not non_person:
            tag = "kept-system-idle" if system else "kept-human-idle"
        elif state == ACTIVE:
            tag = "kept-active"
        elif state == UNKNOWN:
            tag = "kept-unknown"
    elif state == IDLE and not non_person:
        tag = "open-idle"
    return {"decision": decision, "state": state, "days": days, "label": label, "cost": cost,
            "system": system, "final": final, "nonPerson": non_person, "tag": tag}


def tag_rows(sheet, idle_days=365):
    """Row index -> insight id, for every row that belongs to an insight."""
    idx = resolve_columns(sheet.get("columns", []))
    out = {}
    for i, r in enumerate(sheet.get("rows", [])):
        t = tag_row(r, idx, idle_days)["tag"]
        if t:
            out[i] = t
    return out


def _note(tag, a, days):
    n = f"{a['count']:,}"
    horizon = f"{days} days" if days < 365 else ("1 year" if days == 365 else f"{days / 365:g} years")
    if tag == "removed-idle":
        return (f"{n} licences removed where the workbook records no activity or no use for {horizon}+. "
                f"{a['human']:,} chosen by a manager, {a['system']:,} by a system rule.")
    if tag == "kept-active":
        return f"{n} keeps where the person used the licence in the last 30 days."
    if tag == "kept-human-idle":
        return (f"{n} licences a person chose to keep although there is no activity or no use for {horizon}+. "
                f"{a['editable']:,} are not finalized and can still be changed.")
    if tag == "kept-system-idle":
        return (f"{n} licences kept by a rule although there is no activity or no use for {horizon}+. "
                "The rule sets the answer with no approval step, so the rule itself is what to review.")
    if tag == "open-idle":
        return f"{n} licences nobody has answered for, with no use for {horizon}+. They renew by default."
    if tag == "removed-active":
        return f"{n} removals where the person used the licence in the last 30 days. Confirm before it takes effect."
    return f"{n} keeps where the workbook has no usage figure, so non-use cannot be shown."


_ACTIONS = {
    "kept-human-idle": "Open the rows, confirm the person has not left or moved, and change the answer to Remove. Start with the ones that are not finalized.",
    "kept-system-idle": "Check whether the rule should skip accounts with no recorded activity, or confirm each as a service or shared account.",
    "open-idle": "Answer these before renewal. Leaving them open renews them by default.",
    "removed-active": "Check each person still needs the licence before the removal takes effect. A wrong removal stops a working user.",
}
_ORDER = ["kept-human-idle", "kept-system-idle", "open-idle", "removed-active"]


def analyse(sheet, idle_days=365):
    """Statistics, insight tiles and ranked high-risk recommendations for one decision sheet."""
    idx = resolve_columns(sheet.get("columns", []))
    if "decision" not in idx:
        raise ValueError("That sheet needs a decision column to read insights from it.")
    agg = {t: {"count": 0, "annualCost": 0.0, "human": 0, "system": 0, "editable": 0, "finalized": 0} for t in INSIGHTS}
    total = cost_total = 0
    by = {"Keep": [0, 0.0], "Remove": [0, 0.0], "": [0, 0.0]}
    known = idle_known = non_person_idle = 0
    for r in sheet.get("rows", []):
        f = tag_row(r, idx, idle_days)
        if not f["decision"] and not _norm(_get(r, idx, "decision")):
            continue
        total += 1
        cost_total += f["cost"]
        by[f["decision"]][0] += 1
        by[f["decision"]][1] += f["cost"]
        if f["state"] != UNKNOWN:
            known += 1
        if f["state"] == IDLE:
            idle_known += 1
            if f["nonPerson"]:
                non_person_idle += 1
        if f["tag"]:
            a = agg[f["tag"]]
            a["count"] += 1
            a["annualCost"] += f["cost"]
            a["system" if f["system"] else "human"] += 1
            a["finalized" if f["final"] else "editable"] += 1

    insights = []
    for tag, (tone, trend, title) in INSIGHTS.items():
        a = agg[tag]
        a["annualCost"] = round(a["annualCost"], 2)
        insights.append({"id": tag, "tone": tone, "trend": trend, "title": title, "count": a["count"],
                         "annualCost": a["annualCost"], "human": a["human"], "system": a["system"],
                         "editable": a["editable"], "finalized": a["finalized"], "note": _note(tag, a, idle_days)})

    recs = []
    for tag in _ORDER:
        a = agg[tag]
        if not a["count"]:
            continue
        tone, _, title = INSIGHTS[tag]
        recs.append({"id": tag, "severity": "high" if tone == BAD or a["annualCost"] >= HIGH_COST else "medium", "title": title,
                     "count": a["count"], "annualCost": round(a["annualCost"], 2),
                     "detail": _note(tag, a, idle_days), "action": _ACTIONS[tag]})
    recs.sort(key=lambda x: (x["severity"] != "high", -x["annualCost"]))

    at_risk = round(sum(agg[t]["annualCost"] for t in ("kept-human-idle", "kept-system-idle", "open-idle")), 2)
    return {
        "idleDays": idle_days,
        "stats": {
            "records": total, "annualCost": round(cost_total, 2),
            "keep": {"count": by["Keep"][0], "annualCost": round(by["Keep"][1], 2)},
            "remove": {"count": by["Remove"][0], "annualCost": round(by["Remove"][1], 2)},
            "undecided": {"count": by[""][0], "annualCost": round(by[""][1], 2)},
            "withUsageEvidence": known, "evidencePct": round(100 * known / total, 1) if total else 0,
            "verifiedIdle": idle_known, "nonPersonIdleExcluded": non_person_idle,
            "securedSaving": round(agg["removed-idle"]["annualCost"], 2),
            "spendAtRisk": at_risk,
        },
        "insights": insights, "recommendations": recs,
    }
