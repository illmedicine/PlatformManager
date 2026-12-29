"""Tableau estate assessment from the data source export the Tableau team supplies (the DS Name / Parent Type sheet).

Pure functions, no network access. `parse` turns the sheet into data sources, the projects, workbooks and flows that link to them, the views of each
workbook and the connections that are stated; `assess` turns that into what the move to Fabric has to deal with: what to retire, what each source
becomes, which workbooks belong together, who owns what, the effort, and the waves to move them in.

The export states a database connection for only a few percent of its data sources: most are published extracts or embedded sources whose origin it
does not name. Where the origin is read from a data source's name (a schema in brackets) it is marked as inferred, never as fact. The export holds no
sizes, refresh schedules, view counts or last-viewed dates, so none are estimated here. Effort uses the weights in `WEIGHTS`, which are planning
assumptions and can be changed with `fabric.tableauWeights` and `fabric.tableauTeamSize` in the config.
"""
import math
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

# ---- columns

FIELDS = (("ds name", "ds"), ("ds owner", "dsOwner"), ("auth", "auth"), ("parent type", "ptype"), ("wb owner", "wbOwner"), ("flow owner", "flowOwner"),
          ("parent name", "pname"), ("effective project name", "project"), ("db type", "dbType"), ("db connection name", "conn"), ("db server", "server"),
          ("db connection user", "user"), ("view name", "view"))
REQUIRED = {"ds", "dsOwner", "ptype", "pname", "project"}


def _field(col):
    c = re.sub(r"\s+", " ", str(col or "").strip().lower())
    return next((f for head, f in FIELDS if c.startswith(head)), None)


def is_export(columns):
    """True when a sheet has the columns of the Tableau data source export."""
    return REQUIRED <= {_field(c) for c in columns}


def _na(v):
    v = re.sub(r"\s+", " ", str(v or "").strip())
    return "" if v.upper() in ("N/A", "NA", "NONE", "NULL") else v


def parse(columns, rows):
    """Data sources with their parents. A row with a data source name starts a source; a row with a parent type or parent name starts a parent
    (a blank type next to a name repeats the previous type); a row with only a view name adds a view to the last parent; a row with only connection
    details adds a connection to the source. Returns {"sources": [...]}."""
    idx = {}
    for i, c in enumerate(columns):
        f = _field(c)
        if f and f not in idx:
            idx[f] = i
    if not REQUIRED <= set(idx):
        raise ValueError("That sheet does not have the columns of the Tableau data source export (DS Name, DS Owner, Parent Type, Parent Name, Effective Project Name).")
    sources, cur, par = [], None, None
    for r in rows:
        g = lambda f: _na(r[idx[f]]) if f in idx and idx[f] < len(r) else ""  # noqa: E731
        if g("ds"):
            cur = {"name": g("ds"), "owner": g("dsOwner"), "auth": g("auth"), "parents": [], "connections": []}
            sources.append(cur)
            par = None
        if cur is None:
            continue
        ptype, pname = g("ptype"), g("pname")
        if ptype or pname:
            kind = (ptype or (par["type"] if par else "Project")).title()
            par = {"type": kind, "name": pname, "project": g("project"), "owner": g("wbOwner") if kind == "Workbook" else g("flowOwner") if kind == "Flow" else "", "views": []}
            cur["parents"].append(par)
        if g("dbType") or g("conn") or g("server"):
            c = {"type": g("dbType").lower(), "name": g("conn"), "server": g("server"), "user": g("user")}
            if not c["type"] and cur["connections"]:
                c["type"] = cur["connections"][-1]["type"]  # a second connection on its own row has no type of its own: it is the same kind as the one above
            if c not in cur["connections"]:
                cur["connections"].append(c)
        if g("auth") and not cur["auth"]:
            cur["auth"] = g("auth")
        if g("view") and par is not None:
            par["views"].append(g("view"))
    if not sources:
        raise ValueError("That sheet has no data sources in it.")
    return {"sources": sources}


# ---- classification

SAMPLE_PROJECT = re.compile(r"(^|[^a-z])samples?($|[^a-z])", re.I)
TEST_PROJECT = re.compile(r"(^|[^a-z])tests?($|[^a-z])|sandbox|scratch", re.I)
ARCHIVE_PROJECT = re.compile(r"(^|_)archive(_|$)", re.I)
TOOLING_PROJECT = re.compile(r"tableau tools|server stats|view count", re.I)
SAMPLE_NAME = re.compile(r"^(sample\s*-\s*superstore|superstore( sales)?)\b", re.I)
REPO_NAME = re.compile(r"\(workgroup\)|^workgroup$|^_?(workbooks|datasources|users|groups|projects|site_roles|system_users|background_tasks|views_stats|subscriptions|historical_\w+|flow_\w+|extracts|desktop_reporting|identity_based_activation_reporting)\b", re.I)
REPO_TABLES = {"audit tables", "sessions", "background tasks", "start times for sessions", "flow tasks", "monitor requests and users", "resources and extracts", "view stats",
               "historical disk usage", "historical events", "views", "tableau historical events"}
