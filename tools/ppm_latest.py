"""Latest activity per product: what happened most recently, from the newest events Platform Manager has read.

Each product's main page leads with this panel instead of only counts of licences and inventory. It is assembled from data the collectors already keep: the audit log and its per-person recent events,
the Power Automate run history, the Dataverse flow runs, the Power BI activity log and the sign-in logs. Pure functions over the hub's data dict. A source that has not been read leaves its tiles out and
says so; nothing is guessed. Times are returned as UTC with a Z so a browser shows them in local time.
"""
import heapq
from collections import Counter
from datetime import datetime, timedelta, timezone

import ppm_activity

PRODUCTS = ("powerplatform", "m365", "powerbi", "sharepoint", "copilot", "dynamics")
AUDIT = {
    "m365": {"title": "Latest Microsoft 365 activity", "workloads": None, "group": None, "unit": "audit events"},
    "sharepoint": {"title": "Latest SharePoint and OneDrive activity", "workloads": ["SharePoint", "OneDrive"], "group": "sharepoint", "unit": "SharePoint and OneDrive events"},
    "copilot": {"title": "Latest Copilot activity", "workloads": ["Copilot"], "group": "copilot", "unit": "Copilot events"},
}
EVENT_ROWS = 15


def _n(s):
    return str(s or "")[:19]


def _z(s):
    s = _n(s)
    return s + "Z" if s else None


