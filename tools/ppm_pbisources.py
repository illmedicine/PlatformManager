"""Data sources behind the Power BI models, for the Fabric migration: what each model reads from, where that lives, and the size an administrator has recorded for it.

Pure functions over what the pbisources collector read (Power BI admin API: a dataset's data sources). Power BI does not know how large a source database or
file share is, so sizes are never inferred here: they are entered or imported by an administrator and shown as "not known" until then.
Connection strings are reduced to a few safe keys; a user name, password, key, token or signature is never kept.
"""
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

DB_TYPES = {"sql": "SQL Server / Azure SQL", "oracle": "Oracle", "db2": "DB2", "teradata": "Teradata", "postgresql": "PostgreSQL", "mysql": "MySQL", "informix": "Informix", "sybase": "Sybase",
            "sap": "SAP", "saphana": "SAP HANA", "sapbw": "SAP BW", "analysisservices": "Analysis Services", "snowflake": "Snowflake", "azuresql": "Azure SQL", "azuresqldw": "Azure Synapse",
            "odbc": "ODBC", "oledb": "OLE DB"}
FILE_TYPES = {"file": "File", "folder": "Folder"}
CLOUD_HOST = re.compile(r"(\.database\.windows\.net|\.windows\.net|\.azure[\w.-]*|\.fabric\.microsoft\.com|\.dynamics\.com|\.sharepoint\.com|\.office\.com|\.microsoft\.com|\.powerbi\.com|\.snowflakecomputing\.com|\.onmicrosoft\.com)$", re.I)
SECRET_PAIR = re.compile(r"(^|[;,&?\s])(pwd|password|passwd|uid|user\s*id|user|key|accountkey|token|sig|secret|sas|access[_ ]?token)\s*=[^;&]*", re.I)
IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
INTERNAL = ("example.com",)
STALE_DAYS = 14


def _clean(v, n=200):
    return SECRET_PAIR.sub("", str(v or "")).strip(" ;,")[:n]


def _host(server):
    """The host part of a server string such as host\\instance,1433 or tcp:host:1433."""
    s = re.sub(r"^(tcp:|np:)", "", str(server or "").strip(), flags=re.I)
    s = re.split(r"[\\,:/]", s, maxsplit=1)[0]
    return s.strip().lower()


def _url(u):
    p = urlsplit(str(u or "").strip())
    return f"{p.scheme}://{p.netloc}{p.path}".rstrip("/")[:200] if p.scheme and p.netloc else _clean(u)


def odbc_parts(cs):
    """The only parts of an ODBC connection string that are kept: DSN, driver, server and database."""
    out = {}
    for piece in str(cs or "").split(";"):
        k, _, v = piece.partition("=")
        k = k.strip().lower()
        if k in ("dsn", "driver", "server", "host", "hostname", "database", "dbq", "dbname") and v.strip():
            out["server" if k in ("host", "hostname") else "database" if k in ("dbq", "dbname") else k] = v.strip().strip("{}")[:120]
    return out


def location(kind, host, internal=INTERNAL):
    """Where a source lives: on-premises, Azure, Microsoft 365 / Dynamics, Power Platform, or elsewhere."""
    h = str(host or "").lower()
    if kind == "extension":
        return "Power Platform" if "dataflow" in h or "dataverse" in h or "powerplatform" in h else "Other"
    if h.startswith("\\\\") or re.match(r"^[a-z]:\\", h):
        return "On-premises"
    if h.endswith("sharepoint.com") or ".sharepoint." in h or h.endswith("dynamics.com") or h.endswith("office.com"):
        return "Microsoft 365 / Dynamics"
    if CLOUD_HOST.search(h):
        return "Azure / cloud"
    if not h:
        return "Unknown"
    bare = h.split("/")[0]
    if "." not in bare or IP_RE.match(bare) or any(bare.endswith(d) for d in internal):
        return "On-premises"
    return "External"


