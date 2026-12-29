import csv
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_fabric as F  # noqa: E402
import ppm_tableauinv as T  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

COLS = ["DS Name", "DS Owner", "Auth", "Parent Type", "WB Owner", "Flow Owner", "Parent Name\n(if parent = a WB, this is WB name)", "Effective Project Name", "DB Type", "DB Connection Name", "DB Server", "DB Connection User", "View Name"]
NA = "N/A"


def ds(name, owner, project, auth=NA, db=NA, conn=NA, server=NA, user=NA):
    return [name, owner, auth, "Project", NA, NA, project, project, db, conn, server, user, NA]


def wb(name, owner, project, *views):
    rows = [["", "", "", "Workbook", owner, NA, name, project, NA, NA, NA, NA, views[0] if views else NA]]
    return rows + [[""] * 12 + [v] for v in views[1:]]


def flow(name, owner, project):
    return ["", "", "", "Flow", NA, owner, name, project, "hyper", "Data/Extracts/Extract.hyper", NA, "", NA]


ROWS = (
    [ds("claims_dm (claimsdb.claims_dm) (claimsdb)", "ANN LEE", "Production_Claims_Ops")] + wb("Claims Overview", "ANN LEE", "Production_Claims_Ops", "Summary", "Detail")
    + [ds("claims_dm (claimsdb.claims_dm) (claimsdb) (2)", "ANN LEE", "Production_Claims_Ops")] + wb("Claims Overview", "ANN LEE", "Production_Claims_Ops", "Summary", "Detail", "Trend")
    + wb("Claims By Plan", "ANN LEE", "Production_Claims_Ops", "Plans")
    + [ds("Tickets (SMS)", "SVC_TABLEAU", "Production_Service_Ops", "sspi", "sqlserver", "SMS", "sqlhost01", "svcacct")] + [["", "", "", "", "", "", "", "", "", "MPSInfo", "sqlhost02", NA, NA]]
    + wb("Ticket Trends", "SVC_TABLEAU", "Production_Service_Ops", "Trend", "Aging")
    + [ds("Member Roster", "RAJ PATEL", "Production_Members_Ops", db="hyper", conn="Data/Extracts/Extract.hyper")]
    + [flow("Member Roster Flow", "RAJ PATEL", "Production_Members_Ops"), ["", "", "", "", NA, NA, "Second Flow", "Production_Members_Ops", "hyper", "Data/Extracts/Extract.hyper", NA, "", NA]]
    + [ds("Sheet1 (Budget)", "RAJ PATEL", "Production_Members_Ops")] + wb("Budget View", "RAJ PATEL", "Production_Members_Ops", "Budget")
    + [ds("Orders (Sample - Superstore)", "ANN LEE", "Samples_Tableau Samples")] + wb("Superstore", "ANN LEE", "Samples_Tableau Samples", "Overview")
    + [ds("Sessions", "RAJ PATEL", "Production_Tableau Tools"), ds("users+ (workgroup)", "RAJ PATEL", "Kristen's Tests_ Changed the Folder Name")]
    + [ds("Member Outreach Datasources (copy)", "ANN LEE", "Production_Claims_Ops"), ds("Custom SQL Query (RA40I)", "ANN LEE", "Production_Claims_Ops")] + wb("Outreach", "ANN LEE", "Production_Claims_Ops", "Home")
)


def assessed(cfg=None):
    return T.assess(T.parse(COLS, ROWS), cfg, today=date(2026, 12, 1))


class ParseTests(unittest.TestCase):
    def test_the_long_header_is_recognised(self):
        self.assertTrue(T.is_export(COLS))
        self.assertFalse(T.is_export(["UPN", "Decision"]))

    def test_a_sheet_without_the_columns_is_refused(self):
        with self.assertRaises(ValueError):
            T.parse(["a", "b"], [["1", "2"]])

    def test_continuation_rows_extend_the_source_before_them(self):
        inv = T.parse(COLS, ROWS)
        tick = next(s for s in inv["sources"] if s["name"] == "Tickets (SMS)")
        self.assertEqual([c["server"] for c in tick["connections"]], ["sqlhost01", "sqlhost02"])
        self.assertEqual(tick["auth"], "sspi")
        roster = next(s for s in inv["sources"] if s["name"] == "Member Roster")
        self.assertEqual([(p["type"], p["name"]) for p in roster["parents"]], [("Project", "Production_Members_Ops"), ("Flow", "Member Roster Flow"), ("Flow", "Second Flow")])
        claims = inv["sources"][0]
        self.assertEqual(next(p for p in claims["parents"] if p["type"] == "Workbook")["views"], ["Summary", "Detail"])

    def test_na_is_not_a_value(self):
        inv = T.parse(COLS, ROWS)
        self.assertEqual(inv["sources"][0]["connections"], [])


