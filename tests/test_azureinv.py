import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_azureinv as AI  # noqa: E402
import ppm_fabriccap as FC  # noqa: E402
import ppm_http  # noqa: E402
from ppm_hub import Hub  # noqa: E402

SUB = "11111111-1111-4111-8111-111111111111"
CAP_ID = f"/subscriptions/{SUB}/resourceGroups/rg-fabric/providers/Microsoft.Fabric/capacities/fabcaporgmigration"


def res(name, rtype, rg="rg1", props=None, **kw):
    return {"id": f"/subscriptions/{SUB}/resourceGroups/{rg}/providers/{rtype}/{name}", "name": name, "type": rtype.lower(), "location": "eastus2", "resourceGroup": rg,
            "subscriptionId": SUB, "properties": props or {}, **kw}


class InventoryTests(unittest.TestCase):
    def build(self, raws, cap=AI.ROWS_KEEP):
        inv = AI.Inventory(cap)
        for r in raws:
            inv.add(r)
        return inv, inv.result()

    def test_a_link_is_drawn_when_one_resources_settings_name_another(self):
        vnet = res("vnet1", "Microsoft.Network/virtualNetworks")
        nic = res("nic1", "Microsoft.Network/networkInterfaces", props={"ipConfigurations": [{"properties": {"subnet": {"id": vnet["id"] + "/subnets/default"}}}]})
        _, out = self.build([vnet, nic])
        names = [r["name"] for r in out[SUB]["resources"]]
        self.assertEqual([(names[a], names[b]) for a, b in out[SUB]["edges"]], [("nic1", "vnet1")])

    def test_a_disk_is_linked_to_the_vm_that_manages_it_and_nothing_links_to_itself(self):
        vm = res("vm1", "Microsoft.Compute/virtualMachines", props={"self": f"/subscriptions/{SUB}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm1/extensions/x"})
        disk = res("d1", "Microsoft.Compute/disks", managedBy=vm["id"])
        _, out = self.build([vm, disk])
        names = [r["name"] for r in out[SUB]["resources"]]
        self.assertEqual([(names[a], names[b]) for a, b in out[SUB]["edges"]], [("d1", "vm1")])

    def test_ids_are_matched_whatever_their_case(self):
        a = res("a", "Microsoft.Storage/storageAccounts")
        b = res("b", "Microsoft.EventGrid/systemTopics", props={"source": a["id"].upper()})
        self.assertEqual(len(self.build([a, b])[1][SUB]["edges"]), 1)

    def test_settings_and_tag_values_are_read_for_links_and_never_kept(self):
        r = res("kv1", "Microsoft.KeyVault/vaults", props={"secretish": "hunter2-do-not-keep"}, tags={"db-password": "hunter2"})
        _, out = self.build([r])
        text = json.dumps(out)
        self.assertNotIn("hunter2", text)
        self.assertEqual(out[SUB]["resources"][0]["tagCount"], 1)

    def test_labels_categories_and_states(self):
        _, out = self.build([res("c1", "Microsoft.Fabric/capacities", props={"state": "Paused"}), res("x", "Microsoft.Foo/barBazThings")])
        rows = {r["name"]: r for r in out[SUB]["resources"]}
        self.assertEqual((rows["c1"]["label"], rows["c1"]["category"], rows["c1"]["state"]), ("Fabric capacity", "Analytics", "Paused"))
        self.assertEqual((rows["x"]["category"], rows["x"]["label"]), ("Other", "Barbazthings"))

    def test_a_cap_drops_the_rest_and_says_how_many(self):
        inv, out = self.build([res(f"s{i}", "Microsoft.Storage/storageAccounts") for i in range(5)], cap=3)
        self.assertEqual((len(out[SUB]["resources"]), out[SUB]["capped"]), (3, 2))

    def test_a_resource_with_no_subscription_is_skipped(self):
        _, out = self.build([{"id": "/x", "name": "x"}])
        self.assertEqual(out, {})


