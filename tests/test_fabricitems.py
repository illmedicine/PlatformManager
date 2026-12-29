import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_collect as C  # noqa: E402
import ppm_demo  # noqa: E402
import ppm_fabricitems as FI  # noqa: E402
import ppm_http  # noqa: E402
import ppm_read  # noqa: E402

TRIAL = "9ed3e894-d79f-4507-bef7-c7778e3db75e"
P1 = "06B6C7C1-02F0-4D78-9883-025AB3D0528A"


class FakeAuth:
    tenant_id = "11111111-1111-1111-1111-111111111111"

    def token(self, scope):
        return "t"


def item(t, name, ws="w1", who="Someone"):
    return {"type": t, "name": name, "workspaceId": ws.upper(), "lastUpdatedDate": "2026-12-03T19:00:47.4698823", "creatorPrincipal": {"displayName": who, "userDetails": {"userPrincipalName": "a@x.com"}}}


class SkuTests(unittest.TestCase):
    def test_sku_kind_and_capacity_units(self):
        self.assertEqual((FI.kind_of("FTL64"), FI.units_of("FTL64")), ("trial", 64))
        self.assertEqual((FI.kind_of("F128"), FI.units_of("F128")), ("fabric", 128))
        self.assertEqual((FI.kind_of("P1"), FI.units_of("P1")), ("premium", 64))
        self.assertEqual((FI.kind_of("PP3"), FI.units_of("PP3")), ("ppu", None))
        self.assertEqual((FI.kind_of(None), FI.units_of(None)), ("other", None))


class BuildTests(unittest.TestCase):
    def build(self):
        ci = FI.CapacityItems()
        ci.add([item("Lakehouse", "lh", "w1"), item("Notebook", "nb", "w2"), item("Report", "r", "w1"), item("SemanticModel", "m", "w1")])
        caps = [{"id": P1, "name": "Premium", "sku": "P1", "state": "Active", "region": "East US 2"}, {"id": TRIAL.upper(), "name": "Trial", "sku": "FTL64", "state": "Active", "region": "East US 2"}]
        return FI.build(caps, {TRIAL: ci}, {"w1": "ws-prod-01", "w2": "ws-dev-01"})

    def test_fabric_items_are_listed_and_power_bi_items_only_counted(self):
        trial = next(c for c in self.build() if c["kind"] == "trial")
        self.assertEqual((trial["fabricItems"], trial["powerBiItems"], trial["items"]), (2, 2, 4))
        self.assertEqual({r["type"] for r in trial["rows"]}, {"Lakehouse", "Notebook"})
        self.assertEqual({r["workspace"] for r in trial["rows"]}, {"ws-prod-01", "ws-dev-01"})

    def test_who_created_an_item_is_not_kept(self):
        text = json.dumps(self.build())
        self.assertNotIn("Someone", text)
        self.assertNotIn("a@x.com", text)

    def test_a_capacity_that_was_not_read_is_not_read_never_empty(self):
        prem = next(c for c in self.build() if c["kind"] == "premium")
        self.assertEqual((prem["read"], prem["fabricItems"], prem["items"]), (False, None, None))

    def test_the_trial_is_listed_first(self):
        self.assertEqual(self.build()[0]["kind"], "trial")


class CollectorTests(unittest.TestCase):
    def collect(self, items_for, refuse=False):
        def fake_get(url, tok, **kw):
            if "/admin/items" in url:
                if refuse:
                    raise ppm_http.ApiError(403, "HTTP 403: nope")
                return items_for(url)
            if "/admin/workspaces" in url:
                return {"workspaces": [{"id": "w1", "name": "ws-prod-01"}], "continuationToken": None, "continuationUri": None}
            if "/groups?" in url:
                return {"value": []}
            return {"activityEventEntities": []}
        caps = [{"id": TRIAL, "displayName": "Trial", "sku": "FTL64", "state": "Active", "region": "East US 2"}, {"id": "ppu", "displayName": "PPU", "sku": "PP3", "state": "Active"}]
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter(caps)), mock.patch.object(C, "get_json", fake_get):
            return C.collect_powerbi(C.Ctx(FakeAuth(), {"modules": {"powerbi": {"activityDays": 1}}}))

    def test_items_are_followed_across_pages_and_named_by_workspace(self):
        pages = {}

        def items(url):
            if "continuationToken=t2" in url:
                return {"itemEntities": [item("Warehouse", "wh")], "continuationToken": None, "continuationUri": None}
            return {"itemEntities": [item("Lakehouse", "lh")], "continuationToken": "t2", "continuationUri": "https://api.fabric.microsoft.com/v1/admin/items?capacityId=x&continuationToken=t2"}
        out = self.collect(items)
        trial = next(c for c in out["fabric"] if c["kind"] == "trial")
        self.assertEqual((trial["fabricItems"], sorted(r["type"] for r in trial["rows"]), trial["rows"][0]["workspace"]), (2, ["Lakehouse", "Warehouse"], "ws-prod-01"))
        self.assertFalse(next(c for c in out["fabric"] if c["kind"] == "ppu")["read"])

    def test_a_refusal_is_a_warning_and_the_rest_of_the_module_still_collects(self):
        out = self.collect(lambda url: {}, refuse=True)
        self.assertIsNone(out["fabric"])
        self.assertTrue(any("Fabric admin API refused" in w for w in out["warnings"]))
        self.assertEqual(out["counts"]["capacities"], 2)


class OtherTests(unittest.TestCase):
    def test_the_read_tool_allows_the_fabric_host_for_gets_only(self):
        self.assertTrue(ppm_read.scope_for("https://api.fabric.microsoft.com/v1/admin/items").endswith("api.fabric.microsoft.com/.default"))
        with self.assertRaises(ValueError):
            ppm_read.scope_for("http://api.fabric.microsoft.com/v1/admin/items")

    def test_the_demo_has_a_trial_capacity_with_fabric_items(self):
        trial = next(c for c in ppm_demo.generate()["powerbi"]["fabric"] if c["kind"] == "trial")
        self.assertGreater(trial["fabricItems"], 0)
        json.dumps(trial)


if __name__ == "__main__":
    unittest.main()
