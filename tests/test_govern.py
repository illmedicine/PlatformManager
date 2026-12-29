import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_collect as C  # noqa: E402
import ppm_demo  # noqa: E402
import ppm_http  # noqa: E402
import ppm_labels as L  # noqa: E402
import ppm_pulls  # noqa: E402
import ppm_tags as T  # noqa: E402
from ppm_hub import Hub  # noqa: E402

SUB = "11111111-1111-4111-8111-111111111111"
LID = "5b3f0c1e-0000-4000-8000-000000000001"


class FakeAuth:
    tenant_id = "11111111-1111-1111-1111-111111111111"

    def token(self, scope):
        return "t"


def ctx(modules=None):
    return C.Ctx(FakeAuth(), {"modules": modules or {}})


def ev(op, workload="SharePoint", label=LID, source="Manual", who="a@example.com", t="2026-12-01T10:00:00Z", **extra):
    return {"Operation": op, "Workload": workload, "UserId": who, "CreationTime": t, "ObjectId": "https://x/y.docx",
            "SensitivityLabelEventData": {"SensitivityLabelId": label, "ActionSourceDetail": source}, **extra}


class LabelEventTests(unittest.TestCase):
    def test_only_label_operations_are_kept_and_sorted_into_kinds_and_sources(self):
        e = L.Events()
        self.assertFalse(e.add({"Operation": "FileAccessed", "Workload": "SharePoint"}))
        e.add(ev("FileSensitivityLabelApplied"))
        e.add(ev("FileSensitivityLabelApplied", source="Automatic"))
        e.add(ev("FileSensitivityLabelChanged", who="b@example.com"))
        e.add(ev("FileSensitivityLabelRemoved", workload="OneDrive"))
        r = e.result()
        sp = r["byWorkload"]["SharePoint"]["labels"][LID]
        self.assertEqual((sp["applied"], sp["changed"], sp["manual"], sp["automatic"]), (2, 1, 2, 1))
        self.assertEqual(r["byWorkload"]["OneDrive"]["labels"][LID]["removed"], 1)
        self.assertEqual((r["events"], len(r["recent"])), (4, 4))
        self.assertEqual(set(r["byWorkload"]["SharePoint"]["people"]), {"a@example.com", "b@example.com"})

    def test_a_failed_label_event_is_counted(self):
        e = L.Events()
        e.add(ev("SensitivityLabelApplied", ResultStatus="Failed"))
        self.assertEqual(e.result()["byWorkload"]["SharePoint"]["failed"], 1)

    def test_a_pull_replaces_only_the_pulled_workloads(self):
        e1 = L.Events()
        e1.add(ev("FileSensitivityLabelApplied", workload="SharePoint"))
        e1.add(ev("SensitivityLabelApplied", workload="Exchange"))
        e2 = L.Events()
        for _ in range(3):
            e2.add(ev("FileSensitivityLabelApplied", workload="SharePoint"))
        merged = L.merge(e1.result(), e2.result(), ["SharePoint", "OneDrive"])
        self.assertEqual(merged["byWorkload"]["SharePoint"]["events"], 3)
        self.assertEqual(merged["byWorkload"]["Exchange"]["events"], 1)
        self.assertEqual(merged["events"], 4)
        self.assertEqual(L.merge(None, e2.result(), ["SharePoint"])["events"], 3)

    def test_the_apply_step_of_a_pull_keeps_label_events(self):
        data = {"purview": {"audit": {"events": 0, "byWorkload": [], "byOperation": [], "recent": [], "workloadsSeen": {}}}}
        e = L.Events()
        e.add(ev("FileSensitivityLabelApplied"))
        res = {"workloads": ["SharePoint"], "person": {}, "detail": {}, "days": 7, "listed": 1, "read": 1, "events": 1, "truncated": False, "failed": 0, "throttled": 0, "firstError": "",
               "byWorkload": [], "byOperation": [], "recent": [], "source": "sharepoint", "labelEvents": e.result()}
        ppm_pulls.apply(data, res, "2026-12-01T00:00:00Z")
        self.assertEqual(data["purview"]["audit"]["labelEvents"]["events"], 1)

    def test_power_bi_keeps_labelled_items_and_label_changes(self):
        p = L.PbiLabels()
        p.add({"Activity": "ViewReport", "ArtifactId": "r1", "SensitivityLabelId": LID, "UserId": "a@example.com"})
        p.add({"Activity": "ViewReport", "ArtifactId": "r2", "SensitivityLabelId": LID, "UserId": "a@example.com"})
        p.add({"Activity": "ViewReport", "ArtifactId": "r3"})  # an unlabelled item says nothing about labels
        p.add({"Activity": "SensitivityLabelChanged", "ArtifactId": "r1", "ArtifactName": "KPIs", "SensitivityLabelId": LID, "UserId": "a@example.com", "CreationTime": "2026-12-01T00:00:00Z"})
        r = p.result()
        self.assertEqual((r["events"], r["byLabel"][LID]["items"], r["byLabel"][LID]["changed"], len(r["recent"])), (3, 2, 1, 1))


class LabelViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.demo = ppm_demo.generate()

    def test_the_demo_view_joins_every_source(self):
        v = L.view(self.demo, self.demo["azuretags"]["totals"])
        self.assertEqual({s["id"]: s["state"] for s in v["sources"]}, {"definitions": "ok", "groups": "ok", "audit": "ok", "powerbi": "ok"})
        names = {r["name"] for r in v["labels"]}
        self.assertIn("Sensitive / PHI", names)
        self.assertGreater(v["totals"]["applied"], 0)
        self.assertGreater(v["containers"]["labeled"], 0)
        self.assertTrue(any("encryption" in f["text"] for f in v["findings"]))
        self.assertTrue(v["recent"] and all("label" in r for r in v["recent"]))
        json.dumps(v)

    def test_a_label_known_only_from_activity_is_named_as_unknown(self):
        data = {"labels": {"definitions": {"state": "ok", "labels": [{"id": LID, "name": "Public"}]}}, "purview": {"audit": {"labelEvents": {"byWorkload": {}, "recent": [], "events": 0}}},
                "powerbi": {"labelUse": {"events": 1, "byLabel": {"ffffffff-aaaa": {"events": 1, "items": 1, "applied": 0, "changed": 0, "removed": 0}}, "recent": []}}}
        v = L.view(data)
        self.assertTrue(any(r["name"].startswith("Unknown label") and not r["defined"] for r in v["labels"]))
        self.assertTrue(any("not in the label definitions" in f["text"] for f in v["findings"]))

    def test_a_source_that_was_not_read_is_missing_not_zero(self):
        v = L.view({})
        self.assertTrue(all(s["state"] == "missing" for s in v["sources"]))
        self.assertIsNone(v["containers"])
        self.assertIsNone(v["totals"]["auditEvents"])

    def test_an_unreadable_part_is_reported_with_its_reason(self):
        data = {"labels": {"definitions": {"state": "error", "labels": [], "error": "HTTP 403: nope"}, "groups": {"state": "ok", "total": 10, "labeled": 2, "teams": 4, "byLabel": {}}}}
        v = L.view(data)
        self.assertEqual(v["sources"][0]["state"], "error")
        self.assertTrue(any("HTTP 403" in f["text"] for f in v["findings"]))
        self.assertEqual(v["containers"]["labeledPct"], 20.0)


