import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_collect as C  # noqa: E402
import ppm_demo  # noqa: E402
import ppm_fabric as F  # noqa: E402
import ppm_http  # noqa: E402
import ppm_query  # noqa: E402
import ppm_tableau as T  # noqa: E402
from ppm_hub import Hub  # noqa: E402

NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)


def ago(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeAuth:
    tenant_id = "11111111-1111-1111-1111-111111111111"

    def token(self, scope):
        return "t"


class SummariseTests(unittest.TestCase):
    users = [{"name": "Ann@Example.com", "siteRole": "Creator", "lastLogin": ago(3)}, {"name": "bob@example.com", "siteRole": "ExplorerCanPublish", "lastLogin": ago(200)},
             {"name": "cy@example.com", "siteRole": "Viewer", "lastLogin": ago(10)}, {"name": "di@example.com", "siteRole": "Explorer", "lastLogin": None},
             {"name": "ed@example.com", "siteRole": "Unlicensed", "lastLogin": ago(1)}]

    def test_roles_are_grouped_and_inactive_users_are_not_active(self):
        d, names = T.summarise(self.users, [], [], [], NOW)
        u = d["users"]
        self.assertEqual((u["licensed"], u["unlicensed"], u["creators"], u["publishers"], u["viewers"]), (4, 1, 1, 1, 2))
        self.assertEqual(u["active"], {"creators": 1, "publishers": 0, "viewers": 1})
        self.assertEqual((u["inactive"], u["neverSignedIn"]), (1, 1))
        self.assertEqual(names, {"ann@example.com": "creators", "cy@example.com": "viewers"})

    def test_a_workbook_is_in_use_when_viewed_or_recently_updated(self):
        wbs = [{"id": "a", "name": "Viewed", "size": "100", "updatedAt": ago(900), "project": {"name": "P1"}}, {"id": "b", "name": "Fresh", "size": "50", "updatedAt": ago(10), "project": {"name": "P1"}},
               {"id": "c", "name": "Dead", "size": "2048", "updatedAt": ago(900), "project": {"name": "P2"}}]
        views = [{"workbook": {"id": "a"}, "usage": {"totalViewCount": "7"}}, {"workbook": {"id": "a"}, "usage": {"totalViewCount": "3"}}]
        d, _ = T.summarise([], wbs, views, [{"type": "hyper", "hasExtracts": "true"}, {"type": "sqlserver", "hasExtracts": "false"}], NOW)
        w = d["workbooks"]
        self.assertEqual((w["total"], w["active"], w["unused"], w["sizeMb"], w["activeSizeMb"], w["largestMb"]), (3, 2, 1, 2198.0, 150.0, 2048.0))
        self.assertEqual(next(x for x in w["top"] if x["name"] == "Viewed")["views"], 10)
        self.assertEqual(d["datasources"]["withExtracts"], 1)
        self.assertEqual(d["workbooks"]["byProject"][0]["project"], "P2")


class ClientTests(unittest.TestCase):
    def fake(self, log, pages=None):
        def fetch(method, url, headers, body=None):
            log.append((method, url, dict(headers), body))
            if url.endswith("/auth/signin"):
                return 200, json.dumps({"credentials": {"token": "TOK", "site": {"id": "site-1"}}}).encode()
            if url.endswith("/auth/signout"):
                return 204, b""
            if "/serverinfo" in url:
                return 200, json.dumps({"serverInfo": {"productVersion": {"value": "2026.1"}}}).encode()
            return 200, json.dumps((pages or {}).get(url.split("?")[0].rsplit("/", 1)[-1], {})).encode()
        return fetch

    def test_sign_in_sends_the_token_and_every_later_call_carries_the_auth_header(self):
        log = []
        c = T.Client("https://t.example.com", "3.22", "", fetch=self.fake(log, {"users": {"pagination": {"totalAvailable": "1"}, "users": {"user": [{"name": "a"}]}}}))
        c.sign_in("n", "s", "")
        rows = c.paged("/users", "users", "user")
        c.sign_out()
        self.assertEqual(rows, [{"name": "a"}])
        self.assertEqual(log[0][3]["credentials"]["personalAccessTokenName"], "n")
        self.assertEqual(log[1][2]["X-Tableau-Auth"], "TOK")
        self.assertIn("/api/3.22/sites/site-1/users?", log[1][1])
        self.assertTrue(all(x[0] == "GET" for x in log[1:-1]))  # only the sign-in and sign-out are not reads

    def test_paging_continues_until_the_total_is_read(self):
        calls = []

        def fetch(method, url, headers, body=None):
            if url.endswith("/auth/signin"):
                return 200, json.dumps({"credentials": {"token": "T", "site": {"id": "s"}}}).encode()
            calls.append(url)
            page = int(url.split("pageNumber=")[1].split("&")[0])
            rows = [{"name": f"u{page}-{i}"} for i in range(T.PAGE)] if page == 1 else [{"name": "last"}]
            return 200, json.dumps({"pagination": {"totalAvailable": str(T.PAGE + 1)}, "users": {"user": rows}}).encode()
        c = T.Client("https://t.example.com", "3.22", "", fetch=fetch)
        c.sign_in("n", "s", "")
        self.assertEqual(len(c.paged("/users", "users", "user")), T.PAGE + 1)
        self.assertEqual(len(calls), 2)

    def test_a_server_that_returns_no_token_is_an_error(self):
        c = T.Client("https://t.example.com", "3.22", "", fetch=lambda m, u, h, b=None: (200, b"{}"))
        with self.assertRaises(ppm_http.ApiError):
            c.sign_in("n", "s", "")

    def test_settings_need_an_https_server_and_a_saved_token(self):
        env = {"PPM_TABLEAU_PAT_NAME": "n", "PPM_TABLEAU_PAT_SECRET": "s"}.get
        for bad in ({}, {"server": "http://t.example.com"}, {"server": "https://t.example.com/path?x"}):
            with self.assertRaises(ppm_http.ApiError):
                T.settings({"tableau": bad}, env)
        with self.assertRaises(ppm_http.ApiError):
            T.settings({"tableau": {"server": "https://t.example.com", "apiVersion": "9"}}, env)
        with self.assertRaises(ppm_http.ApiError):
            T.settings({"tableau": {"server": "https://t.example.com", "site": "a b"}}, env)
        with self.assertRaises(ppm_http.ApiError) as cm:
            T.settings({"tableau": {"server": "https://t.example.com"}}, {}.get)
        self.assertIn("Save-TableauCredential", str(cm.exception))
        self.assertEqual(T.settings({"tableau": {"server": "https://t.example.com/", "site": "bcbs"}}, env)[:3], ("https://t.example.com", "bcbs", "3.22"))

    def test_collect_reads_everything_signs_out_and_never_stores_the_secret(self):
        log = []
        pages = {"users": {"pagination": {"totalAvailable": "1"}, "users": {"user": [{"name": "a@example.com", "siteRole": "Viewer", "lastLogin": ago(2)}]}},
                 "workbooks": {"pagination": {"totalAvailable": "1"}, "workbooks": {"workbook": [{"id": "w", "name": "W", "size": "10", "updatedAt": ago(5), "project": {"name": "P"}}]}},
                 "views": {"views": {"view": []}}, "datasources": {"datasources": {"datasource": [{"type": "hyper", "hasExtracts": "true"}]}}}
        ctx = C.Ctx(FakeAuth(), {"tableau": {"server": "https://t.example.com"}}, {})
        with mock.patch.dict(os.environ, {"PPM_TABLEAU_PAT_NAME": "n", "PPM_TABLEAU_PAT_SECRET": "SECRET-VALUE"}), mock.patch.object(T.Client, "_fetch", staticmethod(self.fake(log, pages))):
            out = C.COLLECTORS["tableau"](ctx)
        self.assertEqual((out["counts"], out["server"]), ({"users": 1, "workbooks": 1, "dataSources": 1}, "t.example.com"))
        self.assertEqual(log[-1][1].rsplit("/", 1)[-1], "signout")
        self.assertNotIn("SECRET-VALUE", json.dumps(out))
        self.assertEqual(ctx.data["_tableau_users"], {"a@example.com": "viewers"})

    def test_a_token_that_sees_nobody_is_warned_about(self):
        pages = {"users": {"users": {}}, "workbooks": {"workbooks": {}}, "views": {}, "datasources": {}}
        ctx = C.Ctx(FakeAuth(), {"tableau": {"server": "https://t.example.com"}}, {})
        with mock.patch.dict(os.environ, {"PPM_TABLEAU_PAT_NAME": "n", "PPM_TABLEAU_PAT_SECRET": "s"}), mock.patch.object(T.Client, "_fetch", staticmethod(self.fake([], pages))):
            out = C.COLLECTORS["tableau"](ctx)
        self.assertTrue(any("site administrator" in w for w in out["warnings"]))


def table(columns, rows, name="export.csv"):
    return ppm_query.Table("d1", name, "Sheet1", {"columns": columns, "rows": rows})


class StorageTests(unittest.TestCase):
    estate = [{"capacityId": "c1", "name": "Prod", "sku": "P1", "region": "East US", "workspaces": 10, "models": 100, "largeModels": 4},
              {"capacityId": "c2", "name": "Dev", "sku": "P1", "workspaces": 2, "models": 10, "largeModels": 0},
              {"capacityId": None, "name": "Shared (Pro)", "sku": None, "workspaces": 50, "models": 300, "largeModels": 0}]
    caps = [{"id": "c1", "name": "Prod", "sku": "P1"}, {"id": "c2", "name": "Dev", "sku": "P1"}]

    def test_sizes_are_read_in_their_stated_unit(self):
        t = table(["Capacity name", "Dataset size (MB)"], [["Prod", 2048], ["Prod", 1024], ["Dev", 512]])
        by = {x["capacity"]: x for x in F.storage([t])}
        self.assertEqual((by["Prod"]["totalGb"], by["Prod"]["largestGb"], by["Prod"]["items"]), (3.0, 2.0, 2))
        self.assertEqual(F.storage([table(["Name", "Size"], [["a", 5]])]), [])  # a bare "size" has no unit and is never guessed
        self.assertEqual(F.storage([table(["Storage (bytes)"], [[2 * 1024 ** 3]])])[0]["totalGb"], 2.0)

    def test_without_an_export_storage_is_estimated_from_model_counts_and_says_so(self):
        p = F.storage_plan(self.estate, self.caps, [])
        prod = next(r for r in p["rows"] if r["capacity"] == "Prod")
        self.assertEqual((prod["basis"], prod["estimatedGb"], prod["knownGb"]), ("estimated", 96 * 0.5 + 4 * 10, None))
        self.assertEqual((p["basis"], p["measuredGb"]), ("estimated", 0))
        self.assertEqual(p["f64"]["memoryGb"], 25)
        self.assertEqual(p["f64"]["largeFormatModels"], 4)
        self.assertEqual(prod["memoryLimitGb"], 25)

    def test_a_measured_capacity_uses_the_export_and_a_model_too_big_to_refresh_is_flagged(self):
        t = table(["Capacity", "Storage GB"], [["Prod", 15], ["Prod", 3]])
        p = F.storage_plan(self.estate, self.caps, F.storage([t]))
        prod = next(r for r in p["rows"] if r["capacity"] == "Prod")
        self.assertEqual((prod["basis"], prod["knownGb"], prod["gb"], prod["largestKnownGb"], prod["overLimit"]), ("measured", 18.0, 18.0, 15.0, True))
        self.assertEqual(p["basis"], "mixed")
        self.assertEqual(p["measuredGb"], 18.0)
        self.assertEqual(p["f64"]["largestKnownGb"], 15.0)

    def test_the_shared_pro_workspaces_are_not_counted_towards_f64(self):
        p = F.storage_plan(self.estate, self.caps, [])
        self.assertEqual(p["powerBiGb"], round(sum(r["gb"] for r in p["rows"] if r["sku"] == "P1"), 1))

    def test_a_stated_total_and_the_tableau_volume_are_added(self):
        p = F.storage_plan(self.estate, self.caps, [], {"onelakeGb": 500}, {"workbooks": {"activeSizeMb": 2048}})
        self.assertEqual((p["basis"], p["statedGb"], p["tableauGb"], p["totalGb"]), ("stated", 500.0, 2.0, 502.0))
        self.assertEqual(p["f64"]["annualUsd"], round(502 * F.ONELAKE_HOT_PER_GB * 12))

    def test_assumptions_can_be_changed_in_config(self):
        p = F.storage_plan(self.estate, self.caps, [], {"assumedModelGb": 1, "assumedLargeModelGb": 20})
        self.assertEqual(next(r for r in p["rows"] if r["capacity"] == "Prod")["estimatedGb"], 96 + 80)


class TableauAdditionTests(unittest.TestCase):
    tab = {"users": {"active": {"creators": 5, "publishers": 5, "viewers": 100}, "inactiveDays": 90}, "workbooks": {"active": 200, "total": 500, "activeSizeMb": 10240}, "datasources": {"withExtracts": 40}}

    def test_creators_and_publishers_become_power_bi_creators_and_the_rest_viewers(self):
        a = F.tableau_addition(self.tab, {}, set())
        self.assertEqual((a["creators"], a["viewers"], a["extraCreators"], a["extraViewers"], a["overlap"]), (10, 100, 10, 100, None))
        self.assertEqual((a["storageGb"], a["migrationDays"]), (10.0, round(200 * 0.25 + 40 * 0.5)))

    def test_people_already_in_power_bi_are_not_counted_twice_when_names_are_addresses(self):
        names = {"a@x.com": "creators", "b@x.com": "viewers", "c@x.com": "viewers"}
        a = F.tableau_addition(self.tab, names, {"a@x.com", "b@x.com"})
        self.assertEqual((a["overlap"], a["extraCreators"], a["extraViewers"]), ({"creators": 1, "viewers": 1}, 9, 99))

    def test_names_that_are_not_addresses_leave_the_overlap_unknown(self):
        self.assertIsNone(F.tableau_addition(self.tab, {"corp\\ann": "creators"}, {"ann@x.com"})["overlap"])
        self.assertIsNone(F.tableau_addition(None, {}, set()))

    def test_tableau_adds_migration_days(self):
        base = F.estimate_migration(workspaces=10)["estimatedDays"]
        more = F.estimate_migration(workspaces=10, tableau_workbooks=200, tableau_extracts=40)["estimatedDays"]
        self.assertEqual(more - base, 70)

    def test_active_power_bi_names_are_those_who_viewed_or_built(self):
        d = {"A@x.com": {"powerbi": {"ops": {"ViewReport": 2}}}, "b@x.com": {"powerbi": {"ops": {"RefreshDataset": 1}}}}
        self.assertEqual(F.active_names(d), {"a@x.com"})


class OverviewTests(unittest.TestCase):
    def test_the_overview_carries_storage_and_tableau(self):
        ov = F.overview({"capacities": [{"id": "c1", "name": "Prod", "sku": "P1"}], "estate": [{"capacityId": "c1", "name": "Prod", "sku": "P1", "models": 10, "largeModels": 0, "workspaces": 1}]}, [],
                        tableau={"users": {"active": {"creators": 1, "publishers": 0, "viewers": 2}}, "workbooks": {"active": 3, "total": 4, "activeSizeMb": 1024}, "datasources": {"withExtracts": 1}})
        self.assertEqual(ov["storage"]["rows"][0]["estimatedGb"], 5.0)
        self.assertEqual(ov["tableauAddition"]["extraViewers"], 2)
        self.assertIsNone(F.overview({}, [])["tableauAddition"])

    def test_the_demo_hub_serves_it_and_the_plan_counts_tableau_effort(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        ov = hub.fabric_overview()
        self.assertGreater(ov["tableau"]["users"]["licensed"], 0)
        self.assertIsNotNone(ov["tableauAddition"]["overlap"])
        self.assertTrue(ov["storage"]["rows"])
        json.dumps(ov)
        body = {"premiumSku": "P1", "viewers": 100, "creators": 10, "migration": {"workspaces": 5, "overlapDays": 200}}
        base = hub.fabric_plan(body)["migration"]["estimatedDays"]
        body["migration"].update(tableauWorkbooks=100, tableauExtracts=10)
        self.assertEqual(hub.fabric_plan(body)["migration"]["estimatedDays"] - base, 30)
        self.assertIn("tableau", {m["id"] for m in hub.describe()["modules"]})


if __name__ == "__main__":
    unittest.main()