REPO_PREFIX = re.compile(r"^ts (users|events|content|web requests|background tasks|data connections)\b", re.I)
SCHEMA_TABLE = re.compile(r"\(([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)\)", re.I)
SCHEMA_ONLY = re.compile(r"\(([a-z][a-z0-9_]*)\)\s*(?:\(\d+\))?\s*$", re.I)
GENERIC_TOKEN = {"copy", "local", "default", "new", "old", "test", "temp", "backup", "final", "latest", "extract", "data", "sample", "workgroup"}
FILE_NAME = re.compile(r"^(sheet\d+|clipboard_)|\bcsv\b|\.xlsx?\b", re.I)
SERVICE = re.compile(r"^(svc|service)[_\-. ]|[_\-.]svc$", re.I)
RELATIONAL = ("sqlserver", "db2", "postgres", "oracle", "mysql", "teradata", "snowflake")
LAKE = ("hadoophive", "hive", "impala", "spark")

KINDS = {
    "datalake": ("Data lake tables", "Lakehouse tables fed from the data lake, then a semantic model (Direct Lake or Import)"),
    "relational": ("Relational databases", "Copied into a Lakehouse through the on-premises data gateway, or read in Import mode through it"),
    "file": ("Files and clipboard extracts", "Files in SharePoint or OneLake, read by a Dataflow Gen2 or a Lakehouse table"),
    "prep": ("Tableau Prep flow outputs", "Dataflow Gen2, or a pipeline with a notebook, writing a Lakehouse table"),
    "extract": ("Published extracts, origin not stated", "Import-mode semantic model once the upstream source is traced and reconnected"),
    "unknown": ("Origin not stated", "The owner has to say where the data comes from"),
    "admin": ("Tableau administration and tooling", "Not migrated: the Power BI activity log, the Fabric Capacity Metrics app and Platform Manager replace it"),
    "sample": ("Tableau sample content", "Not migrated"),
}
RETIRE = {"sample": "Tableau sample content", "test": "Test project", "admin": "Tableau administration and tooling", "archive": "Archive project"}

WEIGHTS = {"workbookBase": 1.5, "perView": 0.25, "perExtraSource": 0.5, "perFlow": 3.0, "perSystem": 3.0, "perLakeSchema": 1.0, "perFile": 0.5, "perCustomSql": 0.5, "perRetired": 0.1, "overheadPct": 20}
TEAM = 4


def _weights(cfg):
    w = dict(WEIGHTS)
    for k, v in ((cfg or {}).get("tableauWeights") or {}).items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if k in w and math.isfinite(f) and 0 <= f <= 1000:
            w[k] = f
    return w


def _team(cfg):
    try:
        t = int((cfg or {}).get("tableauTeamSize") or TEAM)
    except (TypeError, ValueError):
        t = TEAM
    return min(50, max(1, t))


def logical(name):
    """A data source's name without the copy markers Tableau adds, so the same source published many times counts once."""
    n = re.sub(r"\((?:\d+|local copy)\)", " ", str(name or ""), flags=re.I)
    return re.sub(r"\s+", " ", n.replace("+", " ")).strip().lower()


def area_of(project):
    """Projects are named from the innermost folder out, joined with an underscore, so the last part is the business area and the one before it the team folder."""
    parts = [p.strip() for p in str(project or "").split("_") if p.strip()]
    return (parts[-1] if parts else "", parts[-2] if len(parts) > 1 else "")


def _is_person(name):
    return bool(name) and not SERVICE.search(name)


def _title(name):
    name = str(name or "").strip()
    if not name or SERVICE.search(name):
        return name
    return " ".join(w.capitalize() if w.isupper() or w.islower() else w for w in name.split())


def _home(src):
    p = next((x for x in src["parents"] if x["type"] == "Project"), None) or (src["parents"][0] if src["parents"] else None)
    return p["project"] if p else ""


def _retire_reason(project, name, ln):
    if SAMPLE_PROJECT.search(project or "") or SAMPLE_NAME.match(name):
        return "sample"
    if TEST_PROJECT.search(project or ""):
        return "test"
    if TOOLING_PROJECT.search(project or "") or REPO_NAME.search(name) or ln in REPO_TABLES or REPO_PREFIX.match(ln):
        return "admin"
    if ARCHIVE_PROJECT.search(project or ""):
        return "archive"
    return ""


