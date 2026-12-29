"""The signed-in person's own overview: their footprint across Microsoft products, set against peers in their department and job title.

Pure functions over the per-person datasets the collectors store (the same ones ppm_people and ppm_peopleviews read). Nothing here calls Microsoft.
Only aggregates about other people are ever returned: a share, a median or a rank, never a name, address or figure belonging to one other person.
A group of fewer than MIN_COHORT peers is never compared; the whole organisation is used instead, and the result says so.
A source that was not collected is reported as "not measured", never as "no use".
"""
import re
from datetime import datetime, timezone

import ppm_copilot
import ppm_e7
import ppm_people
import ppm_peopleviews

MIN_COHORT = 5
PRODUCTS = [("m365", "Microsoft 365"), ("sharepoint", "SharePoint & OneDrive"), ("powerplatform", "Power Platform"),
            ("powerbi", "Power BI & Fabric"), ("dynamics", "Dynamics 365"), ("copilot", "Microsoft Copilot")]
TITLE = dict(PRODUCTS)
KEY_OF = {"Power Platform": "powerplatform", "Power BI & Fabric": "powerbi", "Dynamics 365": "dynamics", "SharePoint": "sharepoint",
          "Microsoft Copilot": "copilot", "Microsoft 365": "m365"}
# Products that need their own licence: the ones where "licensed and not using it" is worth telling someone.
ADD_ON = {"powerplatform": ppm_e7.PP_PREMIUM, "powerbi": ppm_peopleviews.LICENCE["powerbi"], "dynamics": ppm_peopleviews.LICENCE["dynamics"],
          "copilot": ppm_peopleviews.LICENCE["copilot"]}
DEFAULT_WINDOWS = {"m365": 3, "sharepoint": 3, "copilot": 3, "powerplatform": 14, "powerbi": 3, "dynamics": 30}
APP_ROWS = 12
STALE_SIGNIN_DAYS = 30
TONE_ORDER = {"warn": 0, "info": 1, "ok": 2}


def _low(s):
    return str(s or "").strip().lower()


def _later(a, b):
    return max(x for x in (a, b) if x) if (a or b) else None


def _days_since(ts):
    try:
        return max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(str(ts).replace("Z", "+00:00"))).days)
    except (ValueError, TypeError):
        return None


def _median(values):
    v = sorted(values)
    if not v:
        return None
    mid = len(v) // 2
    return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2


def _rank(values, mine):
    """Where `mine` sits among `values`, as a percentage: ties count half."""
    return round(100 * (sum(1 for x in values if x < mine) + 0.5 * sum(1 for x in values if x == mine)) / len(values))


def _pct(part, whole):
    return round(100 * part / whole) if whole else 0


def _num(x):
    return int(x) if x == int(x) else round(x, 1)


# ---------------------------------------------------------------- activity of everyone, built once per sync

def _person_activity(key, audit, usage, pbi, dyn):
    """{product: (events, last)} for one person, from every source that has a trace of them."""
    out = {}

    def add(product, count, last):
        c, l = out.get(product, (0, None))
        out[product] = (c + (count or 0), _later(l, last))
    for workload, v in (audit.get(key) or {}).items():
        if workload in ppm_people.ADMIN_WORKLOADS:
            continue
        add(KEY_OF[ppm_people.product_of(workload)], v.get("count"), v.get("last"))
    for v in (usage.get(key) or {}).values():
        add("powerplatform", v.get("count"), v.get("last"))
    if pbi.get(key):
        add("powerbi", pbi[key].get("count"), pbi[key].get("last"))
    if dyn.get(key):
        add("dynamics", dyn[key].get("count"), dyn[key].get("last"))
    return out


