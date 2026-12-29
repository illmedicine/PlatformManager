import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_demo  # noqa: E402
import ppm_groupfind as GF  # noqa: E402
from ppm_http import ApiError  # noqa: E402

GID = "11111111-2222-3333-4444-555555555555"


class Ctx:
    data = {}

    def tok(self, name):
        return "token"


def person(i, name, **kw):
    return {"@odata.type": "#microsoft.graph.user", "id": f"u{i}", "displayName": name, "userPrincipalName": f"{name.lower().replace(' ', '.')}@example.com", "mail": f"{name.lower().replace(' ', '.')}@example.com",
            "accountEnabled": True, "userType": "Member", **kw}


class Graph:
    """Stands in for Microsoft Graph: answers each URL the module asks for."""

    def __init__(self, props=None, members=None, accepted=None, rejected=None, deny=(), fail=(), block=False):
        self.props = {"id": GID, "displayName": "IS.Ackerson.CNTR", "mail": "is.ackerson.cntr@example.com", "mailEnabled": True, "securityEnabled": False, "groupTypes": [],
                      "onPremisesSyncEnabled": True, **(props or {})}
        self.members = members if members is not None else [person(1, "Ann One"), person(2, "Bo Two", accountEnabled=False), {"@odata.type": "#microsoft.graph.group", "id": "g9", "displayName": "Nested"}]
        self.accepted, self.rejected, self.deny, self.fail, self.block, self.urls = accepted or [], rejected or [], deny, fail, block, []

    def get_json(self, url, token=None, **kw):
        self.urls.append(url)
        if self.block and "allowExternalSenders" in url:
            raise ApiError(403, "AppOnlyAccessNotEnabledForTarget")
        return self.props

    def paged(self, url, token, limit=None, **kw):
        self.urls.append(url)
        for part, rows in (("/members?", self.members), ("/acceptedSenders?", self.accepted), ("/rejectedSenders?", self.rejected)):
            if part in url:
                if part.strip("/?") in self.deny:
                    raise ApiError(403, "Forbidden")
                if part.strip("/?") in self.fail:
                    raise ApiError(500, "Boom")
                return iter(rows)
        if "/groups?" in url:
            return iter(self.search_rows(url))
        return iter([])

    def search_rows(self, url):
        return self.found

    def http(self, method, url, token, **kw):
        self.urls.append(url)
        return 200, (b"3" if url.endswith("/members/$count") else b"2"), {}

    def patched(self):
        return mock.patch.multiple(GF, get_json=self.get_json, paged=self.paged, http=self.http)


class SearchTests(unittest.TestCase):
    def test_the_query_is_cleaned_before_it_reaches_a_filter(self):
        self.assertEqual(GF.clean("IS.Ackerson.CNTR"), "IS.Ackerson.CNTR")
        self.assertEqual(GF.clean("a' or 1 eq 1 --\"x\\"), "a or 1 eq 1 --x")
        self.assertEqual(GF.clean("  x"), "x")
        self.assertEqual(len(GF.clean("a" * 200)), 80)

    def test_kinds(self):
        self.assertEqual(GF.kind({"groupTypes": ["Unified"]}), "Microsoft 365 group")
        self.assertEqual(GF.kind({"mailEnabled": True}), "Distribution list")
        self.assertEqual(GF.kind({"mailEnabled": True, "securityEnabled": True}), "Mail-enabled security group")
        self.assertEqual(GF.kind({"securityEnabled": True}), "Security group")

    def test_results_are_merged_and_the_exact_name_comes_first(self):
        g = Graph()
        g.found = [{"id": "2", "displayName": "IS.Ackerson.CNTR.Old", "mailEnabled": True}, {"id": "1", "displayName": "IS.Ackerson.CNTR", "mailEnabled": True, "onPremisesSyncEnabled": True},
                   {"id": "3", "displayName": "Other IS.Ackerson.CNTR", "securityEnabled": True}]
        with g.patched():
            rows = GF.search(Ctx(), "is.ackerson.cntr")
        self.assertEqual([r["id"] for r in rows], ["1", "2", "3"])
        self.assertEqual((rows[0]["kind"], rows[0]["synced"]), ("Distribution list", True))
        self.assertTrue(any("startswith%28displayName" in u for u in g.urls))
        self.assertTrue(any("%24search" in u or "$search" in u for u in g.urls))

    def test_a_short_query_asks_nothing(self):
        g = Graph()
        with g.patched():
            self.assertEqual(GF.search(Ctx(), "a"), [])
        self.assertEqual(g.urls, [])

    def test_a_search_graph_refuses_gives_a_readable_error(self):
        def boom(url, token, limit=None, **kw):
            raise ApiError(403, "Insufficient privileges")
        with mock.patch.object(GF, "paged", boom):
            with self.assertRaises(ApiError) as e:
                GF.search(Ctx(), "ackerson")
        self.assertIn("Group.Read.All", str(e.exception))