class FabricCapacityTests(unittest.TestCase):
    cfg = {"enabled": True, "capacities": ["fabcaporgmigration"], "subscriptions": [SUB]}

    def raw(self, state="Paused", name="fabcaporgmigration"):
        return {"id": CAP_ID.replace("fabcaporgmigration", name), "name": name, "location": "eastus2", "sku": {"name": "F2", "tier": "Fabric"}, "properties": {"state": state}}

    def test_states_become_on_off_changing_or_problem(self):
        self.assertEqual([FC.phase(s) for s in ("Active", "Paused", "Suspended", "Resuming", "Failed", "")], ["on", "off", "off", "changing", "problem", "unknown"])

    def test_read_lists_capacities_and_marks_only_the_named_ones_controllable(self):
        def paged(url, tok, **kw):
            return iter([self.raw("Active"), self.raw("Paused", "otherfabriccap")])
        with mock.patch.object(FC, "paged", paged):
            out = FC.read([SUB], "t", self.cfg)
        by = {c["name"]: c for c in out["capacities"]}
        self.assertEqual((by["fabcaporgmigration"]["control"], by["otherfabriccap"]["control"], out["capacities"][0]["phase"]), (True, False, "on"))
        with mock.patch.object(FC, "paged", paged):
            self.assertFalse(any(c["control"] for c in FC.read([SUB], "t", {"enabled": False, "capacities": ["fabcaporgmigration"]})["capacities"]))

    def test_only_the_named_subscription_may_be_controlled(self):
        other = "22222222-2222-4222-8222-222222222222"
        rid = CAP_ID.replace(SUB, other)
        with mock.patch.object(FC, "post_json", lambda *a, **k: {}), self.assertRaises(ppm_http.ApiError) as cm:
            FC.act("t", rid, "suspend", "fabcaporgmigration", self.cfg)
        self.assertEqual(cm.exception.status, 403)
        raw = self.raw("Active")
        raw["id"] = rid
        self.assertFalse(FC.row(raw, {"fabcaporgmigration"}, True, FC.allowed_subscriptions(self.cfg))["control"])
        self.assertFalse(FC.row(self.raw("Active"), {"fabcaporgmigration"}, True)["control"])  # no subscription named: nothing can be controlled

    def test_a_capacity_named_in_the_config_but_not_readable_is_reported_missing(self):
        with mock.patch.object(FC, "paged", lambda url, tok, **kw: iter([])):
            out = FC.read([SUB], "t", self.cfg)
        self.assertEqual((out["capacities"], out["missing"]), ([], ["fabcaporgmigration"]))
        with mock.patch.object(FC, "paged", lambda url, tok, **kw: iter([self.raw("Active")])):
            self.assertEqual(FC.read([SUB], "t", self.cfg)["missing"], [])

    def test_named_resource_groups_are_read_directly_in_the_control_subscription_only(self):
        urls = []
        with mock.patch.object(FC, "paged", lambda url, tok, **kw: urls.append(url) or iter([self.raw("Active")])):
            out = FC.read([SUB, "22222222-2222-4222-8222-222222222222"], "t", {**self.cfg, "resourceGroups": ["rg-one", "bad/../rg"]})
        self.assertEqual(len(urls), 2)
        self.assertIn(f"/subscriptions/{SUB}/resourceGroups/rg-one/providers/Microsoft.Fabric/capacities", urls[0])
        self.assertNotIn("resourceGroups", urls[1])
        self.assertTrue(out["capacities"][0]["control"])

    def test_a_subscription_without_the_provider_is_not_an_error_but_other_failures_are_listed(self):
        def paged(url, tok, **kw):
            raise ppm_http.ApiError(409, "MissingSubscriptionRegistration: not registered") if "11111111" in url else ppm_http.ApiError(403, "HTTP 403: nope")
        with mock.patch.object(FC, "paged", paged):
            out = FC.read([SUB, "22222222-2222-4222-8222-222222222222"], "t", self.cfg)
        self.assertEqual([e["sub"] for e in out["errors"]], ["22222222-2222-4222-8222-222222222222"])

    def test_act_refuses_unless_every_check_passes(self):
        sent = []
        with mock.patch.object(FC, "post_json", lambda url, tok, body, **kw: sent.append(url) or {}):
            for cfg, rid, action, confirm, status in [
                ({"enabled": False, "capacities": ["fabcaporgmigration"]}, CAP_ID, "suspend", "fabcaporgmigration", 403),
                (self.cfg, CAP_ID, "delete", "fabcaporgmigration", 400),
                (self.cfg, "/subscriptions/x/../etc", "suspend", "x", 400),
                (self.cfg, CAP_ID.replace("fabcaporgmigration", "someothercap"), "suspend", "someothercap", 403),
                (self.cfg, CAP_ID, "suspend", "wrong", 400),
            ]:
                with self.assertRaises(ppm_http.ApiError) as cm:
                    FC.act("t", rid, action, confirm, cfg)
                self.assertEqual(cm.exception.status, status, (rid, action, confirm))
            self.assertEqual(sent, [])
            self.assertEqual(FC.act("t", CAP_ID, "resume", "FabCapOrgMigration", self.cfg), {"name": "fabcaporgmigration", "action": "resume"})
        self.assertTrue(sent[0].endswith("/capacities/fabcaporgmigration/resume?api-version=2023-11-01"))

    def test_an_azure_refusal_says_which_role_is_missing(self):
        def deny(url, tok, body, **kw):
            raise ppm_http.ApiError(403, "AuthorizationFailed")
        with mock.patch.object(FC, "post_json", deny), self.assertRaises(ppm_http.ApiError) as cm:
            FC.act("t", CAP_ID, "suspend", "fabcaporgmigration", self.cfg)
        self.assertIn("suspend/action", str(cm.exception))