def build_index(src):
    """{lower-case address: {product: (events, last)}} for everyone with any trace. Cheap to keep until the next sync."""
    audit, usage, pbi = src.get("audit") or {}, src.get("usage") or {}, src.get("pbi") or {}
    dyn = (((src.get("signins") or {}).get("dynamics") or {}).get("users")) or {}
    return {k: _person_activity(k, audit, usage, pbi, dyn) for k in set(audit) | set(usage) | set(pbi) | set(dyn)}


def measured(src):
    """Which products have a usage source at all. A product without one is "not measured", not "unused"."""
    audit = src.get("audit") is not None
    return {"m365": audit, "sharepoint": audit, "copilot": audit, "powerplatform": src.get("usage") is not None or audit,
            "powerbi": src.get("pbi") is not None, "dynamics": bool((src.get("signins") or {}).get("dynamics"))}


# ---------------------------------------------------------------- who counts as a peer

def _licensed_members(directory):
    return {_low(u["upn"]): u for u in (directory or {}).values() if u.get("upn") and u.get("enabled", True) and not u.get("guest") and u.get("skus")}


def cohorts(key, me, directory):
    """The peers to compare with: the department when it has enough licensed colleagues, otherwise everyone; and people with the same job title."""
    members = _licensed_members(directory)
    dept, title = str(me.get("dept") or "").strip().lower(), str(me.get("title") or "").strip().lower()
    others = {u: e for u, e in members.items() if u != key}
    same_dept = {u: e for u, e in others.items() if dept and str(e.get("dept") or "").strip().lower() == dept}
    if len(same_dept) >= MIN_COHORT:
        scope, label, peers = "department", f"your department ({me['dept'].strip()})", same_dept
    else:
        scope, label, peers = "organisation", "your colleagues across the organisation", others
    same_title = {u: e for u, e in others.items() if title and str(e.get("title") or "").strip().lower() == title}
    by_title = same_title if len(same_title) >= MIN_COHORT else None
    return {"scope": scope, "label": label, "peers": peers, "title": by_title, "titleLabel": f"people titled {me['title'].strip()}" if by_title else ""}


def _standing(product, mine_count, peers, index):
    """Aggregate numbers for one product across a group of peers, or None when the group is too small to say anything about."""
    pool = peers
    basis = "all"
    if product in ADD_ON:
        pool = {u: e for u, e in peers.items() if any(ADD_ON[product].search(str(s)) for s in e.get("skus") or [])}
        basis = "licensed"
    if len(pool) < MIN_COHORT:
        return {"size": len(pool), "basis": basis, "tooSmall": True, "holders": len(pool)}
    counts = [index.get(u, {}).get(product, (0, None))[0] for u in pool]
    active = sorted(c for c in counts if c > 0)
    out = {"size": len(pool), "basis": basis, "active": len(active), "activePct": _pct(len(active), len(pool)), "holders": len(pool)}
    if mine_count and active:
        out["percentile"], out["median"] = _rank(active, mine_count), _num(_median(active))
    return out


# ---------------------------------------------------------------- the overview