def normalize(raw, internal=INTERNAL):
    """One data source record from the admin API as {key, type, label, server, database, location, gateway}; None when it names nothing."""
    t = str(raw.get("datasourceType") or "").strip()
    cd = raw.get("connectionDetails") or {}
    low = t.lower()
    server = database = ""
    hint = ""
    if low == "odbc":
        p = odbc_parts(cd.get("connectionString"))
        server, database = p.get("server") or p.get("dsn", ""), p.get("database", "")
        hint = " ".join(p.get(k, "") for k in ("driver", "dsn")).lower()
    elif low in FILE_TYPES or low == "file":
        server = _clean(cd.get("path"))
    elif "url" in cd:
        server = _url(cd.get("url"))
    elif low == "extension":
        server = _clean(cd.get("path") or cd.get("kind"))
    else:
        server = _clean(cd.get("server") or cd.get("path") or cd.get("account") or cd.get("kind"))
        database = _clean(cd.get("database"))
    if not t or not (server or database):
        return None
    label = DB_TYPES.get(low) or FILE_TYPES.get(low) or {"sharepointlist": "SharePoint list", "sharepointdoclib": "SharePoint library", "web": "Web", "odata": "OData", "extension": "Connector"}.get(low) or t
    if low == "odbc" and "db2" in hint:
        label = "DB2 (ODBC)"
    key = "|".join([low, server.lower(), database.lower()])
    if low == "extension":
        place = location("extension", server, internal)
    else:
        host = urlsplit(server).netloc if server.startswith("http") else server if (server.startswith("\\\\") or re.match(r"^[a-z]:\\", server, re.I)) else _host(server)
        place = location("", host, internal)
    return {"key": key, "type": t, "label": label, "server": server, "database": database, "location": place, "gateway": bool(raw.get("gatewayId"))}


def retry_seconds(msg):
    m = re.search(r"Retry in (\d+) seconds", str(msg or ""))
    return int(m.group(1)) if m else None


def build(sources, done, datasets, wsmeta, now_iso, throttled_until=None, sizes=None):
    """The collector result.

    sources: {key: normalised source}; done: {dataset id: {"t": time read, "w": workspace id, "k": [source keys], "e": error text}};
    datasets: every dataset in shared workspaces [{"id","w"}]; wsmeta: {workspace id: {"name","capacity"}}.
    """
    agg = {}
    for did, d in done.items():
        for k in d.get("k") or []:
            src = sources.get(k)
            if not src:
                continue
            a = agg.setdefault(k, {**src, "datasets": 0, "workspaces": set(), "capacities": set(), "gatewayDatasets": 0})
            a["datasets"] += 1
            a["workspaces"].add(d.get("w"))
            a["capacities"].add((wsmeta.get(d.get("w")) or {}).get("capacity") or "Shared (Pro)")
            a["gatewayDatasets"] += 1 if src.get("gateway") else 0
    rows = []
    for a in agg.values():
        rows.append({**{k: v for k, v in a.items() if k not in ("workspaces", "capacities")}, "workspaces": len(a["workspaces"]), "capacities": sorted(a["capacities"])})
    rows.sort(key=lambda r: (-r["datasets"], r["label"], r["server"]))
    ids = {d["id"] for d in datasets}
    read = sum(1 for i in ids if i in done)
    errors = sum(1 for i in ids if (done.get(i) or {}).get("e"))
    by_loc, by_type = {}, {}
    for r in rows:
        by_loc[r["location"]] = by_loc.get(r["location"], 0) + 1
        by_type[r["label"]] = by_type.get(r["label"], 0) + 1
    return {"asOf": now_iso, "sources": rows, "progress": {"datasets": len(ids), "read": read, "errors": errors, "throttledUntil": throttled_until},
            "byLocation": [{"location": k, "sources": v} for k, v in sorted(by_loc.items(), key=lambda x: -x[1])],
            "byType": [{"type": k, "sources": v} for k, v in sorted(by_type.items(), key=lambda x: -x[1])],
            "done": done, "known": {k: v for k, v in sources.items()},
            "counts": {"sources": len(rows), "datasetsRead": read, "datasets": len(ids)}}


