import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import ppm_capacity as C  # noqa: E402
from ppm_http import ApiError  # noqa: E402

RATE = 100000 / (52 * 40)
PEOPLE = {"ann@example.com": ("Ann Lee", "Engineer"), "bob@example.com": ("Bob Ray", "Analyst"), "cy@example.com": ("Cy Moss", "Lead")}
MON = date(2026, 1, 5)  # a Monday


def person(i, hpw=40.0):
    return {"id": i, "name": i.title(), "upn": f"{i}@example.com", "hoursPerWeek": hpw}


def proj(i, status="In progress", est=0, target="", priority=5, effort=5):
    return {"id": i, "name": i.title(), "status": status, "priority": priority, "effort": effort, "estimateHours": est, "target": target, "start": ""}


def alloc(pid, prj, hpw, a, b):
    return {"id": f"{pid}{prj}{hpw}", "projectId": prj, "personId": pid, "hoursPerWeek": hpw, "start": a.isoformat(), "end": b.isoformat()}


class PlanTests(unittest.TestCase):
    def test_a_week_is_forty_hours_less_the_days_off(self):
        off = [{"personId": "ann", "start": "2026-01-07", "end": "2026-01-08"}]
        run = C.Plan([person("ann")], off, [], [], RATE, today=MON).run(MON, MON + timedelta(days=4))
        self.assertEqual(run["people"][0]["available"], 24.0)
        self.assertEqual(run["people"][0]["offDays"], 2)

    def test_weekends_carry_no_hours_and_the_rate_is_salary_over_a_working_year(self):
        run = C.Plan([person("ann")], [], [], [], RATE, today=MON).run(MON, MON + timedelta(days=13))
        self.assertEqual(run["totals"]["available"], 80.0)
        self.assertEqual(run["totals"]["capacityCost"], round(80 * RATE))
        self.assertAlmostEqual(RATE, 48.0769, places=3)

    def test_an_allocation_skips_days_off_and_costs_the_hours_that_happen(self):
        off = [{"personId": "ann", "start": "2026-01-07", "end": "2026-01-08"}]
        run = C.Plan([person("ann")], off, [proj("p")], [alloc("ann", "p", 20, MON, MON + timedelta(days=11))], RATE, today=MON).run(MON, MON + timedelta(days=13))
        p = run["projects"][0]
        self.assertEqual(p["plannedHours"], 32.0)  # 8 working days at 4 hours
        self.assertEqual(p["plannedCost"], round(32 * RATE))
        self.assertEqual(p["blockedHours"], 8.0)  # the two days off
        self.assertIn("time-off-clash", p["flags"])

    def test_booking_beyond_available_hours_is_over_not_negative_free(self):
        allocs = [alloc("ann", "a", 30, MON, MON + timedelta(days=4)), alloc("ann", "b", 30, MON, MON + timedelta(days=4))]
        run = C.Plan([person("ann")], [], [proj("a"), proj("b")], allocs, RATE, today=MON).run(MON, MON + timedelta(days=4))
        row = run["people"][0]
        self.assertEqual((row["allocated"], row["over"], row["free"]), (60.0, 20.0, 0.0))
        self.assertTrue(any("booked beyond" in i["title"] for i in C.insights(run, RATE)))

    def test_many_over_booked_people_make_one_finding_not_a_wall_of_names(self):
        ids = ["a", "b", "c", "d", "e"]
        allocs = [alloc(i, "p", 50, MON, MON + timedelta(days=4)) for i in ids]
        run = C.Plan([person(i) for i in ids], [], [proj("p")], allocs, RATE, today=MON).run(MON, MON + timedelta(days=4))
        found = [i for i in C.insights(run, RATE) if "booked beyond" in i["title"]]
        self.assertEqual(len(found), 1)
        self.assertIn("5 people", found[0]["title"])

    def test_health_bands_under_50_is_under_used_75_to_95_is_healthy_and_96_up_is_over_allocated(self):
        for util, want in ((0.0, "under"), (0.4949, "under"), (0.5, "low"), (0.74, "low"), (0.75, "ok"), (0.9549, "ok"), (0.96, "high"), (1.0, "high"), (1.4, "high")):
            self.assertEqual(C.health(util, 40.0, 0), want, util)
        self.assertEqual(C.health(0.0, 0.0, 0.0), "off")  # a week off with nothing planned
        self.assertEqual(C.health(1.0, 0.0, 8.0), "high")  # planned work in a week with no hours available

    def test_each_person_carries_their_band_and_under_used_and_near_full_are_both_flagged(self):
        people = [person("low"), person("full"), person("good")]
        allocs = [alloc("low", "p", 16, MON, MON + timedelta(days=4)), alloc("full", "p", 39, MON, MON + timedelta(days=4)), alloc("good", "p", 30, MON, MON + timedelta(days=4))]
        run = C.Plan(people, [], [proj("p")], allocs, RATE, today=MON).run(MON, MON + timedelta(days=4))
        self.assertEqual({p["id"]: p["health"] for p in run["people"]}, {"low": "under", "full": "high", "good": "ok"})
        titles = [i["title"] for i in C.insights(run, RATE)]
        self.assertTrue(any("planned under 50% of their available hours" in t for t in titles))
        self.assertTrue(any("planned at 96% or more of their available hours" in t for t in titles))
        self.assertFalse(any("booked beyond" in t for t in titles))  # 97.5% is full but not over 100%

    def test_cancelled_projects_take_no_hours(self):
        run = C.Plan([person("ann")], [], [proj("a", "Cancelled")], [alloc("ann", "a", 40, MON, MON + timedelta(days=4))], RATE, today=MON).run(MON, MON + timedelta(days=4))
        self.assertEqual((run["people"][0]["allocated"], run["projects"][0]["plannedHours"]), (0.0, 0.0))

    def test_the_forecast_is_the_day_allocated_hours_reach_the_estimate(self):
        a = alloc("ann", "p", 8, MON, MON + timedelta(days=60))
        run = C.Plan([person("ann")], [], [proj("p", est=16, target="2026-01-14")], [a], RATE, today=MON).run(MON, MON + timedelta(days=30))
        p = run["projects"][0]
        self.assertEqual(p["forecastFinish"], "2026-01-16")  # 1.6 hours a day: ten working days
        self.assertEqual(p["varianceDays"], 2)
        self.assertIn("forecast-late", p["flags"])

    def test_too_few_hours_allocated_is_a_shortfall_and_nobody_assigned_is_flagged(self):
        run = C.Plan([person("ann")], [], [proj("p", est=100), proj("q")], [alloc("ann", "p", 10, MON, MON + timedelta(days=4))], RATE, today=MON).run(MON, MON + timedelta(days=30))
        p, q = run["projects"]
        self.assertEqual((p["forecastFinish"], p["shortfallHours"]), ("", 90.0))
        self.assertIn("short", p["flags"])
        self.assertIn("unstaffed", q["flags"])

    def test_a_project_past_its_target_is_late_unless_it_is_done(self):
        past = (date.today() - timedelta(days=10)).isoformat()
        run = C.Plan([person("ann")], [], [proj("a", target=past), proj("b", "Completed", target=past)], [], RATE).run(MON, MON + timedelta(days=4))
        self.assertIn("late", run["projects"][0]["flags"])
        self.assertNotIn("late", run["projects"][1]["flags"])

    def test_part_time_people_have_fewer_hours(self):
        run = C.Plan([person("ann", 20.0)], [], [], [], RATE, today=MON).run(MON, MON + timedelta(days=4))
        self.assertEqual(run["people"][0]["available"], 20.0)


