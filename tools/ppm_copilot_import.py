"""Copilot activity for one person from a Purview audit search export (CSV), for periods the live feed cannot reach.

The Office 365 Management Activity API only keeps 7 days. An export from the Purview audit search page goes back much further, so one
person's own events can be imported here. Only rows for that exact address are kept; every other row in the file is counted and dropped,
and an address on the exclude list is refused. The kept events are trimmed to the fields the Copilot views read and stored in data/copilot_import.json
(git-ignored). Views rebuild that person's Copilot figures from them, so a later sync does not remove the older days.

    python tools/ppm_copilot_import.py --file export.csv --user first.last@example.com [--exclude admin-account@example.com] [--dry-run]
"""
import argparse
import csv
import io
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

import ppm_activity
import ppm_copilot

FILE = "copilot_import.json"
MAX_EVENTS = 20000
COLS = {"user": ("userid", "user", "userids", "userprincipalname", "upn"), "op": ("operation", "operations", "activity"),
        "when": ("creationdate", "creationtime", "date", "datetimeutc", "datetime"), "data": ("auditdata", "auditdatajson", "auditlogdata", "data"),
        "id": ("recordid", "id")}
_cache = {}


def _norm(h):
    return "".join(c for c in str(h).lower() if c.isalnum())


def _pick(header, names):
    wanted = [_norm(h) for h in header]
    for n in names:
        if n in wanted:
            return wanted.index(n)
    return None


def _trim(ev):
    """Only what ppm_activity reads from a Copilot event."""
    data = ev.get("CopilotEventData") if isinstance(ev.get("CopilotEventData"), dict) else {}
    d = {k: data[k] for k in ("AppHost", "ThreadId", "ConversationId", "TargetAgentName") if data.get(k)}
    d["Messages"] = [{"isPrompt": m.get("isPrompt"), "JailbreakDetected": bool(m.get("JailbreakDetected"))} for m in (data.get("Messages") or []) if isinstance(m, dict)][:200]
    d["AISystemPlugin"] = [{"Id": str(p.get("Id", ""))[:60], "Name": str(p.get("Name", ""))[:60]} for p in (data.get("AISystemPlugin") or []) if isinstance(p, dict)][:20]
    d["AccessedResources"] = [{"Type": str(r.get("Type", ""))[:40], "Name": str(r.get("Name", ""))[:80], "Status": str(r.get("Status", ""))[:40],
                               "Action": str(r.get("Action", ""))[:30], "Id": str(r.get("Id") or r.get("ID") or "")[:80]}
                              for r in (data.get("AccessedResources") or []) if isinstance(r, dict)][:50]
    found = ppm_activity.meters(data)
    if found:
        d["Meters"] = found
    d["ModelTransparencyDetails"] = [{"ModelName": str(m.get("ModelName", ""))[:40]} for m in (data.get("ModelTransparencyDetails") or []) if isinstance(m, dict)][:5]
    out = {"CreationTime": str(ev.get("CreationTime") or "")[:19], "Operation": ev.get("Operation"), "Workload": ev.get("Workload") or "Copilot",
           "CopilotEventData": d}
    for k in ("ClientIP", "IsSuccess", "ResultStatus", "AppIdentity", "AgentName"):
        if ev.get(k) not in (None, ""):
            out[k] = ev[k]
    return out


def parse_export(text, upn, exclude=()):
    """{"events": [...], "summary": {...}} for one address; ValueError when the file or the request cannot be used."""
    me = str(upn or "").strip().lower()
    if "@" not in me:
        raise ValueError("Give the person's full sign-in address.")
    if me in {str(e).strip().lower() for e in exclude}:
        raise ValueError("That address is on the exclude list.")
    csv.field_size_limit(2 ** 31 - 1)
    rows = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    header = next(rows, None) or []
    idx = {k: _pick(header, names) for k, names in COLS.items()}
    if idx["user"] is None and idx["data"] is None:
        raise ValueError("No user column or AuditData column was found. Export from the Purview audit search page and keep all columns.")
    if idx["data"] is None and (idx["op"] is None or idx["when"] is None):
        raise ValueError("The file has no AuditData column, so it needs both an Operation and a date column.")
    cell = lambda row, k: row[idx[k]] if idx[k] is not None and idx[k] < len(row) else ""
    events, seen, total, other, not_copilot, dup = [], set(), 0, 0, 0, 0
    for row in rows:
        if not any(row):
            continue
        total += 1
        ev = {}
        raw = cell(row, "data").strip()
        if raw:
            try:
                parsed = json.loads(raw)
                ev = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                ev = {}
        who = str(ev.get("UserId") or cell(row, "user")).strip().lower()
        if who != me:
            other += 1
            continue
        if not ev:
            ev = {"CreationTime": cell(row, "when")[:19], "Operation": cell(row, "op"), "Workload": "Copilot"}
        if not (ev.get("Workload") == "Copilot" or "copilot" in str(ev.get("Operation") or "").lower()):
            not_copilot += 1
            continue
        rid = str(ev.get("Id") or cell(row, "id") or "")
        if rid and rid in seen:
            dup += 1
            continue
        seen.add(rid)
        events.append(_trim(ev))
    events = events[:MAX_EVENTS]
    days = sorted(e["CreationTime"][:10] for e in events if e["CreationTime"])
    return {"events": events, "summary": {"rows": total, "otherPeople": other, "notCopilot": not_copilot, "duplicates": dup, "events": len(events),
                                          "interactions": sum(1 for e in events if e.get("Operation") == "CopilotInteraction"),
                                          "from": days[0] if days else None, "to": days[-1] if days else None,
                                          "hasDetail": any(e["CopilotEventData"].get("Messages") for e in events)}}


