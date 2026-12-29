import json
import os
import sys
import unittest
from datetime import date
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_azure as Z  # noqa: E402
import ppm_collect as C  # noqa: E402
import ppm_demo  # noqa: E402
import ppm_http  # noqa: E402
from ppm_hub import Hub  # noqa: E402

SUB = "11111111-1111-4111-8111-111111111111"
SUB2 = "22222222-2222-4222-8222-222222222222"


class FakeAuth:
    tenant_id = "11111111-1111-1111-1111-111111111111"

    def token(self, scope):
        return "t"


def ctx(modules=None):
    return C.Ctx(FakeAuth(), {"modules": modules or {}})


def cost_rows(rows):
    cols = ["PreTaxCost", "UsageDate", "ResourceGroupName", "ServiceName", "Currency"]
    return {"properties": {"columns": [{"name": c} for c in cols], "rows": rows}}


class AdvisorTests(unittest.TestCase):
    def test_a_recommendation_becomes_a_flat_row_with_its_resource_group(self):
        raw = {"properties": {"category": "Security", "impact": "High", "impactedField": "Microsoft.Storage/storageAccounts", "impactedValue": "st1",
                              "shortDescription": {"problem": "Restrict network access", "solution": "Add a rule"},
                              "resourceMetadata": {"resourceId": f"/subscriptions/{SUB}/resourceGroups/rg-data/providers/Microsoft.Storage/storageAccounts/st1"}, "lastUpdated": "2026-12-01T10:00:00Z"}}
        a = Z.advisor_item(raw, SUB)
        self.assertEqual((a["category"], a["impact"], a["name"], a["rg"], a["updated"]), ("Security", "High", "st1", "rg-data", "2026-12-01"))

    def test_a_bare_recommendation_does_not_fail(self):
        a = Z.advisor_item({"properties": {"category": "Cost"}}, SUB)
        self.assertEqual((a["category"], a["rg"], a["problem"]), ("Cost", "", ""))


class CostTests(unittest.TestCase):
    def agg(self):
        a = Z.CostAgg()
        rows = []
        for i in range(60):  # 60 days ending 2026-12-01: the last 30 cost 2 a day, the 30 before cost 1
            d = date.fromordinal(date(2026, 12, 1).toordinal() - i)
            rows.append({"PreTaxCost": 2.0 if i < 30 else 1.0, "UsageDate": int(d.strftime("%Y%m%d")), "ResourceGroupName": "RG-Data", "ServiceName": "Storage", "Currency": "USD"})
        a.add(rows, SUB)
        a.add([{"PreTaxCost": 5.0, "UsageDate": 20261201, "ResourceGroupName": "", "ServiceName": "Support", "Currency": "USD"}, {"PreTaxCost": "x", "UsageDate": 20261201}], SUB)
        return a.result()

    def test_cost_is_split_into_the_last_30_days_and_the_30_before(self):
        r = self.agg()
        g = next(x for x in r["byGroup"] if x["name"] == "rg-data")
        self.assertEqual((g["last30"], g["prev30"], g["cost"]), (60.0, 30.0, 90.0))
        self.assertEqual((r["last"], r["total"], r["currency"]), ("2026-12-01", 95.0, "USD"))
        self.assertEqual(len(r["byDay"]), 60)

    def test_a_row_with_no_resource_group_is_kept_and_a_bad_row_is_skipped(self):
        r = self.agg()
        self.assertIn("", {x["name"] for x in r["byGroup"]})
        self.assertEqual(sum(x["cost"] for x in r["byService"]), 95.0)

    def test_cost_is_kept_per_subscription_and_adds_up(self):
        a = Z.CostAgg()
        a.add([{"PreTaxCost": 2.0, "UsageDate": 20261201, "ResourceGroupName": "x", "ServiceName": "Storage", "Currency": "USD"}], SUB)
        a.add([{"PreTaxCost": 3.0, "UsageDate": 20261201, "ResourceGroupName": "y", "ServiceName": "Storage", "Currency": "USD"}], SUB2)
        r = a.result()
        self.assertEqual((r["bySub"][SUB]["total"], r["bySub"][SUB2]["total"], r["total"]), (2.0, 3.0, 5.0))
        self.assertEqual((r["byService"][0]["cost"], r["bySub"][SUB]["byService"][0]["service"], len(r["bySub"][SUB]["byDay"])), (5.0, "Storage", 1))

    def test_no_rows_means_no_cost_not_zero(self):
        self.assertIsNone(Z.CostAgg().result())

    def test_movers_split_rises_from_falls_and_ignore_noise(self):
        m = Z.movers([{"name": "a", "last30": 10, "prev30": 2}, {"name": "b", "last30": 1, "prev30": 9}, {"name": "c", "last30": 5, "prev30": 4.8}])
        self.assertEqual(([x["name"] for x in m["up"]], [x["name"] for x in m["down"]]), (["a"], ["b"]))


