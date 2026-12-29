"""Correlate: match an uploaded table to Platform Manager's live tenant data, so a file from anywhere can be compared with what this tenant actually looks like.

A column of people (addresses, account names), flows, apps or environments is matched against the directory, licences, sign-in and audit footprint, and the Power Platform inventory. The matches become extra
`Tenant ...` columns on the table, so every finding, plain-English question and AI query can use them. Pure functions: the caller passes in whatever it has, and a source that is missing leaves its columns blank.
"""
import re
from collections import Counter
from datetime import datetime, timezone

import ppm_analyzer as A
import ppm_people

ENTITIES = ("person", "flow", "app", "environment")
ENTITY_LABEL = {"person": "people", "flow": "flows", "app": "apps", "environment": "environments"}
GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SAMPLE = 1500
MIN_PCT = 25.0
PRODUCTS = ["Power Platform", "Power BI & Fabric", "Dynamics 365", "SharePoint", "Microsoft Copilot", "Microsoft 365"]
PRODUCT_COL = {"Power Platform": "Tenant Power Platform Last Used", "Power BI & Fabric": "Tenant Power BI Last Used", "Dynamics 365": "Tenant Dynamics Last Used",
               "SharePoint": "Tenant SharePoint Last Used", "Microsoft Copilot": "Tenant Copilot Last Used", "Microsoft 365": "Tenant Microsoft 365 Last Used"}
COLS = {
    "person": ["Tenant Match", "Tenant Found", "Tenant Name", "Tenant Department", "Tenant Job Title", "Tenant Account Enabled", "Tenant Account Type", "Tenant Licences", "Tenant Licence Count", "Tenant Power Platform Tier",
               "Tenant Last Sign-In", "Tenant Days Since Sign-In", *PRODUCT_COL.values(), "Tenant Activity Events", "Tenant Flows Owned", "Tenant Suspended Flows Owned", "Tenant Apps Owned"],
    "flow": ["Tenant Match", "Tenant Found", "Tenant Flow Name", "Tenant Flow Environment", "Tenant Flow State", "Tenant Flow Suspension Reason", "Tenant Flow Owner", "Tenant Flow Owner Enabled", "Tenant Flow Created",
             "Tenant Flow Last Modified", "Tenant Flow Connector Count", "Tenant Flow Connectors"],
    "app": ["Tenant Match", "Tenant Found", "Tenant App Name", "Tenant App Environment", "Tenant App Type", "Tenant App Owner", "Tenant App Owner Enabled", "Tenant App Shared Users", "Tenant App Premium", "Tenant App Created", "Tenant App Last Modified"],
    "environment": ["Tenant Match", "Tenant Found", "Tenant Environment Name", "Tenant Environment Type", "Tenant Environment Region", "Tenant Environment State", "Tenant Environment Created", "Tenant Environment Dataverse",
                    "Tenant Flows In Environment", "Tenant Apps In Environment"],
}
PERSONAL = {"Tenant Name", "Tenant Flow Owner", "Tenant App Owner"}


def _low(s):
    return str(s or "").strip().lower()


def _day(s):
    return str(s)[:10] if s else ""


def _norm_name(s):
    s = _low(s)
    if "," in s:
        last, _, first = s.partition(",")
        s = f"{first.strip()} {last.strip()}"
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", s)).strip()


