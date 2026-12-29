"""Resource capacity planner (Microsoft 365 > Plan): resource groups, people, time off, projects and who works on what.

A team lead keeps one or more resource groups (like boards). Each group has people found in the company directory, the time off of each person, and
projects with a relative effort score, a priority score, a target date, a status and an hours estimate. Allocations give a person some hours a week on a
project between two dates. Everything is typed in by the lead: nothing here reads or changes a Microsoft service.

The arithmetic is plain and the same everywhere: a person has `hoursPerWeek` (40) spread over Monday to Friday, a day of time off has no hours, and an
hour costs `annualSalary / (52 * hoursPerWeek)` ($100,000 a year is $48.08 an hour). Cost is salary only: no benefits, overhead or tools.
Pure functions do the sums; `Service` holds the rules about who may see and change what (a group's leads and viewers, and administrators).
"""
import json
import logging
import os
import threading
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import ppm_ai
import ppm_rdpsync
from ppm_http import ApiError

log = logging.getLogger("ppm.capacity")

STATUSES = ("Not started", "In progress", "On hold", "At risk", "Completed", "Cancelled")
OPEN = frozenset(("Not started", "In progress", "On hold", "At risk"))
OFF_KINDS = ("Vacation", "Holiday", "Sick leave", "Personal day", "Training", "Other")
LIMITS = {"groups": 300, "people": 300, "projects": 500, "timeOff": 6000, "allocations": 6000}  # all but groups are per group
# Company holidays (first day, last day) from the 2027 Payroll & Holiday Dates calendar. Every person in the planner is given these as time off; add the next year's here.
COMPANY_HOLIDAYS = (
    ("2027-01-01", "2027-01-01"), ("2027-01-18", "2027-01-18"), ("2027-05-31", "2027-05-31"), ("2027-07-05", "2027-07-05"), ("2027-09-06", "2027-09-06"),
    ("2027-11-25", "2027-11-26"), ("2027-12-23", "2027-12-24"), ("2027-12-31", "2027-12-31"),
)
HOLIDAY_NOTE = "Company holiday"
MAX_SPAN = 1100  # days one allocation or period may cover
DEFAULT_SALARY, DEFAULT_HOURS = 100000.0, 40.0
LOW, HIGH = date(2000, 1, 1), date(2100, 12, 31)
NO_MANAGER = "No manager recorded"
UNDER, HEALTHY_FROM, HIGH_FROM = 50, 75, 96  # share of available hours planned, in percent: under 50 is under-used, 75 to 95 is healthy, 96 and over is over-allocated


def health(util, available, allocated=0.0):
    """One word for how a person's plan sits against their available hours: under (below 50%), low (50 to 74%), ok (75 to 95%), high (96% and over), or off (no hours available and none planned)."""
    if available <= 0:
        return "high" if allocated > 0 else "off"
    pct = int(util * 100 + 0.5)
    return "under" if pct < UNDER else "low" if pct < HEALTHY_FROM else "ok" if pct < HIGH_FROM else "high"


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _id():
    return uuid.uuid4().hex[:12]


def _low(s):
    return str(s or "").strip().lower()


def _text(v, n, what, required=False):
    s = " ".join(str(v or "").split())[:n] if "\n" not in str(v or "") else str(v)[:n].strip()
    if required and not s:
        raise ApiError(400, f"Enter {what}.")
    return s


def _num(v, lo, hi, what, default=None):
    if v in (None, ""):
        if default is None:
            raise ApiError(400, f"Enter {what}.")
        return default
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ApiError(400, f"{what[0].upper() + what[1:]} must be a number.") from None
    if not lo <= x <= hi:
        raise ApiError(400, f"{what[0].upper() + what[1:]} must be between {lo:g} and {hi:g}.")
    return x


def _date(v, what, required=True):
    if v in (None, ""):
        if required:
            raise ApiError(400, f"Choose {what}.")
        return None
    try:
        d = date.fromisoformat(str(v)[:10])
    except ValueError:
        raise ApiError(400, f"Choose a valid {what}.") from None
    if not LOW <= d <= HIGH:
        raise ApiError(400, f"Choose a valid {what}.")
    return d


def monday(d):
    return d - timedelta(days=d.weekday())


def workdays(a, b):
    d = a
    while d <= b:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


def count_workdays(a, b):
    return sum(1 for _ in workdays(a, b))


# ------------------------------------------------------------------ the sums

