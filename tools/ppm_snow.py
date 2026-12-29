"""ServiceNow as a read-only data source: ticket analytics for the groups you work in, and the vendor and contract records you may read.

Every call is a GET to the Table API of one instance (https only). Nothing is created, changed or deleted in ServiceNow, and what the account may
read is decided by ServiceNow's own access rules: a table the account cannot read is reported as such, never worked around.

Stored data holds counts, dates, states, priorities, categories, group names and ticket numbers. Ticket text (descriptions, comments, caller
names) is read only to count topics and is dropped before anything is stored. Table and field names marked "unverified" below follow ServiceNow's
documentation and have not been checked against this instance: the Tables page shows what was actually readable.

Config "servicenow": {"instance": "https://<name>.service-now.com", "days": 90, "maxRows": 5000, "groups": [] (names; default: every group you belong to)}.
The account comes from the environment variables PPM_SNOW_USER and PPM_SNOW_PASSWORD, which the start script fills from a DPAPI-encrypted file
(scripts\\Save-ServiceNowCredential.ps1). They are never logged, stored in the config or returned by the API.
"""
import base64
import json
import logging
import os
import re
import urllib.parse
from collections import Counter
from datetime import datetime, timedelta, timezone

import ppm_http
from ppm_http import ApiError

log = logging.getLogger("ppm.snow")

HOST_RE = re.compile(r"^https://[a-z0-9][a-z0-9.\-]{1,100}\.(?:service-now\.com|servicenowservices\.com|servicenow\.com)/?$", re.I)
TABLE_RE = re.compile(r"^[a-z0-9_]{1,80}$")
PAGE = 1000
TOPICS = {  # counted in ticket text, then the text is dropped
    "Power BI": r"power ?bi", "Power Automate": r"power ?automate|\bflow\b", "Power Apps": r"power ?apps?", "Copilot": r"copilot", "Teams": r"\bteams\b",
    "SharePoint": r"sharepoint", "OneDrive": r"onedrive", "Outlook / Exchange": r"outlook|exchange|mailbox", "Licence request": r"licen[sc]e|subscription",
    "Access / permissions": r"access|permission|role\b", "Password / sign-in": r"password|sign.?in|log.?in|mfa|authenticator", "Dynamics": r"dynamics|dataverse",
}
PROBE = (("incident", "Incidents"), ("sc_req_item", "Requested items"), ("sc_task", "Catalog tasks"), ("change_request", "Changes"), ("problem", "Problems"),
         ("sys_user_group", "Groups"), ("sys_user_grmember", "Group members"), ("core_company", "Companies and vendors"), ("ast_contract", "Contracts (Contract Management)"),
         ("alm_license", "Software licences"), ("cmdb_software_product_model", "Software product models"), ("cmdb_ci_service", "Business services"), ("kb_knowledge", "Knowledge articles"))


def settings(cfg, env=os.environ.get):
    """(instance, user, password, config) or an ApiError saying what is missing. The password never leaves this tuple."""
    c = (cfg or {}).get("servicenow") or {}
    inst = str(c.get("instance") or "").strip()
    if not HOST_RE.match(inst):
        raise ApiError(400, 'Set servicenow.instance in the config to your instance address, such as "https://yourcompany.service-now.com".')
    user, pw = env("PPM_SNOW_USER"), env("PPM_SNOW_PASSWORD")
    if not user or not pw:
        raise ApiError(400, "No ServiceNow account is saved for the service. Run scripts\\Save-ServiceNowCredential.ps1 as the account that runs Platform Manager, then restart it.")
    if re.search(r"[\^\r\n]", user):
        raise ApiError(400, "The saved ServiceNow user name is not valid.")
    return inst.rstrip("/"), user, pw, c


class Client:
    """Table API reads for one instance. `fetch(url, headers)` -> (status, body, headers); replaced in tests."""

    def __init__(self, instance, user, password, fetch=None):
        self.base = instance
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.fetch = fetch or self._fetch

    def _fetch(self, url, headers):
        return ppm_http.http("GET", url, headers=headers, timeout=60, retries=2)

    def get(self, table, query="", fields="", limit=PAGE, offset=0, display=False):
        if not TABLE_RE.match(table):
            raise ApiError(400, "That table name is not valid.")
        q = {"sysparm_limit": str(int(limit)), "sysparm_offset": str(int(offset)), "sysparm_exclude_reference_link": "true"}
        if query:
            q["sysparm_query"] = query
        if fields:
            q["sysparm_fields"] = fields
        if display:
            q["sysparm_display_value"] = "all"
        url = f"{self.base}/api/now/table/{table}?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)
        status, body, hdrs = self.fetch(url, {"Authorization": self.auth, "Accept": "application/json"})
        try:
            rows = json.loads(body).get("result", [])
        except (ValueError, AttributeError):
            raise ApiError(502, "ServiceNow did not answer with data. The address may be wrong, or sign-in may be required.") from None
        total = None
        try:
            total = int((hdrs or {}).get("X-Total-Count"))
        except (TypeError, ValueError):
            pass
        return rows if isinstance(rows, list) else [], total

    def pages(self, table, query="", fields="", cap=5000, display=False):
        out, off = [], 0
        while len(out) < cap:
            want = min(PAGE, cap - len(out))
            rows, _ = self.get(table, query, fields, want, off, display)
            out += rows
            if len(rows) < want:
                break
            off += len(rows)
        return out


