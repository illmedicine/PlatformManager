"""What AI costs, and what it would cost on each path: pure functions over data the hub already holds. Nothing here calls Microsoft.

Prompt counts come from the Copilot audit events (see ppm_copilot) over the days the audit feed was read, scaled to a month, so they are
estimates and say so. Prices are one of: measured (read from the tenant), stated (given by the owner), list (a published list price) or assumed.
"""
import math
import re

import ppm_copilot

COPILOT = "MICROSOFT_365_COPILOT"
E5_PARTS = {"SPE_E5", "SPE_E5_CALLINGMINUTES", "SPE_E5_NOPSTNCONF", "M365_E5_SUITE_COMPONENTS", "SPE_E5_USGOV_GCCHIGH", "M365_G5_GCC"}
MONTH_DAYS = 30.4
STATED = {
    "e5Price": 60.0, "e7Price": 99.0,  # list prices from analyst and reseller pages, not from a Microsoft price list
    "pilotPerPrompt": 5.0,  # Copilot Cowork and Claude pilots, per prompt: an assumption until the organisation sets foundry.spend.pilotPerPrompt
    "savingsTargetMonthly": None,  # the organisation's own target, set in foundry.spend.savingsTargetMonthly; none by default
    "minutesSaved": (2, 5, 10), "loadedHourly": 50.0,  # assumed: what a minute of a person's time is worth
}


AI_SERVICE = re.compile(r"openai|cognitive|foundry|ai services|azure ai|ai search|machine learning|ai studio|speech|vision|document intelligence|content safety|translator|bot service", re.I)
STUDIO_SERVICE = re.compile(r"copilot studio|copilot credit", re.I)
AI_TYPE = re.compile(r"^microsoft\.(cognitiveservices/accounts|machinelearningservices/workspaces|search/searchservices|botservice/botservices)$")


def azure_ai(azure, inventory=None):
    """AI cost and AI resources across every Azure subscription the app reads, from the azure module's cost by service and its resource inventory.

    Cost is billed per service, not per resource, so a resource is never given a cost of its own: a subscription holding AI resources with no AI cost line
    is reported as having no billed use in the period, which is different from an unread subscription.
    """
    cost = (azure or {}).get("cost") or {}
    by_sub = cost.get("bySub")
    if not by_sub:
        return None
    names = {s["id"]: s.get("name") or s["id"] for s in (azure.get("subscriptions") or [])}
    unread = [names.get(s["id"], s["id"]) for s in (azure.get("subscriptions") or []) if (s.get("errors") or {}).get("cost")]
    rows, tot = [], {"studio": [0.0, 0.0, 0.0], "ai": [0.0, 0.0, 0.0]}
    for sub, c in by_sub.items():
        for sv in c.get("byService") or []:
            kind = "studio" if STUDIO_SERVICE.search(sv["service"]) else "ai" if AI_SERVICE.search(sv["service"]) else None
            if not kind:
                continue
            rows.append({"sub": sub, "subName": names.get(sub, sub), "service": sv["service"], "kind": kind, "cost": sv["cost"], "last30": sv["last30"], "prev30": sv["prev30"]})
            for i, k in enumerate(("cost", "last30", "prev30")):
                tot[kind][i] += sv[k]
    rows.sort(key=lambda r: -r["last30"])
    res_by = {}
    for sub, inv in (inventory or {}).items():
        items = [{"name": r.get("name") or "", "label": r.get("label") or "", "kind": r.get("kind") or "", "sku": r.get("sku") or "", "rg": r.get("rg") or "", "location": r.get("location") or ""}
                 for r in (inv or {}).get("resources") or [] if AI_TYPE.match(str(r.get("type") or "").lower())]
        if items:
            res_by[sub] = items
    subs = []
    for sub in sorted(set(res_by) | {r["sub"] for r in rows}, key=lambda s: names.get(s, s).lower()):
        mine = [r for r in rows if r["sub"] == sub]
        subs.append({"sub": sub, "subName": names.get(sub, sub), "resources": res_by.get(sub, []), "studio30": round(sum(r["last30"] for r in mine if r["kind"] == "studio"), 2),
                     "ai30": round(sum(r["last30"] for r in mine if r["kind"] == "ai"), 2), "ai90": round(sum(r["cost"] for r in mine if r["kind"] == "ai"), 2)})
    rnd = lambda v: {"cost": round(v[0], 2), "last30": round(v[1], 2), "prev30": round(v[2], 2)}  # noqa: E731
    return {"currency": cost.get("currency") or "USD", "through": cost.get("last"), "days": azure.get("days"), "studio": rnd(tot["studio"]), "ai": rnd(tot["ai"]), "services": rows[:50], "subscriptions": subs,
            "resourceCount": sum(len(v) for v in res_by.values()), "inventoryRead": inventory is not None, "unreadCost": unread, "subscriptionsRead": len(by_sub), "subscriptionsTotal": len(names)}


def _skus(e):
    return {str(s).upper() for s in (e.get("skus") or [])}


def _is_e5(skus):
    return bool(skus & E5_PARTS) or ("ENTERPRISEPREMIUM" in skus and "EMSPREMIUM" in skus)