class Plan:
    """One group's people, time off, projects and allocations, with the sums for a period."""

    def __init__(self, people, time_off, projects, allocations, rate, today=None):
        self.people = {p["id"]: p for p in people}
        self.projects = {p["id"]: p for p in projects}
        self.allocs = [a for a in allocations if a["personId"] in self.people and a["projectId"] in self.projects]
        self.rate, self.today = rate, today or date.today()
        self.off = defaultdict(set)  # person id -> the workdays they are off
        for t in time_off:
            if t["personId"] in self.people:
                s, e = date.fromisoformat(t["start"]), date.fromisoformat(t["end"])
                self.off[t["personId"]].update(workdays(s, min(e, s + timedelta(days=MAX_SPAN))))

    def hours_a_day(self, pid):
        return self.people[pid]["hoursPerWeek"] / 5.0

    def available(self, pid, a, b):
        """Hours the person could work between a and b, time off taken out."""
        per = self.hours_a_day(pid)
        return sum(per for d in workdays(a, b) if d not in self.off[pid])

    def run(self, start, end):
        """{people, projects, weeks, totals} for the period start..end. Allocations count only on days the person is working and the project is not cancelled."""
        if (end - start).days > MAX_SPAN:
            end = start + timedelta(days=MAX_SPAN)
        wk_av, wk_al = defaultdict(lambda: defaultdict(float)), defaultdict(lambda: defaultdict(float))
        for pid in self.people:
            per = self.hours_a_day(pid)
            for d in workdays(start, end):
                if d not in self.off[pid]:
                    wk_av[pid][monday(d)] += per
        proj = {k: {"hours": 0.0, "periodHours": 0.0, "blocked": 0.0, "series": defaultdict(float), "people": set(), "first": None, "last": None} for k in self.projects}
        for a in self.allocs:
            pr = self.projects[a["projectId"]]
            if pr["status"] == "Cancelled":
                continue
            per, pid, row = a["hoursPerWeek"] / 5.0, a["personId"], proj[a["projectId"]]
            s, e = date.fromisoformat(a["start"]), date.fromisoformat(a["end"])
            row["people"].add(pid)
            row["first"] = s if row["first"] is None or s < row["first"] else row["first"]
            row["last"] = e if row["last"] is None or e > row["last"] else row["last"]
            for d in workdays(s, min(e, s + timedelta(days=MAX_SPAN))):
                if d in self.off[pid]:
                    row["blocked"] += per
                    continue
                row["hours"] += per
                row["series"][d] += per
                if start <= d <= end:
                    row["periodHours"] += per
                    wk_al[pid][monday(d)] += per
        people = []
        weeks = defaultdict(lambda: {"available": 0.0, "allocated": 0.0, "free": 0.0, "over": 0.0})
        mondays, m = [], monday(start)
        while m <= end:
            mondays.append(m)
            m += timedelta(days=7)
        for pid, p in self.people.items():
            av = sum(wk_av[pid].values())
            al = sum(wk_al[pid].values())
            free = over = 0.0
            plist, first_free = [], None
            for wk in mondays:
                a_, l_ = wk_av[pid].get(wk, 0.0), wk_al[pid].get(wk, 0.0)
                f_, o_ = max(0.0, a_ - l_), max(0.0, l_ - a_)
                free, over = free + f_, over + o_
                plist.append({"week": wk.isoformat(), "available": round(a_, 1), "allocated": round(l_, 1)})
                w = weeks[wk]
                w["available"] += a_
                w["allocated"] += l_
                w["free"] += f_
                w["over"] += o_
                if first_free is None and f_ >= 4 and wk + timedelta(days=6) >= self.today:
                    first_free = wk.isoformat()
            util = round(al / av, 3) if av else (1.0 if al else 0.0)
            people.append({"id": pid, "upn": p["upn"], "name": p["name"], "title": p.get("title", ""), "dept": p.get("dept", ""), "hoursPerWeek": p["hoursPerWeek"],
                           "available": round(av, 1), "allocated": round(al, 1), "free": round(free, 1), "over": round(over, 1), "util": util, "health": health(util, av, al),
                           "offDays": sum(1 for d in self.off[pid] if start <= d <= end), "weeks": plist, "firstFreeWeek": first_free,
                           "projects": sorted({self.projects[a["projectId"]]["name"] for a in self.allocs if a["personId"] == pid and self.projects[a["projectId"]]["status"] != "Cancelled"})})
        projects = [self._project(k, pr, proj[k], start, end) for k, pr in self.projects.items()]
        wk_rows = [{"week": k.isoformat(), **{x: round(v, 1) for x, v in w.items()}} for k, w in sorted(weeks.items())]
        tot = {k: round(sum(p[k] for p in people), 1) for k in ("available", "allocated", "free", "over")}
        tot["util"] = round(tot["allocated"] / tot["available"], 3) if tot["available"] else 0.0
        tot["capacityCost"] = round(tot["available"] * self.rate)
        tot["plannedCost"] = round(sum(p["periodCost"] for p in projects))
        tot["freeCost"] = round(tot["free"] * self.rate)
        return {"people": people, "projects": projects, "weeks": wk_rows, "totals": tot}

    def _project(self, pid, pr, row, start, end):
        hours = row["hours"]
        est = pr.get("estimateHours") or 0
        cum, finish = 0.0, None
        if est:
            for d in sorted(row["series"]):
                cum += row["series"][d]
                if cum + 1e-9 >= est:
                    finish = d
                    break
        target = date.fromisoformat(pr["target"]) if pr.get("target") else None
        is_open = pr["status"] in OPEN
        variance = (finish - target).days if finish and target else None
        late = bool(is_open and target and target < self.today)
        short = round(max(0.0, est - hours), 1) if est and is_open else 0.0
        flags = []
        if is_open and not row["people"]:
            flags.append("unstaffed")
        if late:
            flags.append("late")
        if is_open and variance is not None and variance > 0:
            flags.append("forecast-late")
        if short > 0 and row["people"]:
            flags.append("short")
        if row["blocked"] >= 4 and is_open:
            flags.append("time-off-clash")
        return {"id": pid, "name": pr["name"], "description": pr.get("description", ""), "manager": pr.get("manager", ""), "status": pr["status"], "priority": pr["priority"], "effort": pr["effort"],
                "start": pr.get("start") or "", "target": pr.get("target") or "", "estimateHours": est, "plannedHours": round(hours, 1), "plannedCost": round(hours * self.rate),
                "periodHours": round(row["periodHours"], 1), "periodCost": round(row["periodHours"] * self.rate), "blockedHours": round(row["blocked"], 1), "people": len(row["people"]),
                "firstAllocated": row["first"].isoformat() if row["first"] else "", "lastAllocated": row["last"].isoformat() if row["last"] else "",
                "forecastFinish": finish.isoformat() if finish else "", "varianceDays": variance, "shortfallHours": short,
                "daysToTarget": (target - self.today).days if target else None, "flags": flags,
                "value": round(pr["priority"] / pr["effort"], 2) if pr["effort"] else None}