class ClassifyTests(unittest.TestCase):
    def kind(self, name, project="Production_X_Y", **kw):
        s = T.parse(COLS, [ds(name, "A B", project, **kw)])["sources"][0]
        return T.classify(s)

    def test_samples_tests_and_tableau_administration_are_retired(self):
        self.assertEqual(self.kind("Economy", "Samples_Tableau Samples")["retire"], "sample")
        self.assertEqual(self.kind("Whatever", "Kristen's Tests_ Changed the Folder Name")["retire"], "test")
        self.assertEqual(self.kind("site_roles+ (workgroup)")["retire"], "admin")
        self.assertEqual(self.kind("Sessions (2)")["retire"], "admin")
        self.assertEqual(self.kind("Anything", "Production_Tableau Tools")["retire"], "admin")
        self.assertEqual(self.kind("Old Report", "Archive_Production_X")["retire"], "archive")
        self.assertEqual(self.kind("Latest Report", "Production_Tests_Y")["retire"], "test")

    def test_a_business_source_is_not_retired(self):
        self.assertEqual(self.kind("Claims")["retire"], "")
        self.assertEqual(self.kind("Contestants", "Production_Attestation_Y")["retire"], "")

    def test_origin_is_stated_or_read_from_the_name_and_says_which(self):
        a = self.kind("tickets", db="sqlserver", server="h1")
        self.assertEqual((a["kind"], a["basis"]), ("relational", "stated"))
        b = self.kind("claims_dm (claimsdb.claims_dm) (claimsdb)")
        self.assertEqual((b["kind"], b["schema"], b["table"], b["basis"]), ("datalake", "claimsdb", "claims_dm", "inferred from the name"))
        c = self.kind("TAA_X (ACTANLYS.TAA_X) (ACTANLYS)")
        self.assertEqual((c["kind"], c["schema"], c["basis"]), ("relational", "ACTANLYS", "inferred from the name"))
        self.assertEqual(self.kind("Budget (copy)")["kind"], "unknown")
        self.assertEqual(self.kind("Sheet1 (Budget)")["kind"], "file")
        self.assertEqual(self.kind("Data", db="hyper", conn="x.hyper")["kind"], "extract")
        self.assertTrue(self.kind("Custom SQL Query (abc)")["custom"])

    def test_a_flow_output_is_a_prep_source(self):
        inv = T.parse(COLS, [ds("Out", "A B", "Production_X_Y", db="hyper", conn="e.hyper"), flow("F", "A B", "Production_X_Y")])
        self.assertEqual(T.classify(inv["sources"][0])["kind"], "prep")

    def test_names_and_areas(self):
        self.assertEqual(T.logical("Site_Roles+ (workgroup) (2)"), "site_roles (workgroup)")
        self.assertEqual(T.logical("X (local copy)"), "x")
        self.assertEqual(T.area_of("Production_4097 Analytics_CPSS"), ("CPSS", "4097 Analytics"))
        self.assertEqual(T.area_of("Production_BOIT"), ("BOIT", "Production"))
        self.assertEqual(T.area_of(""), ("", ""))


