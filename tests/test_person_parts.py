"""The person page opens on a fast profile; workstations and groups arrive as separate parts."""
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_collect as C  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

G1, G2, G3 = ("11111111-1111-4111-8111-%012d" % n for n in (1, 2, 3))


class Ctx:
    data = {"_sku_names": {"s1": "SPE_E5"}}

    def tok(self, _):
        return "token"


class BatchedGroupStats(unittest.TestCase):
    def fake_http(self, calls):
        def http(method, url, tok=None, data=None, headers=None, **kw):
            calls.append((method, url.split("/v1.0")[-1]))
            if method == "POST":
                out = []
                for r in data["requests"]:
                    gid = r["url"].split("/")[2].split("?")[0]
                    if r["id"].startswith("c"):
                        out.append({"id": r["id"], "status": 403 if gid == G2 else 200, "body": 12 if gid == G1 else {"error": {}}})
                    else:
                        out.append({"id": r["id"], "status": 200, "body": {"id": gid, "assignedLicenses": [{"skuId": "s1"}] if gid == G1 else [], "isAssignableToRole": False}})
                return 200, json.dumps({"responses": out}).encode(), {}
            return 200, b"7", {}  # a single $count read
        return http

    def test_many_groups_cost_one_call_and_a_refused_one_is_read_on_its_own(self):
        calls = []
        single = {"id": G2, "assignedLicenses": [], "isAssignableToRole": False}
        with mock.patch.object(C, "http", self.fake_http(calls)), mock.patch.object(C, "get_json", return_value=single):
            got = C.group_stats(Ctx(), [G1, G2, "not-a-guid"])
        self.assertEqual(set(got), {G1, G2})
        self.assertEqual((got[G1]["size"], got[G1]["licences"]), (12, ["SPE_E5"]))
        self.assertEqual(got[G2]["size"], 7)  # the batch said 403, so the group was read the slow way
        self.assertEqual(len([c for c in calls if c[0] == "POST"]), 1)

    def test_groups_are_sent_ten_to_a_batch(self):
        calls = []
        ids = ["11111111-1111-4111-8111-%012d" % n for n in range(25)]
        with mock.patch.object(C, "http", self.fake_http(calls)), mock.patch.object(C, "get_json", return_value={"assignedLicenses": []}):
            C.group_stats(Ctx(), ids)
        self.assertEqual(len([c for c in calls if c[0] == "POST"]), 3)

    def test_a_failed_batch_falls_back_to_single_reads(self):
        def http(method, url, tok=None, data=None, headers=None, **kw):
            if method == "POST":
                raise ApiError(429, "throttled")
            return 200, b"5", {}
        with mock.patch.object(C, "http", http), mock.patch.object(C, "get_json", return_value={"assignedLicenses": []}):
            got = C.group_stats(Ctx(), [G1, G3])
        self.assertEqual([got[G1]["size"], got[G3]["size"]], [5, 5])


class PersonParts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        cls.upn = next(iter(cls.hub.data["_directory"].values()))["upn"]

    def setUp(self):
        self.hub._group_cache.clear()

    def test_the_fast_profile_leaves_out_the_parts_that_call_microsoft(self):
        p = self.hub.person_profile(self.upn, deep=False)
        self.assertNotIn("groups", p)
        self.assertNotIn("devices", p)
        self.assertEqual(p["deferred"], ["devices", "groups"])
        self.assertIn("licences", p)
        self.assertIn("workbook", p)

    def test_the_full_profile_is_unchanged(self):
        p = self.hub.person_profile(self.upn)
        self.assertIn("groups", p)
        self.assertIn("devices", p)
        self.assertNotIn("deferred", p)

    def test_the_parts_come_back_separately(self):
        self.assertIn("available", self.hub.person_part(self.upn, "devices")["devices"])
        quick = self.hub.person_part(self.upn, "groups-quick")["groups"]
        self.assertTrue(quick["available"] and quick["pending"] == "sizes" and quick["items"])
        self.assertIsNone(quick["peers"])
        sizes = self.hub.person_part(self.upn, "groups-sizes")["groups"]
        self.assertEqual(sizes["pending"], "peers")
        self.assertIsNone(sizes["peers"])
        self.assertTrue(any(i["tier"] != "unknown" for i in sizes["items"]))
        self.assertEqual(self.hub._group_cache, {})  # only the full answer is kept
        full = self.hub.person_part(self.upn, "groups")["groups"]
        self.assertNotIn("pending", full)
        self.assertEqual(len(full["items"]), len(quick["items"]))
        self.assertIsNotNone(full.get("categories"))

    def test_a_cached_full_answer_serves_the_quick_request_too(self):
        self.hub.person_part(self.upn, "groups")
        self.assertNotIn("pending", self.hub.person_part(self.upn, "groups-quick")["groups"])

    def test_unknown_people_and_parts_are_refused(self):
        with self.assertRaises(ApiError) as e:
            self.hub.person_part("nobody@example.com", "groups")
        self.assertEqual(e.exception.status, 404)
        with self.assertRaises(ApiError) as e:
            self.hub.person_part(self.upn, "everything")
        self.assertEqual(e.exception.status, 400)

    def test_the_parts_follow_the_same_access_rule_as_the_profile(self):
        me = {"role": "user", "upn": self.upn}
        self.assertIsNone(ppm_auth.authorize(me, "GET", ["api", "people", "profile"], {"upn": [self.upn], "part": ["groups"]}))
        self.assertIsNotNone(ppm_auth.authorize(me, "GET", ["api", "people", "profile"], {"upn": ["someone.else@example.com"], "part": ["groups"]}))


if __name__ == "__main__":
    unittest.main()