class BuildTests(unittest.TestCase):
    def test_groups_join_cost_and_advisor_case_insensitively_and_secret_tags_are_hidden(self):
        agg = CostTests().agg()
        subs = [{"id": SUB, "name": "Prod", "state": "Enabled", "errors": {}}]
        groups = [{"sub": SUB, "name": "RG-Data", "location": "eastus2", "tags": {"Owner": "claims", "db-password": "hunter2hunter2"}}, {"sub": SUB, "name": "rg-empty", "location": "", "tags": {}}]
        adv = [Z.advisor_item({"properties": {"category": "Cost", "impact": "Low", "resourceMetadata": {"resourceId": f"/subscriptions/{SUB}/resourceGroups/rg-DATA/x"}}}, SUB)]
        out = Z.build(subs, groups, adv, agg, 90)
        g = {x["name"]: x for x in out["groups"]}
        self.assertEqual((g["RG-Data"]["cost"], g["RG-Data"]["advisor"], g["RG-Data"]["tagCount"]), (90.0, 1, 2))
        self.assertEqual(g["RG-Data"]["tags"], {"Owner": "claims"})
        self.assertNotIn("hunter2", json.dumps(out))
        self.assertEqual((out["totals"]["untaggedGroups"], out["totals"]["secretTags"], g["rg-empty"]["cost"]), (1, 1, None))
        self.assertEqual(out["subscriptions"][0]["cost"], 95.0)

    def test_no_cost_read_is_none_not_zero(self):
        out = Z.build([{"id": SUB, "name": "P", "errors": {"cost": "403"}}], [], [], None, 90)
        self.assertIsNone(out["cost"])
        self.assertIsNone(out["subscriptions"][0]["cost"])

    def test_advisor_is_counted_per_subscription_and_an_unread_cost_stays_unread(self):
        a1 = Z.advisor_item({"properties": {"category": "Cost", "impact": "High"}}, SUB)
        a2 = Z.advisor_item({"properties": {"category": "Security", "impact": "Low"}}, SUB2)
        agg = Z.CostAgg()
        agg.add([{"PreTaxCost": 4.0, "UsageDate": 20261201, "ServiceName": "S", "Currency": "USD"}], SUB)
        out = Z.build([{"id": SUB, "name": "A", "errors": {}}, {"id": SUB2, "name": "B", "errors": {"cost": "403"}}], [], [a1, a2], agg.result(), 90)
        self.assertEqual(out["advisor"]["bySub"][SUB2], {"total": 1, "byCategory": {"Security": 1}, "byImpact": {"Low": 1}})
        self.assertEqual([s["cost"] for s in out["subscriptions"]], [4.0, None])

    def test_no_cost_read_is_none_not_zero_old(self):
        out = Z.build([{"id": SUB, "name": "P", "errors": {"cost": "403"}}], [], [], None, 90)
        self.assertIsNone(out["cost"])
        self.assertIsNone(out["subscriptions"][0]["cost"])