class AssessTests(unittest.TestCase):
    def test_the_same_source_published_twice_is_one_source_and_views_are_not_counted_twice(self):
        a = assessed()
        t = a["totals"]
        self.assertEqual(t["records"], len(T.parse(COLS, ROWS)["sources"]))
        self.assertLess(t["logical"], t["records"])
        w = next(x for x in a["workbooks"] if x["name"] == "Claims Overview")
        self.assertEqual(w["views"], 3)

    def test_retired_work_is_counted_apart_and_costs_nothing_to_rebuild(self):
        a = assessed()
        by = {x["name"]: x for x in a["workbooks"]}
        self.assertEqual(by["Superstore"]["retire"], "sample")
        self.assertEqual(by["Superstore"]["days"], 0)
        self.assertEqual(a["totals"]["workbooksMigrating"], a["totals"]["workbooks"] - 1)
        self.assertGreater(a["disposition"]["dataSources"]["admin"], 0)

    def test_workbooks_that_share_a_source_are_one_group(self):
        a = assessed()
        self.assertEqual(a["clusterSummary"]["shared"], 1)
        self.assertEqual(a["clusters"][0]["workbooks"], 2)
        self.assertIn("Claims Overview", a["clusters"][0]["names"])

    def test_the_service_account_is_named_and_flagged_and_people_are_not(self):
        a = assessed()
        svc = [o for o in a["owners"] if o["serviceAccount"]]
        self.assertEqual([o["name"] for o in svc], ["SVC_TABLEAU"])
        self.assertEqual(a["totals"]["owners"], len(a["owners"]) - 1)
        self.assertTrue(any("service account" in f["text"] for f in a["findings"]))

    def test_stated_connections_are_listed_and_tableaus_own_are_not(self):
        a = assessed()
        self.assertEqual({s["server"] for s in a["systems"]}, {"sqlhost01", "sqlhost02"})
        self.assertEqual(next(s for s in a["systems"] if s["server"] == "sqlhost01")["auth"], ["sspi"])

    def test_the_effort_adds_up_and_the_weights_and_team_can_be_changed(self):
        a = assessed()
        e = a["effort"]
        self.assertAlmostEqual(sum(x["days"] for x in e["lines"]), e["personDays"], delta=2)
        b = assessed({"tableauWeights": {"perFlow": 30, "bogus": 5, "workbookBase": "x"}, "tableauTeamSize": 2})
        self.assertGreater(b["effort"]["personDays"], e["personDays"])
        self.assertEqual(b["effort"]["weights"]["workbookBase"], T.WEIGHTS["workbookBase"])
        self.assertNotIn("bogus", b["effort"]["weights"])
        self.assertEqual(b["effort"]["teamSize"], 2)
        self.assertGreater(b["effort"]["elapsedDays"], e["elapsedDays"])

    def test_every_area_with_work_lands_in_a_wave_once_and_the_foundation_comes_first(self):
        a = assessed()
        self.assertEqual(a["waves"][0]["wave"], 0)
        placed = [x for wv in a["waves"] for x in wv["areas"]]
        self.assertEqual(len(placed), len(set(placed)))
        for ar in a["areas"]:
            if ar["days"] > 0:
                self.assertTrue(ar["waves"], ar["area"])
        self.assertLessEqual(a["waves"][0]["start"], a["waves"][-1]["end"])
        self.assertEqual(a["waves"][0]["start"], "2026-12-01")

    def test_a_big_area_is_split_by_team_folder_and_a_small_one_is_not(self):
        areas = [{"area": "Big", "days": 100.0, "tier": 0, "workbooks": 9, "views": 9, "flows": 0, "units": [
            {"team": "a", "days": 60.0, "tier": 0, "workbooks": 5, "views": 5, "flows": 0}, {"team": "b", "days": 40.0, "tier": 1, "workbooks": 4, "views": 4, "flows": 0}]},
            {"area": "Small", "days": 10.0, "tier": 0, "workbooks": 2, "views": 2, "flows": 0, "units": [{"team": "x", "days": 6.0}, {"team": "y", "days": 4.0}]}]
        labels = [u["label"] for u in T.plan_units(areas)]
        self.assertEqual(labels, ["Big / a", "Big / b", "Small"])

    def test_nothing_is_estimated_that_the_export_does_not_hold(self):
        a = assessed()
        self.assertTrue(any("Sizes" in g for g in a["gaps"]))
        self.assertTrue(any("Use" in g for g in a["gaps"]))
        text = json.dumps(a)
        self.assertNotIn("storageGb", text)

    def test_the_demo_assessment_is_whole_and_serialisable(self):
        d = T.demo()
        json.dumps(d)
        self.assertGreater(d["totals"]["workbooks"], 0)