def classify(src):
    """What one data source record is, and whether its origin was stated or read from its name: {kind, retire, schema, table, custom, basis, home}."""
    name, ln = src["name"], logical(src["name"])
    home = _home(src)
    retire = _retire_reason(home, name, ln)
    stated = [c["type"] for c in src["connections"] if c["type"] and c["type"] != "hyper"]
    flows = any(p["type"] == "Flow" for p in src["parents"])
    schema = table = ""
    m = SCHEMA_TABLE.search(name)
    if m:
        schema, table = m.group(1), m.group(2)
    else:
        m = SCHEMA_ONLY.search(name)
        if m and m.group(1).lower() not in GENERIC_TOKEN:
            schema = m.group(1)
    basis = "stated"
    if retire in ("sample", "admin"):
        kind = retire
    elif flows:
        kind = "prep"
    elif any(t in RELATIONAL for t in stated):
        kind = "relational"
    elif any(t in LAKE for t in stated):
        kind = "datalake"
    elif any(t.startswith("excel") or t in ("csv", "textscan") for t in stated) or FILE_NAME.search(name):
        kind = "file"
    elif schema and schema.islower():
        kind, basis = "datalake", "inferred from the name"
    elif schema:
        kind, basis = "relational", "inferred from the name"
    elif any(c["type"] == "hyper" for c in src["connections"]):
        kind = "extract"
    else:
        kind = "unknown"
    return {"kind": kind, "retire": retire, "schema": schema.lower() if schema.islower() else schema, "table": table.lower(), "custom": bool(re.search(r"custom sql", name, re.I)), "basis": basis, "home": home}


def _complexity(views, sources):
    score = views + 3 * sources
    return "simple" if score <= 8 else "medium" if score <= 24 else "complex"


# ---- the assessment

