"""Merge a one-time product pull into the data the last full sync produced.

A pull reads one product's events from the audit feed more deeply than the all-products sweep (every blob in the window, not a capped sample).
Its numbers replace the sweep's numbers for that product's workloads and leave everything else alone. Pure functions over the hub's data dict.
"""
import ppm_activity
import ppm_labels


def apply(data, res, at):
    """Replace the pulled workloads' people, per-person detail and audit totals; record the pull. Returns the pull's summary."""
    ws, groups = set(res["workloads"]), {ppm_activity.group_of(w) for w in res["workloads"]}
    audit_users = data.setdefault("_audit_users", {})
    for upn in list(audit_users):
        for w in ws:
            audit_users[upn].pop(w, None)
        if not audit_users[upn]:
            del audit_users[upn]
    for upn, apps in res["person"].items():
        audit_users.setdefault(upn, {}).update(apps)
    detail = data.setdefault("_audit_detail", {})
    for upn in list(detail):
        for g in groups:
            detail[upn].pop(g, None)
        if not detail[upn]:
            del detail[upn]
    for upn, by_group in res["detail"].items():
        detail.setdefault(upn, {}).update(by_group)

    summary = {"at": at, "days": res["days"], "listed": res["listed"], "read": res["read"], "events": res["events"], "people": len(res["person"]),
               "truncated": res["truncated"], "failed": res["failed"], "throttled": res["throttled"], "firstError": res["firstError"], "workloads": res["workloads"]}
    audit = ((data.get("purview") or {}).get("audit"))
    if audit is None:
        return summary
    old = {x["workload"]: x for x in audit.get("byWorkload", []) if x["workload"] in ws}
    audit["events"] = audit.get("events", 0) + res["events"] - sum(x["events"] for x in old.values())
    audit["byWorkload"] = sorted([x for x in audit.get("byWorkload", []) if x["workload"] not in ws] + res["byWorkload"], key=lambda x: -x["events"])
    seen = audit.setdefault("workloadsSeen", {})
    for w in ws:
        seen.pop(w, None)
    seen.update({x["workload"]: x["events"] for x in res["byWorkload"]})
    audit["byOperation"] = sorted([x for x in audit.get("byOperation", []) if x["workload"] not in ws] + res["byOperation"], key=lambda x: -x["count"])[:300]
    audit["recent"] = sorted([x for x in audit.get("recent", []) if x["workload"] not in ws] + res["recent"], key=lambda r: r["time"] or "", reverse=True)[:200]
    audit.setdefault("pulls", {})[res["source"]] = summary
    if res.get("labelEvents") is not None:
        audit["labelEvents"] = ppm_labels.merge(audit.get("labelEvents"), res["labelEvents"], ws)
    if res.get("perDayByWorkload") is not None:
        merged = {w: rows for w, rows in (audit.get("perDayByWorkload") or {}).items() if w not in ws}
        merged.update(res["perDayByWorkload"])
        audit["perDayByWorkload"] = merged
    return summary
