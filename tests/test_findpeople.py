"""Find people: the plain-English reader, the manager tree, the filters, the hub method and who may call the route."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_findpeople as F  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

NOW = F.datetime(2026, 12, 1, tzinfo=F.timezone.utc)


def person(name, mgr="", skus=(), last="2026-11-25T10:00:00Z", **kw):
    return {"name": name, "upn": name.lower().replace(" ", ".") + "@example.com", "mail": "", "enabled": True, "dept": "IT", "title": "Analyst", "guest": False,
            "skus": list(skus), "mgr": mgr, "mgrName": "", "last": last, **kw}


def tree():
    d = {
        "b1": person("Bhanu Rao", "c1", ["SPE_E5"], title="Director"),
        "b2": person("Bhanu Patel", "", ["SPE_E5"], title="Analyst"),  # a second Bhanu with nobody reporting to her
        "c1": person("Chris Lane", "", ["SPE_E5"], title="VP"),
        "a1": person("Ana Diaz", "b1", ["SPE_E5", "Microsoft_365_Copilot"]),
        "a2": person("Ben Cho", "b1", ["SPE_E3"]),
        "a3": person("Cara Dunn", "b1", ["Microsoft_365_Copilot"], last="2026-01-02T00:00:00Z"),
        "a4": person("Dev Shah", "a1", ["Microsoft_365_Copilot", "POWER_BI_PRO"]),  # reports to Ana, so Bhanu's second level
        "a5": person("Eli Fox", "b1", [], enabled=False),
        "g1": person("Gina Guest", "b1", ["SPE_E3"], guest=True),
    }
    for uid, u in d.items():
        if u["mgr"]:
            u["mgrName"] = d[u["mgr"]]["name"]
    return d


class Reading(unittest.TestCase):
    def read(self, q):
        return F.parse_question(q)[0]

    def test_the_bosss_question(self):
        f = self.read("can I see all people who report to Bhanu that has a copilot license")
        self.assertEqual((f["reportsTo"], f["licences"]), ("Bhanu", ["copilot"]))

    def test_other_ways_to_say_who_reports_to_someone(self):
        for q in ("Bhanu Rao's team with a copilot licence", "show me Bhanu Rao's direct reports", "everyone under Bhanu Rao", "who works for Bhanu Rao?", "reports directly to Bhanu Rao"):
            self.assertEqual(self.read(q).get("reportsTo"), "Bhanu Rao", q)

    def test_a_licence_can_be_missing_or_any(self):
        f = self.read("people who report to Bhanu without a copilot licence")
        self.assertEqual((f.get("licences"), f["without"]), (None, ["copilot"]))
        self.assertEqual(self.read("people with no licence at all")["without"], ["any"])
        self.assertEqual(self.read("staff who are licensed")["licences"], ["any"])

    def test_power_bi_pro_is_not_also_power_bi(self):
        self.assertEqual(self.read("who has a power bi pro licence")["licences"], ["power bi pro"])

    def test_job_words_are_not_read_as_products_unless_they_sit_beside_licence(self):
        self.assertNotIn("licences", self.read("project managers who report to Bhanu"))
        self.assertEqual(self.read("who has a visio licence")["licences"], ["visio"])

    def test_inactivity_departments_and_titles(self):
        f = self.read("licensed people in the Claims department who have not signed in for 60 days")
        self.assertEqual((f["dept"], f["inactiveDays"]), ("Claims", 60))
        self.assertEqual(self.read("people inactive")["inactiveDays"], 90)
        self.assertEqual(self.read("title contains director")["title"], "director")
        self.assertEqual(self.read("disabled accounts that report to Bhanu")["status"], "disabled")

    def test_it_says_how_it_read_the_question(self):
        _, said = F.parse_question("people who report to Bhanu with a copilot licence")
        self.assertEqual(said, ["Reports to: Bhanu", "Has a licence: copilot"])

    def test_nothing_in_means_no_filters(self):
        self.assertEqual(F.parse_question("")[0], {})


class Tree(unittest.TestCase):
    def setUp(self):
        self.d = tree()

    def test_a_name_finds_the_person_who_has_reports_not_the_namesake_without(self):
        got = F.resolve_people(self.d, "Bhanu")
        self.assertEqual([p["id"] for p in got], ["b1"])
        self.assertEqual(got[0]["direct"], 5)

    def test_two_people_with_reports_are_both_offered(self):
        self.d["a2"]["name"] = "Bhanu Cho"  # now also leads someone
        self.d["a4"]["mgr"] = "a2"
        self.assertEqual({p["id"] for p in F.resolve_people(self.d, "bhanu")}, {"b1", "a2"})

    def test_a_full_name_or_address_wins(self):
        self.assertEqual([p["id"] for p in F.resolve_people(self.d, "bhanu.patel@example.com")], ["b2"])
        self.assertEqual(F.resolve_people(self.d, "nobody here"), [])

    def test_direct_and_indirect_reports(self):
        self.assertEqual(set(F.team_of(self.d, ["b1"])), {"a1", "a2", "a3", "a5", "g1"})
        full = F.team_of(self.d, ["b1"], True)
        self.assertEqual((set(full), full["a4"]["level"]), ({"a1", "a2", "a3", "a4", "a5", "g1"}, 2))

    def test_a_loop_in_the_data_ends(self):
        self.d["c1"]["mgr"] = "a4"  # Chris reports to Dev, who sits under Bhanu, who reports to Chris
        self.assertEqual(len(F.team_of(self.d, ["b1"], True)), 7)


class Finding(unittest.TestCase):
    def setUp(self):
        self.d = tree()

    def names(self, **f):
        return [r["name"] for r in F.find(self.d, f, NOW)["rows"]]

    def test_who_reports_to_bhanu_with_a_copilot_licence(self):
        got = F.find(self.d, {"reportsToIds": ["b1"], "licences": ["copilot"]}, NOW)
        self.assertEqual([r["name"] for r in got["rows"]], ["Ana Diaz", "Cara Dunn"])
        self.assertEqual(got["team"], {"direct": 5, "all": 6})
        self.assertEqual(got["rows"][0]["matched"], ["Microsoft_365_Copilot"])

    def test_indirect_reports_are_included_on_request(self):
        self.assertEqual(self.names(reportsToIds=["b1"], licences=["copilot"], indirect=True), ["Ana Diaz", "Cara Dunn", "Dev Shah"])

    def test_without_a_licence_and_any_licence(self):
        self.assertEqual(self.names(reportsToIds=["b1"], without=["copilot"]), ["Ben Cho"])
        self.assertEqual(self.names(reportsToIds=["b1"], without=["any"], status="any"), ["Eli Fox"])
        self.assertEqual(self.names(reportsToIds=["b1"], licences=["any"]), ["Ana Diaz", "Ben Cho", "Cara Dunn"])

    def test_disabled_and_guest_accounts_are_left_out_unless_asked_for(self):
        self.assertNotIn("Eli Fox", self.names(reportsToIds=["b1"]))
        self.assertIn("Eli Fox", self.names(reportsToIds=["b1"], status="any"))
        self.assertNotIn("Gina Guest", self.names(reportsToIds=["b1"]))
        self.assertIn("Gina Guest", self.names(reportsToIds=["b1"], includeGuests=True))

    def test_not_signed_in_for_a_while_includes_people_who_never_did(self):
        self.d["a2"]["last"] = None
        self.assertEqual(self.names(reportsToIds=["b1"], inactiveDays=90), ["Ben Cho", "Cara Dunn"])

    def test_department_title_and_a_part_number(self):
        self.d["a1"]["dept"] = "Claims"
        self.assertEqual(self.names(dept="claim"), ["Ana Diaz"])
        self.assertEqual(self.names(title="director"), ["Bhanu Rao"])
        self.assertEqual(self.names(licences=["POWER_BI_PRO"]), ["Dev Shah"])
        self.assertEqual(self.names(licences=["power bi pro"]), ["Dev Shah"])

    def test_the_manager_is_not_in_their_own_team_and_a_limit_is_kept(self):
        got = F.find(self.d, {"reportsToIds": ["b1"], "limit": 2}, NOW)
        self.assertEqual((len(got["rows"]), got["total"], got["truncated"]), (2, 3, True))
        self.assertNotIn("Bhanu Rao", [r["name"] for r in got["rows"]])


class HubAndRoute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)

    def test_the_demo_directory_has_a_manager_tree(self):
        d = self.hub.data["_directory"]
        self.assertTrue(F.managers_known(d))
        self.assertTrue(any(u["title"] == "Director" for u in d.values()))
        self.assertTrue(any(F.team_of(d, [i]) for i in d))

    def test_a_typed_question_is_read_and_answered(self):
        d = self.hub.data["_directory"]
        lead = max(d, key=lambda i: len(F.team_of(d, [i])))
        name = d[lead]["name"]
        out = self.hub.find_people({"q": f"everyone who reports to {name} with an any licence"})
        self.assertEqual(out["understood"][0], f"Reports to: {name}")
        self.assertTrue(out["managersAvailable"])
        self.assertEqual(out["managers"][0]["id"], lead)
        self.assertGreaterEqual(out["total"], 1)
        self.assertIn("found", out["summary"])

    def test_page_fields_override_the_sentence_and_unknown_names_are_explained(self):
        out = self.hub.find_people({"q": "people who report to Nobody Atall"})
        self.assertEqual((out["total"], out["managers"]), (0, []))
        self.assertIn("No one in the directory matches", out["message"])
        out = self.hub.find_people({"licences": ["copilot"], "dept": ""})
        self.assertTrue(all(any("copilot" in s.lower() for s in r["skus"]) for r in out["rows"]))

    def test_without_managers_read_the_answer_says_so_instead_of_nobody(self):
        d = {k: {**v, "mgr": "", "mgrName": ""} for k, v in self.hub.data["_directory"].items()}
        keep = self.hub.data["_directory"]
        self.hub.data["_directory"] = d
        try:
            out = self.hub.find_people({"q": "who reports to Avery Chen"})
        finally:
            self.hub.data["_directory"] = keep
        self.assertFalse(out["managersAvailable"])
        self.assertIn("next sync", out["message"])
        self.assertEqual(out["rows"], [])

    def test_no_directory_is_a_clear_error(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        hub.data = {}
        with self.assertRaises(ApiError) as e:
            hub.find_people({"q": "anyone"})
        self.assertEqual(e.exception.status, 409)

    def test_only_administrators_may_call_it(self):
        for role, ok in (("admin", True), ("contracts", False), ("user", False)):
            self.assertEqual(ppm_auth.authorize({"role": role}, "POST", ["api", "people", "find"]) is None, ok, role)


if __name__ == "__main__":
    unittest.main()