def assess(inv, cfg=None, today=None):
    """Everything the move to Fabric needs from the export. `cfg` is the `fabric` config section (tableauWeights, tableauTeamSize, tableauWaves)."""
    w, team = _weights(cfg), _team(cfg)
    srcs = inv["sources"]
    recs = [(s, classify(s)) for s in srcs]

    # distinct sources: the same name published for each workbook counts once
    by_ln = defaultdict(list)
    for s, c in recs:
        by_ln[logical(s["name"])].append((s, c))
    rows, row_of = [], {}
    for ln, items in by_ln.items():
        live_items = [(s, c) for s, c in items if not c["retire"]]
        s0, c0 = (live_items or items)[0]
        row = {"name": s0["name"], "kind": c0["kind"], "basis": c0["basis"], "retire": "" if live_items else c0["retire"], "schema": c0["schema"], "table": c0["table"], "custom": c0["custom"],
               "records": len(items), "owners": sorted({_title(s["owner"]) for s, _ in items if s["owner"]}), "home": c0["home"], "area": area_of(c0["home"])[0],
               "servers": sorted({cn["server"] for s, _ in items for cn in s["connections"] if cn["server"]}), "workbooks": 0, "unused": False}
        rows.append(row)
        row_of[ln] = row

    wbs = {}
    for s, c in recs:
        for p in s["parents"]:
            if p["type"] == "Workbook":
                wb = wbs.setdefault((p["name"], p["project"]), {"name": p["name"], "project": p["project"], "owner": p["owner"], "views": set(), "sources": set()})
                wb["owner"] = wb["owner"] or p["owner"]
                wb["views"].update(p["views"])
                wb["sources"].add(logical(s["name"]))
    flows = {}
    for s, c in recs:
        for p in s["parents"]:
            if p["type"] == "Flow":
                f = flows.setdefault((p["name"], p["project"]), {"name": p["name"], "project": p["project"], "owner": p["owner"], "outputs": set()})
                f["outputs"].add(logical(s["name"]))
                f["owner"] = f["owner"] or p["owner"]

    def wb_retire(wb):
        r = _retire_reason(wb["project"], wb["name"], logical(wb["name"]))
        if r:
            return r
        rs = [row_of[ln]["retire"] for ln in wb["sources"]]
        return rs[0] if rs and all(rs) else ""

    wb_rows = []
    for wb in wbs.values():
        a, team_folder = area_of(wb["project"])
        retire = wb_retire(wb)
        n_src, n_views = len(wb["sources"]), len(wb["views"])
        kinds = Counter(row_of[ln]["kind"] for ln in wb["sources"])
        custom = sum(1 for ln in wb["sources"] if row_of[ln]["custom"])
        days = 0.0 if retire else w["workbookBase"] + w["perView"] * n_views + w["perExtraSource"] * max(0, n_src - 1)
        cross = sum(1 for ln in wb["sources"] if not row_of[ln]["retire"] and row_of[ln]["area"] and row_of[ln]["area"] != a)
        wb_rows.append({"name": wb["name"], "project": wb["project"], "area": a, "team": team_folder, "owner": _title(wb["owner"]), "views": n_views, "sources": n_src, "kinds": dict(kinds), "customSql": custom,
                        "crossArea": cross, "complexity": _complexity(n_views, n_src), "retire": retire, "days": round(days, 1), "_srcs": sorted(wb["sources"])})
    wb_rows.sort(key=lambda r: (r["retire"] != "", -r["days"], r["name"].lower()))
    live = [r for r in wb_rows if not r["retire"]]
    for r in live:
        for ln in r["_srcs"]:
            row_of[ln]["workbooks"] += 1
    used = {ln for r in wb_rows for ln in r["_srcs"]}
    for ln, row in row_of.items():
        row["unused"] = ln not in used and not row["retire"]
    rows.sort(key=lambda r: (-r["records"], r["name"].lower()))

    # workbooks that share a data source are one group: one semantic model, several reports
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for r in live:
        for ln in r["_srcs"]:
            parent[find(("w", r["name"], r["project"]))] = find(("s", ln))
    groups = defaultdict(lambda: {"wbs": [], "sources": set()})
    for r in live:
        g = groups[find(("w", r["name"], r["project"]))]
        g["wbs"].append(r)
        g["sources"].update(r["_srcs"])
    clusters = sorted(({"workbooks": len(g["wbs"]), "sources": len(g["sources"]), "areas": sorted({x["area"] for x in g["wbs"]}), "names": sorted({x["name"] for x in g["wbs"]})[:8]} for g in groups.values()),
                      key=lambda c: (-c["workbooks"], -c["sources"], c["names"]))

    # connections stated in the export
    conns = {}
    for s, c in recs:
        if c["retire"]:
            continue  # Tableau's own repository connection and the like are not part of the move
        for cn in s["connections"]:
            if cn["type"] in ("hyper", "") or not cn["server"]:
                continue
            e = conns.setdefault((cn["type"], cn["server"].lower(), cn["name"]), {"type": cn["type"], "server": cn["server"], "database": cn["name"], "users": set(), "auth": set(), "records": 0})
            e["records"] += 1
            if cn["user"]:
                e["users"].add(cn["user"])
            if s["auth"]:
                e["auth"].add(s["auth"])
    systems = sorted(({"type": e["type"], "server": e["server"], "database": e["database"], "users": sorted(e["users"]), "auth": sorted(e["auth"]), "records": e["records"]} for e in conns.values()),
                     key=lambda e: (-e["records"], e["server"].lower()))
    servers = {s["server"].lower() for s in systems}

    live_rows = [r for r in rows if not r["retire"]]
    lake = {}
    for r in live_rows:
        if r["kind"] == "datalake" and r["schema"]:
            e = lake.setdefault(r["schema"], {"schema": r["schema"], "tables": set(), "sources": 0, "wbs": set()})
            e["sources"] += 1
            if r["table"]:
                e["tables"].add(r["table"])
    for r in live:
        for ln in r["_srcs"]:
            if row_of[ln]["kind"] == "datalake" and row_of[ln]["schema"] in lake:
                lake[row_of[ln]["schema"]]["wbs"].add((r["name"], r["project"]))
    lake_rows = sorted(({"schema": e["schema"], "tables": len(e["tables"]), "sources": e["sources"], "workbooks": len(e["wbs"])} for e in lake.values()), key=lambda e: (-e["sources"], e["schema"]))
    rel_inferred = sorted({r["schema"] for r in live_rows if r["kind"] == "relational" and r["basis"] != "stated" and r["schema"]})
    hive_stated = any(s["type"] in LAKE for s in systems)
    n_systems = len(servers) + (1 if lake_rows and not hive_stated else 0)

    # areas: where the work sits
    units = {}  # (business area, team folder)

    def unit(project):
        a, t = area_of(project)
        return units.setdefault((a, t), {"area": a, "team": t, "projects": set(), "workbooks": 0, "views": 0, "wbDays": 0.0, "flows": 0, "files": 0, "customSql": 0, "sources": 0, "owners": set(), "kinds": Counter(), "systems": set()})
    live_flows = [f for f in flows.values() if not _retire_reason(f["project"], f["name"], logical(f["name"]))]
    for r in live:
        u = unit(r["project"])
        u["projects"].add(r["project"])
        u["workbooks"] += 1
        u["views"] += r["views"]
        u["wbDays"] += r["days"]
        if r["owner"]:
            u["owners"].add(r["owner"])
    for f in live_flows:
        u = unit(f["project"])
        u["flows"] += 1
        u["projects"].add(f["project"])
        if f["owner"]:
            u["owners"].add(_title(f["owner"]))
    for r in live_rows:
        if not r["home"]:
            continue
        u = unit(r["home"])
        u["sources"] += 1
        u["kinds"][r["kind"]] += 1
        u["files"] += r["kind"] == "file"
        u["customSql"] += r["custom"]
        u["systems"].update(s.lower() for s in r["servers"])
    for u in units.values():
        u["days"] = u["wbDays"] + u["flows"] * w["perFlow"] + u["files"] * w["perFile"] + u["customSql"] * w["perCustomSql"]
        u["tier"] = 2 if u["systems"] or u["kinds"].get("relational") else 1 if u["flows"] or u["customSql"] else 0
    areas = {}
    for u in units.values():
        a = areas.setdefault(u["area"], {"area": u["area"], "projects": set(), "workbooks": 0, "views": 0, "flows": 0, "files": 0, "customSql": 0, "sources": 0, "owners": set(), "kinds": Counter(), "systems": set(), "days": 0.0, "tier": 0, "units": []})
        for k in ("workbooks", "views", "flows", "files", "customSql", "sources", "days"):
            a[k] += u[k]
        a["projects"] |= u["projects"]
        a["owners"] |= u["owners"]
        a["systems"] |= u["systems"]
        a["kinds"].update(u["kinds"])
        a["tier"] = max(a["tier"], u["tier"])
        a["units"].append(u)

    # effort
    n_files, n_custom = sum(a["files"] for a in areas.values()), sum(a["customSql"] for a in areas.values())
    lines = [("Rebuild workbooks as Power BI reports", len(live), "workbooks", sum(r["days"] for r in live)),
             ("Rebuild Prep flows as Dataflow Gen2 or pipelines", len(live_flows), "flows", len(live_flows) * w["perFlow"]),
             ("Move Excel and CSV sources", n_files, "files", n_files * w["perFile"]),
             ("Review Custom SQL for Power Query or a view", n_custom, "queries", n_custom * w["perCustomSql"]),
             ("Connect each upstream system once (gateway, credentials, Fabric connection)", n_systems, "systems", n_systems * w["perSystem"]),
             ("Set up the data lake tables in a Lakehouse", len(lake_rows), "schemas", len(lake_rows) * w["perLakeSchema"])]
    subtotal = sum(x[3] for x in lines)
    overhead = subtotal * w["overheadPct"] / 100
    n_retired = sum(1 for r in wb_rows if r["retire"]) + sum(1 for r in rows if r["retire"])
    retire_days = n_retired * w["perRetired"]
    person = subtotal + overhead + retire_days
    effort = {"weights": w, "teamSize": team, "personDays": round(person), "elapsedDays": math.ceil(person / team),
              "lines": [{"label": a, "count": b, "unit": c, "days": round(d, 1)} for a, b, c, d in lines]
              + [{"label": f"Testing, user sign-off, training and cutover ({int(w['overheadPct'])}% of the above)", "count": None, "unit": "", "days": round(overhead, 1)},
                 {"label": "Switch off what is retired", "count": n_retired, "unit": "items", "days": round(retire_days, 1)}]}

    # waves: a foundation, a pilot, then the rest by difficulty
    plan_in = plan_units(list(areas.values()), (cfg or {}).get("tableauWaves"))
    waves = plan_waves(plan_in, w, team, (cfg or {}).get("tableauWaves"))
    found = (n_systems * w["perSystem"] + len(lake_rows) * w["perLakeSchema"]) * (1 + w["overheadPct"] / 100) + retire_days
    waves.insert(0, {"wave": 0, "label": "Foundation and clean-up", "areas": [], "workbooks": 0, "views": 0, "flows": 0, "effortDays": round(found), "elapsedDays": math.ceil(found / team),
                     "note": f"Create the platform workspace and Lakehouse, install the gateway, make {n_systems} connections and switch off {n_retired} retired items."})
    cursor = today or date.today()
    for wv in waves:
        end = cursor + timedelta(days=math.ceil(wv["elapsedDays"] * 7 / 5))
        wv["start"], wv["end"] = cursor.isoformat(), end.isoformat()
        cursor = end
    wave_of = {label: wv["wave"] for wv in waves for label in wv["areas"]}
    area_rows = sorted(({"area": a["area"], "projects": len(a["projects"]), "workbooks": a["workbooks"], "views": a["views"], "sources": a["sources"], "flows": a["flows"], "owners": sorted(a["owners"]),
                         "kinds": dict(a["kinds"]), "systems": len(a["systems"]), "customSql": a["customSql"], "days": round(a["days"], 1), "tier": a["tier"],
                         "waves": sorted({wave_of[x["label"]] for x in plan_in if x["area"] == a["area"] and x["label"] in wave_of})}
                        for a in areas.values()), key=lambda a: (a["waves"][0] if a["waves"] else 99, -a["days"], a["area"]))

    # owners
    own = {}

    def note(name, what, a=""):
        if name:
            e = own.setdefault(name.casefold(), {"name": _title(name), "serviceAccount": not _is_person(name), "dataSources": 0, "workbooks": 0, "flows": 0, "areas": set()})
            e[what] += 1
            if a:
                e["areas"].add(a)
    for r in live_rows:
        for o in r["owners"]:
            note(o, "dataSources", r["area"])
    for r in live:
        note(r["owner"], "workbooks", r["area"])
    for f in live_flows:
        note(f["owner"], "flows", area_of(f["project"])[0])
    owners = sorted(({**e, "areas": sorted(e["areas"])} for e in own.values()), key=lambda e: (-(e["workbooks"] + e["dataSources"] + e["flows"]), e["name"]))

    kind_rows = []
    for k, (label, target) in KINDS.items():
        rs = [r for r in rows if r["kind"] == k]
        if rs:
            kind_rows.append({"kind": k, "label": label, "target": target, "records": sum(r["records"] for r in rs), "logical": len(rs), "workbooks": sum(r["workbooks"] for r in rs),
                              "inferred": sum(1 for r in rs if r["basis"] != "stated")})
    disp = Counter(c["retire"] or "migrate" for _, c in recs)
    wb_disp = Counter(r["retire"] or "migrate" for r in wb_rows)
    unused = [r for r in rows if r["unused"]]
    cross = sum(1 for r in live if r["crossArea"])
    findings = _findings(len(srcs), rows, wb_rows, live, owners, clusters, systems, lake_rows, rel_inferred, flows, unused, disp, srcs, cross)
    return {
        "totals": {"records": len(srcs), "logical": len(rows), "workbooks": len(wb_rows), "workbooksMigrating": len(live), "views": sum(r["views"] for r in live), "flows": len(flows), "flowsMigrating": len(live_flows),
                   "projects": len({p["project"] for s in srcs for p in s["parents"] if p["project"]}), "areas": len(area_rows), "owners": sum(1 for o in owners if not o["serviceAccount"]),
                   "serviceAccounts": sum(1 for o in owners if o["serviceAccount"]), "unusedSources": len(unused), "clusters": len(clusters), "systems": len(systems), "liveSources": len(live_rows)},
        "disposition": {"dataSources": dict(disp), "workbooks": dict(wb_disp), "labels": RETIRE},
        "kinds": kind_rows, "areas": area_rows, "workbooks": [{k: v for k, v in r.items() if k != "_srcs"} for r in wb_rows], "sources": rows, "owners": owners,
        "flows": sorted(({"name": f["name"], "project": f["project"], "owner": _title(f["owner"]), "outputs": len(f["outputs"])} for f in flows.values()), key=lambda f: (-f["outputs"], f["name"])),
        "systems": systems, "lake": lake_rows, "relationalInferred": rel_inferred, "clusters": clusters[:25],
        "clusterSummary": {"count": len(clusters), "shared": sum(1 for c in clusters if c["workbooks"] > 1), "largest": clusters[0] if clusters else None},
        "effort": effort, "waves": waves, "architecture": _architecture(live, kind_rows, lake_rows, systems, live_flows, clusters, area_rows, n_files), "findings": findings, "gaps": GAPS,
    }