def insights(run, rate, label="", year_people_without_off=None):
    """Plain findings from one run, worst first: [{level, title, detail}]. `label` is put in front of a title when several groups are shown together."""
    out, pre = [], (label + ": " if label else "")
    add = lambda level, title, detail: out.append({"level": level, "title": pre + title, "detail": detail})  # noqa: E731
    people, projects, tot = run["people"], run["projects"], run["totals"]
    money = lambda h: f"${round(h * rate):,}"  # noqa: E731
    clash = [p["id"] for p in sorted(projects, key=lambda p: -p["blockedHours"]) if "time-off-clash" in p["flags"]][:3]  # only the worst three: the rest would drown the list
    over = sorted((p for p in people if p["over"] >= 2), key=lambda p: -p["over"])
    if len(over) >= 4:  # a long list of names would bury everything else: one finding with the worst few
        worst = "; ".join(f"{p['name']} {p['over']:g} h" for p in over[:5]) + (f"; and {len(over) - 5} more" if len(over) > 5 else "")
        add("risk", f"{len(over)} people are booked beyond their available hours", f"{sum(p['over'] for p in over):g} hours over in all. Worst: {worst}. Move work to people with free hours or move dates.")
    else:
        for p in over:
            peak = max(((w["allocated"] - w["available"], w["week"]) for w in p["weeks"]), default=(0, ""))
            add("risk" if p["over"] >= 20 else "warn", f"{p['name']} is booked beyond their available hours",
                f"{p['over']:g} hours over in the period; the worst week is {peak[0]:g} hours over, week of {peak[1]}. Move some of it to someone with free hours or move a date.")
    for pr in projects:
        nm = pr["name"]
        if "late" in pr["flags"]:
            add("risk", f"{nm} is past its target date", f"The target was {pr['target']} ({-pr['daysToTarget']} days ago) and it is still {pr['status'].lower()}. Set a new date or close it.")
        if "forecast-late" in pr["flags"]:
            add("risk" if pr["varianceDays"] > 14 else "warn", f"{nm} is forecast to finish after its target",
                f"The hours allocated reach the estimate of {pr['estimateHours']:g} hours on {pr['forecastFinish']}, {pr['varianceDays']} days after the target of {pr['target']}.")
        if "short" in pr["flags"]:
            add("warn", f"{nm} has fewer hours allocated than estimated",
                f"{pr['plannedHours']:g} hours are allocated against an estimate of {pr['estimateHours']:g}: {pr['shortfallHours']:g} hours short, about {money(pr['shortfallHours'])} still to staff.")
        if "unstaffed" in pr["flags"]:
            add("warn" if pr["priority"] >= 7 else "info", f"{nm} has nobody assigned", f"Priority {pr['priority']}, status {pr['status'].lower()}. Assign people or put it on hold.")
        if "time-off-clash" in pr["flags"] and pr["id"] in clash:
            add("info", f"{nm} loses {pr['blockedHours']:g} planned hours to time off", "Some people are allocated on days they are off. Those hours do not happen: move the dates or add cover.")
    live = [p for p in projects if p["status"] in OPEN and p["plannedHours"] > 0]
    for hi in live:
        for lo in live:
            if hi["priority"] - lo["priority"] >= 3 and hi["plannedHours"] < lo["plannedHours"] * 0.5:
                add("warn", f"{hi['name']} (priority {hi['priority']}) has far less capacity than {lo['name']} (priority {lo['priority']})",
                    f"{hi['plannedHours']:g} hours planned against {lo['plannedHours']:g}. Check this matches what the business wants.")
                break
    under = sorted((p for p in people if p["health"] == "under" and p["available"] >= 40), key=lambda p: -p["free"])
    if under:  # under-used is as much a problem as over-allocated: management wants both visible
        who = "; ".join(f"{p['name']} {round(p['util'] * 100)}%" for p in under[:5]) + (f"; and {len(under) - 5} more" if len(under) > 5 else "")
        add("warn", f"{len(under)} {'person is' if len(under) == 1 else 'people are'} planned under {UNDER}% of their available hours", f"About {money(sum(p['free'] for p in under))} of time is not planned on any project. Lowest: {who}.")
    high = sorted((p for p in people if p["health"] == "high" and p["over"] < 2), key=lambda p: -p["util"])
    if high:
        who = "; ".join(f"{p['name']} {round(p['util'] * 100)}%" for p in high[:5]) + (f"; and {len(high) - 5} more" if len(high) > 5 else "")
        add("warn", f"{len(high)} {'person is' if len(high) == 1 else 'people are'} planned at {HIGH_FROM}% or more of their available hours", f"Healthy is {HEALTHY_FROM}% to {HIGH_FROM - 1}%. At the top there is no room for anything unplanned: {who}.")
    weeks = [w for w in run["weeks"][1:-1] if people and len(people) >= 3 and w["available"] < 0.7 * sum(p["hoursPerWeek"] for p in people)]
    if weeks:
        w = min(weeks, key=lambda w: w["available"])
        add("info", "A week with much of the team away", f"Only {w['available']:g} of {sum(p['hoursPerWeek'] for p in people):g} hours are available in the week of {w['week']}. Avoid starting deliveries then.")
    spend = [p for p in projects if p["periodCost"] > 0]
    total = sum(p["periodCost"] for p in spend)
    if len(spend) >= 3 and total and max(p["periodCost"] for p in spend) / total >= 0.4:
        big = max(spend, key=lambda p: p["periodCost"])
        add("info", f"{big['name']} holds {round(100 * big['periodCost'] / total)}% of the planned cost", f"${big['periodCost']:,} of ${round(total):,} planned in the period. Check it deserves the share.")
    if year_people_without_off:
        add("info", "Some people have no time off entered this year", f"{year_people_without_off} people have no time off recorded, so their availability may be overstated. Ask for their holiday plans.")
    if not people:
        add("info", "No people in this group yet", "Add people from the directory to see capacity.")
    elif not projects:
        add("info", "No projects in this group yet", "Add a project and assign people to it to see cost and forecasts.")
    elif tot["available"] and tot["util"] < 0.5 and tot["allocated"]:
        add("info", f"The team is planned at {round(100 * tot['util'])}% of its available hours", f"{tot['free']:g} hours (about {money(tot['free'])}) are not planned on any project in this period.")
    order = {"risk": 0, "warn": 1, "info": 2, "ok": 3}
    out.sort(key=lambda i: order[i["level"]])
    return out


# ------------------------------------------------------------------ storage

class Store:
    def __init__(self, path=None):
        self.path, self.lock = path, threading.RLock()
        self.d = {"groups": [], "people": [], "timeOff": [], "projects": [], "allocations": []}
        if path:
            try:
                with open(path, encoding="utf-8") as f:
                    for k, v in (json.load(f) or {}).items():
                        if k in self.d and isinstance(v, list):
                            self.d[k] = v
            except (OSError, ValueError):
                pass

    def save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.d, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError as e:
            raise ApiError(500, f"The change could not be saved ({e.strerror or e}), so it was not made.") from None


def _plain(members):
    """The part of a lead or viewer record the page shows (the sign-in names kept for access stay on the server)."""
    return [{k: m.get(k, "") for k in ("upn", "mail", "name")} for m in members]


def _members(v):
    return [{"upn": _low(m.get("upn")), "mail": _low(m.get("mail")), "name": str(m.get("name") or "")[:120]} for m in (v if isinstance(v, list) else []) if isinstance(m, dict) and m.get("upn")]


def _idents(user):
    s = {_low(user.get("upn"))} | {_low(i) for i in user.get("idents") or []}
    s.discard("")
    return s