def load(data_dir):
    """The saved imports, re-read only when the file changes; None when nothing has been imported."""
    path = os.path.join(data_dir, FILE)
    try:
        m = os.stat(path).st_mtime
    except OSError:
        return None
    hit = _cache.get(path)
    if hit and hit[0] == m:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            store = json.load(f)
    except (OSError, ValueError):
        return None
    store["_mtime"] = m
    _cache[path] = (m, store)
    return store


def save(data_dir, upn, source, parsed, now=None):
    path = os.path.join(data_dir, FILE)
    store = {"users": {}}
    try:
        with open(path, encoding="utf-8") as f:
            store = json.load(f)
    except (OSError, ValueError):
        pass
    s = parsed["summary"]
    store.setdefault("users", {})[str(upn).strip().lower()] = {
        "imported": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"), "source": os.path.basename(source), "from": s["from"], "to": s["to"],
        "count": s["events"], "events": parsed["events"]}
    os.makedirs(data_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f)
    os.replace(tmp, path)
    _cache.pop(path, None)


def _bucket(upn, events, since=None):
    tmp = {}
    for ev in events:
        if since and str(ev.get("CreationTime") or "")[:10] < since:
            continue
        ppm_activity.add(tmp, upn, "copilot", ev)
    ppm_activity.finish(tmp)
    return (tmp.get(upn) or {}).get("copilot")


def overlay(detail, store):
    """`detail` with each imported person's Copilot bucket rebuilt from their export; everyone else is left as it is.

    The rebuilt bucket covers the whole export. `peerWindow` holds the same person's figures for just the days everyone else was read for,
    so the peer comparison is like for like. When the export ends before those days begin there is no overlap, so the person's last days of
    the same length are used instead and `peerWindow["shifted"]` says which days on each side.
    """
    users = (store or {}).get("users") or {}
    if not users or detail is None:
        return detail
    firsts, lasts = [], []
    for upn, groups in detail.items():
        m = None if upn in users else ppm_copilot.usage((groups or {}).get("copilot"))
        if m and m["interactions"] > 0 and m["first"]:
            firsts.append(m["first"])
            lasts.append(m["last"])
    since = min(firsts) if firsts else None
    until = max(lasts) if lasts else None
    out = dict(detail)
    for upn, u in users.items():
        events = u.get("events") or []
        full = _bucket(upn, events)
        if not full:
            continue
        full["imported"] = {k: u.get(k) for k in ("imported", "source", "from", "to", "count")}
        peer = _bucket(upn, events, since) if since else full
        shifted = None
        if since and not (peer or {}).get("usage"):
            shifted = _shifted_window(events, since, until)
            if shifted:
                peer = _bucket(upn, events, shifted["from"])
        full["peerWindow"] = {"usage": (peer or {}).get("usage"), "objects": (peer or {}).get("objects") or {}}
        if shifted:
            full["peerWindow"]["shifted"] = {**shifted, "peerFrom": since, "peerTo": until}
        out[upn] = {**(detail.get(upn) or {}), "copilot": full}
    return out


def _shifted_window(events, since, until):
    """The person's last days, as many as the peers were read for: {from, to, days}, or None when there is nothing to use."""
    try:
        n = (date.fromisoformat(until) - date.fromisoformat(since)).days + 1
        last = max(str(e.get("CreationTime") or "")[:10] for e in events)
        first = (date.fromisoformat(last) - timedelta(days=n - 1)).isoformat()
    except (TypeError, ValueError):
        return None
    return {"from": first, "to": last, "days": n}


def main(argv=None):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description="Import one person's Copilot events from a Purview audit search export (CSV).")
    ap.add_argument("--file", required=True)
    ap.add_argument("--user", required=True, help="the sign-in address whose events to keep; all other rows are dropped")
    ap.add_argument("--exclude", action="append", default=[], help="an address that must never be imported (repeatable)")
    ap.add_argument("--data-dir", default=os.path.join(root, "data"))
    ap.add_argument("--dry-run", action="store_true", help="read and report, save nothing")
    a = ap.parse_args(argv)
    with open(a.file, encoding="utf-8-sig", newline="") as f:
        text = f.read()
    try:
        parsed = parse_export(text, a.user, a.exclude)
    except ValueError as e:
        print("Not imported:", e)
        return 2
    s = parsed["summary"]
    print(f"Rows in file: {s['rows']}; kept for the requested address: {s['events']}; dropped (other people): {s['otherPeople']}; "
          f"dropped (not Copilot): {s['notCopilot']}; duplicates: {s['duplicates']}")
    print(f"Copilot interactions: {s['interactions']}; period: {s['from']} to {s['to']}; prompt detail present: {'yes' if s['hasDetail'] else 'no'}")
    if not s["events"]:
        print("Nothing to import for that address.")
        return 1
    if a.dry_run:
        print("Dry run: nothing saved.")
        return 0
    save(a.data_dir, a.user, a.file, parsed)
    print("Saved. Delete the export file when you are done: it holds this person's raw audit records.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
