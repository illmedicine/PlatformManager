"""Azure overview: subscriptions, resource groups, Advisor recommendations and cost by resource group and service.

Pure functions over what the azure collector read; nothing here calls Microsoft.
Cost shows only what is billed to the subscriptions the app can read. A part the app may not read is reported as unread, never as zero.
"""
import re
from datetime import date, timedelta

import ppm_spend
import ppm_tags

RG_RE = re.compile(r"/resourcegroups/([^/]+)", re.I)
IMPACT_ORDER = {"high": 0, "medium": 1, "low": 2}
CATEGORY_LABEL = {"Cost": "Cost", "Security": "Security", "HighAvailability": "High availability", "Performance": "Performance",
                  "OperationalExcellence": "Operational excellence"}
ADVISOR_KEEP = 2000
GROUP_KEEP = 2000
TAGS_KEEP = 12


def _day(v):
    """A date from a UsageDate number (20261101) or an ISO string; None when it is neither."""
    s = str(v or "")
    try:
        if re.fullmatch(r"\d{8}", s):
            return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        if re.match(r"\d{4}-\d{2}-\d{2}", s):
            return date.fromisoformat(s[:10])
    except ValueError:
        return None
    return None


def safe_tags(tags):
    """Tag name and value pairs with any value that looks like a secret left out (counted by the caller, never kept)."""
    out, hidden = {}, 0
    for k, v in (tags or {}).items():
        if ppm_tags.secret_suspect(str(k), str(v)):
            hidden += 1
        elif len(out) < TAGS_KEEP:
            out[str(k)[:60]] = str(v)[:80]
    return out, hidden


def advisor_item(raw, sub):
    """One Advisor recommendation as a flat row. Field names are from Microsoft's Advisor API reference; only `category` has been seen on this tenant."""
    p = (raw or {}).get("properties") or {}
    short = p.get("shortDescription") or {}
    rid = str((p.get("resourceMetadata") or {}).get("resourceId") or "")
    m = RG_RE.search(rid)
    return {"sub": sub, "category": str(p.get("category") or ""), "impact": str(p.get("impact") or ""), "type": str(p.get("impactedField") or "")[:120],
            "name": str(p.get("impactedValue") or "")[:160], "rg": m.group(1) if m else "", "problem": str(short.get("problem") or "")[:300],
            "solution": str(short.get("solution") or "")[:300], "updated": str(p.get("lastUpdated") or "")[:10]}


class CostAgg:
    """Adds Cost Management rows one page at a time, so a 90-day daily query never has to sit in memory as rows."""

    def __init__(self):
        self.total = 0.0
        self.currency = ""
        self.sub_day, self.sub_service, self.group = {}, {}, {}

    def add(self, rows, sub):
        for r in rows:
            cost = ppm_spend._first(r, ppm_spend.COST_COLS)
            d = _day(ppm_spend._first(r, ("UsageDate", "BillingMonth", "Month")))
            if not isinstance(cost, (int, float)) or d is None:
                continue
            self.currency = self.currency or str(r.get("Currency") or "")
            rg = str(r.get("ResourceGroupName") or r.get("ResourceGroup") or "").lower()
            svc = str(r.get("ServiceName") or "")
            self.total += cost
            days = self.sub_day.setdefault(sub, {})
            days[d] = days.get(d, 0.0) + cost
            for table, key in ((self.group, (sub, rg)), (self.sub_service.setdefault(sub, {}), svc)):
                e = table.setdefault(key, {})
                e[d] = e.get(d, 0.0) + cost

    def result(self):
        if not self.sub_day:
            return None
        all_days = {}
        for days in self.sub_day.values():
            for d, v in days.items():
                all_days[d] = all_days.get(d, 0.0) + v
        last = max(all_days)
        cut = last - timedelta(days=29), last - timedelta(days=59)

        def split(per_day):
            now = sum(v for d, v in per_day.items() if d >= cut[0])
            before = sum(v for d, v in per_day.items() if cut[1] <= d < cut[0])
            return round(sum(per_day.values()), 2), round(now, 2), round(before, 2)

        def months(per_day):
            m = {}
            for d, v in per_day.items():
                m[d.strftime("%Y-%m")] = m.get(d.strftime("%Y-%m"), 0.0) + v
            return [{"month": k, "cost": round(v, 2)} for k, v in sorted(m.items())]
        groups = []
        for (sub, rg), per_day in self.group.items():
            tot, now, before = split(per_day)
            groups.append({"sub": sub, "name": rg, "cost": tot, "last30": now, "prev30": before})
        by_sub, all_services = {}, {}
        for sub, days in self.sub_day.items():
            svcs = []
            for svc, per_day in self.sub_service.get(sub, {}).items():
                tot, now, before = split(per_day)
                svcs.append({"service": svc or "Unassigned", "cost": tot, "last30": now, "prev30": before})
                merged = all_services.setdefault(svc, {})
                for d, v in per_day.items():
                    merged[d] = merged.get(d, 0.0) + v
            svcs.sort(key=lambda x: -x["cost"])
            tot, now, before = split(days)
            by_sub[sub] = {"total": tot, "last30": now, "prev30": before, "byMonth": months(days), "byDay": [{"date": d.isoformat(), "cost": round(v, 2)} for d, v in sorted(days.items())], "byService": svcs[:40]}
        services = []
        for svc, per_day in all_services.items():
            tot, now, before = split(per_day)
            services.append({"service": svc or "Unassigned", "cost": tot, "last30": now, "prev30": before})
        groups.sort(key=lambda x: -x["cost"])
        services.sort(key=lambda x: -x["cost"])
        return {"currency": self.currency or "USD", "total": round(self.total, 2), "last": last.isoformat(), "byMonth": months(all_days),
                "byDay": [{"date": d.isoformat(), "cost": round(v, 2)} for d, v in sorted(all_days.items())],
                "byGroup": groups, "byService": services, "bySub": by_sub}


