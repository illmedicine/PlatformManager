"""Evidence for the Microsoft 365 E7 decision, read from data the hub already holds.

Pure functions: nothing here calls Microsoft. Licences are recognised by SKU part number, so an unusual SKU is simply not counted.
Copilot use comes from audit events (see ppm_copilot) and covers only the days the audit feed was read, so it understates use.
Nothing is measured for the Entra Suite or Agent 365: the app has no usage source for them, and the result says so.
"""
import re

import ppm_copilot

E5_PARTS = {"SPE_E5", "SPE_E5_CALLINGMINUTES", "SPE_E5_NOPSTNCONF", "M365_E5_SUITE_COMPONENTS", "SPE_E5_USGOV_GCCHIGH", "M365_G5_GCC"}
COPILOT = "MICROSOFT_365_COPILOT"
PP_PREMIUM = re.compile(r"POWERAPPS_PER_USER|POWER_APPS_PER_USER|FLOW_PER_USER|POWER_AUTOMATE|POWERAPPS_PER_APP|POWERAPPS_PREMIUM", re.I)
PROMPT_STEPS = (1, 10, 30)


def _skus(entry):
    return {str(s).upper() for s in (entry.get("skus") or [])}


def is_e5_class(skus):
    """E5 as one suite, or as the usual stack (Office 365 E5 with EMS E5)."""
    return bool(skus & E5_PARTS) or ("ENTERPRISEPREMIUM" in skus and "EMSPREMIUM" in skus)


def _median(values):
    v = sorted(values)
    if not v:
        return None
    mid = len(v) // 2
    return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2


def evidence(directory, audit_detail, lic_users=None, usage_users=None, pull=None):
    """Who holds what, and what the Copilot audit trail shows about them. `audit_detail` is keyed by lower-case address."""
    members = [e for e in (directory or {}).values() if e.get("upn") and e.get("enabled", True) and not e.get("guest")]
    by_upn = {str(e["upn"]).lower(): e for e in members}
    e5 = {u for u, e in by_upn.items() if is_e5_class(_skus(e))}
    licensed = {u for u, e in by_upn.items() if COPILOT in _skus(e)}

    usage = {}
    for upn, groups in (audit_detail or {}).items():
        m = ppm_copilot.usage((groups or {}).get("copilot"))
        if m:
            usage[str(upn).lower()] = m
    measured = bool(usage)
    active = {u for u, m in usage.items() if (m.get("prompts") or 0) > 0 and u in by_upn}

    lic_active = licensed & active
    lic_prompts = [usage[u]["prompts"] for u in lic_active]
    steps = [{"atLeast": n, "users": sum(1 for p in lic_prompts if p >= n)} for n in PROMPT_STEPS]
    unlicensed_active = active - licensed
    pp_premium = [u for u in (lic_users or []) if str(u.get("tier", "")).lower() == "premium" or any(PP_PREMIUM.search(str(s)) for s in u.get("skus") or [])]
    maker_signins = {str(k).lower() for k in (usage_users or {})}
    pp_upns = {str(u.get("upn") or "").lower() for u in pp_premium}

    return {
        "available": bool(members),
        "people": {"members": len(members), "e5Class": len(e5), "copilotLicensed": len(licensed), "copilotLicensedOnE5": len(licensed & e5),
                   "powerPlatformPremium": len(pp_premium), "powerPlatformPremiumSignedIn": len(pp_upns & maker_signins)},
        "copilot": {
            "measured": measured,
            "licensedActive": len(lic_active) if measured else None,
            "licensedIdle": len(licensed - active) if measured else None,
            "activeShareOfLicensed": round(len(lic_active) / len(licensed), 3) if measured and licensed else None,
            "medianPrompts": _median(lic_prompts),
            "promptSteps": steps if measured else [],
            "unlicensedActive": len(unlicensed_active) if measured else None,
            "unlicensedActiveOnE5": len(unlicensed_active & e5) if measured else None,
            "agentUsers": sum(1 for u, m in usage.items() if u in by_upn and (m.get("agentEvents") or 0) > 0) if measured else None,
            "window": ppm_copilot.window({u: usage[u] for u in active}) if active else None,
        },
        "pull": {k: (pull or {}).get(k) for k in ("at", "days", "events", "people", "truncated")} if pull else None,
        "notMeasured": ["Microsoft Entra Suite (Private Access, Internet Access, ID Governance, Verified ID)", "Agent 365"],
    }