class FakeHub:
    def __init__(self, tmp, cfg=None, ai=False):
        self.demo, self.data_dir, self.cfg, self._ai, self.sent = False, tmp, cfg or {}, ai, []

    def roster_person(self, upn):
        key = str(upn or "").strip().lower()
        if key not in PEOPLE:
            raise ApiError(404, "That person is not an enabled, non-guest user with a company address in the directory.")
        return {"upn": key, "mail": key, "name": PEOPLE[key][0], "title": PEOPLE[key][1], "dept": "Tech", "also": ["CORP\\" + key.split("@")[0]]}

    def roster_search(self, q):
        return [{"id": "1", "name": n, "upn": u, "mail": u, "dept": "Tech", "title": t} for u, (n, t) in PEOPLE.items() if q.lower() in n.lower()]

    def ai_status(self):
        return {"enabled": self._ai}

    def directory_managers(self):
        return {"ann@example.com": "Pat Boss", "bob@example.com": "Pat Boss", "cy@example.com": "Lee Chief"}

    def provider(self, who=None, agent=None):
        hub = self

        class P:
            name = "fake"

            def complete(self, system, user, json_mode=True, images=None):
                hub.sent.append((agent, user))
                return json.dumps({"summary": "S", "forecast": "F", "risks": [{"title": "R", "why": "W"}], "recommendations": []})
        return P()