def movers(items, n=6):
    """The items whose cost rose and fell most between the previous 30 days and the last 30 (only those with a change worth showing)."""
    diff = [{**x, "change": round(x["last30"] - x["prev30"], 2)} for x in items if abs(x["last30"] - x["prev30"]) >= 1]
    up = sorted((x for x in diff if x["change"] > 0), key=lambda x: -x["change"])[:n]
    down = sorted((x for x in diff if x["change"] < 0), key=lambda x: x["change"])[:n]
    return {"up": up, "down": down}


def build(subs, groups, advisor, cost, days, warnings=None, resource_counts=None):
    """The module result. subs: [{id, name, state, errors:{part: text}}]; groups: [{sub, name, location, tags}]; advisor: rows from advisor_item; cost: CostAgg.result() or None."""
    cost_by = {(g["sub"], g["name"]): g for g in (cost or {}).get("byGroup", [])}
    adv_by_group, by_sub_adv = {}, {}
    for a in advisor:
        key = (a["sub"], a["rg"].lower())
        adv_by_group[key] = adv_by_group.get(key, 0) + 1
        by_sub_adv[a["sub"]] = by_sub_adv.get(a["sub"], 0) + 1
    names = {s["id"]: s["name"] for s in subs}
    rows, hidden_total = [], 0
    for g in groups:
        key = (g["sub"], g["name"].lower())
        tags, hidden = safe_tags(g.get("tags"))
        hidden_total += hidden
        c = cost_by.get(key)
        rows.append({"sub": g["sub"], "subName": names.get(g["sub"], ""), "name": g["name"], "location": g.get("location") or "", "tags": tags, "tagCount": len(g.get("tags") or {}),
                     "cost": c["cost"] if c else None, "last30": c["last30"] if c else None, "prev30": c["prev30"] if c else None, "advisor": adv_by_group.get(key, 0)})
    rows.sort(key=lambda r: (-(r["cost"] or 0), r["name"].lower()))
    adv_rows = sorted(advisor, key=lambda a: (IMPACT_ORDER.get(a["impact"].lower(), 3), a["category"], a["name"].lower()))
    cats, impacts = {}, {}
    for a in advisor:
        cats[a["category"]] = cats.get(a["category"], 0) + 1
        impacts[a["impact"]] = impacts.get(a["impact"], 0) + 1
    sub_rows = []
    adv_by_sub = {}
    for a in advisor:
        e = adv_by_sub.setdefault(a["sub"], {"total": 0, "byCategory": {}, "byImpact": {}})
        e["total"] += 1
        e["byCategory"][a["category"]] = e["byCategory"].get(a["category"], 0) + 1
        e["byImpact"][a["impact"]] = e["byImpact"].get(a["impact"], 0) + 1
    for s in subs:
        n_groups = sum(1 for r in rows if r["sub"] == s["id"])
        cs = ((cost or {}).get("bySub") or {}).get(s["id"])
        sub_rows.append({"id": s["id"], "name": s["name"], "state": s.get("state") or "", "groups": n_groups, "advisor": by_sub_adv.get(s["id"], 0),
                         "resources": None if resource_counts is None else resource_counts.get(s["id"], 0), "cost": (None if "cost" in (s.get("errors") or {}) or not cost else (cs["total"] if cs else 0.0)),
                         "last30": cs["last30"] if cs else None, "prev30": cs["prev30"] if cs else None, "errors": s.get("errors") or {}})
    out = {"subscriptions": sub_rows, "groups": rows[:GROUP_KEEP], "advisor": {"total": len(advisor), "byCategory": [{"category": k, "label": CATEGORY_LABEL.get(k, k), "count": v} for k, v in sorted(cats.items(), key=lambda x: -x[1])],
                                                                               "byImpact": [{"impact": k, "count": v} for k, v in sorted(impacts.items(), key=lambda x: IMPACT_ORDER.get(x[0].lower(), 3))],
                                                                               "items": adv_rows[:ADVISOR_KEEP], "capped": len(advisor) > ADVISOR_KEEP, "bySub": adv_by_sub},
           "cost": ({**cost, "byGroup": cost["byGroup"][:1000], "byService": cost["byService"][:50], "movers": {"groups": movers(cost["byGroup"]), "services": movers(cost["byService"])}} if cost else None),
           "days": days, "warnings": list(warnings or []),
           "totals": {"subscriptions": len(sub_rows), "resourceGroups": len(rows), "resources": None if resource_counts is None else sum(resource_counts.values()),
                      "untaggedGroups": sum(1 for r in rows if not r["tagCount"]), "secretTags": hidden_total}}
    out["counts"] = {"subscriptions": len([s for s in sub_rows if not s["errors"]]), "resourceGroups": len(rows), "advisor": len(advisor), **({} if resource_counts is None else {"resources": sum(resource_counts.values())})}
    return out