class CollectorTests(unittest.TestCase):
    def run_collect(self, groups=True, advisor=True, cost=True, modules=None, arg=True):
        def paged(url, tok, **kw):
            if url.endswith("2022-12-01"):
                return iter([{"subscriptionId": SUB, "displayName": "Prod", "state": "Enabled"}, {"subscriptionId": "3", "state": "Disabled"}])
            if "/resourcegroups" in url:
                if not groups:
                    raise ppm_http.ApiError(403, "HTTP 403: nope")
                return iter([{"name": "rg1", "location": "eastus2", "tags": {"Owner": "a"}}])
            if not advisor:
                raise ppm_http.ApiError(403, "HTTP 403: nope")
            return iter([{"properties": {"category": "Cost", "impact": "High", "resourceMetadata": {"resourceId": f"/subscriptions/{SUB}/resourceGroups/rg1/x"}}}])

        def post(url, tok, body, waits=()):
            if not cost:
                raise ppm_http.ApiError(403, "HTTP 403: nope")
            self.body = body
            return cost_rows([[3.5, 20261201, "rg1", "Storage", "USD"]])

        def graph(url, tok, body, **kw):
            if not arg:
                raise ppm_http.ApiError(403, "HTTP 403: nope")
            self.graph_body = body
            return {"data": [{"id": f"/subscriptions/{SUB}/resourceGroups/rg1/providers/Microsoft.Storage/storageAccounts/st1", "name": "st1", "type": "microsoft.storage/storageaccounts", "location": "eastus2",
                              "resourceGroup": "rg1", "subscriptionId": SUB, "properties": {}}]}
        self.ctx = ctx({"azure": modules or {}})
        with mock.patch.object(C, "paged", paged), mock.patch.object(C, "_cost_post", post), mock.patch.object(C, "post_json", graph):
            return C.collect_azure(self.ctx)

    def test_all_three_parts_are_read_for_an_enabled_subscription(self):
        out = self.run_collect()
        self.assertEqual((out["counts"], out["warnings"]), ({"subscriptions": 1, "resourceGroups": 1, "advisor": 1, "resources": 1}, []))
        self.assertEqual(out["groups"][0]["cost"], 3.5)
        self.assertEqual(out["groups"][0]["advisor"], 1)
        self.assertEqual([g["name"] for g in self.body["dataset"]["grouping"]], ["ResourceGroupName", "ServiceName"])
        self.assertEqual(self.body["dataset"]["granularity"], "Daily")

    def test_a_part_that_is_refused_is_reported_and_the_rest_still_shows(self):
        out = self.run_collect(cost=False)
        self.assertEqual(out["subscriptions"][0]["errors"].keys(), {"cost"})
        self.assertIsNone(out["cost"])
        self.assertEqual((out["totals"]["resourceGroups"], out["advisor"]["total"], len(out["warnings"])), (1, 1, 1))
        self.assertIn("counts", out)

    def test_resources_are_kept_for_the_visualizer_outside_the_served_module(self):
        out = self.run_collect()
        self.assertNotIn("inventory", out)
        self.assertEqual(len(self.ctx.data["_azure_inventory"][SUB]["resources"]), 1)
        self.assertEqual(out["subscriptions"][0]["resources"], 1)
        self.assertEqual(self.graph_body["subscriptions"], [SUB])

    def test_a_refused_resource_query_is_a_warning_and_the_rest_still_shows(self):
        out = self.run_collect(arg=False)
        self.assertTrue(any("Resources were not listed" in w for w in out["warnings"]))
        self.assertIsNone(out["subscriptions"][0]["resources"])
        self.assertEqual(out["totals"]["resourceGroups"], 1)

    def test_when_nothing_can_be_read_it_is_an_error_that_names_the_roles(self):
        with self.assertRaises(ppm_http.ApiError) as cm:
            self.run_collect(groups=False, advisor=False, cost=False)
        self.assertIn("Reader", str(cm.exception))

    def test_a_bad_subscription_id_in_the_config_is_refused(self):
        with self.assertRaises(ppm_http.ApiError):
            self.run_collect(modules={"subscriptions": ["../x"]})


class RouteTests(unittest.TestCase):
    def test_only_administrators_may_read_the_azure_data(self):
        for role in ("user", "contracts"):
            self.assertIsNotNone(ppm_auth.authorize({"role": role, "upn": "a@example.com"}, "GET", ["api", "data", "azure"]), role)
        self.assertIsNone(ppm_auth.authorize({"role": "admin"}, "GET", ["api", "data", "azure"]))

    def test_the_demo_azure_data_is_served_through_the_same_builder(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        v = hub.data["azure"]
        self.assertGreater(v["totals"]["resourceGroups"], 0)
        self.assertGreater(v["advisor"]["total"], 0)
        self.assertTrue(v["cost"]["movers"]["groups"]["up"])
        self.assertIn("azure", {m["id"] for m in hub.describe()["modules"]})
        json.dumps(v)

    def test_the_demo_generator_includes_the_module(self):
        self.assertIn("azure", ppm_demo.generate())


if __name__ == "__main__":
    unittest.main()