class Tenant:
    """Indexes over the datasets Platform Manager has collected, built once and reused for every lookup."""

    def __init__(self, directory, lic_users=None, usage_users=None, audit_users=None, pbi_users=None, signins=None, platform=None, today=None):
        self.today = today or datetime.now(timezone.utc).replace(tzinfo=None)
        self.directory = directory or {}
        self.lic = {_low(u.get("upn")): u for u in (lic_users or [])}
        self.usage, self.audit, self.pbi = usage_users or {}, audit_users or {}, pbi_users or {}
        self.dyn = ((signins or {}).get("dynamics") or {}).get("users", {}) if signins else {}
        self.by_upn, self.by_mail, self.by_id, alias, names, self.domains = {}, {}, {}, {}, {}, set()
        for uid, u in self.directory.items():
            e = {**u, "id": uid}
            self.by_id[_low(uid)] = e
            for a, idx in ((_low(u.get("upn")), self.by_upn), (_low(u.get("mail")), self.by_mail)):
                if a:
                    idx.setdefault(a, e)
                    alias.setdefault(a.split("@")[0], {})[uid] = e
                    if "@" in a:
                        self.domains.add(a.rsplit("@", 1)[1])
            if u.get("name"):
                names.setdefault(_norm_name(u["name"]), {})[uid] = e
        self.alias = {k: next(iter(v.values())) for k, v in alias.items() if len(v) == 1}
        self.names = {k: next(iter(v.values())) for k, v in names.items() if len(v) == 1 and k}
        p = platform or {}
        self.flows, self.apps, self.envs = p.get("flows") or [], p.get("apps") or [], p.get("environments") or []
        self.flow_id = {_low(f.get("id")): f for f in self.flows}
        self.app_id = {_low(a.get("id")): a for a in self.apps}
        self.env_id = {_low(e.get("id")): e for e in self.envs}
        self.flow_name, self.app_name, self.env_name = (self._unique(x, "name") for x in (self.flows, self.apps, self.envs))
        self.flows_owned, self.flows_suspended, self.apps_owned = Counter(), Counter(), Counter()
        for f in self.flows:
            self.flows_owned[_low(f.get("ownerId"))] += 1
            if f.get("state") == "Suspended":
                self.flows_suspended[_low(f.get("ownerId"))] += 1
        for a in self.apps:
            self.apps_owned[_low(a.get("ownerUpn")) or _low(a.get("ownerId"))] += 1
        self.env_flows = Counter(f.get("env") for f in self.flows)
        self.env_apps = Counter(a.get("env") for a in self.apps)
        self.has = {"person": bool(self.directory), "flow": bool(self.flows), "app": bool(self.apps), "environment": bool(self.envs)}

    @staticmethod
    def _unique(items, key):
        seen = {}
        for i in items:
            seen.setdefault(_low(i.get(key)), []).append(i)
        return {k: v[0] for k, v in seen.items() if k and len(v) == 1}

    # ---- lookups: (entry, how) or (None, "")
    def person(self, raw):
        v = _low(raw)
        if not v:
            return None, ""
        if "\\" in v:
            v = v.split("\\", 1)[1]
        if "@" in v:
            e = self.by_upn.get(v) or self.by_mail.get(v)
            if e:
                return e, "Exact"
            e = self.alias.get(v.split("@")[0])
            return (e, "Alias") if e else (None, "")
        if GUID.match(v) and v in self.by_id:
            return self.by_id[v], "Exact"
        e = self.alias.get(v)
        if e:
            return e, "Alias"
        e = self.names.get(_norm_name(raw))
        return (e, "Name") if e else (None, "")

    def thing(self, entity, raw):
        v = _low(raw)
        by_id, by_name = {"flow": (self.flow_id, self.flow_name), "app": (self.app_id, self.app_name), "environment": (self.env_id, self.env_name)}[entity]
        if v in by_id:
            return by_id[v], "Exact"
        return (by_name[v], "Name") if v in by_name else (None, "")

    def footprint(self, upn):
        """{product: (latest day, events)} across the sign-in, audit and Power BI sources, for one address."""
        out = {}

        def add(product, last, count):
            old = out.get(product, ("", 0))
            out[product] = (max(old[0], _day(last)), old[1] + int(count or 0))
        for v in (self.usage.get(upn) or {}).values():
            add("Power Platform", v.get("last"), v.get("count"))
        for w, v in (self.audit.get(upn) or {}).items():
            add(ppm_people.product_of(w), v.get("last"), v.get("count"))
        if upn in self.pbi:
            add("Power BI & Fabric", self.pbi[upn].get("last"), self.pbi[upn].get("count"))
        if upn in self.dyn:
            add("Dynamics 365", self.dyn[upn].get("last"), self.dyn[upn].get("count"))
        return out

    def owner_state(self, owner_id):
        e = self.by_id.get(_low(owner_id))
        return "" if not e else ("Enabled" if e.get("enabled", True) else "Disabled")

    # ---- the columns each entity adds
    def values(self, entity, entry, how):
        if entry is None:
            return {"Tenant Match": "Not found", "Tenant Found": "No"}
        base = {"Tenant Match": how, "Tenant Found": "Yes"}
        if entity == "person":
            upn = _low(entry.get("upn"))
            lic = self.lic.get(upn) or {}
            last = _day(entry.get("last") or lic.get("lastSignIn"))
            days = (self.today - datetime.strptime(last, "%Y-%m-%d")).days if last else ""
            fp = self.footprint(upn)
            skus = list(entry.get("skus") or lic.get("skus") or [])
            base.update({"Tenant Name": entry.get("name", ""), "Tenant Department": entry.get("dept", ""), "Tenant Job Title": entry.get("title", ""), "Tenant Account Enabled": "Enabled" if entry.get("enabled", True) else "Disabled",
                         "Tenant Account Type": "Guest" if entry.get("guest") else "Member", "Tenant Licences": ", ".join(skus), "Tenant Licence Count": len(skus), "Tenant Power Platform Tier": lic.get("tier", ""),
                         "Tenant Last Sign-In": last, "Tenant Days Since Sign-In": days, "Tenant Activity Events": sum(c for _, c in fp.values()),
                         "Tenant Flows Owned": self.flows_owned.get(_low(entry.get("id")), 0), "Tenant Suspended Flows Owned": self.flows_suspended.get(_low(entry.get("id")), 0),
                         "Tenant Apps Owned": self.apps_owned.get(upn, 0) + (self.apps_owned.get(_low(entry.get("id")), 0) if _low(entry.get("id")) != upn else 0)})
            for product, col in PRODUCT_COL.items():
                base[col] = (fp.get(product) or ("", 0))[0]
        elif entity == "flow":
            conns = entry.get("connectors") or []
            base.update({"Tenant Flow Name": entry.get("name", ""), "Tenant Flow Environment": entry.get("envName", ""), "Tenant Flow State": entry.get("state", ""), "Tenant Flow Suspension Reason": entry.get("suspensionReason", ""),
                         "Tenant Flow Owner": entry.get("owner", ""), "Tenant Flow Owner Enabled": self.owner_state(entry.get("ownerId")), "Tenant Flow Created": _day(entry.get("created")),
                         "Tenant Flow Last Modified": _day(entry.get("modified")), "Tenant Flow Connector Count": len(conns), "Tenant Flow Connectors": ", ".join(conns)})
        elif entity == "app":
            base.update({"Tenant App Name": entry.get("name", ""), "Tenant App Environment": entry.get("envName", ""), "Tenant App Type": entry.get("type", ""), "Tenant App Owner": entry.get("owner", ""),
                         "Tenant App Owner Enabled": self.owner_state(entry.get("ownerId")), "Tenant App Shared Users": entry.get("sharedUsers", 0), "Tenant App Premium": "Yes" if entry.get("premium") else "No",
                         "Tenant App Created": _day(entry.get("created")), "Tenant App Last Modified": _day(entry.get("modified"))})
        else:
            base.update({"Tenant Environment Name": entry.get("name", ""), "Tenant Environment Type": entry.get("type", ""), "Tenant Environment Region": entry.get("region", ""), "Tenant Environment State": entry.get("state", ""),
                         "Tenant Environment Created": _day(entry.get("created")), "Tenant Environment Dataverse": "Yes" if entry.get("hasDataverse") else "No",
                         "Tenant Flows In Environment": self.env_flows.get(entry.get("id"), 0), "Tenant Apps In Environment": self.env_apps.get(entry.get("id"), 0)})
        return base