def build(upn, src, index=None, windows=None):
    """One person's overview, or None when they are not in the directory."""
    key = _low(upn)
    directory = src.get("directory") or {}
    me = next((u for u in directory.values() if _low(u.get("upn")) == key), None)
    if not me:
        me = next((u for u in (src.get("lic") or []) if _low(u.get("upn")) == key), None)
    if not me:
        return None
    index = index if index is not None else build_index(src)
    windows = {**DEFAULT_WINDOWS, **(windows or {})}
    seen = measured(src)
    group = cohorts(key, me, directory)
    peers, tpeers = group["peers"], group["title"]
    skus = list(me.get("skus") or [])
    mine = index.get(key, {})

    products, insights = [], []
    for pk, title in PRODUCTS:
        count, last = mine.get(pk, (0, None))
        active = (count > 0 or bool(last)) if seen[pk] else None
        held = [s for s in skus if pk in ADD_ON and ADD_ON[pk].search(str(s))]
        licensed = bool(held) if pk in ADD_ON else None
        st = _standing(pk, count, peers, index) if seen[pk] else None
        tst = _standing(pk, count, tpeers, index) if seen[pk] and tpeers else None
        status = "unmeasured" if active is None else "active" if active else "licensed-idle" if licensed else "none"
        products.append({"key": pk, "title": title, "measured": seen[pk], "licensed": licensed, "licences": held, "active": active, "status": status,
                         "events": count, "last": last, "days": windows[pk], "peers": st, "titlePeers": tst})
        _product_insights(insights, pk, title, active, licensed, held, count, st, group["label"], windows[pk], peers)

    insights += _copilot_insights(src, key)
    insights += _app_gaps(key, src, peers, group["label"])
    days = _days_since(me.get("last") or me.get("lastSignIn"))
    if days is not None and days >= STALE_SIGNIN_DAYS:
        insights.append({"tone": "warn", "title": "No sign-in for a while", "product": "", "text": f"Your last sign-in to Microsoft 365 was {days} days ago."})
    insights.sort(key=lambda i: TONE_ORDER.get(i["tone"], 3))

    in_use = [p for p in products if p["active"]]
    counted = [p for p in products if p["measured"]]
    peer_counts = [sum(1 for pk, (c, _l) in index.get(u, {}).items() if c > 0 and seen.get(pk)) for u in peers]
    median_in_use = _median(peer_counts) if len(peers) >= MIN_COHORT else None
    return {
        "available": True,
        "me": {"name": me.get("name", ""), "upn": me.get("upn", upn), "title": me.get("title", ""), "dept": me.get("dept", ""), "enabled": me.get("enabled", True)},
        "peers": {"scope": group["scope"], "label": group["label"], "size": len(peers), "minimum": MIN_COHORT,
                  "titleLabel": group["titleLabel"], "titleSize": len(tpeers) if tpeers else 0},
        "headline": [
            {"label": "Products in use", "value": f"{len(in_use)} of {len(counted)}" if counted else "-",
             "note": (f"median in {group['label']}: {_num(median_in_use)}" if median_in_use is not None else "products with a usage source")},
            {"label": "Licences held", "value": len(skus), "note": "assigned to your account"},
            {"label": "Last sign-in", "value": _signin_text(me), "note": "any Microsoft 365 app"},
            {"label": "Compared with", "value": len(peers), "note": group["label"]},
        ],
        "products": products,
        "apps": _apps(key, src, peers),
        "attention": _attention(upn, src),
        "insights": insights[:10],
        "licences": skus,
        "notes": _notes(src, seen, group, windows),
    }


def _signin_text(me):
    d = _days_since(me.get("last") or me.get("lastSignIn"))
    return "-" if d is None else "today" if d == 0 else f"{d}d ago"


def _product_insights(out, pk, title, active, licensed, held, count, st, label, window, peers):
    add = lambda tone, head, text: out.append({"tone": tone, "title": head, "text": text, "product": pk})  # noqa: E731
    span = f"in the {window} days this covers"
    if st and not st.get("tooSmall") and st["basis"] == "licensed":
        who = f"the {st['size']} people in {label} who hold it"
    else:
        who = label
    if licensed and active is False:
        peer = f" {st['activePct']}% of {who} were active." if st and not st.get("tooSmall") else ""
        add("warn", f"{title} licence not in use", f"You hold {', '.join(held)}, but no {title} activity was seen {span}.{peer} "
            "If you still need it, the AI Builder can help you get started. If not, tell the licence desk so it can go to someone who will use it.")
        return
    if active and st and "percentile" in st:
        if st["percentile"] >= 75 and st["active"] >= MIN_COHORT:
            add("ok", f"One of the most active in {title}", f"More active than {st['percentile']}% of the {st['active']} people in {label} who used {title} {span}.")
        elif st["percentile"] <= 25 and st["active"] >= MIN_COHORT:
            add("info", f"Lighter {title} use than most", f"You had {count} events {span}; the median among active peers is {st['median']}.")
    if active is False and licensed is not True and pk in ("m365", "sharepoint", "powerplatform") and st and not st.get("tooSmall") and st["activePct"] >= 50:
        add("info", f"Most of {label} use {title}", f"{st['activePct']}% of {label} used {title} {span}; you have no activity.")
    if active is False and licensed is False and peers:
        held_n = sum(1 for e in peers.values() if any(ADD_ON[pk].search(str(s)) for s in e.get("skus") or []))
        share = _pct(held_n, len(peers))
        if share >= 30:
            add("info", f"{share}% of {label} hold a {title} licence", "You do not. If it would help your work, ask your manager to request one.")


