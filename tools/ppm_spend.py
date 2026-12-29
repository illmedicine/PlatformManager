"""Spend and capacity: what Power Platform and Copilot pay-as-you-go cost in Azure, and how much Dataverse storage each environment uses.

Pure functions over what the costmgmt and capacity collectors read: nothing here calls Microsoft.
Cost Management reports only what is billed to an Azure subscription (pay-as-you-go plans). Prepaid licences and prepaid
Copilot Credits are not in it, and Microsoft does not report Microsoft 365 Copilot tokens at all.
"""
import re

DEFAULT_MATCH = r"Power Platform|Power Apps|Power Automate|Power Pages|Dataverse|Copilot|Power BI|Fabric"
COPILOT_METER = re.compile(r"copilot studio|copilot credit|microsoft copilot", re.I)
CREDIT_USD = 0.01  # Copilot Studio pay-as-you-go, per Copilot Credit: Microsoft's published rate, override with pricing.copilotCreditUsd
COST_COLS = ("PreTaxCost", "Cost", "CostUSD", "totalCost")
MONTH_COLS = ("BillingMonth", "UsageDate", "Month")
MAX_LINES = 100
CAPACITY_TYPES = {"database": "database", "file": "file", "log": "log"}


def parse_query(result):
    """Rows of a Cost Management query result as dicts keyed by column name."""
    props = (result or {}).get("properties") or {}
    cols = [str(c.get("name")) for c in props.get("columns") or [] if isinstance(c, dict)]
    return [dict(zip(cols, r)) for r in props.get("rows") or [] if isinstance(r, list)]


def _month(v):
    """'2026-10' from a BillingMonth string ('2026-10-01T00:00:00') or a UsageDate number (20261001)."""
    s = str(v or "")
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}"
    return s[:7] if re.match(r"\d{4}-\d{2}", s) else ""


def _first(row, names):
    return next((row[n] for n in names if n in row), None)


def summarize(rows, match=DEFAULT_MATCH, credit_usd=CREDIT_USD):
    """Totals, the lines that belong to Power Platform and Copilot, and the Copilot Studio credits those lines imply.

    rows: dicts with a cost column, ServiceName, MeterCategory, an optional month column and Currency.
    credits are cost divided by the per-credit rate, so they are a derived figure, not one Microsoft reports.
    """
    try:
        rx = re.compile(match or DEFAULT_MATCH, re.I)
    except re.error:
        rx = re.compile(DEFAULT_MATCH, re.I)
    total, lines, months, currency = 0.0, {}, {}, ""
    studio = {"cost": 0.0, "months": {}}
    for r in rows:
        cost = _first(r, COST_COLS)
        if not isinstance(cost, (int, float)):
            continue
        service, category = str(r.get("ServiceName") or ""), str(r.get("MeterCategory") or "")
        month, currency = _month(_first(r, MONTH_COLS)), currency or str(r.get("Currency") or "")
        total += cost
        if not rx.search(f"{service} {category}"):
            continue
        ln = lines.setdefault((service, category), {"service": service, "category": category, "cost": 0.0, "byMonth": {}})
        ln["cost"] += cost
        if month:
            ln["byMonth"][month] = ln["byMonth"].get(month, 0.0) + cost
            months[month] = months.get(month, 0.0) + cost
        if COPILOT_METER.search(f"{service} {category}"):
            studio["cost"] += cost
            if month:
                studio["months"][month] = studio["months"].get(month, 0.0) + cost
    ordered = sorted(lines.values(), key=lambda x: -x["cost"])
    for ln in ordered:
        ln["cost"] = round(ln["cost"], 2)
        ln["byMonth"] = {k: round(v, 2) for k, v in sorted(ln["byMonth"].items())}
    credits = lambda c: round(c / credit_usd) if credit_usd else None
    return {"currency": currency or "USD", "total": round(total, 2), "matched": round(sum(x["cost"] for x in ordered), 2), "lines": ordered[:MAX_LINES],
            "byMonth": [{"month": k, "cost": round(v, 2)} for k, v in sorted(months.items())],
            "copilotStudio": {"cost": round(studio["cost"], 2), "credits": credits(studio["cost"]), "creditUsd": credit_usd,
                              "byMonth": [{"month": k, "cost": round(v, 2), "credits": credits(v)} for k, v in sorted(studio["months"].items())]}}