def unfinished(result, now_ts):
    """True when some datasets are still unread and Power BI's wait (if it asked for one) is over, so the next read can start."""
    p = (result or {}).get("progress") or {}
    if not p or p.get("read", 0) >= p.get("datasets", 0):
        return False
    until = p.get("throttledUntil")
    if not until:
        return True
    try:
        return datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() <= now_ts
    except ValueError:
        return True


def pick_next(datasets, done, limit, now_ts, stale_days=STALE_DAYS):
    """Datasets to read next: never read first (dedicated-capacity ones before shared), then the oldest reads and the ones that failed long ago."""
    def age(d):
        r = done.get(d["id"])
        return -1 if not r else r.get("ts", 0)
    never = [d for d in datasets if d["id"] not in done]
    never.sort(key=lambda d: (d.get("shared", False), d["id"]))
    stale = [d for d in datasets if d["id"] in done and now_ts - done[d["id"]].get("ts", 0) > stale_days * 86400]
    stale.sort(key=age)
    return (never + stale)[:limit]


def join_sizes(view, sizes):
    """The view with the recorded size (GB, note, who, when) beside each source, and how many sources have none."""
    sizes = sizes or {}
    rows = []
    for r in view["sources"]:
        s = sizes.get(r["key"])
        rows.append({**r, "sizeGb": s.get("gb") if s else None, "sizeNote": s.get("note", "") if s else "", "sizeBy": s.get("by", "") if s else "", "sizeAt": s.get("at", "") if s else ""})
    known = [r for r in rows if r["sizeGb"] is not None]
    return {**{k: v for k, v in view.items() if k not in ("done", "known", "sources")}, "sources": rows,
            "totals": {"sources": len(rows), "sized": len(known), "unsized": len(rows) - len(known), "knownGb": round(sum(r["sizeGb"] for r in known), 1),
                       "onPrem": sum(1 for r in rows if r["location"] == "On-premises"), "onPremUnsized": sum(1 for r in rows if r["location"] == "On-premises" and r["sizeGb"] is None)}}


def parse_sizes(rows, sources):
    """Match imported rows (server, database, size in GB) to the sources found. Returns ({key: gb}, [rows that matched nothing])."""
    index = {}
    for s in sources:
        index.setdefault((s["server"].lower(), s["database"].lower()), []).append(s["key"])
        index.setdefault((s["server"].lower(), ""), []).append(s["key"])
    out, missed = {}, []
    for r in rows:
        srv, db = str(r.get("server") or "").strip().lower(), str(r.get("database") or "").strip().lower()
        try:
            gb = float(str(r.get("gb")).replace(",", ""))
        except (TypeError, ValueError):
            missed.append(r)
            continue
        keys = index.get((srv, db)) or (index.get((srv, "")) if not db else None) or []
        if gb < 0 or not keys:
            missed.append(r)
            continue
        for k in keys:
            out[k] = gb
    return out, missed


def capacity_check(powerbi):
    """Each capacity's figures from the planner's estate set beside the same capacity read a second way (the Fabric admin API's item list), so a gap is visible.

    Sizes are never read from any API: the planner estimates them (0.5 GB a model, 10 GB a large-format model) unless an export with real sizes was uploaded.
    """
    pb = powerbi or {}
    fabric = {str(c.get("id") or "").lower(): c for c in pb.get("fabric") or []}
    rows = []
    for e in pb.get("estate") or []:
        f = fabric.get(str(e.get("capacityId") or "").lower())
        types = {t["type"]: t["count"] for t in (f or {}).get("byType", [])}
        models = e.get("models")
        other = types.get("SemanticModel", 0) + types.get("Dataset", 0) if f and f.get("read") else None
        rows.append({"capacity": e.get("name"), "sku": e.get("sku"), "workspaces": e.get("workspaces"), "models": models, "largeModels": e.get("largeModels"), "reports": e.get("reports"),
                     "fabricModels": other, "fabricReports": types.get("Report") if other is not None else None, "modelGap": (other - models) if other is not None and models is not None else None,
                     "units": (f or {}).get("units")})
    return rows