def _copilot_insights(src, key):
    bucket = ((src.get("audit_detail") or {}).get(key) or {}).get("copilot")
    cmp_mine = ppm_copilot.comparable(bucket)
    if not cmp_mine:
        return []
    comp = ppm_copilot.compare(src.get("audit_detail"), src.get("directory"), key, cmp_mine)
    return [{"tone": tone if tone in TONE_ORDER else "info", "title": kind, "text": text, "product": "copilot"} for kind, text, tone in ppm_copilot.insights(cmp_mine, comp)]


def _workload_users(audit, peers):
    counts = {}
    for u in peers:
        for w in (audit.get(u) or {}):
            counts[w] = counts.get(w, 0) + 1
    return counts


def _is_app(w):
    return w not in ppm_people.ADMIN_WORKLOADS and KEY_OF[ppm_people.product_of(w)] in ("m365", "sharepoint", "copilot")


def _apps(key, src, peers):
    """Microsoft 365 apps by name: what this person used and how many of their peers use each."""
    audit = src.get("audit")
    if audit is None:
        return []
    mine = {w: v for w, v in (audit.get(key) or {}).items() if _is_app(w)}
    used = _workload_users(audit, peers) if len(peers) >= MIN_COHORT else {}
    rows = [{"app": w, "events": mine.get(w, {}).get("count", 0), "last": mine.get(w, {}).get("last"), "used": w in mine,
             "peerPct": _pct(used.get(w, 0), len(peers)) if used else None} for w in set(mine) | {w for w in used if _is_app(w)}]
    rows.sort(key=lambda r: (not r["used"], -(r["peerPct"] or 0), -r["events"]))
    return rows[:APP_ROWS]


def _app_gaps(key, src, peers, label):
    rows = [r for r in _apps(key, src, peers) if not r["used"] and (r["peerPct"] or 0) >= 60][:2]
    return [{"tone": "info", "title": f"Most of {label} use {r['app']}", "product": "m365",
             "text": f"{r['peerPct']}% of {label} used {r['app']} in the days this covers; you have no activity there."} for r in rows]


def _attention(upn, src):
    """Things that went wrong for this person, from every product view, newest first."""
    out = []
    for product, s in ppm_peopleviews.summaries(upn, src).items():
        out += [{"product": product, "title": s["title"], "kind": p["kind"], "text": p["text"], "time": p["time"], "tone": p["tone"]} for p in s["problems"]]
    out.sort(key=lambda p: p["time"] or "", reverse=True)
    return out[:8]


def _notes(src, seen, group, windows):
    notes = []
    missing = [TITLE[k] for k, ok in seen.items() if not ok]
    if missing:
        notes.append(f"No usage source has been collected yet for {', '.join(missing)}, so they are shown as not measured, which is not the same as not used.")
    if group["scope"] == "organisation":
        notes.append(f"Your department has fewer than {MIN_COHORT} licensed colleagues, so you are compared with the whole organisation. Groups that small are never compared, so nobody can be picked out.")
    notes.append("Activity covers only the days each source was collected for, shown on each product. Other people's figures are never shown, only shares, medians and your rank.")
    return notes