def _median(v):
    v = sorted(v)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2


def _line(id_, label, monthly, basis, note=""):
    return {"id": id_, "label": label, "monthly": None if monthly is None else round(monthly), "basis": basis, "note": note}


def _total(lines):
    return round(sum(x["monthly"] for x in lines if x["monthly"] is not None))


def analyze(directory, audit_detail, pricing, stated=None, studio_monthly=None, platform_monthly=0.0, azure_ai_data=None):
    s = {**STATED, **(stated or {})}
    studio_note = ""
    if azure_ai_data and azure_ai_data["studio"]["cost"]:  # the latest 30 days across every subscription is the current rate; a 90-day average understates a rising bill
        st = azure_ai_data["studio"]
        studio_monthly, studio_note = st["last30"], f"last 30 days across all subscriptions; ${st['prev30']:,.0f} the 30 days before"
    given = lambda k: "stated" if k in (stated or {}) else "assumed"  # noqa: E731
    members = [e for e in (directory or {}).values() if e.get("upn") and e.get("enabled", True) and not e.get("guest")]
    if not members:
        return {"available": False, "why": "The Entra directory has not been read yet, so licences cannot be counted."}
    by = {str(e["upn"]).lower(): e for e in members}
    seat, seat_src = ppm_copilot.price(pricing)
    cur = (pricing or {}).get("currency", "USD")
    sym = "$" if cur == "USD" else cur + " "
    platform_cost = platform_monthly(len({u for u, e in by.items() if COPILOT in _skus(e)}) or 300) if callable(platform_monthly) else platform_monthly
    e5 = {u for u, e in by.items() if _is_e5(_skus(e))}
    licensed = {u for u, e in by.items() if COPILOT in _skus(e)}

    usage = {}
    for upn, groups in (audit_detail or {}).items():
        m = ppm_copilot.usage((groups or {}).get("copilot"))
        if m and str(upn).lower() in by:
            usage[str(upn).lower()] = m
    active = {u for u, m in usage.items() if m["prompts"] > 0}
    win = ppm_copilot.window({u: usage[u] for u in active}) if active else None
    days = (win or {}).get("days") or 0
    measured = days > 0
    month = lambda u: usage[u]["prompts"] * MONTH_DAYS / days if measured and u in usage else 0.0  # noqa: E731

    per_prompt = max(0.01, s["pilotPerPrompt"])
    time = [{"minutes": m, "prompts": math.ceil(seat / (m / 60 * s["loadedHourly"]))} for m in s["minutesSaved"]]
    worth = time[len(time) // 2]["prompts"]  # a seat is worth it from here, at the middle estimate of time saved
    out = {"available": True, "measured": measured, "currency": cur, "window": win,
           "people": {"members": len(members), "e5": len(e5), "copilotLicensed": len(licensed), "copilotLicensedOnE5": len(licensed & e5)},
           "seat": {"price": seat, "source": seat_src},
           "breakeven": {"vsPilotPrice": math.ceil(seat / per_prompt), "pilotPrice": s["pilotPerPrompt"], "byTime": time, "loadedHourly": s["loadedHourly"], "worthIt": worth}}

    lic_m = sorted(month(u) for u in licensed)
    unl = sorted(((month(u), u) for u in active - licensed), key=lambda t: t[0])
    unl_m = [m for m, _ in unl]
    if measured:
        total_p = sum(lic_m)
        act = [x for x in lic_m if x > 0]
        out["perPrompt"] = {
            "allSeats": round(seat * len(licensed) / total_p, 2) if total_p else None,
            "medianActiveSeat": round(seat / _median(act), 2) if act else None,
            "medianPromptsActiveSeat": round(_median(act), 1) if act else None,
            "seatsIdle": len(lic_m) - len(act), "seatsBelowBreakEven": sum(1 for x in lic_m if x < worth),
            "seatsCostlierThanPilotPrompt": sum(1 for x in lic_m if x < out["breakeven"]["vsPilotPrice"]),
            "bands": [{"label": "No prompts seen", "people": sum(1 for x in lic_m if x == 0)},
                      {"label": f"Fewer than {worth} a month", "people": sum(1 for x in lic_m if 0 < x < worth)},
                      {"label": f"{worth} to {3 * worth - 1} a month", "people": sum(1 for x in lic_m if worth <= x < 3 * worth)},
                      {"label": f"{3 * worth} or more a month", "people": sum(1 for x in lic_m if x >= 3 * worth)}]}
        steps = sorted({worth, 15, 30})
        apps = {}
        for _, u in unl:
            for ob in ((audit_detail.get(u) or {}).get("copilot") or {}).get("objects", {}).values():
                label = ppm_copilot.app_label(ob.get("object"))
                apps[label] = apps.get(label, 0) + int(ob.get("count") or 0)
        out["basic"] = {"people": len(unl), "onE5": sum(1 for _, u in unl if u in e5), "medianPrompts": round(_median(unl_m), 1) if unl_m else None,
                        "steps": [{"atLeast": n, "people": sum(1 for x in unl_m if x >= n)} for n in steps],
                        "wouldJustifyASeat": sum(1 for x in unl_m if x >= worth),
                        "apps": [{"app": k, "events": v} for k, v in sorted(apps.items(), key=lambda kv: -kv[1])[:6]]}
        cow = [(u, sum(int(ob.get("count") or 0) for ob in ((audit_detail.get(u) or {}).get("copilot") or {}).get("objects", {}).values() if str(ob.get("object")).lower() == "cowork")) for u in usage]
        cow = [(u, n) for u, n in cow if n]
        out["cowork"] = {"people": len(cow), "events": sum(n for _, n in cow), "eventsPerMonth": round(sum(n for _, n in cow) * MONTH_DAYS / days)}
    else:
        out["perPrompt"] = out["basic"] = out["cowork"] = None

    # ---- the three money views, per month
    today = [_line("seats", "Microsoft 365 Copilot seats", seat * len(licensed), "measured", f"{len(licensed)} seats at {sym}{seat:g} a month")]
    today.append(_line("studio", "Copilot Studio pay-as-you-go", studio_monthly, "measured" if studio_monthly is not None else "unmeasured", studio_note if studio_monthly is not None else "no pay-as-you-go lines in Azure cost data"))
    az = None
    if azure_ai_data:
        n_res, n_sub = azure_ai_data["resourceCount"], len([x for x in azure_ai_data["subscriptions"] if x["resources"]])
        az_note = f"{n_res} AI resources in {n_sub} subscriptions; billed cost is the last 30 days of Azure AI services" if azure_ai_data["inventoryRead"] else "last 30 days of Azure AI services; resources not listed yet"
        az = _line("azure-ai", "Azure AI services already running (Azure OpenAI, AI Search, Foundry)", azure_ai_data["ai"]["last30"], "measured", az_note)
        today.append(az)
    cow_month = out["cowork"]["eventsPerMonth"] * per_prompt if out.get("cowork") else None
    today.append(_line("cowork", "Copilot Cowork pilot", cow_month, given("pilotPerPrompt") if cow_month is not None else "unmeasured",
                       f"{out['cowork']['eventsPerMonth']} interactions a month at {sym}{per_prompt:g} each" if cow_month is not None else f"{sym}{per_prompt:g} a prompt; use not seen in the audit data"))
    today.append(_line("claude", "Claude pilot", None, "unmeasured", f"{sym}{per_prompt:g} a prompt; no usage source, so the cost cannot be counted"))

    uplift = len(e5) * (s["e7Price"] - s["e5Price"])
    e7 = [_line("e7", f"E7 for all {len(e5)} E5 users ({sym}{s['e7Price']:g} instead of {sym}{s['e5Price']:g})", uplift, "list", "Includes Copilot, Agent 365 and the Entra Suite; list prices from analyst pages"),
          _line("e7-retired", "Stand-alone Copilot seats E7 replaces", -seat * len(licensed & e5), "measured", "E7 includes Copilot, so these licences are removed"),
          _line("seats-other", "Copilot seats held outside E5", seat * len(licensed - e5), "measured")] + today[1:]

    keep_seats = len([u for u in licensed if month(u) >= worth]) + sum(1 for x in unl_m if x >= worth) if measured else None
    cap = s.get("seatCap")
    if keep_seats is not None and isinstance(cap, (int, float)) and cap > 0:
        keep_seats = min(keep_seats, int(cap))
    future = [_line("seats", "Copilot seats for people whose use pays for one", seat * keep_seats if keep_seats is not None else None, "measured" if keep_seats is not None else "unmeasured",
                    f"{keep_seats} seats: those at {worth} or more prompts a month" if keep_seats is not None else "needs the audit data"),
              _line("studio", "Copilot Studio pay-as-you-go", studio_monthly, "measured" if studio_monthly is not None else "unmeasured", studio_note if studio_monthly is not None else ""),
              *([az] if az else []),
              _line("foundry", "Foundry platform and models for every other agent, pilot and builder", platform_cost, "assumed", "Cowork and Claude pilots move onto Foundry models, paid by the token"),
              _line("e5", "Everyone stays on E5: no uplift", 0, "list")]
    t_today, t_e7, t_future = _total(today), _total(e7), _total(future)
    target = s.get("savingsTargetMonthly")
    out["paths"] = {"today": {"lines": today, "monthly": t_today}, "e7": {"lines": e7, "monthly": t_e7}, "future": {"lines": future, "monthly": t_future},
                    "savingVsE7": t_e7 - t_future, "savingVsToday": t_today - t_future, "target": target, "meetsTarget": ((t_e7 - t_future) >= target) if target else None,
                    "unmeasured": [x["label"] for x in today + future if x["basis"] == "unmeasured"],
                    "seatsKept": keep_seats, "seatsReclaimed": (len(licensed) - len([u for u in licensed if month(u) >= worth])) if measured else None,
                    "seatsAdded": sum(1 for x in unl_m if x >= worth) if measured else 0}
    out["notes"] = ["Prompt counts are scaled from the audit days read, so they are estimates." if measured else "No Copilot prompt counts yet: the audit feed has not been read."]
    return out
