import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_demo  # noqa: E402
import ppm_groupfind as GF  # noqa: E402
import ppm_groupinsights as GI  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

GID = "11111111-2222-3333-4444-555555555555"


def facts(**kw):
    props = {"id": GID, "displayName": "IS.Ackerson.CNTR", "mailEnabled": True, "securityEnabled": False, "groupTypes": [], "onPremisesSyncEnabled": False,
             "description": "Claims contractors", "allowExternalSenders": False, "createdDateTime": (datetime.now(timezone.utc) - timedelta(days=100)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    counts = {"total": 40, "people": 40, "guests": 0, "disabled": 0, "nestedGroups": 0, "senders": 0}
    owners, stat = kw.pop("owners", [{"enabled": True}]), kw.pop("stat", None)
    props.update({k: kw.pop(k) for k in list(kw) if k in props or k in ("hideFromAddressLists",)})
    counts.update(kw)
    return GI.facts_from(props, counts, owners, stat)


def ids(f):
    return [x["id"] for x in GI.findings(f)]


class FakeModel:
    name = "fake"

    def __init__(self, answer):
        self.answer, self.sent = answer, None

    def complete(self, system, user, json_mode=True):
        self.sent = user
        return json.dumps(self.answer)


class RuleTests(unittest.TestCase):
    def test_a_healthy_closed_list_has_nothing_to_flag(self):
        f = facts(senders=3)
        self.assertEqual([x for x in ids(f) if x not in ("licences", "synced")], [])
        self.assertEqual((GI.risk_of(GI.findings(f)), GI.rule_verdict(f, GI.findings(f))), ("none", "keep"))

    def test_outsiders_able_to_email_a_big_open_list_is_high_risk(self):
        f = facts(allowExternalSenders=True, total=900, people=900)
        found = {x["id"]: x["severity"] for x in GI.findings(f)}
        self.assertEqual((found["external"], found["open-large"]), ("high", "medium"))
        self.assertEqual(GI.risk_of(GI.findings(f)), "high")
        self.assertEqual(GI.findings(f)[0]["severity"], "high")  # worst first
        self.assertEqual({x["id"]: x["severity"] for x in GI.findings(facts(allowExternalSenders=True, total=30))}["external"], "medium")

    def test_a_named_sender_list_closes_the_outside_and_open_findings(self):
        self.assertNotIn("external", ids(facts(allowExternalSenders=True, total=900, senders=4)))
        self.assertNotIn("open-large", ids(facts(total=900, senders=4)))

    def test_unreadable_sender_settings_are_unknown_not_open(self):
        f = facts(allowExternalSenders=None, senders=None, total=900)
        found = ids(f)
        self.assertIn("senders-unknown", found)
        self.assertNotIn("open-large", found)
        self.assertNotIn("external", found)
        self.assertIsNone(f["restrictedSenders"])
        self.assertIn("senders-unknown", ids(facts(allowExternalSenders=None)))

    def test_guests_disabled_accounts_and_owners(self):
        f = facts(guests=3, disabled=8, total=40, owners=[{"enabled": False}])
        found = ids(f)
        self.assertTrue({"guests", "disabled", "owners-disabled"} <= set(found))
        self.assertEqual({x["id"]: x["severity"] for x in GI.findings(f)}["disabled"], "medium")  # 20% of the group
        self.assertEqual({x["id"]: x["severity"] for x in GI.findings(facts(disabled=1, total=100))}["disabled"], "low")
        self.assertIn("no-owner", ids(facts(owners=[], groupTypes=["Unified"])))
        self.assertNotIn("no-owner", ids(facts(owners=[], onPremisesSyncEnabled=True)))  # synced: the owner is not a cloud property

    def test_an_empty_or_single_member_group_is_a_removal_candidate_but_never_called_unused(self):
        empty = facts(total=0, people=0)
        fs = GI.findings(empty)
        self.assertIn("empty", [x["id"] for x in fs])
        self.assertEqual(GI.rule_verdict(empty, fs), "remove")
        self.assertIn("message trace", " ".join(x["action"] for x in fs if x["id"] == "usage-unknown"))
        self.assertEqual(GI.rule_verdict(facts(total=1, people=1), GI.findings(facts(total=1, people=1))), "remove")
        self.assertNotIn("unused", json.dumps(fs).lower())

    def test_removal_is_not_suggested_for_a_group_that_grants_licences_or_roles(self):
        for extra in ({"licences": ["SPE_E5"]}, {"roles": ["Global Reader"]}):
            f = facts(total=0, people=0, stat=extra)
            self.assertNotEqual(GI.rule_verdict(f, GI.findings(f)), "remove")
        self.assertEqual(GI.findings(facts(stat={"roles": ["Global Reader"]}))[0]["id"], "roles")

    def test_synced_nested_and_undescribed_groups(self):
        f = facts(onPremisesSyncEnabled=True, description="", nestedGroups=4)
        self.assertTrue({"synced", "nested", "no-description"} <= set(ids(f)))


class ReviewTests(unittest.TestCase):
    def rows(self):
        return [GI.row(facts(allowExternalSenders=True, total=900)), GI.row(facts(total=0, people=0, id="22222222-2222-3333-4444-555555555555"))]

    def test_the_model_sees_counts_and_findings_not_member_names(self):
        m = FakeModel({"summary": "s", "groups": []})
        GI.review(m, self.rows())
        sent = json.loads(m.sent)
        self.assertEqual(len(sent["groups"]), 2)
        self.assertIn("findings", sent["groups"][0])
        self.assertNotIn("@", m.sent)  # no addresses reach the model

    def test_the_answer_is_bounded_and_only_known_groups_survive(self):
        rows = self.rows()
        out = GI.review(FakeModel({"summary": "x" * 5000, "groups": [
            {"id": rows[0]["id"], "verdict": "tune", "risk": "high", "why": "y" * 3000, "actions": ["a", "b", "c", "d", {"x": 1}]},
            {"id": "not-in-the-request", "verdict": "remove", "risk": "low", "why": "z", "actions": []},
            {"id": rows[1]["id"], "verdict": "delete-everything", "risk": "catastrophic", "why": "w", "actions": []}, "junk"]}), rows)
        self.assertEqual(len(out["summary"]), 1200)
        self.assertEqual([g["id"] for g in out["groups"]], [rows[0]["id"], rows[1]["id"]])
        self.assertEqual((out["groups"][0]["verdict"], out["groups"][0]["risk"], len(out["groups"][0]["why"]), out["groups"][0]["actions"]), ("tune", "high", 600, ["a", "b", "c"]))
        self.assertEqual((out["groups"][1]["verdict"], out["groups"][1]["risk"]), ("review", "medium"))

    def test_a_reply_that_is_not_json_is_an_error(self):
        class Bad(FakeModel):
            def complete(self, *a, **k):
                return "I cannot help with that"
        with self.assertRaises(ApiError):
            GI.review(Bad(None), self.rows())


class HubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub({}, self.tmp.name, demo=True)

    def test_the_demo_review_returns_findings_and_a_labelled_ai_read(self):
        gids = [g["id"] for g in ppm_demo.group_search("DL-")]
        out = self.hub.group_insights(gids)
        self.assertEqual([g["id"] for g in out["groups"]], gids)
        self.assertTrue(out["ai"]["available"])
        self.assertIn("DEMO", out["ai"]["summary"])
        self.assertTrue(all(g["findings"] is not None and g["risk"] in ("high", "medium", "low", "none") for g in out["groups"]))

    def test_the_review_works_without_the_ai(self):
        hub = Hub({}, self.tmp.name, demo=True)
        hub.demo = False  # a live hub with no tenant connection: the review itself needs Graph, so it refuses
        with self.assertRaises(ApiError) as e:
            hub.group_insights([GID])
        self.assertEqual(e.exception.status, 409)

    def test_ids_are_checked_and_limited(self):
        for bad in (None, [], ["x"], [GID, "../x"], "not a list"):
            with self.assertRaises(ApiError, msg=str(bad)):
                self.hub.group_insights(bad)
        with self.assertRaises(ApiError) as e:
            self.hub.group_insights(["00000000-0000-0000-0000-000000000000"])
        self.assertEqual(e.exception.status, 404)

    def test_the_live_scan_reads_counts_not_members(self):
        calls = []

        class Ctx:
            def tok(self, n):
                return "t"
        import unittest.mock as mock

        def fake_http(method, url, tok, **kw):
            calls.append(url)
            return 200, b"7", {}
        with mock.patch.object(GF, "http", fake_http), mock.patch.object(GF, "get_json", lambda url, tok=None, **kw: {"id": GID, "displayName": "G", "mailEnabled": True}), \
                mock.patch.object(GF, "paged", lambda url, tok, limit=None, **kw: iter([{"id": "o1", "accountEnabled": True}])):
            props, counts, owners = GF.scan(Ctx(), GID)
        self.assertEqual((counts["total"], counts["guests"], counts["senders"], len(owners)), (7, 7, 1, 1))
        self.assertTrue(any("userType%20eq%20%27Guest%27" in u for u in calls))
        self.assertFalse(any("/members?" in u for u in calls))
        with self.assertRaises(ApiError):
            GF.scan(Ctx(), "../x")

    def test_when_a_group_will_not_answer_a_count_the_members_are_counted_instead(self):
        class Ctx:
            def tok(self, n):
                return "t"
        import unittest.mock as mock
        rows = [{"@odata.type": "#microsoft.graph.user", "id": "u1", "userType": "Guest", "accountEnabled": True}, {"@odata.type": "#microsoft.graph.user", "id": "u2", "accountEnabled": False},
                {"@odata.type": "#microsoft.graph.group", "id": "g1"}]

        def refuse(method, url, tok, **kw):
            raise ApiError(400, "count not supported")

        def paged(url, tok, limit=None, **kw):
            if "acceptedSenders" in url:
                raise ApiError(403, "AppOnlyAccessNotEnabledForTarget")
            return iter(rows if "/members?" in url else [])
        with mock.patch.object(GF, "http", refuse), mock.patch.object(GF, "get_json", lambda url, tok=None, **kw: {"id": GID, "displayName": "G", "mailEnabled": True}), mock.patch.object(GF, "paged", paged):
            props, counts, owners = GF.scan(Ctx(), GID)
        self.assertEqual((counts["total"], counts["people"], counts["guests"], counts["disabled"], counts["nestedGroups"]), (3, 2, 1, 1, 1))
        self.assertIsNone(counts["senders"])  # refused: unknown, not zero
        self.assertEqual(owners, [])


if __name__ == "__main__":
    unittest.main()