# ---- finding the column to match on

def detect(t, tenant):
    """Columns of `t` that look like a list of people, flows, apps or environments in this tenant: [{column, entity, matchPct, matched, sampled, how}], best first."""
    out = []
    for c in t.profile():
        if c["type"] not in ("email", "id", "text", "category") or c.get("tenant") or c["filled"] < 3:
            continue
        values = list(dict.fromkeys(v for v in t.strs(c["index"]) if v))
        step = max(1, len(values) // SAMPLE)
        sample = values[::step][:SAMPLE]
        if len(sample) < 3:
            continue
        for entity in ENTITIES:
            if not tenant.has[entity]:
                continue
            hows = Counter()
            for v in sample:
                if entity == "person":
                    if c["type"] == "category" and c["distinct"] <= 12:
                        break
                    e, how = tenant.person(v)
                else:
                    e, how = tenant.thing(entity, v)
                if e is not None:
                    hows[how] += 1
            hit = sum(hows.values())
            strong = hit - hows["Name"]
            pct = 100.0 * hit / len(sample)
            if hit >= 2 and ((strong * 100.0 / len(sample) >= MIN_PCT) or (hows["Name"] * 100.0 / len(sample) >= 50)):
                out.append({"column": c["name"], "entity": entity, "matchPct": round(pct, 1), "matched": hit, "sampled": len(sample), "how": dict(hows)})
    out.sort(key=lambda j: (-j["matchPct"], ENTITIES.index(j["entity"])))
    return out


# ---- adding the tenant columns

def enrich(t, column, entity, tenant):
    """(table with `Tenant ...` columns added, stats). Rows with no match get 'Not found' and blank tenant columns."""
    i = t.idx(column)
    if i is None:
        raise ValueError(f"There is no column called '{str(column)[:60]}'.")
    if entity not in ENTITIES or not tenant.has[entity]:
        raise ValueError(f"Platform Manager has no {ENTITY_LABEL.get(entity, 'such')} data yet, so the file cannot be matched to it.")
    names = [c for c in COLS[entity] if c not in t.columns]
    cache, rows, hows, unmatched, domains = {}, [], Counter(), Counter(), Counter()
    raw = t.strs(i)
    for r, v in zip(t.rows, raw):
        if v not in cache:
            e, how = tenant.person(v) if entity == "person" else tenant.thing(entity, v) if v else (None, "")
            vals = tenant.values(entity, e, how)
            cache[v] = (how, vals if v else {})
        how, vals = cache[v]
        if v:
            hows[how or "Not found"] += 1
        if not how and v:
            unmatched[v] += 1
            if "@" in v:
                domains[v.rsplit("@", 1)[1].lower()] += 1
        rows.append(list(r) + [vals.get(c, "") for c in names])
    sheet = {"columns": list(t.columns) + names, "rows": rows}
    out = A.Table(t.name, sheet, t.today, tenant_columns=names, personal_columns=PERSONAL & set(names))
    stats = {"column": t.columns[i], "entity": entity, "rows": t.n, "matched": hows["Exact"] + hows["Alias"] + hows["Name"], "exact": hows["Exact"], "alias": hows["Alias"], "name": hows["Name"], "notFound": hows["Not found"],
             "blank": sum(1 for v in raw if not v), "unmatchedSample": [v for v, _ in unmatched.most_common(8)], "outsideDomains": [(d, n) for d, n in domains.most_common(8) if d not in tenant.domains]}
    return out, stats


# ---- what the match shows

def _pct(a, b):
    return f"{100.0 * a / b:.0f}%" if b else "0%"


def _same(a, b):
    n = lambda s: re.sub(r"[^a-z0-9]", "", _low(s))  # noqa: E731
    return n(a) == n(b)


def _status_value(v):
    v = _low(v)
    if v in ("enabled", "active", "true", "yes", "1", "y", "on"):
        return "Enabled"
    if v in ("disabled", "inactive", "false", "no", "0", "n", "blocked", "off", "terminated", "deleted"):
        return "Disabled"
    return ""


def insights(t, stats, tenant, plain):
    """What the match against the tenant shows: [{level, title, detail, question?}]. `t` is the enriched table, `plain` the file as uploaded."""
    out, entity, col = [], stats["entity"], stats["column"]
    rows, matched = stats["rows"] - stats["blank"], stats["matched"]
    if not rows:
        return [{"level": "warn", "title": f"'{col}' is blank in every row", "detail": "There is nothing to match."}]
    how = ", ".join(f"{n:,} {label}" for n, label in ((stats["exact"], "exact"), (stats["alias"], "by account name or alias"), (stats["name"], "by display name only")) if n)
    out.append({"level": "good" if matched * 10 >= rows * 8 else "info" if matched * 2 >= rows else "warn", "title": f"{matched:,} of {rows:,} rows ({_pct(matched, rows)}) match {ENTITY_LABEL[entity]} in your tenant, using '{col}'",
                "detail": (how + ". " if how else "") + f"{stats['notFound']:,} were not found." + (" Alias and name matches are weaker evidence than an exact address." if stats["alias"] or stats["name"] else ""), "question": "how many rows where Tenant Found is No"})
    if stats["outsideDomains"]:
        n = sum(c for _, c in stats["outsideDomains"])
        out.append({"level": "info", "title": f"{n:,} unmatched addresses are on domains that are not in your tenant", "detail": "Mostly " + ", ".join(f"{d} ({c:,})" for d, c in stats["outsideDomains"][:4]) +
                    ". They look like another tenant's or an outside organisation's people; this is the pattern to expect from an adjacent tenant's export."})
    elif stats["unmatchedSample"] and entity == "person":
        out.append({"level": "info", "title": "Some values were not found in the directory", "detail": "These can be former staff, service or shared mailboxes, or a different spelling of the account name.", "personal": True})
    g = lambda name: t.strs(t.idx(name)) if t.idx(name) is not None else []  # noqa: E731
    found = [k for k, v in enumerate(g("Tenant Found")) if v == "Yes"]
    if not found:
        return out
    if entity == "person":
        enabled, typ, lic, days = g("Tenant Account Enabled"), g("Tenant Account Type"), g("Tenant Licence Count"), t.nums(t.idx("Tenant Days Since Sign-In"))
        dis = sum(1 for k in found if enabled[k] == "Disabled")
        guests = sum(1 for k in found if typ[k] == "Guest")
        nolic = sum(1 for k in found if not (lic[k] and float(lic[k]) > 0))
        if dis or guests:
            out.append({"level": "warn" if dis else "info", "title": f"{dis:,} of the matched people have a disabled account in your tenant" + (f" and {guests:,} are guests" if guests else ""), "detail": f"Out of {matched:,} matched. A disabled account that still appears in this file is worth checking.",
                        "question": "how many rows where Tenant Account Enabled is Disabled"})
        if nolic:
            out.append({"level": "info", "title": f"{nolic:,} matched people hold no licence in your tenant", "detail": "Shared mailboxes, service accounts and unlicensed members look like this.", "question": "how many rows where Tenant Licence Count is 0 and Tenant Found is Yes"})
        stale = sum(1 for k in found if days[k] is None or days[k] > 90)
        never = sum(1 for k in found if days[k] is None)
        out.append({"level": "warn" if stale * 4 > len(found) else "info", "title": f"{stale:,} matched people ({_pct(stale, len(found))}) have not signed in to your tenant in 90 days", "detail": f"{never:,} have no sign-in recorded at all. The tenant's last sign-in is the latest of the interactive, non-interactive and successful sign-ins.",
                    "question": "how many rows where Tenant Last Sign-In not used in 90 days and Tenant Found is Yes"})
        lics = Counter(s.strip() for k in found for s in g("Tenant Licences")[k].split(",") if s.strip())
        if lics:
            out.append({"level": "info", "title": "Licences held by the matched people: " + ", ".join(f"{k} ({v:,})" for k, v in lics.most_common(4)), "detail": f"{len(lics):,} different licence{'s' if len(lics) != 1 else ''} across {len(found):,} people.", "question": "number of rows by Tenant Licences"})
        if "department" not in {c["role"] for c in plain.profile()}:
            dept = Counter(v for v in (g("Tenant Department")[k] for k in found) if v)
            if dept:
                out.append({"level": "info", "title": "Where the matched people work: " + ", ".join(f"{k} ({v:,})" for k, v in dept.most_common(4)), "detail": "Departments come from the tenant directory because the file has no department column.", "question": "number of rows by Tenant Department"})
        use = []
        for product, colname in PRODUCT_COL.items():
            vals = g(colname)
            recent = sum(1 for k in found if vals[k] and (tenant.today - datetime.strptime(vals[k], "%Y-%m-%d")).days <= 90)
            if recent:
                use.append((product, recent))
        quiet = sum(1 for k in found if not g("Tenant Activity Events")[k] or float(g("Tenant Activity Events")[k]) == 0)
        out.append({"level": "info", "title": "Recent use among the matched people: " + (", ".join(f"{p} {_pct(n, len(found))}" for p, n in use) if use else "no recorded activity in the last 90 days"),
                    "detail": f"From the audit, sign-in and Power BI sources Platform Manager has collected; {quiet:,} matched people have no recorded activity in any of them. A source that has not been collected shows as no use, so check Data sources before concluding.", "question": "how many rows where Tenant Activity Events is 0 and Tenant Found is Yes"})
        owners = sum(1 for k in found if g("Tenant Flows Owned")[k] and float(g("Tenant Flows Owned")[k]) > 0)
        if owners:
            flows = sum(float(g("Tenant Flows Owned")[k] or 0) for k in found)
            susp = sum(float(g("Tenant Suspended Flows Owned")[k] or 0) for k in found)
            out.append({"level": "warn" if susp else "info", "title": f"{owners:,} matched people own Power Automate flows ({flows:,.0f} in total, {susp:,.0f} suspended)", "detail": "Moving or removing these people affects those flows.", "question": "how many rows where Tenant Flows Owned over 0"})
        out += _agreement(t, plain, found, g)
    elif entity == "flow":
        st = Counter(g("Tenant Flow State")[k] for k in found)
        dis = sum(1 for k in found if g("Tenant Flow Owner Enabled")[k] == "Disabled")
        old = sum(1 for k in found if g("Tenant Flow Last Modified")[k] and (tenant.today - datetime.strptime(g("Tenant Flow Last Modified")[k], "%Y-%m-%d")).days > 180)
        out.append({"level": "warn" if st.get("Suspended") or dis else "info", "title": "State of the matched flows: " + ", ".join(f"{k or 'unknown'} {v:,}" for k, v in st.most_common(4)), "detail": f"{dis:,} are owned by a disabled account; {old:,} have not been edited in 180 days.", "question": "number of rows by Tenant Flow State"})
        env = Counter(g("Tenant Flow Environment")[k] for k in found)
        out.append({"level": "info", "title": "Environments of the matched flows: " + ", ".join(f"{k} ({v:,})" for k, v in env.most_common(3)), "detail": "", "question": "number of rows by Tenant Flow Environment"})
    elif entity == "app":
        dis = sum(1 for k in found if g("Tenant App Owner Enabled")[k] == "Disabled")
        shared = sum(float(g("Tenant App Shared Users")[k] or 0) for k in found)
        prem = sum(1 for k in found if g("Tenant App Premium")[k] == "Yes")
        out.append({"level": "warn" if dis else "info", "title": f"{dis:,} matched apps are owned by a disabled account; {prem:,} use premium connectors", "detail": f"They are shared with {shared:,.0f} people in total.", "question": "how many rows where Tenant App Owner Enabled is Disabled"})
    else:
        typ = Counter(g("Tenant Environment Type")[k] for k in found)
        out.append({"level": "info", "title": "Types of the matched environments: " + ", ".join(f"{k or 'unknown'} {v:,}" for k, v in typ.most_common(4)), "detail": "", "question": "number of rows by Tenant Environment Type"})
    return out


def _agreement(t, plain, found, g):
    """Where the file's own department, job title, status and licence columns disagree with the tenant's: the mismatches are the pattern."""
    out = []
    pairs = []
    for c in plain.profile():
        low = c["name"].lower()
        if c["role"] == "department" or re.search(r"^(department|dept)$", low):
            pairs.append((c["name"], "Tenant Department", "department"))
        elif re.search(r"job ?title|^title$|position", low):
            pairs.append((c["name"], "Tenant Job Title", "job title"))
        elif c["role"] == "status" and c["distinct"] <= 8:
            pairs.append((c["name"], "Tenant Account Enabled", "account status"))
        elif c["role"] == "license":
            pairs.append((c["name"], "Tenant Licences", "licence"))
    seen = set()
    for file_col, tenant_col, label in pairs:
        if tenant_col in seen:
            continue
        seen.add(tenant_col)
        fv, tv = t.strs(t.idx(file_col)), g(tenant_col)
        diff, comp, ex = 0, 0, Counter()
        for k in found:
            a, b = fv[k], tv[k]
            if not a:
                continue
            if tenant_col == "Tenant Account Enabled":
                sa = _status_value(a)
                if not sa:
                    continue
                same = sa == b
            elif tenant_col == "Tenant Licences":
                parts = [p.strip() for p in b.split(",") if p.strip()]
                same = any(_same(a, p) or _low(a) in _low(p) or _low(p) in _low(a) for p in parts) if parts else False
            else:
                same = _same(a, b)
            comp += 1
            if not same:
                diff += 1
                if len(ex) < 50:
                    ex[f"'{a}' in the file, '{b or 'none'}' in the tenant"] += 1
        if comp >= 5:
            out.append({"level": "warn" if diff * 10 >= comp else "info", "title": f"{diff:,} of {comp:,} matched rows have a different {label} than your tenant ('{file_col}')",
                        "detail": ("For example: " + "; ".join(k for k, _ in ex.most_common(3)) + ". Disagreement is common when the file comes from another system or an older export.") if diff else "They agree."})
    act = next((c for c in plain.profile() if c["role"] == "activity"), None)
    if act:
        fd, td = t.dates(t.idx(act["name"])), g("Tenant Last Sign-In")
        a = b = 0
        for k in found:
            tdate = datetime.strptime(td[k], "%Y-%m-%d") if td[k] else None
            f_recent = fd[k] is not None and (t.today - fd[k]).days <= 30
            t_recent = tdate is not None and (t.today - tdate).days <= 30
            t_old = tdate is None or (t.today - tdate).days > 90
            f_old = fd[k] is None or (t.today - fd[k]).days > 90
            a += f_recent and t_old
            b += f_old and t_recent
        if a or b:
            out.append({"level": "warn", "title": f"File and tenant disagree on activity for {a + b:,} matched rows", "detail": f"{a:,} look active in the file ('{act['name']}') with no tenant sign-in for 90 days; {b:,} look idle in the file but signed in to your tenant in the last 30 days. Different sources measure different things, so treat these as questions to ask."})
    return out