def _dt(s):
    try:
        return datetime.strptime(_n(s).replace(" ", "T"), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _max(*times):
    found = [_n(t) for t in times if t]
    return max(found) if found else ""


def _now(now):
    return (now or datetime.now(timezone.utc)).replace(tzinfo=None)


def _tile(label, value=None, note="", time=None, tone=""):
    return {"label": label, "value": value, "time": _z(time) if time else None, "note": note, "tone": tone}


def _table(title, columns, rows, note=""):
    return {"title": title, "columns": [{"label": c, "type": t} for c, t in columns], "rows": rows, "note": note}


def _panel(kind, title, tiles=(), per_day=None, tables=(), notes=(), available=True, reason=""):
    return {"product": kind, "title": title, "available": available, "reason": reason, "tiles": list(tiles), "perDay": per_day, "tables": [t for t in tables if t["rows"]], "notes": [n for n in notes if n]}


def _unavailable(kind, title, reason):
    return _panel(kind, title, available=False, reason=reason)


def _short(s, n=110):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _events(store, group, cap=400):
    """The newest events of one group across everyone: each person's kept recent events, newest first."""
    out = []
    for upn, groups in (store or {}).items():
        b = groups.get(group)
        for e in (b or {}).get("recent") or []:
            out.append((_n(e.get("time")), upn, e))
    return [{**e, "who": upn, "time": t} for t, upn, e in heapq.nlargest(cap, out, key=lambda x: x[0])]


def _raw_recent(audit, workloads):
    return [{"time": _n(r.get("time")), "who": r.get("user", ""), "op": r.get("operation") or "?", "object": r.get("workload") or "", "result": r.get("result") or ""} for r in (audit or {}).get("recent", [])
            if workloads is None or r.get("workload") in workloads]


def _day_rows(by_day, now, days=7, keys=("events",)):
    today = now.date()
    rows = []
    for back in range(days - 1, -1, -1):
        d = str(today - timedelta(days=back))
        if d in by_day:
            rows.append({"date": d, **{k: by_day[d].get(k, 0) for k in keys}})
    return rows


def _problem(e):
    return ppm_activity.is_problem({"result": e.get("result"), "op": e.get("op"), "detail": e.get("detail")})


def _event_rows(events, limit=EVENT_ROWS):
    return [[_z(e["time"]), e.get("who", ""), e.get("op", ""), _short(e.get("object", ""), 80), _short(e.get("detail") or e.get("result") or "", 120)] for e in events[:limit]]


EVENT_COLS = [("Time", "time"), ("Who", "text"), ("What", "text"), ("Where", "text"), ("Result", "text")]


# ---- audit-based products

def audit_panel(kind, data, now):
    spec = AUDIT[kind]
    audit = (data.get("purview") or {}).get("audit")
    users = data.get("_audit_users") or {}
    if not audit and not users:
        return _unavailable(kind, spec["title"], "The audit log has not been collected yet, so there are no events to show.")
    ws = set(spec["workloads"]) if spec["workloads"] else None
    audit = audit or {}
    per_w = {}
    for upn, apps in users.items():
        for w, v in apps.items():
            if ws is None or w in ws:
                p = per_w.setdefault(w, {"last": "", "people": 0, "events": 0})
                p["people"] += 1
                p["events"] += v.get("count") or 0
                p["last"] = _max(p["last"], v.get("last"))
    events = _events(data.get("_audit_detail"), spec["group"]) if spec["group"] else []
    if not events:
        events = _raw_recent(audit, ws)
        events.sort(key=lambda e: e["time"], reverse=True)
    last = _max(*(p["last"] for p in per_w.values()), events[0]["time"] if events else "")
    people = len({u for u, apps in users.items() if any(ws is None or w in ws for w in apps)})
    bad = [e for e in events if _problem(e)]
    pdw = audit.get("perDayByWorkload")
    by_day = None
    if pdw is not None:
        by_day = {}
        for w, rows in pdw.items():
            if ws is None or w in ws:
                for r in rows:
                    by_day.setdefault(r["date"], {"events": 0})["events"] += r["count"]
    partial = by_day is None
    if partial:
        by_day = {}
        for e in events:
            by_day.setdefault(e["time"][:10], {"events": 0})["events"] += 1
    rows = _day_rows(by_day, now)
    today, yday = str(now.date()), str(now.date() - timedelta(days=1))
    ops = [o for o in audit.get("byOperation", []) if ws is None or o["workload"] in ws][:5]
    tiles = [_tile("Latest event", time=last, note=(", ".join(x for x in (events[0].get("op", ""), events[0].get("object", "")) if x) if events else "newest time anyone was seen in these apps")) if last else _tile("Latest event", "none yet", "no events read"),
             _tile("Events today (UTC)", f"{by_day.get(today, {}).get('events', 0):,}", f"yesterday {by_day.get(yday, {}).get('events', 0):,}" + (" (counted from the newest events only)" if partial else "")),
             _tile("People active", f"{people:,}", "distinct people with events in the audit period"),
             _tile("Failed or blocked", f"{len(bad):,}", (f"newest at {_n(bad[0]['time'])[:16].replace('T', ' ')} UTC: {_short(bad[0].get('detail') or bad[0].get('op'), 70)}" if bad else f"none in the newest {len(events)} events"), tone="warn" if bad else "ok")]
    if ops:
        tiles.append(_tile("Most frequent operation", ops[0]["operation"], f"{ops[0]['count']:,} events in the audit period"))
    tables = []
    if ws is None and per_w:
        tables.append(_table("Latest event by app", [("App", "app"), ("Last event", "time"), ("Events in the period", "number"), ("People", "number")],
                             [[w, _z(p["last"]), p["events"], p["people"]] for w, p in sorted(per_w.items(), key=lambda kv: kv[1]["last"], reverse=True)[:15]]))
    tables.append(_table("Latest events", EVENT_COLS, _event_rows(events)))
    if bad:
        tables.append(_table("Latest failed or blocked", EVENT_COLS, _event_rows(bad, 8)))
    if kind == "copilot" and events:
        where = Counter(e.get("object") or "Copilot" for e in events)
        tables.append(_table("Where Copilot was used (newest events)", [("App", "text"), ("Events", "number")], [[k, v] for k, v in where.most_common(8)]))
    if ops and kind != "m365":
        tables.append(_table("Most frequent operations", [("Operation", "text"), ("Events", "number")], [[o["operation"], o["count"]] for o in ops]))
    notes = ["From the Purview audit log as of the last sync; events reach the audit log up to a few hours after they happen.",
             "Counts per day appear after the next daily sync." if partial else None,
             "The audit read hit its blob limit, so counts are a sample of the period." if audit.get("truncated") else None]
    return _panel(kind, spec["title"], tiles, {"series": ["events"], "label": f"{spec['unit'].capitalize()} per day (UTC)", "rows": rows} if rows else None, tables, notes)


# ---- Power Platform: flow runs and portal use

def powerplatform_panel(data, now):
    title = "Latest Power Platform activity"
    platform = data.get("platform") or {}
    flows = platform.get("flows") or []
    dv = data.get("dataverse") or {}
    fruns, fhist = data.get("_flowruns") or {}, data.get("_flowhistory") or {}
    usage = data.get("usage") or {}
    events = _events(data.get("_audit_detail"), "powerplatform")
    if not (flows or dv or fruns or fhist or usage or events):
        return _unavailable("powerplatform", title, "No flow, run or sign-in data has been collected yet.")
    name = {str(f.get("id", "")).lower(): f for f in flows}
    latest_run, latest_flow = "", ""
    for fid, ri in list(fruns.items()) + list(fhist.items()):
        t = _n((ri or {}).get("lastRun"))
        if t > latest_run:
            latest_run, latest_flow = t, (name.get(fid) or {}).get("name") or ""
    for r in dv.get("recent") or []:
        if _n(r.get("time")) > latest_run:
            latest_run, latest_flow = _n(r["time"]), r.get("name") or latest_flow
    envs = dv.get("environments") or []
    by_status = Counter()
    for e in envs:
        by_status.update(e.get("byStatus") or {})
    runs, failed_dv = sum(by_status.values()), sum(v for k, v in by_status.items() if k.lower() == "failed")
    ok = sum(v for k, v in by_status.items() if k.lower() == "succeeded")
    failing = [f for f in flows if (f.get("failed28") or 0) > 0 or f.get("lastFailed")]
    failing.sort(key=lambda f: _n(f.get("lastFailed")), reverse=True)
    last_fail = failing[0] if failing else None
    susp = [f for f in flows if f.get("state") == "Suspended"]
    tiles = [_tile("Latest flow run", time=latest_run, note=latest_flow or "the newest run any flow was seen to have") if latest_run else _tile("Latest flow run", "not read", "run history has not been collected yet"),
             _tile(f"Flow runs, last {dv.get('days', 7)} days", f"{runs:,}", f"{100.0 * ok / runs:.0f}% succeeded" + (f" across {len(envs)} environment(s) read from Dataverse" if envs else ""), tone="ok" if runs and ok * 100 >= runs * 95 else "warn") if runs
             else _tile("Flow runs", "not read", "the Dataverse run table has not been read (it only covers solution flows)")]
    if runs:
        tiles.append(_tile("Failed runs", f"{failed_dv:,}", f"flows with failed runs in the service history (28 days): {len(failing):,}", tone="warn" if failed_dv else "ok"))
    elif fhist:
        tiles.append(_tile("Flows with failed runs", f"{len(failing):,}", f"of {len(fhist):,} flows checked, last 28 days", tone="warn" if failing else "ok"))
    if last_fail:
        tiles.append(_tile("Latest failure", time=last_fail.get("lastFailed"), note=f"{last_fail.get('name', '')}: {_short(last_fail.get('lastError'), 80)}", tone="warn"))
    if flows:
        tiles.append(_tile("Suspended flows", f"{len(susp):,}", f"of {len(flows):,} flows", tone="warn" if susp else "ok"))
    days = usage.get("perDay") or []
    if days:
        d = days[-1]
        tiles.append(_tile("Portal sign-ins, latest day", f"{sum(v for k, v in d.items() if k != 'date'):,}", f"{d['date']}, Power Apps and Power Automate portals; {usage.get('uniqueUsers', 0):,} people in {usage.get('days', '')} days"))
    if events:
        tiles.append(_tile("Latest flow or app event", time=events[0]["time"], note=f"{events[0].get('op', '')}: {_short(events[0].get('object'), 50)}"))
    per_day = None
    dvd = dv.get("perDay") or []
    if dvd:
        per_day = {"series": ["runs", "failed"], "label": "Flow runs per day (Dataverse, UTC)", "rows": [{"date": r["date"], "runs": r["runs"] - r.get("failed", 0), "failed": r.get("failed", 0)} for r in dvd][-14:]}
    elif days:
        per_day = {"series": ["signIns"], "label": "Portal sign-ins per day", "rows": [{"date": d["date"], "signIns": sum(v for k, v in d.items() if k != "date")} for d in days][-14:]}
    tables = [
        _table("Latest failed flow runs", [("Flow", "text"), ("Environment", "text"), ("Owner", "text"), ("Last failed", "time"), ("Failed in 28 days", "number"), ("Last error", "text")],
               [[f.get("name", ""), f.get("envName", ""), f.get("owner", ""), _z(f.get("lastFailed")), f.get("failed28") or 0, _short(f.get("lastError"), 120)] for f in failing[:10]]),
        _table("Latest runs (Dataverse)", [("Started", "time"), ("Flow", "text"), ("Status", "text"), ("Took", "text"), ("Error", "text")],
               [[_z(r.get("time")), r.get("name", ""), r.get("status", ""), r.get("took", ""), _short(r.get("error"), 100)] for r in (dv.get("recent") or [])[:10]]),
        _table("Flows with the most runs", [("Flow", "text"), ("Runs", "number"), ("Failed", "number")],
               [[f.get("name", ""), f.get("runs", 0), f.get("failed", 0)] for f in sorted((x for e in envs for x in e.get("topFlows") or []), key=lambda x: -x.get("runs", 0))[:8]]),
        _table("Latest flow and app events (audit log)", EVENT_COLS, _event_rows(events, 10)),
    ]
    notes = ["Run counts come from the Dataverse flow run table (about 7 days, solution flows only); failures for every flow come from the Power Automate run history (28 days). Both are read at the daily sync.",
             "Per-day runs and the latest-runs table appear after the next daily sync." if runs and not dvd else None]
    return _panel("powerplatform", title, tiles, per_day, tables, notes)


# ---- Power BI

def powerbi_panel(data, now):
    title = "Latest Power BI activity"
    pb = data.get("powerbi") or {}
    users = data.get("_pbi_users") or {}
    if not pb and not users:
        return _unavailable("powerbi", title, "The Power BI activity log has not been collected yet.")
    detail = data.get("_pbi_detail") or {}
    events = _events(detail, "powerbi")
    last = _max(*(v.get("last") for v in users.values()), events[0]["time"] if events else "")
    bad = [e for e in events if _problem(e)]
    pd = pb.get("perDay") or []
    today = next((r for r in pd if r["date"] == str(now.date())), None)
    top = (pb.get("byActivity") or [None])[0]
    tiles = [_tile("Latest activity", time=last, note=(f"{events[0].get('op', '')}: {_short(events[0].get('object'), 50)}" if events else "newest time anyone used Power BI")) if last else _tile("Latest activity", "none yet", "no events read"),
             _tile("Events today (UTC)", f"{(today or {}).get('count', 0):,}", f"{pb.get('activities', 0):,} in the last {len(pd)} days"),
             _tile("People active", f"{len(users):,}", "distinct people in the activity window"),
             _tile("Failed or blocked", f"{len(bad):,}", (f"{_short(bad[0].get('detail') or bad[0].get('op'), 80)}" if bad else f"none in the newest {len(events)} events"), tone="warn" if bad else "ok")]
    if top:
        tiles.append(_tile("Most frequent activity", top["activity"], f"{top['count']:,} events"))
    caps = pb.get("capacities") or []
    if caps:
        off = [c for c in caps if str(c.get("state")) not in ("Active", "None", "")]
        tiles.append(_tile("Capacities", f"{len(caps):,}", f"{len(off)} not active" if off else "all active", tone="warn" if off else "ok"))
    cols = [("Time", "time"), ("Who", "text"), ("Activity", "text"), ("Item", "text"), ("Result", "text")]
    tables = [_table("Latest events", cols, _event_rows(events)), _table("Latest failed or blocked", cols, _event_rows(bad, 8)),
              _table("Most frequent activities", [("Activity", "text"), ("Events", "number")], [[a["activity"], a["count"]] for a in (pb.get("byActivity") or [])[:8]])]
    return _panel("powerbi", title, tiles, {"series": ["count"], "label": "Power BI events per day (UTC)", "rows": pd[-14:]} if pd else None, tables,
                  ["From the Power BI activity log, read at the daily sync for the last few days."])


# ---- Dynamics 365: sign-ins to Dataverse, and any Dynamics audit events

def dynamics_panel(data, signins, now):
    title = "Latest Dynamics 365 activity"
    dyn = (signins or {}).get("dynamics") or {}
    events = _events(data.get("_audit_detail"), "dynamics")
    users = dyn.get("users") or {}
    if not users and not events:
        return _unavailable("dynamics", title, "No Dynamics 365 sign-in or audit data has been collected. Turn on the productusage module for Dynamics, or upload an Entra sign-in log export on the Renewal documents tab of Validate renewal decisions.")
    last_users = sorted(users.items(), key=lambda kv: _n(kv[1].get("last")), reverse=True)
    last = _max(*(v.get("last") for v in users.values()), events[0]["time"] if events else "")

    def since(hours):
        cut = _n((now - timedelta(hours=hours)).isoformat())
        return sum(1 for v in users.values() if _n(v.get("last")) >= cut)
    tiles = [_tile("Latest Dynamics activity", time=last, note=(f"sign-in to {last_users[0][1].get('app') or 'Dataverse'}" if last_users and _n(last_users[0][1].get("last")) == _n(last) else (events[0].get("op", "") if events else ""))) if last else _tile("Latest Dynamics activity", "none yet")]
    if users:
        tiles += [_tile("People signed in, last 24 hours", f"{since(24):,}", f"{since(24 * 7):,} in the last 7 days"),
                  _tile("People in the window", f"{len(users):,}", f"{dyn.get('events', 0):,} sign-ins from {_n(dyn.get('from'))[:10]} to {_n(dyn.get('to'))[:10]}")]
    if events:
        bad = [e for e in events if _problem(e)]
        tiles.append(_tile("Failed or blocked (audit)", f"{len(bad):,}", f"in the newest {len(events)} Dynamics audit events", tone="warn" if bad else "ok"))
    tables = [_table("Latest sign-ins", [("Who", "text"), ("Last sign-in", "time"), ("App", "text"), ("Sign-ins in the window", "number")],
                     [[u, _z(v.get("last")), v.get("app", ""), v.get("count", 0)] for u, v in last_users[:12]]),
              _table("Latest Dynamics audit events", EVENT_COLS, _event_rows(events, 10))]
    src = ", ".join(dyn.get("sources") or []) or dyn.get("source") or "Entra sign-in logs"
    return _panel("dynamics", title, tiles, None, tables, [f"Sign-ins come from {src}. Entra keeps sign-in logs for 30 days, so this shows recent use only."])


def build(kind, data, signins=None, now=None):
    """The latest-activity panel for one product: {product, title, available, reason, tiles, perDay, tables, notes}."""
    now = _now(now)
    if kind in AUDIT:
        return audit_panel(kind, data, now)
    if kind == "powerplatform":
        return powerplatform_panel(data, now)
    if kind == "powerbi":
        return powerbi_panel(data, now)
    if kind == "dynamics":
        return dynamics_panel(data, signins, now)
    raise ValueError("Choose one of: " + ", ".join(PRODUCTS))