def _gb(value, unit):
    """GB from a capacity figure; Microsoft reports it in MB unless the unit says otherwise."""
    if not isinstance(value, (int, float)):
        return None
    u = str(unit or "MB").upper()
    per_gb = {"GB": 1, "MB": 1024, "KB": 1024 ** 2, "B": 1024 ** 3, "BYTES": 1024 ** 3}.get(u, 1024)
    return round(value / per_gb, 3)


def capacity_of(env):
    """{database, file, log} GB actually used by one environment, from its properties.capacity list; empty when none was returned."""
    out = {}
    for c in ((env.get("properties") or {}).get("capacity") or []):
        key = CAPACITY_TYPES.get(str(c.get("capacityType") or "").lower()) if isinstance(c, dict) else None
        gb = _gb(c.get("actualConsumption"), c.get("capacityUnit")) if key else None
        if gb is not None:
            out[key] = round(out.get(key, 0) + gb, 3)
    return out


def capacity_rows(envs):
    """One row per environment with its Dataverse database, file and log use, largest first."""
    rows = []
    for e in envs:
        p = e.get("properties") or {}
        cap = capacity_of(e)
        rows.append({"id": e.get("name"), "name": p.get("displayName") or e.get("name"), "type": p.get("environmentSku") or "",
                     "database": cap.get("database"), "file": cap.get("file"), "log": cap.get("log"), "reported": bool(cap),
                     "total": round(sum(cap.values()), 3)})
    rows.sort(key=lambda r: -r["total"])
    return rows


def tenant_capacity(raw):
    """What the tenant is entitled to against what it uses, per storage type (GB), from the Power Platform licensing tenantCapacity response.

    Entitlement is split into the base, per-licence (incremental) and purchased add-on parts, with the licences that contribute most.
    Used is Microsoft's actual consumption; rated is what counts against the entitlement (each environment counts for at least 1 GB of database).
    """
    if not isinstance(raw, dict):
        return None
    by = {c.get("capacityType"): c for c in raw.get("tenantCapacities") or [] if isinstance(c, dict)}
    types = []
    for key in ("Database", "File", "Log"):
        c = by.get(key)
        if not c:
            continue
        unit, cons = c.get("capacityUnits"), c.get("consumption") or {}
        total, used, rated = _gb(c.get("totalCapacity"), unit), _gb(cons.get("actual"), unit), _gb(cons.get("rated"), unit)
        parts, licences, renews = {}, {}, []
        for e in c.get("capacityEntitlements") or []:
            sub = next((k for k in ("Base", "Incremental", "AddOn") if str(e.get("capacitySubType") or "").endswith(k)), None)
            gb = _gb(e.get("totalCapacity"), unit) or 0
            if sub and gb:
                parts[sub.lower()] = round(parts.get(sub.lower(), 0) + gb, 2)
            if gb and str(e.get("maxNextLifecycleDate") or "")[:4] < "9000":
                renews.append(str(e.get("maxNextLifecycleDate"))[:10])
            for lic in e.get("licenses") or []:
                name = lic.get("displayName") or lic.get("entitlementCode") or "Other"
                row = licences.setdefault(name, {"name": name, "gb": 0.0, "users": 0})
                row["gb"] += _gb(lic.get("totalCapacity"), unit) or 0
                row["users"] = max(row["users"], int((lic.get("paid") or {}).get("enabled") or 0))
        top = sorted(licences.values(), key=lambda x: -x["gb"])[:8]
        types.append({"type": key.lower(), "entitled": total, "used": used, "rated": rated, "usedPct": round(used / total * 100, 1) if total and used is not None else None,
                      "free": round(total - used, 2) if total is not None and used is not None else None, "status": c.get("status"), "parts": parts,
                      "licences": [{**x, "gb": round(x["gb"], 2)} for x in top], "updated": str(cons.get("actualUpdatedOn") or "")[:10], "renews": max(renews) if renews else None})
    summary = raw.get("capacitySummary") or {}
    return {"model": raw.get("licenseModelType"), "status": summary.get("status"), "message": summary.get("statusMessage"), "types": types} if types else None


def capacity_totals(rows):
    """Tenant totals by storage type over the environments that reported, and how many did."""
    got = [r for r in rows if r["reported"]]
    return {"environments": len(rows), "reported": len(got), **{k: round(sum(r[k] or 0 for r in got), 2) for k in ("database", "file", "log")}}