class PlannerTests(unittest.TestCase):
    def inv(self):
        return T.for_planner(assessed())

    def test_the_planner_gets_the_assessed_figures_and_the_team_to_finish_by_the_end_date(self):
        inv = self.inv()
        a = F.tableau_addition(None, {}, set(), None, inv, "2027-12-01", today=date(2026, 12, 1))
        self.assertEqual((a["basis"], a["live"], a["extraViewers"], a["storageGb"]), ("inventory", False, 0, 0.0))
        self.assertEqual((a["workbooks"], a["extraCreators"], a["migrationDays"]), (inv["workbooks"], inv["owners"], inv["elapsedDays"]))
        self.assertEqual(a["finishBy"]["workingDays"], round(365 * 5 / 7))
        self.assertEqual(a["finishBy"]["team"], -(-inv["personDays"] // a["finishBy"]["workingDays"]))
        self.assertIsNone(F.tableau_addition(None, {}, set()))

    def test_with_the_server_connected_the_live_people_stay_and_the_effort_comes_from_the_export(self):
        tab = {"users": {"active": {"creators": 5, "publishers": 5, "viewers": 100}}, "workbooks": {"active": 200, "total": 500, "activeSizeMb": 10240}, "datasources": {"withExtracts": 40}}
        a = F.tableau_addition(tab, {}, set(), None, self.inv())
        self.assertEqual((a["extraCreators"], a["extraViewers"], a["storageGb"], a["live"]), (10, 100, 10.0, True))
        self.assertEqual(a["migrationDays"], self.inv()["elapsedDays"])

    def test_assessed_tableau_days_are_reported_beside_the_power_bi_days_and_do_not_move_them(self):
        base = F.estimate_migration(workspaces=10)
        more = F.estimate_migration(workspaces=10, tableau_workbooks=500, tableau_extracts=500, tableau_days=120)
        self.assertEqual(more["estimatedDays"], base["estimatedDays"])
        self.assertEqual(more["tableauDays"], 120)


class HubTests(unittest.TestCase):
    def blob(self):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(COLS)
        w.writerows(ROWS)
        return out.getvalue().encode("utf-8")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub({}, self.tmp.name, demo=False)

    def test_nothing_is_there_until_an_export_is_imported(self):
        with self.assertRaises(ApiError) as e:
            self.hub.tableau_inventory()
        self.assertEqual(e.exception.status, 404)
        self.assertIsNone(self.hub.fabric_overview()["tableauAddition"])

    def test_import_assess_feed_the_planner_and_remove(self):
        out = self.hub.tableau_inventory_import("export.csv", self.blob())
        self.assertGreater(out["rows"], 10)
        a = self.hub.tableau_inventory()
        self.assertEqual(a["totals"]["records"], len(T.parse(COLS, ROWS)["sources"]))
        self.assertFalse(a["demo"])
        ov = self.hub.fabric_overview()
        self.assertEqual(ov["tableauAddition"]["basis"], "inventory")
        body = {"premiumSku": "P1", "viewers": 10, "creators": 2, "migration": {"workspaces": 5, "overlapDays": 200}}
        plain = self.hub.fabric_plan(body)["migration"]
        body["migration"]["tableauFromExport"] = True
        with_export = self.hub.fabric_plan(body)["migration"]
        self.assertEqual(with_export["estimatedDays"], plain["estimatedDays"])
        self.assertEqual(with_export["tableauDays"], a["effort"]["elapsedDays"])
        self.assertTrue(os.path.isdir(os.path.join(self.tmp.name, "tableau")))
        self.assertEqual(self.hub.tableau_inventory_delete(), {"deleted": 1})
        with self.assertRaises(ApiError):
            self.hub.tableau_inventory()

    def test_a_newer_export_replaces_the_older_one(self):
        self.hub.tableau_inventory_import("one.csv", self.blob())
        self.hub.tableau_inventory_import("two.csv", self.blob())
        self.assertEqual(len(os.listdir(os.path.join(self.tmp.name, "tableau"))), 1)

    def test_a_file_without_the_export_columns_is_refused_and_nothing_is_kept(self):
        with self.assertRaises(ApiError) as e:
            self.hub.tableau_inventory_import("other.csv", b"UPN,Decision\na@x.com,Keep\n")
        self.assertEqual(e.exception.status, 400)
        self.assertFalse(os.path.isdir(os.path.join(self.tmp.name, "tableau")) and os.listdir(os.path.join(self.tmp.name, "tableau")))

    def test_the_preview_serves_an_example_and_saves_nothing(self):
        hub = Hub({}, self.tmp.name, demo=True)
        a = hub.tableau_inventory()
        self.assertTrue(a["demo"])
        json.dumps(a)
        with self.assertRaises(ApiError):
            hub.tableau_inventory_import("x.csv", self.blob())
        self.assertEqual(hub.fabric_overview()["tableauAddition"]["basis"], "inventory")


if __name__ == "__main__":
    unittest.main()
