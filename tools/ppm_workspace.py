"""Workspace profile and rate card figures read from what the system already holds.

The licence spend comes from the newest uploaded renewal spend workbook: its "By license" sheet when it has one,
otherwise the licence and annual cost columns of its decision rows. Pure functions; a missing source is reported, never guessed.
"""
import re

GOV_RE = re.compile(r"gcc|\bdod\b", re.I)


def _cols(sheet):
    return {str(c).strip().lower(): i for i, c in enumerate(sheet["columns"])}


def _num(v):
    try:
        return float(str(v).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


def _summary_rows(sheet):
    c = _cols(sheet)
    lic = next((c[k] for k in ("license", "licence") if k in c), None)
    if lic is None or "records" not in c or "annual cost" not in c:
        return None
    out = []
    for r in sheet["rows"]:
        name = str(r[lic]).strip() if lic < len(r) else ""
        recs, annual = _num(r[c["records"]]), _num(r[c["annual cost"]])
        if name and not name.lower().startswith("total") and recs and recs > 0 and annual is not None:
            out.append((name, int(recs), annual))
    return out or None


def _detail_rows(sheet):
    c = _cols(sheet)
    lic = next((c[k] for k in ("license", "licence") if k in c), None)
    if lic is None or "annual cost" not in c:
        return None
    groups = {}
    for r in sheet["rows"]:
        name = str(r[lic]).strip() if lic < len(r) else ""
        annual = _num(r[c["annual cost"]]) if c["annual cost"] < len(r) else None
        if name and annual is not None:
            n, total = groups.get(name, (0, 0.0))
            groups[name] = (n + 1, total + annual)
    return [(k, n, t) for k, (n, t) in groups.items()] or None


def licence_spend(datasets):
    """Per-licence records, annual cost and price per user per month, from the newest workbook that carries them."""
    for ds in sorted(datasets, key=lambda d: d.get("uploaded", ""), reverse=True):
        rows, sheet_name = None, ""
        for name, s in ds["sheets"].items():
            rows = _summary_rows(s)
            if rows:
                sheet_name = name
                break
        if not rows:
            detail = [(n, s) for n, s in ds["sheets"].items() if s.get("profile") == "renewal-decisions" and _detail_rows(s)]
            if detail:
                sheet_name, s = max(detail, key=lambda x: x[1]["rowCount"])
                rows = _detail_rows(s)
        if not rows:
            continue
        lic = sorted(({"license": n, "gov": bool(GOV_RE.search(n)), "records": k, "annual": round(a, 2),
                       "perUserMonth": round(a / k / 12, 2)} for n, k, a in rows), key=lambda x: -x["annual"])
        return {"dataset": {"id": ds["id"], "name": ds["name"], "uploaded": ds.get("uploaded", "")}, "sheet": sheet_name,
                "annualLicenceSpend": round(sum(x["annual"] for x in lic), 2), "licences": lic}
    return None