class TagTests(unittest.TestCase):
    def res(self, name, rtype, rg="rg1", tags=None, sub=SUB):
        return {"sub": sub, "name": name, "type": rtype, "rg": rg, "location": "eastus2", "tags": tags or {}}

    def build(self, resources, groups=None, **opts):
        return T.build(resources, groups or [], [{"id": SUB, "name": "Prod", "state": "Enabled", "tags": {}}], opts)

    def test_data_resources_are_sorted_into_classified_missing_and_other(self):
        out = self.build([
            self.res("sql1", "Microsoft.Sql/servers", tags={"Classification": "sensitive"}),
            self.res("st1", "Microsoft.Storage/storageAccounts", tags={"classification": "Public"}),  # tag names are case-insensitive, values too
            self.res("st2", "Microsoft.Storage/storageAccounts", tags={"Classification": "Confidential"}),
            self.res("st3", "Microsoft.Storage/storageAccounts", tags={"DataClassification": "x"}),
            self.res("st4", "Microsoft.Storage/storageAccounts"),
            self.res("vm1", "Microsoft.Compute/virtualMachines", tags={"Owner": "a"}),
        ])
        g = {x["group"]: x for x in out["groups"]}
        self.assertEqual((g["sql"]["total"], g["sql"]["classified"]), (1, 1))
        self.assertEqual((g["storage"]["total"], g["storage"]["classified"], g["storage"]["badValue"], g["storage"]["otherKey"], g["storage"]["missing"]), (4, 1, 1, 1, 1))
        self.assertEqual((out["totals"]["resources"], out["totals"]["dataResources"], out["totals"]["classified"]), (6, 5, 2))
        self.assertEqual({r["name"]: r["state"] for r in out["dataResources"]}["st3"], "otherKey")
        self.assertEqual(out["dataResources"][-1]["state"], "classified")  # the ones that need attention come first

    def test_the_master_database_is_not_a_data_resource(self):
        out = self.build([self.res("srv/master", "Microsoft.Sql/servers/databases"), self.res("srv/appdb", "Microsoft.Sql/servers/databases")])
        self.assertEqual(out["totals"]["dataResources"], 1)

    def test_a_resource_group_tag_the_resource_lacks_is_flagged(self):
        out = self.build([self.res("st1", "Microsoft.Storage/storageAccounts", rg="rg-data")], [{"sub": SUB, "name": "RG-Data", "tags": {"Classification": "private"}}])
        self.assertTrue(out["dataResources"][0]["groupHas"])
        self.assertEqual(out["groups"][1]["groupHas"], 1)

    def test_a_secret_looking_value_is_counted_and_never_kept(self):
        out = self.build([self.res("app1", "Microsoft.Web/sites", tags={"db-password": "hunter2hunter2", "Owner": "claims", "note": "AccountKey=abcdef=="}),
                          self.res("sql1", "Microsoft.Sql/servers", tags={"Classification": "sensitive"})])
        text = json.dumps(out)
        self.assertNotIn("hunter2", text)
        self.assertNotIn("AccountKey", text)
        self.assertEqual({s["key"] for s in out["secretSuspects"]}, {"db-password", "note"})
        row = next(k for k in out["keys"] if k["key"] == "db-password")
        self.assertEqual((row["resources"], row["hiddenValues"], row["values"]), (1, 1, []))

    def test_secret_detection_does_not_flag_plain_values(self):
        self.assertFalse(T.secret_suspect("TokenRequired", "true"))
        self.assertFalse(T.secret_suspect("Owner", "claims-team"))
        self.assertTrue(T.secret_suspect("api-key", "abc123def456"))
        self.assertTrue(T.secret_suspect("x", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc"))

    def test_a_different_standard_can_be_configured(self):
        out = self.build([self.res("st1", "Microsoft.Storage/storageAccounts", tags={"DataLevel": "L2"})], standardKey="DataLevel", standardValues=["L1", "L2", "L3"])
        self.assertEqual(out["totals"]["classified"], 1)

    def test_the_tags_view_sets_label_names_beside_tag_values(self):
        data = {"azuretags": self.build([self.res("st1", "Microsoft.Storage/storageAccounts", tags={"Classification": "public"})]),
                "labels": {"definitions": {"state": "ok", "labels": [{"id": LID, "name": "Public", "parent": ""}, {"id": "x", "name": "PHI", "parent": "Sensitive"}]}}}
        v = T.view(data)
        cw = {c["value"]: c for c in v["crosswalk"]}
        self.assertEqual((cw["public"]["tagged"], cw["public"]["labels"], cw["sensitive"]["labels"]), (1, ["Public"], ["PHI"]))
        self.assertIsNone(T.view({}))

    def test_the_demo_tags_use_the_same_builder(self):
        v = T.view(ppm_demo.generate())
        self.assertGreater(v["totals"]["dataResources"], 0)
        json.dumps(v)


class CollectorTests(unittest.TestCase):
    def test_tags_are_read_per_subscription_and_a_failing_subscription_is_reported(self):
        seen = []

        def paged(url, tok, **kw):
            seen.append(url)
            if url.endswith("/subscriptions?api-version=2022-12-01"):
                return iter([{"subscriptionId": SUB, "displayName": "Prod", "state": "Enabled", "tags": {"CostCenter": "1"}}, {"subscriptionId": "22222222-2222-4222-8222-222222222222", "displayName": "Bad", "state": "Enabled"}, {"subscriptionId": "3", "state": "Disabled"}])
            if "22222222" in url:
                raise ppm_http.ApiError(403, "HTTP 403: AuthorizationFailed")
            if "/resourcegroups" in url:
                return iter([{"name": "rg1", "tags": {"Classification": "private"}}])
            return iter([{"id": f"/subscriptions/{SUB}/resourceGroups/rg1/providers/Microsoft.Storage/storageAccounts/st1", "name": "st1", "type": "Microsoft.Storage/storageAccounts", "location": "eastus2", "tags": {}}])
        with mock.patch.object(C, "paged", paged):
            out = C.collect_azuretags(ctx({"azuretags": {}}))
        self.assertEqual((out["counts"]["subscriptions"], out["counts"]["resources"], len(out["warnings"])), (1, 1, 1))
        self.assertEqual(out["dataResources"][0]["groupHas"], True)
        self.assertFalse(any("/subscriptions/3/" in u for u in seen))

    def test_all_subscriptions_failing_is_an_error_that_names_the_role(self):
        def paged(url, tok, **kw):
            if url.endswith("2022-12-01"):
                return iter([{"subscriptionId": SUB, "state": "Enabled"}])
            raise ppm_http.ApiError(403, "HTTP 403: nope")
        with mock.patch.object(C, "paged", paged), self.assertRaises(ppm_http.ApiError) as cm:
            C.collect_azuretags(ctx({"azuretags": {}}))
        self.assertIn("Reader", str(cm.exception))

    def test_a_subscription_that_answers_empty_is_reported_as_unreadable(self):
        def paged(url, tok, **kw):
            if url.endswith("2022-12-01"):
                return iter([{"subscriptionId": SUB, "displayName": "Prod", "state": "Enabled"}])
            return iter([])  # Azure answers an empty list to a caller with no Reader role
        with mock.patch.object(C, "paged", paged), self.assertRaises(ppm_http.ApiError) as cm:
            C.collect_azuretags(ctx({"azuretags": {}}))
        self.assertIn("Reader", str(cm.exception))

    def test_resource_groups_without_resources_is_a_note_not_a_failure(self):
        def paged(url, tok, **kw):
            if url.endswith("2022-12-01"):
                return iter([{"subscriptionId": SUB, "displayName": "Prod", "state": "Enabled"}])
            return iter([{"name": "rg1", "tags": {"Owner": "a"}}]) if "/resourcegroups" in url else iter([])
        with mock.patch.object(C, "paged", paged):
            out = C.collect_azuretags(ctx({"azuretags": {}}))
        self.assertIn("lacks the Reader role", out["subscriptions"][0]["note"])
        self.assertEqual((len(out["warnings"]), out["totals"]["resourceGroups"], out["totals"]["resources"]), (1, 1, 0))

    def test_a_bad_subscription_id_in_the_config_is_refused(self):
        with self.assertRaises(ppm_http.ApiError):
            C.collect_azuretags(ctx({"azuretags": {"subscriptions": ["../x"]}}))

    def groups(self, rows):
        return mock.patch.object(C, "paged", lambda url, tok, **kw: iter(rows))

    def test_labelled_groups_are_counted_by_label_and_kind(self):
        rows = [{"displayName": "A", "groupTypes": ["Unified"], "resourceProvisioningOptions": ["Team"], "visibility": "Private", "assignedLabels": [{"labelId": LID.upper(), "displayName": "Public"}]},
                {"displayName": "B", "groupTypes": ["Unified"], "resourceProvisioningOptions": [], "visibility": "Public", "assignedLabels": []},
                {"displayName": "C", "groupTypes": ["Unified"], "resourceProvisioningOptions": [], "visibility": "Private", "assignedLabels": [{"labelId": LID, "displayName": "Public"}]}]
        with self.groups(rows):
            g = C._labelled_groups(ctx(), {})
        self.assertEqual((g["total"], g["teams"], g["labeled"], g["teamsLabeled"], g["publicUnlabeled"]), (3, 1, 2, 1, 1))
        self.assertEqual(g["byLabel"][LID]["groups"], 2)

    def test_the_label_collector_keeps_what_it_could_read_and_fails_only_when_nothing_was(self):
        denied = ppm_http.ApiError(403, "HTTP 403: Forbidden")
        with mock.patch.object(C, "_label_definitions", side_effect=denied), mock.patch.object(C, "_labelled_groups", return_value={"state": "ok", "total": 5, "labeled": 1, "capped": False}):
            out = C.collect_labels(ctx())
        self.assertEqual((out["definitions"]["state"], out["groups"]["state"], len(out["warnings"])), ("error", "ok", 1))
        with mock.patch.object(C, "_label_definitions", side_effect=denied), mock.patch.object(C, "_labelled_groups", side_effect=denied), self.assertRaises(ppm_http.ApiError):
            C.collect_labels(ctx())

    def test_label_definitions_are_normalised_and_the_old_endpoint_is_tried_when_beta_is_missing(self):
        items = [{"id": LID.upper(), "name": "Public", "isActive": True, "isAppliable": True, "hasProtection": False, "contentFormats": ["file"], "parent": None},
                 {"id": "c", "name": "PHI", "parent": {"id": LID}}]
        calls = []

        def paged(url, tok, **kw):
            calls.append(url)
            if "/beta/" in url:
                raise ppm_http.ApiError(404, "HTTP 404")
            return iter(items)
        with mock.patch.object(C, "paged", paged):
            defs = C._label_definitions(ctx())
        self.assertEqual(len(calls), 2)
        self.assertEqual((defs[0]["id"], defs[1]["parent"]), (LID, "Public"))


class RouteTests(unittest.TestCase):
    def test_only_administrators_may_read_the_govern_routes(self):
        for role in ("user", "contracts"):
            for tail in ("labels", "tags"):
                self.assertIsNotNone(ppm_auth.authorize({"role": role, "upn": "a@example.com"}, "GET", ["api", "govern", tail]), (role, tail))
        self.assertIsNone(ppm_auth.authorize({"role": "admin"}, "GET", ["api", "govern", "labels"]))

    def test_the_hub_serves_both_views_in_demo_and_says_so_when_tags_are_missing(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        self.assertGreater(hub.govern_labels()["totals"]["defined"], 0)
        self.assertGreater(hub.govern_tags()["totals"]["resources"], 0)
        hub.data.pop("azuretags")
        with self.assertRaises(ppm_http.ApiError):
            hub.govern_tags()
        self.assertIn("labels", {m["id"] for m in hub.describe()["modules"]})


if __name__ == "__main__":
    unittest.main()