class Service:
    def __init__(self, hub):
        self.hub = hub
        self.store = Store(None if hub.demo else os.path.join(hub.data_dir, "capacity", "capacity.json"))
        if hub.demo:
            _demo(self.store)
        with self.store.lock:
            given = [self._give_holidays(p) for p in self.store.d["people"]]
            if any(given):
                self.store.save()

    def _give_holidays(self, p):
        """Add the company holidays this person has not been given yet; True if any were added. One a lead removes later is not added back."""
        done = set(p.get("holidays") or [])
        new = [h for h in COMPANY_HOLIDAYS if h[0] not in done]
        for s, e in new:
            self.store.d["timeOff"].append({"id": _id(), "groupId": p["groupId"], "personId": p["id"], "start": s, "end": e, "kind": "Holiday", "note": HOLIDAY_NOTE, "auto": True})
        if new:
            p["holidays"] = sorted(done | {h[0] for h in new})
        return bool(new)

    # ---- settings
    def settings(self):
        cfg = (self.hub.cfg.get("capacity") or {}) if isinstance(self.hub.cfg, dict) else {}
        try:
            salary = float(cfg.get("annualSalary", DEFAULT_SALARY))
            hours = float(cfg.get("hoursPerWeek", DEFAULT_HOURS))
        except (TypeError, ValueError):
            salary, hours = DEFAULT_SALARY, DEFAULT_HOURS
        salary, hours = (salary if salary > 0 else DEFAULT_SALARY), (hours if 0 < hours <= 80 else DEFAULT_HOURS)
        return {"annualSalary": salary, "hoursPerWeek": hours, "rate": salary / (52 * hours)}

    # ---- who may do what
    @staticmethod
    def role_in(user, g):
        if user.get("role") == "admin":
            return "admin"
        ids = _idents(user)
        if any(ids & {m["upn"], m["mail"]} for m in g["leads"]):
            return "lead"
        if any(ids & {m["upn"], m["mail"]} for m in g["viewers"]):
            return "viewer"
        return None

    def group(self, user, gid, write=False):
        g = next((x for x in self.store.d["groups"] if x["id"] == gid), None)
        role = self.role_in(user, g) if g else None
        if not role:
            raise ApiError(404, "That resource group was not found.")  # not 403: a group you cannot see is not confirmed to exist
        if write and role == "viewer":
            raise ApiError(403, "You can view this group but not change it. Ask a lead to change it.")
        return g, role

    def visible(self, user):
        return [(g, r) for g in self.store.d["groups"] if (r := self.role_in(user, g))]

    def _resolve(self, people):
        """Directory entries for the people typed into a lead or viewer list: only real, enabled company people."""
        out = []
        for p in (people if isinstance(people, list) else [])[:20]:
            e = self.hub.roster_person(p.get("upn") if isinstance(p, dict) else p)
            out.append({"upn": e["upn"], "mail": e["mail"], "name": e["name"], "also": list(e.get("also") or [])})
        return out

    def provision_access(self, sso, user, gid, only=None):
        """Everyone in a group (leads, viewers and people) must be able to sign in: list each one as a User unless a role already names them, then ask the server to allow their Windows sign-in.
        `only` limits it to those people. Nobody is ever removed or given a higher role here."""
        g, _ = self.group(user, gid)
        who = only if only is not None else g["leads"] + g["viewers"] + [p for p in self.store.d["people"] if p["groupId"] == gid]
        holds = getattr(sso, "holds", None)
        listed = failed = 0
        seen = set()
        for m in who:
            upn = _low(m.get("upn"))
            if not upn or upn in seen:
                continue
            seen.add(upn)
            try:
                if holds and any(src in ("config", "added") for src in holds(upn, m.get("mail", "")).values()):
                    continue
                if "groupId" in m and not m.get("also"):  # a person record: the Windows names come from the directory, so a Windows sign-in is matched to them
                    m = {**m, **{k: v for k, v in self.hub.roster_person(upn).items() if k in ("mail", "name", "also")}}
                listed += bool(sso.ensure_listed(m, user.get("upn") or "", "is in the resource group " + g["name"][:60]))
            except ApiError as e:
                failed += 1
                log.warning("could not list %s as a User: %s", upn, e)
        out = {"listed": listed, "failed": failed}
        if listed:
            out["sync"] = ppm_rdpsync.request_sync()
        return out

    # ---- groups
    def summary(self, g, role):
        d = self.store.d
        gid = g["id"]
        pr = [p for p in d["projects"] if p["groupId"] == gid]
        return {"id": gid, "name": g["name"], "description": g.get("description", ""), "role": role, "leads": _plain(g["leads"]), "viewers": _plain(g["viewers"]),
                "people": sum(1 for p in d["people"] if p["groupId"] == gid), "projects": len(pr), "openProjects": sum(1 for p in pr if p["status"] in OPEN), "updated": g.get("updated", "")}

    def status(self, user):
        s = self.settings()
        ai = self.hub.ai_status()
        return {**s, "statuses": list(STATUSES), "offKinds": list(OFF_KINDS), "ai": bool(ai.get("enabled")), "demo": bool(self.hub.demo), "isAdmin": user.get("role") == "admin",
                "thresholds": {"under": UNDER, "healthyFrom": HEALTHY_FROM, "highFrom": HIGH_FROM},
                "groups": [self.summary(g, r) for g, r in sorted(self.visible(user), key=lambda x: x[0]["name"].lower())]}

    def save_group(self, user, body):
        name = _text(body.get("name"), 120, "a group name", True)
        desc = _text(body.get("description"), 600, "")
        now = _now()
        with self.store.lock:
            if body.get("id"):
                g, role = self.group(user, str(body["id"]), write=True)
                if "leads" in body:
                    leads = self._resolve(body["leads"])
                    me = _idents(user)
                    if user.get("role") != "admin" and not any(me & {m["upn"], m["mail"]} for m in leads):
                        leads.insert(0, {"upn": _low(user.get("upn")), "mail": "", "name": user.get("name", "")})  # a lead cannot remove themselves by accident
                    g["leads"] = leads
                if "viewers" in body:
                    g["viewers"] = self._resolve(body["viewers"])
                g.update(name=name, description=desc, updated=now)
            else:
                if len(self.store.d["groups"]) >= LIMITS["groups"]:
                    raise ApiError(409, "There are too many resource groups.")
                me = _low(user.get("upn"))
                mine = [x for x in self.store.d["groups"] if any(m["upn"] == me for m in x["leads"])] if me else []
                if len(mine) >= 50:
                    raise ApiError(409, "You already lead 50 groups.")
                leads = self._resolve(body.get("leads")) if body.get("leads") else []
                if me and not any(m["upn"] == me for m in leads):
                    leads.insert(0, {"upn": me, "mail": "", "name": user.get("name", "")})
                g = {"id": _id(), "name": name, "description": desc, "leads": leads, "viewers": self._resolve(body.get("viewers")) if body.get("viewers") else [], "created": now, "createdBy": me, "updated": now}
                self.store.d["groups"].append(g)
            self.store.save()
            return self.summary(g, self.role_in(user, g))

    def delete_group(self, user, gid):
        with self.store.lock:
            g, _ = self.group(user, gid, write=True)
            d = self.store.d
            d["groups"] = [x for x in d["groups"] if x["id"] != gid]
            for k in ("people", "timeOff", "projects", "allocations"):
                d[k] = [x for x in d[k] if x["groupId"] != gid]
            self.store.save()
            return {"deleted": g["name"]}

    def _scope(self, gid):
        d = self.store.d
        return ([x for x in d["people"] if x["groupId"] == gid], [x for x in d["timeOff"] if x["groupId"] == gid],
                [x for x in d["projects"] if x["groupId"] == gid], [x for x in d["allocations"] if x["groupId"] == gid])

    def _count(self, kind, gid):
        return sum(1 for x in self.store.d[kind] if x["groupId"] == gid)

    def _managers(self):
        """{lower-case address: manager's name} from the directory, as read at the last sync. Empty until the managers have been read."""
        fn = getattr(self.hub, "directory_managers", None)
        return fn() if fn else {}

    @staticmethod
    def _manager_of(mgrs, p):
        return mgrs.get(_low(p.get("upn"))) or mgrs.get(_low(p.get("mail"))) or NO_MANAGER

    # ---- one group, as the planner shows it
    def group_view(self, user, gid, weeks=26):
        g, role = self.group(user, gid)
        people, off, projects, allocs = self._scope(gid)
        s = self.settings()
        plan = Plan(people, off, projects, allocs, s["rate"])
        start = monday(date.today())
        run = plan.run(start, start + timedelta(weeks=weeks) - timedelta(days=1))
        by_person = {p["id"]: p for p in run["people"]}
        by_proj = {p["id"]: p for p in run["projects"]}
        names = {p["id"]: p["name"] for p in people}
        pn = {p["id"]: p["name"] for p in projects}
        mgrs = self._managers()
        return {"group": self.summary(g, role), "settings": s, "people": [{**p, "manager": self._manager_of(mgrs, p), **{k: by_person[p["id"]][k] for k in ("available", "allocated", "free", "over", "util", "health", "projects", "firstFreeWeek", "weeks")}} for p in people],
                "timeOff": [{**t, "days": count_workdays(date.fromisoformat(t["start"]), date.fromisoformat(t["end"])), "person": names.get(t["personId"], "")} for t in off],
                "projects": [{**by_proj[p["id"]], "description": p.get("description", "")} for p in projects],
                "allocations": [{**a, "person": names.get(a["personId"], ""), "project": pn.get(a["projectId"], ""),
                                 "hours": round(plan.available(a["personId"], date.fromisoformat(a["start"]), date.fromisoformat(a["end"])) * a["hoursPerWeek"] / plan.people[a["personId"]]["hoursPerWeek"], 1) if a["personId"] in plan.people else 0}
                                for a in allocs], "weeksFrom": start.isoformat(), "weeks": run["weeks"]}

    # ---- people
    def add_person(self, user, body):
        g, _ = self.group(user, str(body.get("groupId") or ""), write=True)
        gid = g["id"]
        with self.store.lock:
            if body.get("id"):  # the only thing to change about a person is their weekly hours
                p = next((x for x in self.store.d["people"] if x["id"] == body["id"] and x["groupId"] == gid), None)
                if not p:
                    raise ApiError(404, "That person is not in this group.")
                p["hoursPerWeek"] = _num(body.get("hoursPerWeek"), 1, 80, "weekly hours")
                self.store.save()
                return p
            e = self.hub.roster_person(body.get("upn"))
            if any(x["groupId"] == gid and x["upn"] == e["upn"] for x in self.store.d["people"]):
                raise ApiError(409, f"{e['name']} is already in this group.")
            if self._count("people", gid) >= LIMITS["people"]:
                raise ApiError(409, "This group has the most people it can hold.")
            p = {"id": _id(), "groupId": gid, "upn": e["upn"], "mail": e["mail"], "name": e["name"], "title": e.get("title", ""), "dept": e.get("dept", ""),
                 "hoursPerWeek": _num(body.get("hoursPerWeek"), 1, 80, "weekly hours", self.settings()["hoursPerWeek"]), "added": _now()}
            self._give_holidays(p)
            self.store.d["people"].append(p)
            g["updated"] = _now()
            self.store.save()
            return p

    def delete_person(self, user, pid):
        with self.store.lock:
            p = next((x for x in self.store.d["people"] if x["id"] == pid), None)
            if not p:
                raise ApiError(404, "That person was not found.")
            self.group(user, p["groupId"], write=True)
            d = self.store.d
            d["people"] = [x for x in d["people"] if x["id"] != pid]
            d["timeOff"] = [x for x in d["timeOff"] if x["personId"] != pid]
            d["allocations"] = [x for x in d["allocations"] if x["personId"] != pid]
            self.store.save()
            return {"removed": p["name"], "groupId": p["groupId"]}

    # ---- time off
    def save_time_off(self, user, body):
        g, _ = self.group(user, str(body.get("groupId") or ""), write=True)
        gid = g["id"]
        with self.store.lock:
            p = next((x for x in self.store.d["people"] if x["id"] == body.get("personId") and x["groupId"] == gid), None)
            if not p:
                raise ApiError(404, "Choose a person in this group.")
            s, e = _date(body.get("start"), "a first day"), _date(body.get("end") or body.get("start"), "a last day")
            if e < s:
                raise ApiError(400, "The last day is before the first day.")
            if (e - s).days > 366:
                raise ApiError(400, "One entry can cover at most a year. Split it into two.")
            kind = body.get("kind") if body.get("kind") in OFF_KINDS else "Vacation"
            if count_workdays(s, e) == 0:
                raise ApiError(400, "That range is only weekend days, which are already days off.")
            rec = {"groupId": gid, "personId": p["id"], "start": s.isoformat(), "end": e.isoformat(), "kind": kind, "note": _text(body.get("note"), 200, "")}
            if body.get("id"):
                t = next((x for x in self.store.d["timeOff"] if x["id"] == body["id"] and x["groupId"] == gid), None)
                if not t:
                    raise ApiError(404, "That entry was not found.")
                t.update(rec)
                rec = t
            else:
                if self._count("timeOff", gid) >= LIMITS["timeOff"]:
                    raise ApiError(409, "This group has the most time-off entries it can hold.")
                rec["id"] = _id()
                self.store.d["timeOff"].append(rec)
            self.store.save()
            return {**rec, "days": count_workdays(s, e), "person": p["name"]}

    def delete_time_off(self, user, tid):
        with self.store.lock:
            t = next((x for x in self.store.d["timeOff"] if x["id"] == tid), None)
            if not t:
                raise ApiError(404, "That entry was not found.")
            self.group(user, t["groupId"], write=True)
            self.store.d["timeOff"] = [x for x in self.store.d["timeOff"] if x["id"] != tid]
            self.store.save()
            return {"removed": tid, "groupId": t["groupId"]}

    # ---- projects
    def save_project(self, user, body):
        g, _ = self.group(user, str(body.get("groupId") or ""), write=True)
        gid = g["id"]
        status = body.get("status") if body.get("status") in STATUSES else "Not started"
        start, target = _date(body.get("start"), "a start date", False), _date(body.get("target"), "a target completion date", False)
        if start and target and target < start:
            raise ApiError(400, "The target date is before the start date.")
        rec = {"groupId": gid, "name": _text(body.get("name"), 140, "a project name", True), "description": _text(body.get("description"), 1000, ""), "status": status,
               "priority": int(_num(body.get("priority"), 1, 10, "the priority score", 5)), "effort": int(_num(body.get("effort"), 1, 10, "the relative effort score", 5)),
               "start": start.isoformat() if start else "", "target": target.isoformat() if target else "", "estimateHours": round(_num(body.get("estimateHours"), 0, 200000, "the hours estimate", 0), 1)}
        if "manager" in body:  # an update that does not mention it leaves it as it was
            rec["manager"] = _text(body.get("manager"), 120, "")
        with self.store.lock:
            if body.get("id"):
                p = next((x for x in self.store.d["projects"] if x["id"] == body["id"] and x["groupId"] == gid), None)
                if not p:
                    raise ApiError(404, "That project was not found.")
                p.update(rec, updated=_now())
                rec = p
            else:
                if self._count("projects", gid) >= LIMITS["projects"]:
                    raise ApiError(409, "This group has the most projects it can hold.")
                rec.update(id=_id(), created=_now(), updated=_now())
                self.store.d["projects"].append(rec)
            g["updated"] = _now()
            self.store.save()
            return rec

    def delete_project(self, user, pid):
        with self.store.lock:
            p = next((x for x in self.store.d["projects"] if x["id"] == pid), None)
            if not p:
                raise ApiError(404, "That project was not found.")
            self.group(user, p["groupId"], write=True)
            self.store.d["projects"] = [x for x in self.store.d["projects"] if x["id"] != pid]
            self.store.d["allocations"] = [x for x in self.store.d["allocations"] if x["projectId"] != pid]
            self.store.save()
            return {"removed": p["name"], "groupId": p["groupId"]}

    # ---- allocations
    def _alloc_fields(self, body, gid):
        person = next((x for x in self.store.d["people"] if x["id"] == body.get("personId") and x["groupId"] == gid), None)
        proj = next((x for x in self.store.d["projects"] if x["id"] == body.get("projectId") and x["groupId"] == gid), None)
        if not person or not proj:
            raise ApiError(404, "Choose a project and a person in this group.")
        s, e = _date(body.get("start"), "a first day"), _date(body.get("end"), "a last day")
        if e < s:
            raise ApiError(400, "The last day is before the first day.")
        if (e - s).days > MAX_SPAN:
            raise ApiError(400, "An allocation can cover at most three years.")
        return person, proj, s, e, _num(body.get("hoursPerWeek"), 0.5, 80, "hours a week")

    def preview(self, user, body):
        """What an allocation would plan, before it is saved: its hours and cost, the person's availability in the range and what else they already carry."""
        g, _ = self.group(user, str(body.get("groupId") or ""))
        person, proj, s, e, hpw = self._alloc_fields(body, g["id"])
        people, off, projects, allocs = self._scope(g["id"])
        rate = self.settings()["rate"]
        others = [a for a in allocs if a["personId"] == person["id"] and a["id"] != body.get("id")]
        before = Plan([person], off, projects, others, rate).run(s, e)["people"][0]
        new = {"id": "preview", "groupId": g["id"], "projectId": proj["id"], "personId": person["id"], "hoursPerWeek": hpw, "start": s.isoformat(), "end": e.isoformat()}
        plan = Plan([person], off, projects, others + [new], rate)
        after = plan.run(s, e)["people"][0]
        mine = after["allocated"] - before["allocated"]
        return {"hours": round(mine, 1), "cost": round(mine * rate), "available": after["available"], "alreadyAllocated": before["allocated"], "freeAfter": round(after["available"] - after["allocated"], 1),
                "workdays": count_workdays(s, e), "offDays": after["offDays"], "weeksOverbooked": sum(1 for w in after["weeks"] if w["allocated"] > w["available"] + 0.01), "rate": round(rate, 2)}

    def save_allocation(self, user, body):
        g, _ = self.group(user, str(body.get("groupId") or ""), write=True)
        gid = g["id"]
        person, proj, s, e, hpw = self._alloc_fields(body, gid)
        rec = {"groupId": gid, "projectId": proj["id"], "personId": person["id"], "hoursPerWeek": hpw, "start": s.isoformat(), "end": e.isoformat(), "note": _text(body.get("note"), 200, "")}
        with self.store.lock:
            if body.get("id"):
                a = next((x for x in self.store.d["allocations"] if x["id"] == body["id"] and x["groupId"] == gid), None)
                if not a:
                    raise ApiError(404, "That allocation was not found.")
                a.update(rec)
                rec = a
            else:
                if self._count("allocations", gid) >= LIMITS["allocations"]:
                    raise ApiError(409, "This group has the most allocations it can hold.")
                rec["id"] = _id()
                self.store.d["allocations"].append(rec)
            g["updated"] = _now()
            self.store.save()
            return {**rec, "person": person["name"], "project": proj["name"]}

    def delete_allocation(self, user, aid):
        with self.store.lock:
            a = next((x for x in self.store.d["allocations"] if x["id"] == aid), None)
            if not a:
                raise ApiError(404, "That allocation was not found.")
            self.group(user, a["groupId"], write=True)
            self.store.d["allocations"] = [x for x in self.store.d["allocations"] if x["id"] != aid]
            self.store.save()
            return {"removed": aid, "groupId": a["groupId"]}

    # ---- the report
    def report(self, user, group, start=None, end=None, manager=""):
        s = self.settings()
        today = date.today()
        a = _date(start, "a start date", False) or date(today.year, 1, 1)
        b = _date(end, "an end date", False) or date(today.year, 12, 31)
        if b < a:
            raise ApiError(400, "The end date is before the start date.")
        if (b - a).days > MAX_SPAN:
            raise ApiError(400, "Choose a period of up to three years.")
        chosen = self.visible(user) if group in ("", "all", None) else [self.group(user, str(group))]
        merged = {"people": [], "all_people": [], "projects": [], "weeks": defaultdict(lambda: defaultdict(float)), "groups": [], "insights": []}
        mgrs, manager = self._managers(), str(manager or "").strip()
        for g, role in sorted(chosen, key=lambda x: x[0]["name"].lower()):
            people, off, projects, allocs = self._scope(g["id"])
            run = Plan(people, off, projects, allocs, s["rate"]).run(a, b)
            who = {x["id"]: self._manager_of(mgrs, x) for x in people}
            for p in run["people"]:
                p["manager"] = who[p["id"]]
            merged["all_people"] += [{**p, "group": g["name"]} for p in run["people"]]
            if manager:  # one manager's team: only their people count, so cost, forecast and findings are for that team's hours
                people = [x for x in people if who[x["id"]] == manager]
                run = Plan(people, off, projects, allocs, s["rate"]).run(a, b)
                for p in run["people"]:
                    p["manager"] = manager
                run["projects"] = [p for p in run["projects"] if p["people"] > 0]
                projects = [x for x in projects if x["id"] in {p["id"] for p in run["projects"]}]
            year_start, year_end = date(today.year, 1, 1), date(today.year, 12, 31)
            with_off = {t["personId"] for t in off if not t.get("auto") and date.fromisoformat(t["end"]) >= year_start and date.fromisoformat(t["start"]) <= year_end}
            missing = sum(1 for p in people if p["id"] not in with_off)
            label = g["name"] if len(chosen) > 1 else ""
            merged["insights"] += insights(run, s["rate"], label, missing if people else None)
            merged["people"] += [{**p, "group": g["name"]} for p in run["people"]]
            merged["projects"] += [{**p, "group": g["name"]} for p in run["projects"]]
            for w in run["weeks"]:
                for k in ("available", "allocated", "free", "over"):
                    merged["weeks"][w["week"]][k] += w[k]
            merged["groups"].append({"id": g["id"], "name": g["name"], "people": len(people), "projects": len(projects), **{k: run["totals"][k] for k in ("available", "allocated", "free", "util", "capacityCost", "plannedCost")}})
        people, projects = merged["people"], merged["projects"]
        tot = {k: round(sum(p[k] for p in people), 1) for k in ("available", "allocated", "free", "over")}
        tot["util"] = round(tot["allocated"] / tot["available"], 3) if tot["available"] else 0.0
        tot.update(capacityCost=round(tot["available"] * s["rate"]), plannedCost=round(sum(p["periodCost"] for p in projects)), freeCost=round(tot["free"] * s["rate"]),
                   totalProjectCost=round(sum(p["plannedCost"] for p in projects)), people=len(people), projects=len(projects),
                   open=sum(1 for p in projects if p["status"] in OPEN), atRisk=sum(1 for p in projects if p["status"] in OPEN and any(f in p["flags"] for f in ("late", "forecast-late", "short"))),
                   overbookedPeople=sum(1 for p in people if p["over"] >= 2), underPeople=sum(1 for p in people if p["health"] == "under"), healthyPeople=sum(1 for p in people if p["health"] == "ok"),
                   highPeople=sum(1 for p in people if p["health"] == "high"))
        by_mgr = defaultdict(list)
        for p in merged["all_people"]:
            by_mgr[p["manager"]].append(p)
        managers = []
        for name, ps in sorted(by_mgr.items(), key=lambda kv: (kv[0] == NO_MANAGER, kv[0].lower())):
            av, al = sum(p["available"] for p in ps), sum(p["allocated"] for p in ps)
            managers.append({"manager": name, "people": len(ps), "available": round(av, 1), "allocated": round(al, 1), "free": round(sum(p["free"] for p in ps), 1), "over": round(sum(p["over"] for p in ps), 1),
                             "util": round(al / av, 3) if av else 0.0, "health": health(al / av if av else 0.0, av, al), "under": sum(1 for p in ps if p["health"] == "under"), "low": sum(1 for p in ps if p["health"] == "low"),
                             "healthy": sum(1 for p in ps if p["health"] == "ok"), "high": sum(1 for p in ps if p["health"] == "high"), "projects": len({n for p in ps for n in p["projects"]})})
        order = {"risk": 0, "warn": 1, "info": 2, "ok": 3}
        merged["insights"].sort(key=lambda i: order[i["level"]])
        return {"period": {"start": a.isoformat(), "end": b.isoformat()}, "settings": s, "thresholds": {"under": UNDER, "healthyFrom": HEALTHY_FROM, "highFrom": HIGH_FROM}, "manager": manager, "managers": managers,
                "totals": tot, "groups": merged["groups"], "people": people, "projects": projects,
                "weeks": [{"week": k, **{x: round(v, 1) for x, v in w.items()}} for k, w in sorted(merged["weeks"].items())], "insights": merged["insights"]}

    def ai_review(self, user, group, start, end, manager=""):
        rep = self.report(user, group, start, end, manager)
        keep_names = bool((self.hub.cfg.get("ai") or {}).get("includePersonalData"))
        alias = {p["id"]: (p["name"] if keep_names else f"Person {i + 1}") for i, p in enumerate(rep["people"])}
        names = sorted({p["name"] for p in rep["people"]}, key=len, reverse=True)
        by_name = {p["name"]: alias[p["id"]] for p in rep["people"]}

        def txt(s):
            if not keep_names:
                for n in names:
                    s = s.replace(n, by_name[n])
            return s
        facts = {"period": rep["period"], "hourlyRate": round(rep["settings"]["rate"], 2), "totals": rep["totals"],
                 "projects": [{k: p[k] for k in ("name", "status", "priority", "effort", "target", "estimateHours", "plannedHours", "plannedCost", "periodCost", "forecastFinish", "varianceDays", "shortfallHours", "flags", "people")} for p in rep["projects"]][:60],
                 "people": [{"label": alias[p["id"]], "available": p["available"], "allocated": p["allocated"], "free": p["free"], "over": p["over"], "util": p["util"]} for p in rep["people"]][:80],
                 "findings": [{"level": i["level"], "title": txt(i["title"]), "detail": txt(i["detail"])} for i in rep["insights"][:25]]}
        provider = self.hub.provider(user.get("upn") or None, "capacity")
        return ppm_ai.capacity_review(provider, facts)