class DetailTests(unittest.TestCase):
    def test_size_members_and_a_group_with_no_sender_list(self):
        with Graph().patched():
            d = GF.detail(Ctx(), GID, {"u1": {"dept": "IT", "title": "Analyst", "enabled": True}})
        m = d["members"]
        self.assertEqual((m["total"], m["direct"], m["people"], m["groups"], m["disabled"], m["peopleIncludingNested"]), (3, 3, 2, 1, 1, 2))
        self.assertEqual([x["dept"] for x in m["list"] if x["id"] == "u1"], ["IT"])
        self.assertEqual((d["kind"], d["synced"]), ("Distribution list", True))
        self.assertFalse(d["senders"]["restricted"])
        self.assertTrue(d["senders"]["known"])
        self.assertIsNone(d["external"]["allowed"])
        self.assertIn("did not report", d["external"]["note"])
        self.assertEqual(d["exchangeCheck"].splitlines()[1].split("'")[1], "is.ackerson.cntr@example.com")
        self.assertIn("Get-DistributionGroup", d["exchangeCheck"])

    def test_exchange_held_settings_that_graph_refuses_are_reported_as_unreadable_not_as_open(self):
        with Graph(block=True, deny=("acceptedSenders", "rejectedSenders")).patched():
            d = GF.detail(Ctx(), GID)
        self.assertTrue(d["external"]["blocked"])
        self.assertIsNone(d["external"]["allowed"])
        self.assertFalse(d["senders"]["known"])
        self.assertIsNone(d["senders"]["restricted"])
        self.assertIn("Exchange", d["senders"]["note"])
        self.assertEqual(d["errors"], [])  # a refusal is expected, not a fault

    def test_the_exchange_command_never_carries_a_hostile_address(self):
        self.assertEqual(GF.exchange_check({"mail": "x@y.com'; Remove-Item *"}), "")
        self.assertIn("Get-UnifiedGroup", GF.exchange_check({"mail": "team@example.com", "groupTypes": ["Unified"]}))
        self.assertEqual(GF.exchange_check({"mail": ""}), "")

    def test_a_real_failure_is_listed_not_fatal(self):
        with Graph(fail=("acceptedSenders",)).patched():
            d = GF.detail(Ctx(), GID)
        self.assertEqual(d["members"]["people"], 2)
        self.assertTrue(any("acceptedSenders" in e for e in d["errors"]))

    def test_authorized_senders_and_the_outside_setting_are_reported(self):
        sender = {"@odata.type": "#microsoft.graph.user", "id": "s1", "displayName": "Sam Sender", "userPrincipalName": "sam@example.com"}
        with Graph(props={"allowExternalSenders": False}, accepted=[sender], rejected=[{"@odata.type": "#microsoft.graph.group", "id": "g2", "displayName": "Blocked"}]).patched():
            d = GF.detail(Ctx(), GID)
        self.assertTrue(d["senders"]["restricted"])
        self.assertEqual([(s["name"], s["address"], s["type"]) for s in d["senders"]["accepted"]], [("Sam Sender", "sam@example.com", "Person")])
        self.assertEqual(d["senders"]["rejected"][0]["type"], "Group")
        self.assertIs(d["external"]["allowed"], False)
        self.assertEqual(d["external"]["note"], "")

    def test_a_part_that_cannot_be_read_is_listed_not_fatal(self):
        with Graph(fail=("rejectedSenders",)).patched():
            d = GF.detail(Ctx(), GID)
        self.assertEqual(d["members"]["people"], 2)
        self.assertEqual(d["senders"]["rejected"], [])
        self.assertTrue(any("rejectedSenders" in e for e in d["errors"]))

    def test_a_bad_id_is_refused_before_any_call(self):
        g = Graph()
        with g.patched():
            for bad in ("", "x", "../groups", GID + "/members"):
                with self.assertRaises(ApiError, msg=bad):
                    GF.detail(Ctx(), bad)
        self.assertEqual(g.urls, [])

    def test_a_very_large_group_says_it_was_cut_off(self):
        many = [person(i, f"P{i}") for i in range(GF.MEMBER_CAP)]
        with Graph(members=many).patched():
            d = GF.detail(Ctx(), GID)
        self.assertTrue(d["members"]["truncated"])


class DemoAndRouteTests(unittest.TestCase):
    def test_the_demo_has_searchable_groups_with_members_and_senders(self):
        found = ppm_demo.group_search("DL-")
        self.assertEqual({g["kind"] for g in found}, {"Distribution list"})
        directory = {f"u{i}": {"name": f"Demo {i}", "upn": f"demo{i}@example.com", "enabled": True, "dept": "IT", "title": "Analyst"} for i in range(40)}
        d = ppm_demo.group_detail(found[0]["id"], directory)
        self.assertEqual(d["name"], found[0]["name"])
        self.assertIn("allowed", d["external"])
        with self.assertRaises(ValueError):
            ppm_demo.group_detail("00000000-0000-0000-0000-000000000000", directory)

    def test_only_an_administrator_may_use_the_group_lookup(self):
        parts = ["api", "groups", "search"]
        self.assertIsNone(ppm_auth.authorize({"role": "admin", "upn": "a@x.com"}, "GET", parts))
        for role in ("user", "contracts"):
            for p in (parts, ["api", "groups", "detail"]):
                self.assertIsNotNone(ppm_auth.authorize({"role": role, "upn": "a@x.com"}, "GET", p), (role, p))


if __name__ == "__main__":
    unittest.main()