class HubAndRouteTests(unittest.TestCase):
    def hub(self):
        return Hub({}, tempfile.mkdtemp(), demo=True)

    def test_only_administrators_may_use_the_azure_routes(self):
        for role in ("user", "contracts"):
            who = {"role": role, "upn": "a@example.com"}
            self.assertIsNotNone(ppm_auth.authorize(who, "GET", ["api", "azure", "fabric"]), role)
            self.assertIsNotNone(ppm_auth.authorize(who, "GET", ["api", "azure", "subscription", SUB]), role)
            self.assertIsNotNone(ppm_auth.authorize(who, "POST", ["api", "azure", "fabric", "action"], body={}), role)
        self.assertIsNone(ppm_auth.authorize({"role": "admin"}, "POST", ["api", "azure", "fabric", "action"], body={}))

    def test_the_demo_subscription_view_has_resources_links_and_the_capacity(self):
        h = self.hub()
        sid = h.data["azure"]["subscriptions"][0]["id"]
        v = h.azure_subscription(sid)
        self.assertGreater(len(v["inventory"]["resources"]), 5)
        self.assertTrue(v["inventory"]["edges"])
        self.assertEqual([c["name"] for c in v["fabric"]], ["fabcapdemo"])
        self.assertTrue(v["groups"] and all(g["sub"] == sid for g in v["groups"]))
        json.dumps(v)
        with self.assertRaises(ppm_http.ApiError):
            h.azure_subscription("nope")

    def test_the_demo_capacity_can_be_paused_and_resumed_only_with_its_name_typed(self):
        h = self.hub()
        cap = h.fabric_capacities()["capacities"][0]
        with self.assertRaises(ppm_http.ApiError):
            h.fabric_capacity_action({"id": cap["id"], "action": "resume", "confirm": "no"})
        h.fabric_capacity_action({"id": cap["id"], "action": "resume", "confirm": cap["name"]})
        self.assertEqual(h.fabric_capacities()["capacities"][0]["phase"], "on")
        h.fabric_capacity_action({"id": cap["id"], "action": "suspend", "confirm": cap["name"]})
        self.assertEqual(h.fabric_capacities()["capacities"][0]["phase"], "off")

    def test_the_resource_inventory_is_not_served_as_a_module(self):
        h = self.hub()
        self.assertIn("_azure_inventory", h.data)
        self.assertNotIn("inventory", h.data["azure"])


if __name__ == "__main__":
    unittest.main()