def service_for(hub):
    svc = getattr(hub, "_capacity", None)
    if svc is None:
        svc = hub._capacity = Service(hub)
    return svc


# ------------------------------------------------------------------ demo data (the preview only)

def _demo(st):
    t = monday(date.today())
    iso = lambda n: (t + timedelta(days=n)).isoformat()  # noqa: E731
    people = {}
    for gi, (gname, desc, team) in enumerate([
            ("Platform Engineering", "Cloud platform and integrations", [("Avery Chen", "Senior Engineer"), ("Jordan Blake", "Engineer"), ("Priya Nair", "Engineer"), ("Sam Ortiz", "Analyst")]),
            ("Data & Analytics", "Reporting and data products", [("Maya Patel", "Lead Analyst"), ("Chris Dole", "Data Engineer"), ("Lena Fox", "Analyst")])]):
        gid = f"g{gi + 1}"
        st.d["groups"].append({"id": gid, "name": gname, "description": desc, "leads": [{"upn": "demo.lead@example.com", "mail": "", "name": "Demo Lead"}], "viewers": [], "created": _now(), "createdBy": "", "updated": _now()})
        for pi, (nm, title) in enumerate(team):
            pid = f"{gid}p{pi + 1}"
            people[nm] = pid
            st.d["people"].append({"id": pid, "groupId": gid, "upn": nm.lower().replace(" ", ".") + "@example.com", "mail": "", "name": nm, "title": title, "dept": "Technology", "hoursPerWeek": 40.0, "added": _now()})
    st.d["timeOff"] += [
        {"id": "t1", "groupId": "g1", "personId": "g1p2", "start": iso(14), "end": iso(25), "kind": "Vacation", "note": "Summer trip"},
        {"id": "t2", "groupId": "g1", "personId": "g1p1", "start": iso(35), "end": iso(37), "kind": "Personal day", "note": ""},
        {"id": "t3", "groupId": "g1", "personId": "g1p3", "start": iso(14), "end": iso(18), "kind": "Training", "note": ""},
        {"id": "t4", "groupId": "g2", "personId": "g2p2", "start": iso(7), "end": iso(11), "kind": "Vacation", "note": ""}]
    prj = [("g1", "pr1", "API gateway upgrade", "In progress", 9, 7, -14, 45, 320), ("g1", "pr2", "Identity cleanup", "Not started", 6, 4, 7, 70, 160),
           ("g1", "pr3", "Monitoring dashboards", "At risk", 8, 5, -30, -2, 120), ("g1", "pr4", "Runbook refresh", "Not started", 3, 2, 21, 120, 80),
           ("g2", "pr5", "Executive KPI model", "In progress", 9, 6, -10, 50, 240), ("g2", "pr6", "Data quality rules", "Not started", 5, 3, 14, 90, 140)]
    for gid, pid, name, status, prio, eff, s, e, est in prj:
        st.d["projects"].append({"id": pid, "groupId": gid, "name": name, "description": "", "status": status, "priority": prio, "effort": eff, "start": iso(s), "target": iso(e), "estimateHours": float(est), "created": _now(), "updated": _now()})
    al = [("g1", "pr1", "g1p1", 24, -14, 40), ("g1", "pr1", "g1p2", 16, -14, 40), ("g1", "pr2", "g1p1", 16, 14, 60), ("g1", "pr2", "g1p3", 20, 7, 50), ("g1", "pr3", "g1p4", 20, -30, 10),
          ("g1", "pr3", "g1p2", 24, 0, 30), ("g1", "pr4", "g1p4", 10, 21, 90), ("g2", "pr5", "g2p1", 20, -10, 50), ("g2", "pr5", "g2p2", 30, -10, 50), ("g2", "pr6", "g2p3", 24, 14, 90)]
    for i, (gid, pj, pe, h_, s, e) in enumerate(al):
        st.d["allocations"].append({"id": f"a{i + 1}", "groupId": gid, "projectId": pj, "personId": pe, "hoursPerWeek": float(h_), "start": iso(s), "end": iso(e), "note": ""})