GAPS = [
    "Sizes: the export has no extract or workbook sizes, so storage for these sources is not estimated.",
    "Use: it has no view counts, last-viewed dates or user counts, so a workbook nobody opens cannot be told from a busy one. Connect the Tableau module for that.",
    "Refresh: it has no refresh schedules or durations, so the load on Fabric and the order to cut over cannot be read from it.",
    "Origin: only a few data sources state a database connection. The rest are published extracts or embedded sources, so where their data really comes from has to be asked of their owners.",
    "Complexity: calculated fields, level-of-detail expressions, parameters, actions and maps are not listed. They drive rebuild effort more than anything the export shows.",
    "Links to flows: the export says a Prep flow is linked to a data source, not whether the flow writes it or reads it.",
]


def _pl(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _findings(n, rows, wb_rows, live, owners, clusters, systems, lake_rows, rel_inferred, flows, unused, disp, srcs, cross):
    out = []
    retired = n - disp.get("migrate", 0)
    out.append(("info", f"{n} data source records collapse to {len(rows)} distinct sources: the same source is published again for each workbook that uses it."))
    if retired:
        out.append(("save", f"{retired} of {n} data source records ({round(100 * retired / n)}%) and {sum(1 for r in wb_rows if r['retire'])} workbooks are Tableau samples, tests, archives or Tableau's own administration data. They do not move."))
    if unused:
        out.append(("warn", f"{len(unused)} distinct sources are not read by any workbook in the export. They may feed Tableau Desktop users or Prep flows: confirm with the owner before leaving them behind or moving them."))
    svc = [o for o in owners if o["serviceAccount"]]
    if svc:
        out.append(("warn", f"{', '.join(o['name'] for o in svc)} own{'s' if len(svc) == 1 else ''} {sum(o['dataSources'] + o['workbooks'] for o in svc)} data sources and workbooks. A shared service account cannot own content in Fabric: each item needs a named owner before it moves."))
    if lake_rows:
        out.append(("info", f"Data lake: {_pl(len(lake_rows), 'schema')} and {_pl(sum(r['tables'] for r in lake_rows), 'named table')} are read from data source names. A Hive connection to the lake is stated for one source, which confirms the pattern; the rest are inferred. Whether Fabric can read the lake directly or needs a copy job has to be confirmed."))
    if systems:
        n_srv = len({s['server'].lower() for s in systems})
        out.append(("warn", f"{_pl(len(systems), 'database connection is', 'database connections are')} stated, on {_pl(n_srv, 'server')}. They need the on-premises data gateway; those that use Windows authentication (SSPI) also need a service account the gateway can run as."))
    pw = sum(1 for s in srcs if "password" in (s["auth"] or ""))
    if pw:
        out.append(("warn", f"{pw} data sources use a stored user name and password. They are recreated as Fabric connections, on a service principal or managed account where possible, not copied."))
    if flows:
        out.append(("info", f"{_pl(len(flows), 'Tableau Prep flow is', 'Tableau Prep flows are')} linked to data sources. Each is rebuilt in Fabric (Dataflow Gen2, or a pipeline with a notebook); none converts automatically."))
    if clusters:
        shared = sum(1 for c in clusters if c["workbooks"] > 1)
        out.append(("info", f"{_pl(len(live), 'workbook falls', 'workbooks fall')} into {_pl(len(clusters), 'group')} that share data sources, and {_pl(shared, 'group holds', 'groups hold')} more than one workbook. A group is built as one semantic model with several reports, not one model per workbook."))
    big = [r for r in live if r["complexity"] == "complex"]
    if big:
        out.append(("warn", f"{len(big)} workbooks are complex (many views or many sources). The largest by effort is {big[0]['name']} with {big[0]['views']} views."))
    if cross:
        out.append(("info", f"{cross} workbook{'s' if cross != 1 else ''} read{'' if cross != 1 else 's'} data sources that live in another business area, so those areas depend on each other and should move together or in order."))
    unknown = sum(1 for r in rows if not r["retire"] and r["kind"] in ("unknown", "extract"))
    live_n = sum(1 for r in rows if not r["retire"])
    if live_n and unknown:
        out.append(("warn", f"{unknown} of {live_n} distinct sources ({round(100 * unknown / live_n)}%) have no stated origin: they are published extracts or embedded sources. Their owners have to say where the data comes from before they can be connected in Fabric."))
    if rel_inferred:
        out.append(("info", f"{len(rel_inferred)} relational sources are inferred from an upper-case schema in the name, for example {', '.join(rel_inferred[:4])}. Their database type and server are not in the export."))
    return [{"level": a, "text": b} for a, b in out]


def _n_waves(count):
    try:
        return min(8, max(2, int(count or 4)))
    except (TypeError, ValueError):
        return 4


def plan_units(areas, count=None):
    """The things that move together: a whole business area, or, where an area is bigger than an average wave, each of its team folders on its own."""
    total = sum(a["days"] for a in areas) or 1
    out = []
    for a in sorted(areas, key=lambda x: x["area"]):
        if a["days"] <= 0:
            continue
        if a["days"] > total / _n_waves(count) and len(a["units"]) > 1:
            out += [{"label": f"{a['area']} / {u['team'] or 'general'}", "area": a["area"], "days": u["days"], "tier": u["tier"], "workbooks": u["workbooks"], "views": u["views"], "flows": u["flows"]}
                    for u in a["units"] if u["days"] > 0]
        else:
            out.append({"label": a["area"], "area": a["area"], "days": a["days"], "tier": a["tier"], "workbooks": a["workbooks"], "views": a["views"], "flows": a["flows"]})
    return out


def plan_waves(items, w, team, count=None):
    """Order the units by difficulty (no on-premises source first, then Prep flows or Custom SQL, then databases) and split them into waves of similar effort.
    The pilot is the easiest units, no more than about a tenth of the work. Numbering starts at 1; the caller adds the foundation as wave 0."""
    todo = sorted((a for a in items if a["days"] > 0), key=lambda a: (a["tier"], a["days"], a["label"]))
    if not todo:
        return []
    total = sum(a["days"] for a in todo)
    n_waves = _n_waves(count)
    pilot, used = [], 0.0
    for a in todo:
        if a["tier"] == 0 and a["workbooks"] >= 2 and len(pilot) < 3 and (not pilot or used + a["days"] <= total * 0.10):
            pilot.append(a)
            used += a["days"]
            if used >= total * 0.06:
                break
    rest = [a for a in todo if a not in pilot]
    target = (total - used) / max(1, n_waves - (1 if pilot else 0))
    groups, cur, acc = [], [], 0.0
    for a in rest:
        cur.append(a)
        acc += a["days"]
        if acc >= target and len(groups) < n_waves - (2 if pilot else 1):
            groups.append(cur)
            cur, acc = [], 0.0
    if cur:
        groups.append(cur)
    out = []
    for i, g in enumerate(([pilot] if pilot else []) + groups, 1):
        days = sum(a["days"] for a in g) * (1 + w["overheadPct"] / 100)
        tier = max(a["tier"] for a in g)
        is_pilot = bool(pilot) and i == 1
        out.append({"wave": i, "label": "Pilot" if is_pilot else f"Wave {i - (1 if pilot else 0)}", "areas": [a["label"] for a in g], "workbooks": sum(a["workbooks"] for a in g), "views": sum(a["views"] for a in g),
                    "flows": sum(a["flows"] for a in g), "effortDays": round(days), "elapsedDays": math.ceil(days / team),
                    "note": ("The easiest areas: no on-premises database, no Prep flow, no Custom SQL. It proves the Lakehouse, the review routine and user sign-off before the harder areas." if is_pilot
                             else "Needs the data gateway and database credentials." if tier == 2 else "Includes Prep flows or Custom SQL to rebuild." if tier == 1 else "Lake and file sources only.")})
    return out


def _architecture(live, kind_rows, lake_rows, systems, live_flows, clusters, area_rows, files):
    by = {k["kind"]: k for k in kind_rows}
    n = lambda k: by.get(k, {}).get("logical", 0)  # noqa: E731
    return {"sources": [
        {"id": "datalake", "label": "Data lake", "count": n("datalake"), "unit": "sources", "detail": _pl(len(lake_rows), "schema")},
        {"id": "relational", "label": "Relational databases", "count": n("relational"), "unit": "sources", "detail": f"{_pl(len({s['server'].lower() for s in systems}), 'server')} stated"},
        {"id": "file", "label": "Excel and CSV", "count": files, "unit": "files", "detail": ""},
        {"id": "extract", "label": "Extracts, origin unknown", "count": n("extract") + n("unknown"), "unit": "sources", "detail": "trace with owners"},
        {"id": "prep", "label": "Prep flow outputs", "count": n("prep"), "unit": "sources", "detail": _pl(len(live_flows), "flow")}],
        "ingest": {"gateway": bool(systems) or bool(lake_rows), "dataflows": len(live_flows), "connections": len({s["server"].lower() for s in systems}) + (1 if lake_rows else 0)},
        "workspaces": {"data": 1, "reporting": len(area_rows)}, "models": len(clusters), "reports": len(live), "pages": sum(r["views"] for r in live)}


def for_planner(a):
    """The few figures the Fabric planner needs from an assessment."""
    t, e = a["totals"], a["effort"]
    return {"workbooks": t["workbooksMigrating"], "workbooksTotal": t["workbooks"], "flows": t["flowsMigrating"], "sources": t["liveSources"], "owners": t["owners"], "retired": t["workbooks"] - t["workbooksMigrating"],
            "personDays": e["personDays"], "elapsedDays": e["elapsedDays"], "teamSize": e["teamSize"], "waves": len([x for x in a["waves"] if x["wave"] > 0])}


def demo():
    """A small made-up export in the same shape, so the page can be previewed without a real file."""
    cols = ["DS Name", "DS Owner", "Auth", "Parent Type", "WB Owner", "Flow Owner", "Parent Name", "Effective Project Name", "DB Type", "DB Connection Name", "DB Server", "DB Connection User", "View Name"]
    rows = [
        ["claims_dm (claimsdb.claims_dm) (claimsdb)", "ANN LEE", "N/A", "Project", "N/A", "N/A", "Production_Claims_Operations", "Production_Claims_Operations", "N/A", "N/A", "N/A", "N/A", "N/A"],
        ["", "", "", "Workbook", "ANN LEE", "N/A", "Claims Overview", "Production_Claims_Operations", "N/A", "N/A", "N/A", "N/A", "Summary"],
        ["", "", "", "", "", "", "", "", "", "", "", "", "Detail"],
        ["Member Roster", "RAJ PATEL", "N/A", "Project", "N/A", "N/A", "Production_Members_Operations", "Production_Members_Operations", "hyper", "Data/Extracts/Extract.hyper", "N/A", "N/A", "N/A"],
        ["", "", "", "Flow", "N/A", "RAJ PATEL", "Member Roster Flow", "Production_Members_Operations", "hyper", "Data/Extracts/Extract.hyper", "N/A", "", "N/A"],
        ["", "", "", "Workbook", "RAJ PATEL", "N/A", "Member Counts", "Production_Members_Operations", "N/A", "N/A", "N/A", "N/A", "Counts"],
        ["Tickets (SMS)", "SVC_TABLEAU", "sspi", "Project", "N/A", "N/A", "Production_Service_Operations", "Production_Service_Operations", "sqlserver", "SMS", "sqlhost01", "N/A", "N/A"],
        ["", "", "", "Workbook", "SVC_TABLEAU", "N/A", "Ticket Trends", "Production_Service_Operations", "N/A", "N/A", "N/A", "N/A", "Trend"],
        ["", "", "", "", "", "", "", "", "", "", "", "", "Aging"],
        ["", "", "", "", "", "", "", "", "", "", "", "", "Detail"],
        ["Sample - Superstore", "ANN LEE", "N/A", "Project", "N/A", "N/A", "Samples_Tableau Samples", "Samples_Tableau Samples", "N/A", "N/A", "N/A", "N/A", "N/A"],
        ["Sessions", "RAJ PATEL", "N/A", "Project", "N/A", "N/A", "Production_Tableau Tools", "Production_Tableau Tools", "N/A", "N/A", "N/A", "N/A", "N/A"],
    ]
    return assess(parse(cols, rows))
