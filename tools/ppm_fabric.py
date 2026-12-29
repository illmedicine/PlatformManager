"""Fabric planner: sizes Microsoft Fabric capacity to replace Power BI Premium, from measured utilisation.

Pure functions, no network access. Prices are the published Azure pay-as-you-go and reservation
schedule (US, USD) and are assumptions until confirmed against your organization's agreement; set
`pricing.fabricDiscountPct` and `pricing.skus.POWER_BI_PRO` in config to override. Sizing is driven by
measured utilisation, never by the capacity's name alone.
"""
import math
import re
from datetime import date, timedelta

# CU count -> monthly USD (pay-as-you-go, one-year reservation).
F_SKUS = [
    {"sku": "F2", "cu": 2, "payg": 262.8, "reserved": 156.334},
    {"sku": "F4", "cu": 4, "payg": 525.6, "reserved": 312.667},
    {"sku": "F8", "cu": 8, "payg": 1051.2, "reserved": 625.334},
    {"sku": "F16", "cu": 16, "payg": 2102.4, "reserved": 1250.667},
    {"sku": "F32", "cu": 32, "payg": 4204.8, "reserved": 2501.334},
    {"sku": "F64", "cu": 64, "payg": 8409.6, "reserved": 5002.667},
    {"sku": "F128", "cu": 128, "payg": 16819.2, "reserved": 10005.334},
    {"sku": "F256", "cu": 256, "payg": 33638.4, "reserved": 20010.667},
    {"sku": "F512", "cu": 512, "payg": 67276.8, "reserved": 40021.334},
    {"sku": "F1024", "cu": 1024, "payg": 134553.6, "reserved": 80042.667},
    {"sku": "F2048", "cu": 2048, "payg": 269107.2, "reserved": 160085.334},
]
# Premium P-SKU: Fabric equivalent in CU and an indicative monthly list price.
P_SKUS = {
    "P1": {"f": 64, "monthlyUsd": 4995}, "P2": {"f": 128, "monthlyUsd": 9995}, "P3": {"f": 256, "monthlyUsd": 19995},
    "P4": {"f": 512, "monthlyUsd": 39990}, "P5": {"f": 1024, "monthlyUsd": 79980},
}
PAYG_PER_CU_HOUR = 0.18
HOURS_PER_MONTH = 730
FREE_VIEWER_CU = 64       # F64 and above: report viewers need no Pro licence
TARGET_UTILISATION = 0.8  # size so the measured peak lands at this share of capacity
ONELAKE_HOT_PER_GB = 0.023
DEFAULT_PRO_USD = 14

MIGRATION_WEIGHTS = {"base": 10, "perWorkspace": 0.4, "perLargeModel": 3, "perGatewayDependency": 1.5,
                     "perCrossRegion": 2, "perFabricItemWorkspace": 0.8, "perTableauWorkbook": 0.25, "perTableauExtract": 0.5}

# Most memory one semantic model may use on each SKU (Microsoft Learn, Power BI Premium: semantic model SKU limitation). A refresh keeps a second copy in memory,
# so a model can only be about half this size before it refreshes.
SKU_MEMORY_GB = {"F2": 3, "F4": 3, "F8": 3, "F16": 5, "F32": 10, "F64": 25, "F128": 50, "F256": 100, "F512": 200, "F1024": 400, "F2048": 400}
REFRESH_MEMORY_FACTOR = 2
# Assumptions for a capacity whose models were never measured: an average model, and the least a large-storage-format model holds.
ASSUMED_MODEL_GB = 0.5
ASSUMED_LARGE_MODEL_GB = 10