# ------------------------------------------------------------------ routes (hooked into server.py)

def handle(h, hub, method, parts, user):
    """Answer a request under /api/capacity/. `h` is the request handler. The caller has checked the role; every call checks the group."""
    svc, route, user = service_for(hub), parts[2:], user or {}
    who = user.get("upn") or ""
    audit = lambda event, detail, target="": h.sso.audit(event, who, user.get("role", ""), h.client_address[0], detail, target=target) if getattr(h, "sso", None) else None  # noqa: E731
    try:
        if method == "GET":
            q = parse_qs(urlsplit(h.path).query)
            first = lambda k: (q.get(k) or [""])[0]  # noqa: E731
            if route == ["status"]:
                return h._json(200, svc.status(user))
            if len(route) == 2 and route[0] == "groups":
                return h._json(200, svc.group_view(user, route[1]))
            if route == ["people"]:  # the directory search, for adding someone to a group
                return h._json(200, [{k: p[k] for k in ("upn", "name", "dept", "title")} for p in hub.roster_search(first("q"))])
            if route == ["report"]:
                return h._json(200, svc.report(user, first("group"), first("start"), first("end"), first("manager")))
            return h._json(404, {"error": "not found"})
        if method != "POST":
            return h._json(405, {"error": "method not allowed"})
        if h.headers.get("X-PPM") != "1":
            return h._json(403, {"error": "missing X-PPM header"})
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(n)) if 0 < n <= 65536 else {}
        if not isinstance(body, dict):
            raise ValueError
        if route == ["groups"]:
            out = svc.save_group(user, body)
            out["access"] = svc.provision_access(h.sso, user, out["id"]) if getattr(h, "sso", None) else {"listed": 0, "failed": 0}  # leads and viewers must be able to sign in
            audit("capacity-group-saved", f"{out['name']} ({len(out['leads'])} lead(s), {len(out['viewers'])} viewer(s); {out['access']['listed']} listed as Users)", out["id"])
            return h._json(200, out)
        if len(route) == 3 and route[0] == "groups" and route[2] == "delete":
            out = svc.delete_group(user, route[1])
            audit("capacity-group-removed", out["deleted"], route[1])
            return h._json(200, out)
        if route == ["people"]:
            out = svc.add_person(user, body)
            if not body.get("id") and getattr(h, "sso", None):
                out["access"] = svc.provision_access(h.sso, user, out["groupId"], only=[out])
            audit("capacity-person-saved", f"{out['name']} in group {out['groupId']}", out["id"])
            return h._json(200, out)
        if len(route) == 3 and route[0] == "people" and route[2] == "delete":
            out = svc.delete_person(user, route[1])
            audit("capacity-person-removed", f"{out['removed']} from group {out['groupId']}", route[1])
            return h._json(200, out)
        if route == ["timeoff"]:
            out = svc.save_time_off(user, body)
            audit("capacity-timeoff-saved", f"{out['person']}: {out['kind']} {out['start']} to {out['end']} ({out['days']} working days)", out["id"])
            return h._json(200, out)
        if len(route) == 3 and route[0] == "timeoff" and route[2] == "delete":
            out = svc.delete_time_off(user, route[1])
            audit("capacity-timeoff-removed", route[1], route[1])
            return h._json(200, out)
        if route == ["projects"]:
            out = svc.save_project(user, body)
            audit("capacity-project-saved", f"{out['name']} ({out['status']}, priority {out['priority']}, effort {out['effort']})", out["id"])
            return h._json(200, out)
        if len(route) == 3 and route[0] == "projects" and route[2] == "delete":
            out = svc.delete_project(user, route[1])
            audit("capacity-project-removed", out["removed"], route[1])
            return h._json(200, out)
        if route == ["allocations", "preview"]:
            return h._json(200, svc.preview(user, body))
        if route == ["allocations"]:
            out = svc.save_allocation(user, body)
            audit("capacity-allocation-saved", f"{out['person']} on {out['project']}: {out['hoursPerWeek']:g} h/week, {out['start']} to {out['end']}", out["id"])
            return h._json(200, out)
        if len(route) == 3 and route[0] == "allocations" and route[2] == "delete":
            out = svc.delete_allocation(user, route[1])
            audit("capacity-allocation-removed", route[1], route[1])
            return h._json(200, out)
        if route == ["ai"]:
            out = svc.ai_review(user, str(body.get("group") or ""), body.get("start"), body.get("end"), str(body.get("manager") or ""))
            audit("capacity-ai-review", f"group {body.get('group') or 'all'}", str(body.get("group") or ""))
            return h._json(200, out)
        return h._json(404, {"error": "not found"})
    except (ValueError, TypeError):
        return h._json(400, {"error": "That request was not understood."})
    except ApiError as e:
        return h._json(e.status, {"error": str(e)})