def val(f):
    """A field's raw value, whether it came back plain or as {display_value, value}."""
    return f.get("value") if isinstance(f, dict) else f


def disp(f):
    return (f.get("display_value") or f.get("value") or "") if isinstance(f, dict) else (f or "")


def when(s):
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def probe(client):
    """Which of the usual tables this account can read. 200 with rows is readable; 403 is no access; 400 or 404 is a table this instance does not have."""
    out = []
    for name, label in PROBE:
        try:
            rows, total = client.get(name, fields="sys_id", limit=1)
            out.append({"table": name, "label": label, "state": "readable", "rows": total if total is not None else len(rows)})
        except ApiError as e:
            state = "no access" if e.status in (401, 403) else "not available" if e.status in (400, 404) else "error"
            out.append({"table": name, "label": label, "state": state, "detail": str(e)[:120] if state == "error" else ""})
    return out


# ------------------------------------------------------------------ analytics (pure)

def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else xs[n // 2] if n % 2 else round((xs[n // 2 - 1] + xs[n // 2]) / 2, 1)


def summarize(rows, now, days=90, texts=None):
    """Counts and timings for a set of tickets. Each row: number, state, priority, opened, resolved, category, group, service. `texts` is {number: text} used only to count topics."""
    window = now - timedelta(days=days)
    opened = [(r, when(r.get("opened"))) for r in rows]
    open_rows = [r for r in rows if not r.get("resolved")]
    recent = [r for r, o in opened if o and o >= window]
    resolved = [(r, when(r.get("opened")), when(r.get("resolved"))) for r in rows if r.get("resolved")]
    done_recent = [(r, a, b) for r, a, b in resolved if a and b and b >= window and b >= a]
    ttr = [(b - a).total_seconds() / 86400 for _, a, b in done_recent]
    ages = [(now - when(r.get("opened"))).days for r in open_rows if when(r.get("opened"))]
    weeks = {}
    for r, o in opened:
        if o and o >= now - timedelta(weeks=12):
            k = (o - timedelta(days=o.weekday())).strftime("%Y-%m-%d")
            weeks.setdefault(k, {"week": k, "opened": 0, "resolved": 0})["opened"] += 1
    for _, a, b in resolved:
        if b and b >= now - timedelta(weeks=12):
            k = (b - timedelta(days=b.weekday())).strftime("%Y-%m-%d")
            weeks.setdefault(k, {"week": k, "opened": 0, "resolved": 0})["resolved"] += 1
    top = lambda key, n=8, src=recent: [{"name": k or "(none)", "count": c} for k, c in Counter(str(r.get(key) or "") for r in src).most_common(n)]  # noqa: E731
    topics = Counter()
    for r in recent:
        t = (texts or {}).get(r.get("number"), "").lower()
        for name, rx in TOPICS.items():
            if t and re.search(rx, t):
                topics[name] += 1
    return {"open": len(open_rows), "openedRecent": len(recent), "resolvedRecent": len(done_recent), "days": days,
            "medianDaysToResolve": _median(ttr), "oldestOpenDays": max(ages) if ages else None,
            "openOver30": sum(1 for a in ages if a > 30), "openOver90": sum(1 for a in ages if a > 90),
            "byPriority": [{"name": k or "(none)", "count": c} for k, c in sorted(Counter(str(r.get("priority") or "") for r in recent).items())],
            "byState": [{"name": k or "(none)", "count": c} for k, c in sorted(Counter(str(r.get("state") or "") for r in rows).items())],
            "byCategory": top("category"), "byService": top("service"), "byGroup": top("group"),
            "weekly": sorted(weeks.values(), key=lambda w: w["week"]), "topics": [{"name": k, "count": c} for k, c in topics.most_common()]}


# ------------------------------------------------------------------ what to add to the contract register

def _money(v):
    try:
        return round(float(str(v).replace(",", "").replace("$", "")), 2)
    except (TypeError, ValueError):
        return None


def register_candidates(contracts, vendors):
    """ServiceNow contract and vendor rows as register entries (not yet saved). Field names of ast_contract are unverified."""
    out = []
    for c in contracts:
        ends = str(c.get("ends") or "")[:10]
        starts = str(c.get("starts") or "")[:10]
        out.append({"snowId": c.get("sys_id") or c.get("number"), "vendor": c.get("vendor") or "", "contract": {k: v for k, v in {
            "title": c.get("short_description") or c.get("number"), "number": c.get("number"), "effectiveDate": starts if re.fullmatch(r"\d{4}-\d\d-\d\d", starts) else None,
            "endDate": ends if re.fullmatch(r"\d{4}-\d\d-\d\d", ends) else None, "annualValue": _money(c.get("payment_amount")),
            "status": "Active" if str(c.get("state") or "").lower() in ("active", "") else "Terminated" if str(c.get("state") or "").lower() in ("expired", "cancelled", "canceled", "terminated") else "Draft"}.items() if v}})
    return {"contracts": out, "vendors": [{"snowId": v.get("sys_id") or v.get("name"), "name": v.get("name"), "website": v.get("website") or ""} for v in vendors if v.get("name")]}


# ------------------------------------------------------------------ the collector

def collect(ctx, fetch=None, now=None, env=os.environ.get):
    inst, user, pw, c = settings(ctx.cfg, env)
    client = Client(inst, user, pw, fetch)
    now = now or datetime.now(timezone.utc)
    days = max(7, min(int(c.get("days") or 90), 365))
    cap = max(500, min(int(c.get("maxRows") or 5000), 20000))
    warnings = []
    tables = probe(client)
    readable = {t["table"] for t in tables if t["state"] == "readable"}
    if not readable:
        raise ApiError(403, "This ServiceNow account could not read any of the usual tables. Check the address, the account and its roles.")
    me = {}
    try:
        rows, _ = client.get("sys_user", f"user_name={user}^ORemail={user}", "sys_id,name,department,title", 1, display=True)
        if rows:
            me = {"name": disp(rows[0].get("name")), "department": disp(rows[0].get("department")), "title": disp(rows[0].get("title"))}
            uid = val(rows[0].get("sys_id"))
        else:
            uid = None
    except ApiError as e:
        uid = None
        warnings.append(f"Your own user record could not be read ({e}); groups were taken from the config.")
    groups = []
    if uid and "sys_user_grmember" in readable:
        try:
            gm = client.pages("sys_user_grmember", f"user={uid}", "group", 500, display=True)
            groups = [{"id": val(g.get("group")), "name": disp(g.get("group"))} for g in gm if val(g.get("group"))]
        except ApiError as e:
            warnings.append(f"Your groups could not be read: {e}")
    wanted = [str(x).lower() for x in (c.get("groups") or [])]
    if wanted:
        groups = [g for g in groups if g["name"].lower() in wanted]
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    data = {"instance": inst.split("//", 1)[1], "me": me, "groups": [g["name"] for g in groups], "tables": tables, "days": days, "tickets": {}}
    ids = ",".join(g["id"] for g in groups)
    for table, label in (("incident", "Incidents"), ("sc_req_item", "Requested items"), ("change_request", "Changes"), ("problem", "Problems")):
        if table not in readable or not ids:
            continue
        try:
            q = f"assignment_groupIN{ids}^active=true^ORsys_created_on>={since}"  # in my groups AND (still open OR created in the window)
            raw = client.pages(table, q, "number,state,priority,opened_at,resolved_at,closed_at,category,assignment_group,business_service,cmdb_ci,short_description", cap, display=True)
        except ApiError as e:
            warnings.append(f"{label}: {e}")
            continue
        rows, texts = [], {}
        for r in raw:
            num = val(r.get("number"))
            rows.append({"number": num, "state": disp(r.get("state")), "priority": disp(r.get("priority")), "opened": val(r.get("opened_at")), "resolved": val(r.get("resolved_at")) or val(r.get("closed_at")),
                         "category": disp(r.get("category")), "group": disp(r.get("assignment_group")), "service": disp(r.get("business_service")) or disp(r.get("cmdb_ci"))})
            texts[num] = disp(r.get("short_description"))
        s = summarize(rows, now, days, texts)  # the text is used for counting topics here and goes no further
        s.update(label=label, table=table, rowsRead=len(rows), capped=len(rows) >= cap)
        data["tickets"][table] = s
        if len(rows) >= cap:
            warnings.append(f"{label}: stopped at {cap} rows; raise servicenow.maxRows to read more.")
    if not ids:
        warnings.append("No ServiceNow groups were found for this account, so no tickets were read.")
    contracts, vendors = [], []
    if "ast_contract" in readable:
        try:
            contracts = [{k: disp(v) if k in ("vendor", "state") else val(v) for k, v in r.items()}
                         for r in client.pages("ast_contract", "", "sys_id,number,short_description,vendor,starts,ends,state,payment_amount", 2000, display=True)]
        except ApiError as e:
            warnings.append(f"Contracts: {e}")
    if "core_company" in readable:
        try:
            vendors = [{k: val(v) for k, v in r.items()} for r in client.pages("core_company", "vendor=true", "sys_id,name,website", 3000)]
        except ApiError as e:
            warnings.append(f"Vendors: {e}")
    data["candidates"] = register_candidates(contracts, vendors)
    data["warnings"] = warnings
    tk = data["tickets"]
    data["counts"] = {"tablesReadable": len(readable), "groups": len(groups), "openTickets": sum(t["open"] for t in tk.values()), "contracts": len(contracts), "vendors": len(vendors)}
    return data