class FakeSso:
    def __init__(self, named=()):
        self.named, self.listed, self.events = set(named), [], []

    def ensure_listed(self, person, actor, reason, ip=""):
        if person["upn"] in self.named:
            return False
        self.listed.append((person["upn"], person.get("also"), actor, reason))
        return True

    def audit(self, event, upn, role, ip, detail="", **extra):
        self.events.append((event, detail))


LEAD = {"upn": "lead@example.com", "name": "Lead", "role": "user"}
OTHER = {"upn": "other@example.com", "name": "Other", "role": "user"}
ADMIN = {"upn": "boss@example.com", "name": "Boss", "role": "admin"}


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = FakeHub(self.tmp.name)
        self.svc = C.Service(self.hub)
        self.g = self.svc.save_group(LEAD, {"name": "Platform"})["id"]

    def fill(self):
        self.ann = self.svc.add_person(LEAD, {"groupId": self.g, "upn": "ann@example.com"})["id"]
        self.bob = self.svc.add_person(LEAD, {"groupId": self.g, "upn": "bob@example.com"})["id"]
        self.p = self.svc.save_project(LEAD, {"groupId": self.g, "name": "Gateway", "priority": 9, "effort": 6, "status": "In progress", "target": "2026-03-01", "estimateHours": 100})["id"]

    def test_the_creator_leads_and_others_cannot_see_the_group(self):
        self.assertEqual([x["name"] for x in self.svc.status(LEAD)["groups"]], ["Platform"])
        self.assertEqual(self.svc.status(OTHER)["groups"], [])
        with self.assertRaises(ApiError) as e:
            self.svc.group_view(OTHER, self.g)
        self.assertEqual(e.exception.status, 404)  # a group you cannot see is not confirmed to exist
        self.assertEqual(len(self.svc.status(ADMIN)["groups"]), 1)

    def test_viewers_read_but_never_change(self):
        self.svc.save_group(LEAD, {"id": self.g, "name": "Platform", "viewers": [{"upn": "cy@example.com"}]})
        viewer = {"upn": "cy@example.com", "name": "Cy", "role": "user"}
        self.assertEqual(self.svc.group_view(viewer, self.g)["group"]["role"], "viewer")
        for call in (lambda: self.svc.save_project(viewer, {"groupId": self.g, "name": "X"}), lambda: self.svc.add_person(viewer, {"groupId": self.g, "upn": "ann@example.com"}),
                     lambda: self.svc.save_group(viewer, {"id": self.g, "name": "Renamed"}), lambda: self.svc.delete_group(viewer, self.g)):
            with self.assertRaises(ApiError) as e:
                call()
            self.assertEqual(e.exception.status, 403)

    def test_a_lead_cannot_remove_themselves_and_only_directory_people_can_be_leads(self):
        self.svc.save_group(LEAD, {"id": self.g, "name": "Platform", "leads": [{"upn": "ann@example.com"}]})
        self.assertEqual(self.svc.group_view(LEAD, self.g)["group"]["role"], "lead")
        with self.assertRaises(ApiError) as e:
            self.svc.save_group(LEAD, {"id": self.g, "name": "Platform", "leads": [{"upn": "nobody@example.com"}]})
        self.assertEqual(e.exception.status, 404)

    def test_people_come_only_from_the_directory_once_per_group(self):
        self.fill()
        with self.assertRaises(ApiError) as e:
            self.svc.add_person(LEAD, {"groupId": self.g, "upn": "ann@example.com"})
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(ApiError):
            self.svc.add_person(LEAD, {"groupId": self.g, "upn": "stranger@example.com"})
        self.assertEqual(self.svc.add_person(LEAD, {"groupId": self.g, "id": self.ann, "hoursPerWeek": 32})["hoursPerWeek"], 32.0)

    def test_scores_dates_and_ranges_are_checked(self):
        self.fill()
        for bad in ({"priority": 11}, {"effort": 0}, {"target": "2025-01-01", "start": "2026-01-01"}, {"name": ""}, {"estimateHours": -5}, {"target": "not a date"}):
            with self.assertRaises(ApiError, msg=str(bad)):
                self.svc.save_project(LEAD, {"groupId": self.g, "name": "P", **bad})
        with self.assertRaises(ApiError):
            self.svc.save_time_off(LEAD, {"groupId": self.g, "personId": self.ann, "start": "2026-01-10", "end": "2026-01-11"})  # a weekend
        with self.assertRaises(ApiError):
            self.svc.save_time_off(LEAD, {"groupId": self.g, "personId": self.ann, "start": "2026-02-10", "end": "2026-02-01"})

    def test_allocations_preview_save_and_feed_the_group_view(self):
        self.fill()
        self.svc.save_time_off(LEAD, {"groupId": self.g, "personId": self.ann, "start": "2026-01-07", "end": "2026-01-08", "kind": "Vacation"})
        body = {"groupId": self.g, "projectId": self.p, "personId": self.ann, "hoursPerWeek": 20, "start": "2026-01-05", "end": "2026-01-16"}
        pre = self.svc.preview(LEAD, body)
        self.assertEqual((pre["hours"], pre["offDays"], pre["workdays"]), (32.0, 2, 10))
        self.assertEqual(pre["cost"], round(32 * RATE))
        self.svc.save_allocation(LEAD, body)
        view = self.svc.group_view(LEAD, self.g)
        self.assertEqual(view["allocations"][0]["hours"], 32.0)
        self.assertEqual([t["days"] for t in view["timeOff"] if t["kind"] == "Vacation"], [2])
        self.assertEqual(view["projects"][0]["plannedHours"], 32.0)

    def test_everyone_gets_the_company_holidays_when_added_and_a_removed_one_stays_removed(self):
        self.fill()
        view = self.svc.group_view(LEAD, self.g)
        mine = [t for t in view["timeOff"] if t["personId"] == self.ann]
        self.assertEqual([(t["start"], t["end"]) for t in mine], list(C.COMPANY_HOLIDAYS))
        self.assertTrue(all(t["kind"] == "Holiday" and t["note"] == C.HOLIDAY_NOTE for t in mine))
        self.assertEqual(sum(t["days"] for t in mine), 10)
        self.svc.delete_time_off(LEAD, mine[0]["id"])
        again = C.Service(FakeHub(self.tmp.name))  # a restart gives holidays only to people who have not had them
        self.assertEqual(len([t for t in again.store.d["timeOff"] if t["personId"] == self.ann]), len(C.COMPANY_HOLIDAYS) - 1)
        self.assertEqual(len(again.store.d["timeOff"]), 2 * len(C.COMPANY_HOLIDAYS) - 1)

    def test_people_already_in_the_planner_are_given_the_holidays_at_start(self):
        self.fill()
        d = self.svc.store.d
        d["timeOff"].clear()
        for p in d["people"]:
            p.pop("holidays", None)
        self.svc.store.save()
        again = C.Service(FakeHub(self.tmp.name))
        self.assertEqual(len(again.store.d["timeOff"]), 2 * len(C.COMPANY_HOLIDAYS))

    def test_a_project_keeps_its_manager_until_one_is_given(self):
        self.fill()
        p = self.svc.save_project(LEAD, {"groupId": self.g, "name": "P", "manager": "Anh Gross"})
        self.svc.save_project(LEAD, {"groupId": self.g, "id": p["id"], "name": "P", "status": "In progress"})  # no manager mentioned
        row = next(x for x in self.svc.group_view(LEAD, self.g)["projects"] if x["id"] == p["id"])
        self.assertEqual(row["manager"], "Anh Gross")
        self.svc.save_project(LEAD, {"groupId": self.g, "id": p["id"], "name": "P", "manager": ""})
        self.assertEqual(next(x for x in self.svc.group_view(LEAD, self.g)["projects"] if x["id"] == p["id"])["manager"], "")

    def test_company_holidays_take_the_day_out_of_availability(self):
        self.fill()
        run = C.Plan(self.svc.store.d["people"][:1], self.svc.store.d["timeOff"], [], [], RATE, today=date(2027, 1, 1)).run(date(2027, 1, 18), date(2027, 1, 22))
        self.assertEqual(run["people"][0]["available"], 32.0)  # the 18th is a holiday

    def test_removing_a_person_or_project_takes_their_allocations_and_a_group_takes_everything(self):
        self.fill()
        self.svc.save_allocation(LEAD, {"groupId": self.g, "projectId": self.p, "personId": self.ann, "hoursPerWeek": 10, "start": "2026-01-05", "end": "2026-01-09"})
        self.svc.save_time_off(LEAD, {"groupId": self.g, "personId": self.ann, "start": "2026-01-07", "end": "2026-01-07"})
        self.svc.delete_person(LEAD, self.ann)
        d = self.svc.store.d
        self.assertEqual((len(d["allocations"]), len(d["timeOff"])), (0, len(C.COMPANY_HOLIDAYS)))  # only the other person's holidays remain
        self.svc.delete_group(LEAD, self.g)
        self.assertEqual([len(v) for v in d.values()], [0, 0, 0, 0, 0])

    def test_everything_survives_a_restart(self):
        self.fill()
        again = C.Service(FakeHub(self.tmp.name))
        self.assertEqual(len(again.group_view(LEAD, self.g)["people"]), 2)

    def test_the_salary_and_week_are_settings_with_safe_defaults(self):
        self.assertAlmostEqual(self.svc.settings()["rate"], RATE)
        s = C.Service(FakeHub(self.tmp.name, {"capacity": {"annualSalary": 120000, "hoursPerWeek": 40}})).settings()
        self.assertAlmostEqual(s["rate"], 120000 / 2080)
        self.assertAlmostEqual(C.Service(FakeHub(self.tmp.name, {"capacity": {"annualSalary": "x", "hoursPerWeek": -3}})).settings()["rate"], RATE)

    def test_every_person_shows_their_manager_from_the_directory_and_the_planner_shows_the_bands(self):
        self.fill()
        self.svc.add_person(LEAD, {"groupId": self.g, "upn": "cy@example.com"})
        view = self.svc.group_view(LEAD, self.g)
        self.assertEqual({p["name"]: p["manager"] for p in view["people"]}, {"Ann Lee": "Pat Boss", "Bob Ray": "Pat Boss", "Cy Moss": "Lee Chief"})
        self.assertEqual({p["health"] for p in view["people"]}, {"under"})  # nothing planned yet
        self.assertEqual(self.svc.status(LEAD)["thresholds"], {"under": 50, "healthyFrom": 75, "highFrom": 96})
        self.svc.hub.directory_managers = lambda: {}  # managers not read yet
        self.assertEqual({p["manager"] for p in self.svc.group_view(LEAD, self.g)["people"]}, {C.NO_MANAGER})

    def test_the_report_summarises_by_manager_and_can_show_one_managers_team(self):
        self.fill()
        self.svc.add_person(LEAD, {"groupId": self.g, "upn": "cy@example.com"})
        cy = next(p["id"] for p in self.svc.store.d["people"] if p["upn"] == "cy@example.com")
        self.svc.save_allocation(LEAD, {"groupId": self.g, "projectId": self.p, "personId": self.ann, "hoursPerWeek": 32, "start": "2026-01-05", "end": "2026-01-30"})
        self.svc.save_allocation(LEAD, {"groupId": self.g, "projectId": self.p, "personId": cy, "hoursPerWeek": 8, "start": "2026-01-05", "end": "2026-01-30"})
        rep = self.svc.report(LEAD, self.g, "2026-01-05", "2026-01-30")
        self.assertEqual([(m["manager"], m["people"]) for m in rep["managers"]], [("Lee Chief", 1), ("Pat Boss", 2)])
        boss = next(m for m in rep["managers"] if m["manager"] == "Pat Boss")
        self.assertEqual((boss["healthy"], boss["under"]), (1, 1))  # Ann at 80% is healthy; Bob has nothing planned
        self.assertEqual(rep["totals"]["people"], 3)
        mine = self.svc.report(LEAD, self.g, "2026-01-05", "2026-01-30", "Lee Chief")
        self.assertEqual((mine["manager"], [p["name"] for p in mine["people"]], mine["totals"]["people"]), ("Lee Chief", ["Cy Moss"], 1))
        self.assertEqual([p["name"] for p in mine["projects"]], ["Gateway"])  # only projects that team works on
        self.assertEqual(len(mine["managers"]), 2)  # the summary still lists every team
        none = self.svc.report(LEAD, self.g, "2026-01-05", "2026-01-30", "Nobody Boss")
        self.assertEqual((none["people"], none["projects"]), ([], []))

    def test_the_group_summary_never_shows_the_sign_in_names_kept_for_access(self):
        self.svc.save_group(LEAD, {"id": self.g, "name": "Platform", "viewers": [{"upn": "cy@example.com"}]})
        viewers = self.svc.status(LEAD)["groups"][0]["viewers"]
        self.assertEqual(sorted(viewers[0]), ["mail", "name", "upn"])
        self.assertEqual(self.svc.store.d["groups"][0]["viewers"][0]["also"], ["CORP\\cy"])

    def test_leads_and_viewers_are_listed_as_users_and_the_access_sync_starts(self):
        self.svc.save_group(LEAD, {"id": self.g, "name": "Platform", "leads": [{"upn": "ann@example.com"}], "viewers": [{"upn": "cy@example.com"}]})
        sso = FakeSso()
        with mock.patch.object(C.ppm_rdpsync, "request_sync", return_value="started") as sync:
            out = self.svc.provision_access(sso, LEAD, self.g)
        self.assertEqual((out["listed"], out["failed"], out["sync"]), (3, 0, "started"))  # the lead who made the group, the other lead and the viewer
        self.assertEqual(sorted(x[0] for x in sso.listed), ["ann@example.com", "cy@example.com", "lead@example.com"])
        self.assertEqual(dict((x[0], x[1]) for x in sso.listed)["cy@example.com"], ["CORP\\cy"])  # the Windows name goes with them so the sync can find the account
        sync.assert_called_once()

    def test_the_people_in_a_group_are_listed_as_users_too_with_their_windows_names(self):
        self.fill()
        sso = FakeSso(named=["lead@example.com"])
        with mock.patch.object(C.ppm_rdpsync, "request_sync", return_value="started"):
            out = self.svc.provision_access(sso, LEAD, self.g)
        self.assertEqual(out["listed"], 2)
        self.assertEqual(dict((x[0], x[1]) for x in sso.listed)["ann@example.com"], ["CORP\\ann"])
        with mock.patch.object(C.ppm_rdpsync, "request_sync") as sync:
            one = self.svc.provision_access(FakeSso(), LEAD, self.g, only=[{"upn": "bob@example.com", "groupId": self.g}])
        self.assertEqual(one["listed"], 1)
        sync.assert_called_once()

    def test_nobody_new_to_list_means_no_sync_and_a_failed_listing_is_counted_not_raised(self):
        self.svc.save_group(LEAD, {"id": self.g, "name": "Platform", "viewers": [{"upn": "cy@example.com"}]})
        with mock.patch.object(C.ppm_rdpsync, "request_sync") as sync:
            out = self.svc.provision_access(FakeSso(named=["lead@example.com", "cy@example.com"]), LEAD, self.g)
            self.assertEqual(out, {"listed": 0, "failed": 0})
            sync.assert_not_called()

        class Broken(FakeSso):
            def ensure_listed(self, *a, **k):
                raise ApiError(500, "disk full")
        self.assertEqual(self.svc.provision_access(Broken(), LEAD, self.g)["failed"], 2)

    def test_a_viewer_sees_only_their_group_and_a_stranger_sees_none(self):
        self.svc.save_group(LEAD, {"id": self.g, "name": "Platform", "viewers": [{"upn": "cy@example.com"}]})
        self.svc.save_group(LEAD, {"name": "Secret"})
        viewer = {"upn": "cy@example.com", "name": "Cy", "role": "user"}
        self.assertEqual([g["name"] for g in self.svc.status(viewer)["groups"]], ["Platform"])
        self.assertEqual(self.svc.status(OTHER)["groups"], [])
        self.assertEqual(self.svc.report(viewer, "all", "2026-01-01", "2026-03-31")["groups"][0]["name"], "Platform")

    def test_the_report_covers_every_visible_group_and_raises_findings(self):
        self.fill()
        other = self.svc.save_group(LEAD, {"name": "Data"})["id"]
        self.svc.save_project(LEAD, {"groupId": other, "name": "Empty", "priority": 8, "effort": 3, "status": "In progress"})
        self.svc.save_group(OTHER, {"name": "Hidden"})
        rep = self.svc.report(LEAD, "all", "2026-01-01", "2026-12-31")
        self.assertEqual([g["name"] for g in rep["groups"]], ["Data", "Platform"])
        self.assertEqual(rep["totals"]["people"], 2)
        self.assertTrue(any("nobody assigned" in i["title"] for i in rep["insights"]))
        self.assertTrue(any("no time off" in i["title"].lower() for i in rep["insights"]))
        with self.assertRaises(ApiError):
            self.svc.report(OTHER, self.g)
        one = self.svc.report(LEAD, self.g, "2026-01-01", "2026-03-31")
        self.assertEqual(len(one["groups"]), 1)

    def test_the_ai_gets_numbered_people_never_names(self):
        self.fill()
        self.svc.save_allocation(LEAD, {"groupId": self.g, "projectId": self.p, "personId": self.ann, "hoursPerWeek": 60, "start": "2026-01-05", "end": "2026-01-16"})
        out = self.svc.ai_review(LEAD, self.g, "2026-01-01", "2026-03-31")
        self.assertEqual((out["summary"], out["risks"][0]["title"]), ("S", "R"))
        agent, sent = self.hub.sent[0]
        self.assertEqual(agent, "capacity")
        self.assertNotIn("Ann Lee", sent)
        self.assertNotIn("Bob Ray", sent)
        self.assertIn("Person 1", sent)


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = FakeHub(self.tmp.name)

    def call(self, user, method, path, body=None, header=True, sso=None):
        raw = json.dumps(body or {}).encode()
        got = {}
        h = SimpleNamespace(path=path, headers={"X-PPM": "1" if header else "", "Content-Length": str(len(raw))}, rfile=io.BytesIO(raw), client_address=("127.0.0.1", 1), sso=sso,
                            _json=lambda status, data: got.update(status=status, data=data))
        C.handle(h, self.hub, method, [p for p in path.split("?")[0].split("/") if p], user)
        return got["status"], got["data"]

    def test_the_routes_create_read_and_refuse(self):
        st, g = self.call(LEAD, "POST", "/api/capacity/groups", {"name": "Board"})
        self.assertEqual(st, 200)
        st, view = self.call(LEAD, "GET", f"/api/capacity/groups/{g['id']}")
        self.assertEqual((st, view["group"]["name"]), (200, "Board"))
        self.assertEqual(self.call(OTHER, "GET", f"/api/capacity/groups/{g['id']}")[0], 404)
        self.assertEqual(self.call(LEAD, "POST", "/api/capacity/groups", {"name": "x"}, header=False)[0], 403)
        self.assertEqual(self.call(LEAD, "GET", "/api/capacity/people?q=ann")[1][0]["upn"], "ann@example.com")
        self.assertEqual(self.call(LEAD, "GET", "/api/capacity/nothing")[0], 404)
        st, rep = self.call(LEAD, "GET", "/api/capacity/report?group=all&start=2026-01-01&end=2026-06-30")
        self.assertEqual((st, rep["period"]["start"]), (200, "2026-01-01"))
        self.assertEqual(self.call(LEAD, "GET", "/api/capacity/report?group=all&start=bad")[0], 400)

    def test_saving_a_group_lists_its_leads_and_viewers_and_says_how_many(self):
        sso = FakeSso()
        with mock.patch.object(C.ppm_rdpsync, "request_sync", return_value="started"):
            st, g = self.call(LEAD, "POST", "/api/capacity/groups", {"name": "Board", "viewers": [{"upn": "cy@example.com"}]}, sso=sso)
        self.assertEqual((st, g["access"]["listed"], g["access"]["sync"]), (200, 2, "started"))
        self.assertTrue(any(e[0] == "capacity-group-saved" and "2 listed as Users" in e[1] for e in sso.events))
        st, plain = self.call(LEAD, "POST", "/api/capacity/groups", {"name": "Other"})
        self.assertEqual(plain["access"], {"listed": 0, "failed": 0})  # no sign-in module: nothing to list

    def test_the_directory_search_returns_only_what_the_planner_needs(self):
        st, found = self.call(LEAD, "GET", "/api/capacity/people?q=ann")
        self.assertEqual(sorted(found[0]), ["dept", "name", "title", "upn"])


class DemoTests(unittest.TestCase):
    def test_the_preview_has_example_groups_that_compute(self):
        hub = SimpleNamespace(demo=True, data_dir="", cfg={}, ai_status=lambda: {"enabled": True}, roster_person=None)
        svc = C.Service(hub)
        rep = svc.report(ADMIN, "all", None, None)
        self.assertEqual(len(rep["groups"]), 2)
        self.assertTrue(rep["insights"])
        self.assertEqual(svc.status(ADMIN)["groups"][0]["role"], "admin")


if __name__ == "__main__":
    unittest.main()