def _num(v, default=0.0):
    try:
        f = float(str(v).replace(",", "").replace("$", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _by_sku(sku):
    return next(s for s in F_SKUS if s["sku"] == sku)


def _next_size(cu):
    return next((s for s in F_SKUS if s["cu"] >= cu), F_SKUS[-1])


def _prev_size(cu):
    return next((s for s in reversed(F_SKUS) if s["cu"] <= cu), F_SKUS[0])


def pro_price(pricing):
    return _num(((pricing or {}).get("skus") or {}).get("POWER_BI_PRO"), DEFAULT_PRO_USD) or DEFAULT_PRO_USD


def _discount(monthly, pricing):
    d = _clamp(_num((pricing or {}).get("fabricDiscountPct"), 0) / 100, 0, 0.9)
    return monthly * (1 - d)


def plan(i, pricing=None):
    """Compare Fabric options for one Premium capacity. `i` uses the same field names as the UI."""
    sku = str(i.get("premiumSku", "")).upper()
    p = P_SKUS.get(sku)
    if not p:
        raise ValueError(f"Unknown Premium SKU '{sku}'. Use one of {', '.join(P_SKUS)}.")
    years = _clamp(_num(i.get("termYears"), 3), 1, 5)
    g = _clamp(_num(i.get("growthPctPerYear"), 20), 0, 200) / 100
    peak = _clamp(_num(i.get("peakUtilisationPct"), 70), 1, 150) / 100
    viewers = max(0, _num(i.get("viewers")))
    creators = max(0, _num(i.get("creators")))
    pro_held = max(0, _num(i.get("proHeld")))
    burst = _clamp(_num(i.get("burstSharePct"), 25), 0, 100) / 100
    gb = max(0, _num(i.get("onelakeGb")))
    pro = pro_price(pricing)

    equiv = p["f"]
    need_now = equiv * peak / TARGET_UTILISATION
    need_end = need_now * (1 + g) ** max(0, years - 1)

    # Exact counts (for example from the Power BI export) win; otherwise held licences cover creators first, then viewers.
    if i.get("creatorsWithPro") is not None:
        creators_hold = _clamp(_num(i["creatorsWithPro"]), 0, creators)
    else:
        creators_hold = min(creators, pro_held)
    if i.get("viewersWithPro") is not None:
        viewers_hold = _clamp(_num(i["viewersWithPro"]), 0, viewers)
    else:
        viewers_hold = min(viewers, max(0, pro_held - creators_hold))
    creators_need = creators - creators_hold

    def pro_needed(cu):
        return creators_need + (0 if cu >= FREE_VIEWER_CU else max(0, viewers - viewers_hold))

    current = _num(i.get("currentAnnualCostUsd")) or p["monthlyUsd"] * 12
    before_pro = creators_need * pro * 12
    before_total = current + before_pro
    storage = gb * ONELAKE_HOT_PER_GB * 12

    def scenario(sid, label, s, note, **extra):
        licensing_cu = extra.pop("licensingCu", s["cu"])
        payg = _discount(s["payg"], pricing) * 12
        reserved = _discount(s["reserved"], pricing) * 12
        count = pro_needed(licensing_cu)
        pro_cost = count * pro * 12
        base = extra.pop("annualCapacityUsd", reserved)
        total = base + pro_cost + storage
        return {"id": sid, "label": label, "fSku": s["sku"], "cu": s["cu"],
                "freeViewers": licensing_cu >= FREE_VIEWER_CU, "proLicencesNeeded": int(count),
                "annualPaygUsd": round(payg), "annualReservedUsd": round(reserved), "annualProUsd": round(pro_cost),
                "annualStorageUsd": round(storage), "annualTotalUsd": round(total), "termTotalUsd": round(total * years),
                "vsCurrentUsd": round(before_total - total), "note": note, **extra}

    like = scenario("equivalent", f"Like-for-like ({sku} to F{equiv})", _by_sku(f"F{equiv}"),
                    "Name-based mapping. Safe on capability, but not evidence of correct size.")
    right = scenario("rightsized", "Right-sized for measured peak", _next_size(need_now),
                     f"Sized so the measured peak ({round(peak * 100)}%) lands at {round(TARGET_UTILISATION * 100)}% of capacity.")
    grow = scenario("growth", f"Right-sized with {int(years)}-year growth", _next_size(need_end),
                    f"Includes {round(g * 100)}% a year growth. Reserve the baseline and burst on pay-as-you-go rather than reserving this whole size on day one.")
    base_sku, peak_sku = _prev_size(need_now), _next_size(need_end)
    burst_cu = max(0, peak_sku["cu"] - base_sku["cu"])
    burst_annual = _discount(burst_cu * PAYG_PER_CU_HOUR * HOURS_PER_MONTH, pricing) * 12 * burst
    hybrid_cap = _discount(base_sku["reserved"], pricing) * 12 + burst_annual
    note = (f"Reserve the stable {base_sku['sku']} baseline; run the extra {burst_cu} CU on pay-as-you-go for about {round(burst * 100)}% of hours."
            + (" Viewers need Pro because the always-on size is below F64." if base_sku["cu"] < FREE_VIEWER_CU else ""))
    hybrid = scenario("hybrid", f"Reserve {base_sku['sku']} and burst to {peak_sku['sku']}", peak_sku, note,
                      annualCapacityUsd=hybrid_cap, reservedBaseline=base_sku["sku"], burstCu=burst_cu, licensingCu=base_sku["cu"])
    scenarios = [like, right, grow, hybrid]

    below = _prev_size(FREE_VIEWER_CU - 1)
    if need_now <= below["cu"]:
        scenarios.append(scenario("below-f64", f"Below F64 with Pro for viewers ({below['sku']})", below,
                                  "Viable because measured demand fits. Every viewer then needs a Pro licence."))

    f64_year = _discount(_by_sku("F64")["reserved"], pricing) * 12
    sub_year = _discount(below["reserved"], pricing) * 12
    break_even = max(0, math.ceil((f64_year - sub_year) / (pro * 12))) + int(pro_held)
    best = min(scenarios, key=lambda s: s["annualTotalUsd"])

    findings, warnings = [], []
    if peak < 0.45 and equiv >= 64:
        findings.append({"level": "save", "text": f"Measured peak is only {round(peak * 100)}% of {sku}. Like-for-like would buy capacity you do not use; the right-sized option is {right['fSku']}."})
    if peak > 0.9:
        warnings.append(f"Measured peak is {round(peak * 100)}% of {sku}: the current capacity is already stretched. Do not downsize.")
    if viewers + creators > 0 and pro_held >= viewers + creators:
        findings.append({"level": "info", "text": "Pro licences are already held for everyone, so the free-viewer benefit of F64 is worth little. Decide on compute need alone."})
    if equiv >= 64 and 0 < viewers < 120:
        warnings.append("Few viewers for an F64 or larger capacity: confirm it is justified by compute, not by viewer licensing.")
    if creators_need > 0:
        warnings.append(f"{int(creators_need)} creators lack Pro. Authors need Pro under Premium and on F64 and above.")
    if g > 0.35:
        warnings.append(f"{round(g * 100)}% a year growth is aggressive. Reserve the baseline only and re-size at the first anniversary.")

    return {"premiumSku": sku, "equivalentFSku": like["fSku"], "requiredCuNow": round(need_now),
            "requiredCuEndOfTerm": round(need_end), "targetUtilisation": TARGET_UTILISATION,
            "currentAnnualUsd": round(current),
            "before": {"capacityUsd": round(current), "proUsd": round(before_pro), "proCount": int(creators_need), "totalUsd": round(before_total)},
            "scenarios": scenarios, "cheapestScenario": best["id"], "f64BreakEvenViewers": break_even,
            "proUnitUsd": pro, "findings": findings, "warnings": warnings,
            "caveat": "Modelled from the published Azure Fabric schedule and the inputs supplied, not a quote. Confirm with the Fabric Capacity Metrics app and your Microsoft agreement before reserving."}


def estimate_migration(workspaces=0, large_models=0, gateways=0, cross_region=0, fabric_items=0, overlap_days=None, tableau_workbooks=0, tableau_extracts=0, tableau_days=None):
    """Planning heuristic for migration effort; the weights are returned so they can be audited.

    Large-format models survive a same-region reassignment untouched (Microsoft FAQ), so they only add effort when some
    workspaces change region and the models have to be backed up and recreated.

    `tableau_days` is the assessed Tableau effort (working days with the stated team). Tableau content is built on Fabric after the capacity exists, so it is
    reported beside the Power BI days and does not move the Premium end deadline; the per-workbook weights are used only when there is no assessment.
    """
    w = MIGRATION_WEIGHTS
    rebuilt = _num(large_models) if _num(cross_region) > 0 else 0
    per_tableau = 0 if tableau_days is not None else _num(tableau_workbooks) * w["perTableauWorkbook"] + _num(tableau_extracts) * w["perTableauExtract"]
    days = round(w["base"] + _num(workspaces) * w["perWorkspace"] + rebuilt * w["perLargeModel"]
                 + _num(gateways) * w["perGatewayDependency"] + _num(cross_region) * w["perCrossRegion"]
                 + _num(fabric_items) * w["perFabricItemWorkspace"] + per_tableau)
    od = _num(overlap_days, None) if overlap_days not in (None, "") else None
    risk = "unknown" if od is None else "high" if days > od else "medium" if days > od * 0.7 else "low"
    out = {"estimatedDays": days, "overlapDays": od, "risk": risk, "weights": w}
    if tableau_days is not None:
        out["tableauDays"] = round(_num(tableau_days))
    return out


GRACE_DAYS, REJECT_FROM_DAY = 30, 91  # after a P SKU ends: full access, then throttled, then every operation rejected (Microsoft FAQ)
FINISH_BUFFER_DAYS = 14


def deadline(end_date, f_payg_monthly, migration_days, today=None, overlap_included=False):
    """What the Premium end date means: days left, when access degrades, the latest safe day to buy the F SKU and the cost of overlap.

    The P SKU cannot be renewed at the end of its agreement term. Until then it is already paid for, so every day an F SKU runs
    before that date is paid twice; every day after it without Fabric costs access instead (30 days grace, then throttled, then
    rejected from day 91). Overlap is costed at pay-as-you-go, as Microsoft advises buying pay-as-you-go first and reserving later.
    That the P SKU is not refunded if cancelled early is an assumption to confirm against the agreement.

    With `overlap_included` (an agreement under which the F SKU runs alongside the P SKU at no extra charge until the end date),
    early overlap costs nothing, and missing the date means both are billed from the next day until the move is complete.
    """
    try:
        end = date.fromisoformat(str(end_date or "")[:10])
    except ValueError:
        return None
    today = today or date.today()
    work = max(0, _num(migration_days))
    calendar_days = math.ceil(work * 7 / 5)
    latest_buy = end - timedelta(days=calendar_days + FINISH_BUFFER_DAYS)
    left = (end - today).days
    per_day = _num(f_payg_monthly) * 12 / 365
    overlap_now = max(0, left)
    overlap_latest = max(0, (end - max(latest_buy, today)).days)
    slack = (latest_buy - today).days
    status = "passed" if left < 0 else "late" if slack < 0 else "tight" if slack < 30 else "ok"
    if overlap_included:
        per_month = round(per_day * 365 / 12)
        return {"endDate": end.isoformat(), "daysLeft": left, "doubleFrom": (end + timedelta(days=1)).isoformat(), "overlapIncluded": True,
                "migrationCalendarDays": calendar_days, "latestBuyDate": latest_buy.isoformat(), "slackDays": slack, "status": status,
                "overlapPerMonthUsd": 0, "buyNowExtraUsd": 0, "buyLatestExtraUsd": 0, "lateMonthlyUsd": per_month,
                "late1Usd": per_month, "late3Usd": per_month * 3}
    return {"endDate": end.isoformat(), "daysLeft": left, "graceEnds": (end + timedelta(days=GRACE_DAYS)).isoformat(),
            "rejectedFrom": (end + timedelta(days=REJECT_FROM_DAY - 1)).isoformat(), "migrationCalendarDays": calendar_days,
            "latestBuyDate": latest_buy.isoformat(), "slackDays": slack, "status": status,
            "overlapPerMonthUsd": round(per_day * 365 / 12), "buyNowOverlapDays": overlap_now, "buyNowExtraUsd": round(per_day * overlap_now),
            "buyLatestOverlapDays": overlap_latest, "buyLatestExtraUsd": round(per_day * overlap_latest)}


# ---- measured utilisation from an uploaded Capacity Metrics export

UTIL_COLUMNS = ("cu_utilization", "utilization_percent", "utilization", "utilisation", "cu_percent", "cu_pct", "cu")
CAP_COLUMNS = ("capacity_name", "capacity", "capacity_id")


def _key(name):
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")


def _pick(columns, names):
    keys = [_key(c) for c in columns]
    for n in names:
        if n in keys:
            return keys.index(n)
    return None


def _stats(values, as_ratio):
    s = sorted(v * 100 if as_ratio else v for v in values)
    q = lambda p: s[min(len(s) - 1, int(p * (len(s) - 1)))]
    return {"samples": len(s), "avg": round(sum(s) / len(s), 1), "p50": round(q(0.5), 1), "p95": round(q(0.95), 1),
            "p99": round(q(0.99), 1), "peak": round(s[-1], 1), "overThreshold": round(sum(1 for v in s if v > 100) / len(s), 3)}


def utilisation(tables):
    """Per-capacity utilisation stats from every uploaded sheet that has a utilisation column.

    Values of 1.5 or less are read as ratios (0 to 1), anything larger as percentages.
    """
    out = []
    for t in tables:
        iu = _pick(t.columns, UTIL_COLUMNS)
        if iu is None:
            continue
        ic = _pick(t.columns, CAP_COLUMNS)
        per, allv = {}, []
        for r in t.rows:
            v = _num(r[iu] if iu < len(r) else None, None)
            if v is None or v < 0:
                continue
            allv.append(v)
            per.setdefault(str(r[ic]).strip() if ic is not None and ic < len(r) and str(r[ic]).strip() else "(all)", []).append(v)
        if not allv:
            continue
        ratio = max(allv) <= 1.5
        for name, vals in per.items():
            out.append({"capacity": name, "source": f"{t.ds_name} / {t.sheet_name}", **_stats(vals, ratio)})
    return sorted(out, key=lambda x: -x["peak"])


# Power BI activities that mean someone builds content (the same set as scripts/Export-PowerBIFabricData.ps1) and views it.
CREATE_OPS = {"CreateReport", "EditReport", "CreateDataset", "PostImport", "CreateDashboard", "CreateDataflow", "UpdateReportContent"}
VIEW_OPS = {"ViewReport", "ViewDashboard"}
# Licence part numbers that include Power BI Pro (standalone Pro, Premium Per User, or a suite with Pro). Unverified against
# every SKU in the tenant: a suite missing from this list makes its holders look as if they lack Pro.
PRO_CAPABLE = re.compile(r"^(POWER_BI_PRO.*|PBI_PREMIUM_PER_USER.*|SPE_E5.*|ENTERPRISEPREMIUM.*|Microsoft_365_E5.*no_Teams.*|M365_E5_SUITE_COMPONENTS)$")


def people(detail, directory):
    """Who views and who builds Power BI content, from the activity feed, and who already holds a Pro-capable licence.

    `detail` is hub data `_pbi_detail` ({upn: {"powerbi": {"ops": {...}}}}), `directory` is `_directory` ({id: {upn, skus}}).
    Someone who builds is counted as a creator only, so viewers and creators never overlap. Returns None without activity data.
    """
    if not detail:
        return None
    skus = {str(u.get("upn") or "").lower(): u.get("skus") or [] for u in (directory or {}).values()}
    viewers = creators = viewers_pro = creators_pro = 0
    for upn, groups in detail.items():
        ops = ((groups or {}).get("powerbi") or {}).get("ops") or {}
        builds = any(o in CREATE_OPS for o in ops)
        views = any(o in VIEW_OPS for o in ops)
        if not (builds or views):
            continue
        pro = any(PRO_CAPABLE.match(str(s)) for s in skus.get(upn.lower(), []))
        if builds:
            creators += 1
            creators_pro += pro
        else:
            viewers += 1
            viewers_pro += pro
    return {"viewers": viewers, "creators": creators, "viewersWithPro": viewers_pro, "creatorsWithPro": creators_pro,
            "proHeld": viewers_pro + creators_pro, "licencesKnown": bool(directory)}


def active_names(detail):
    """Lower-case addresses of everyone who viewed or built Power BI content, from hub data `_pbi_detail`."""
    return {str(u).lower() for u, g in (detail or {}).items() if any(o in CREATE_OPS or o in VIEW_OPS for o in (((g or {}).get("powerbi") or {}).get("ops") or {}))}


# ---- storage: what is known (an uploaded export), what is estimated (item counts), and what F64 can hold

# Column names that state a size in a known unit, with the factor to GB. A bare "size" is never guessed at: its unit is unknown.
SIZE_COLUMNS = (("storage_gb", 1), ("size_gb", 1), ("dataset_size_gb", 1), ("model_size_gb", 1), ("semantic_model_size_gb", 1), ("workspace_storage_gb", 1),
                ("storage_mb", 1 / 1024), ("size_mb", 1 / 1024), ("dataset_size_mb", 1 / 1024), ("model_size_mb", 1 / 1024),
                ("storage_bytes", 1 / 1024 ** 3), ("size_bytes", 1 / 1024 ** 3), ("dataset_size_bytes", 1 / 1024 ** 3), ("model_size_bytes", 1 / 1024 ** 3))


def storage(tables):
    """Per-capacity storage from every uploaded sheet with a size column in a stated unit (GB, MB or bytes): total, number of rows and the largest row."""
    out = []
    for t in tables:
        hit = next(((_pick(t.columns, (name,)), f) for name, f in SIZE_COLUMNS if _pick(t.columns, (name,)) is not None), None)
        if not hit:
            continue
        i, factor = hit
        ic = _pick(t.columns, CAP_COLUMNS)
        per = {}
        for r in t.rows:
            v = _num(r[i] if i < len(r) else None, None)
            if v is None or v < 0:
                continue
            k = str(r[ic]).strip() if ic is not None and ic < len(r) and str(r[ic]).strip() else "(all)"
            e = per.setdefault(k, {"items": 0, "totalGb": 0.0, "largestGb": 0.0})
            e["items"] += 1
            e["totalGb"] += v * factor
            e["largestGb"] = max(e["largestGb"], v * factor)
        for k, e in per.items():
            out.append({"capacity": k, "items": e["items"], "totalGb": round(e["totalGb"], 2), "largestGb": round(e["largestGb"], 2), "source": f"{t.ds_name} / {t.sheet_name}"})
    return sorted(out, key=lambda x: -x["totalGb"])


def storage_plan(estate, capacities, known, fabric_cfg=None, tableau=None):
    """Storage per Power BI capacity (known where an export covers it, else estimated from model counts) and what F64 would have to hold.

    The estimate is counts times an assumption, never a measurement: `fabric.assumedModelGb` and `fabric.assumedLargeModelGb` in the config change it.
    OneLake is billed per GB stored; the per-model memory limit is Microsoft's published figure for the SKU.
    """
    cfg = fabric_cfg or {}
    avg = _num(cfg.get("assumedModelGb"), ASSUMED_MODEL_GB) or ASSUMED_MODEL_GB
    big = _num(cfg.get("assumedLargeModelGb"), ASSUMED_LARGE_MODEL_GB) or ASSUMED_LARGE_MODEL_GB
    caps = {str(c.get("id")): c for c in capacities or [] if c.get("id")}
    known_by = {k["capacity"].lower(): k for k in known or []}
    tenant_wide = known_by.get("(all)")
    rows = []
    for e in estate or []:
        cap = caps.get(str(e.get("capacityId"))) or {}
        sku = str(e.get("sku") or cap.get("sku") or "").upper()
        f_eq = f"F{P_SKUS[sku]['f']}" if sku in P_SKUS else (sku if _kind(sku) == "fabric" else None)
        large = int(e.get("largeModels") or 0)
        est = max(0, int(e.get("models") or 0) - large) * avg + large * big
        k = known_by.get(str(e.get("name") or "").lower())
        gb = k["totalGb"] if k else est
        limit = SKU_MEMORY_GB.get(f_eq or "")
        rows.append({"capacity": e.get("name") or "(none)", "sku": sku or None, "fEquivalent": f_eq, "region": e.get("region"), "workspaces": e.get("workspaces", 0), "models": e.get("models", 0), "largeModels": large,
                     "knownGb": k["totalGb"] if k else None, "estimatedGb": round(est, 1), "gb": round(gb, 1), "basis": "measured" if k else "estimated",
                     "largestKnownGb": k["largestGb"] if k else None, "memoryLimitGb": limit,
                     "overLimit": bool(k and limit and k["largestGb"] * REFRESH_MEMORY_FACTOR > limit)})
    premium = [r for r in rows if r["fEquivalent"] and r["sku"] in P_SKUS]
    est_total = sum(r["gb"] for r in premium)
    measured_total = sum(r["knownGb"] for r in premium if r["knownGb"] is not None)
    largest_known = max([r["largestKnownGb"] for r in rows if r["largestKnownGb"] is not None] + [k["largestGb"] for k in (known or [])], default=None)
    tab_gb = round(((tableau or {}).get("workbooks") or {}).get("activeSizeMb", 0) / 1024, 1) if tableau else None
    f64 = SKU_MEMORY_GB["F64"]
    stated = _num(cfg.get("onelakeGb"), None) if cfg.get("onelakeGb") not in (None, "") else None
    total = round(est_total, 1)
    return {"rows": rows, "assumptions": {"modelGb": avg, "largeModelGb": big},
            "powerBiGb": total, "measuredGb": round(measured_total, 1), "estimatedGb": round(est_total - measured_total, 1), "tenantWideKnownGb": tenant_wide["totalGb"] if tenant_wide else None,
            "statedGb": stated, "tableauGb": tab_gb, "totalGb": round((stated if stated is not None else total) + (tab_gb or 0), 1),
            "basis": "stated" if stated is not None else ("measured" if premium and all(r["basis"] == "measured" for r in premium) else "mixed" if measured_total else "estimated"),
            "f64": {"memoryGb": f64, "refreshSafeModelGb": f64 / REFRESH_MEMORY_FACTOR, "largeFormatModels": sum(r["largeModels"] for r in premium), "largestKnownGb": largest_known,
                    "onelakeUsdPerGbMonth": ONELAKE_HOT_PER_GB, "annualUsd": round(((stated if stated is not None else total) + (tab_gb or 0)) * ONELAKE_HOT_PER_GB * 12)}}


def tableau_addition(tab, tab_names, pbi_names, fabric_cfg=None, inv=None, end_date=None, today=None):
    """What moving Tableau adds to the plan: people who are not already Power BI users, the extract and workbook volume, and migration effort. None without Tableau data.

    Roles map as: Creator and users who can publish -> Power BI creators (Pro); Explorer and Viewer -> viewers. A person whose Tableau name is an address that also
    appears in Power BI activity is not counted twice; with no address-like names the overlap is unknown and everyone is counted. The size of a Tableau workbook is
    taken as the size its data would occupy in Fabric: an assumption, since extracts compress differently.

    `inv` is the figures from an imported Tableau data source export (ppm_tableauinv.for_planner). It replaces the per-workbook estimate with the assessed effort and, when
    the Tableau server is not connected, supplies the people who own content (as creators) while viewers, storage and use stay unknown. `end_date` (the Premium end) turns
    the effort into the team needed to finish by then.
    """
    if not tab and not inv:
        return None
    w = MIGRATION_WEIGHTS
    if tab:
        act = (tab.get("users") or {}).get("active") or {}
        creators, viewers = act.get("creators", 0) + act.get("publishers", 0), act.get("viewers", 0)
        overlap = None
        if tab_names and any("@" in n for n in tab_names):
            oc = sum(1 for n, g in tab_names.items() if n in (pbi_names or set()) and g in ("creators", "publishers"))
            ov = sum(1 for n, g in tab_names.items() if n in (pbi_names or set()) and g == "viewers")
            overlap = {"creators": oc, "viewers": ov}
        wb, ds = tab.get("workbooks") or {}, tab.get("datasources") or {}
        days = round(wb.get("active", 0) * w["perTableauWorkbook"] + ds.get("withExtracts", 0) * w["perTableauExtract"])
        out = {"creators": creators, "viewers": viewers, "overlap": overlap, "extraCreators": creators - (overlap["creators"] if overlap else 0), "extraViewers": viewers - (overlap["viewers"] if overlap else 0),
               "workbooks": wb.get("active", 0), "workbooksTotal": wb.get("total", 0), "extracts": ds.get("withExtracts", 0), "storageGb": round(wb.get("activeSizeMb", 0) / 1024, 1),
               "migrationDays": days, "inactiveDays": (tab.get("users") or {}).get("inactiveDays"), "weights": {"perWorkbook": w["perTableauWorkbook"], "perExtract": w["perTableauExtract"]}, "live": True}
    else:
        out = {"creators": inv["owners"], "viewers": 0, "overlap": None, "extraCreators": inv["owners"], "extraViewers": 0, "workbooks": 0, "workbooksTotal": 0, "extracts": 0, "storageGb": 0.0,
               "migrationDays": 0, "inactiveDays": None, "weights": {"perWorkbook": w["perTableauWorkbook"], "perExtract": w["perTableauExtract"]}, "live": False}
    out["basis"] = "live"
    if inv:
        out.update(workbooks=inv["workbooks"], workbooksTotal=inv["workbooksTotal"], extracts=inv["sources"], migrationDays=inv["elapsedDays"], basis="inventory", inventory=dict(inv))
        try:
            end = date.fromisoformat(str((end_date or ""))[:10])
            left = max(1.0, ((end - (today or date.today())).days) * 5 / 7)
            out["finishBy"] = {"date": end.isoformat(), "workingDays": round(left), "team": math.ceil(inv["personDays"] / left)}
        except ValueError:
            pass
    return out


def _kind(sku):
    s = str(sku or "").upper()
    if re.fullmatch(r"P[1-5]", s):
        return "premium"
    if re.fullmatch(r"F\d+", s):
        return "fabric"
    return "other"


def overview(powerbi, tables, pricing=None, pbi_people=None, activity_days=None, premium_end=None, tableau=None, tableau_names=None, pbi_names=None, fabric_cfg=None, tableau_inv=None):
    """Live capacities, measured utilisation where an export covers them, storage, Tableau, and the planning defaults."""
    powerbi = powerbi or {}
    util = utilisation(tables)
    known = storage(tables)
    by_name = {u["capacity"].lower(): u for u in util}
    caps = []
    for c in powerbi.get("capacities") or []:
        k = _kind(c.get("sku"))
        sku = str(c.get("sku") or "").upper()
        caps.append({**c, "kind": k, "fEquivalent": f"F{P_SKUS[sku]['f']}" if k == "premium" else None,
                     "measured": by_name.get(str(c.get("name") or "").lower())})
    only_one = len(util) == 1 and util[0]["capacity"] == "(all)"
    return {"capacities": caps, "workspaces": powerbi.get("workspaces"), "haveLive": bool(powerbi),
            "workspacesByType": powerbi.get("workspacesByType") or {}, "estate": powerbi.get("estate"),
            "people": pbi_people, "activityDays": activity_days, "premiumEnd": premium_end,
            "utilisation": util, "singleSeries": only_one,
            "storage": storage_plan(powerbi.get("estate"), powerbi.get("capacities"), known, fabric_cfg, tableau), "storageExports": known,
            "tableau": tableau, "tableauAddition": tableau_addition(tableau, tableau_names, pbi_names, fabric_cfg, tableau_inv, (premium_end or {}).get("date")),
            "skus": F_SKUS, "premiumSkus": P_SKUS, "proUnitUsd": pro_price(pricing),
            "discountPct": _num((pricing or {}).get("fabricDiscountPct"), 0),
            "freeViewerCu": FREE_VIEWER_CU, "targetUtilisation": TARGET_UTILISATION}
