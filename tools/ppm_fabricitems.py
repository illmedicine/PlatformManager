"""Fabric capacities and what runs on them, from the Fabric admin API (items per capacity) and the Power BI capacity list.

Pure functions over what the powerbi collector read; nothing here calls Microsoft.
A Fabric trial capacity is not an Azure resource: it has no subscription, resource group or bill, so it can only be seen here and in the Fabric admin portal.
Item creators are deliberately not kept.
"""
import re

# Items that belong to Power BI itself; everything else on a capacity is counted as a Fabric item and listed by name.
POWER_BI_TYPES = {"Report", "SemanticModel", "Dataset", "Dashboard", "PaginatedReport", "Dataflow", "Scorecard", "Datamart", "App", "Exploration"}
ROWS_KEEP = 1500
P_UNITS = {1: 64, 2: 128, 3: 256, 4: 512, 5: 1024}  # a Premium P SKU holds the capacity units of the Fabric F SKU of the same size


def kind_of(sku):
    s = str(sku or "").upper()
    if s.startswith("FT"):
        return "trial"
    if s.startswith("F"):
        return "fabric"
    if s.startswith("PP"):
        return "ppu"
    if s.startswith("P") or s.startswith("EM") or s.startswith("A"):
        return "premium"
    return "other"


def units_of(sku):
    """Capacity units of an F or trial SKU (F64, FTL64) or a P SKU (P1 = 64); None for anything else."""
    s = str(sku or "").upper()
    m = re.search(r"(\d+)$", s)
    if not m:
        return None
    n = int(m.group(1))
    if kind_of(s) in ("fabric", "trial"):
        return n
    return P_UNITS.get(n) if kind_of(s) == "premium" and s.startswith("P") else None


def item_row(raw, names):
    """A kept Fabric item: type, name, workspace name and last update. Who created it is dropped."""
    wid = str(raw.get("workspaceId") or "").lower()
    return {"type": str(raw.get("type") or "")[:60], "name": str(raw.get("name") or "")[:160], "workspace": names.get(wid) or wid[:8], "updated": str(raw.get("lastUpdatedDate") or "")[:10]}


class CapacityItems:
    """Counts one capacity's items page by page, keeping only the Fabric ones as rows."""

    def __init__(self):
        self.by_type, self.by_ws, self.rows, self.fabric, self.power_bi = {}, {}, [], 0, 0
        self.pending = []

    def add(self, items):
        for it in items:
            t = str(it.get("type") or "?")
            wid = str(it.get("workspaceId") or "").lower()
            self.by_type[t] = self.by_type.get(t, 0) + 1
            ws = self.by_ws.setdefault(wid, {"fabric": 0, "powerBI": 0})
            if t in POWER_BI_TYPES:
                self.power_bi += 1
                ws["powerBI"] += 1
            else:
                self.fabric += 1
                ws["fabric"] += 1
                self.pending.append(it)


def build(caps, per_cap, ws_names, truncated=()):
    """caps: [{id, name, sku, state, region}]; per_cap: {capacity id lower: CapacityItems or None when it could not be read}; ws_names: {workspace id lower: name}."""
    out = []
    for c in caps:
        cid = str(c.get("id") or "").lower()
        ci = per_cap.get(cid)
        sku = c.get("sku")
        row = {"id": cid, "name": c.get("name") or "", "sku": sku, "kind": kind_of(sku), "units": units_of(sku), "state": c.get("state") or "", "region": c.get("region") or "",
               "read": ci is not None, "items": None, "fabricItems": None, "powerBiItems": None, "byType": [], "workspaces": [], "rows": [], "truncated": cid in truncated}
        if ci is not None:
            rows = [item_row(x, ws_names) for x in ci.pending]
            rows.sort(key=lambda r: (r["workspace"].lower(), r["type"], r["name"].lower()))
            ws = [{"id": w, "name": ws_names.get(w) or w[:8], "fabricItems": v["fabric"], "powerBiItems": v["powerBI"]} for w, v in ci.by_ws.items() if w]
            ws.sort(key=lambda w: (-w["fabricItems"], -w["powerBiItems"], w["name"].lower()))
            row.update(items=ci.fabric + ci.power_bi, fabricItems=ci.fabric, powerBiItems=ci.power_bi,
                       byType=[{"type": k, "count": v, "fabric": k not in POWER_BI_TYPES} for k, v in sorted(ci.by_type.items(), key=lambda x: -x[1])],
                       workspaces=ws[:200], workspaceCount=len(ws), rows=rows[:ROWS_KEEP], rowsCapped=len(rows) > ROWS_KEEP)
        out.append(row)
    order = {"trial": 0, "fabric": 1, "premium": 2, "ppu": 3, "other": 4}
    out.sort(key=lambda r: (order.get(r["kind"], 5), -(r["fabricItems"] or 0), r["name"].lower()))
    return out
