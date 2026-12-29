import json
import os
import sys
import tempfile
import unittest
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ppm_ai  # noqa: E402
import ppm_analyzer as A  # noqa: E402
import ppm_correlate as C  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from test_analyzer import FakeAI  # noqa: E402

TODAY = datetime(2026, 11, 20)


def directory():
    users = {}
    for i in range(12):
        users[f"id-{i}"] = {"name": f"Person {i}", "upn": f"user{i}@example.com", "mail": f"user{i}@example.com", "enabled": i % 4 != 0, "dept": ["IT", "Claims"][i % 2], "title": "Analyst", "guest": i == 5,
                            "skus": ["ENTERPRISEPACK"] if i % 3 else [], "last": f"2026-11-{19 - i:02d}T10:00:00Z" if i < 8 else None}
    users["id-x"] = {"name": "Dana Cole", "upn": "dana.cole@example.com", "mail": "", "enabled": True, "dept": "Finance", "title": "", "guest": False, "skus": [], "last": None}
    return users


PLATFORM = {"flows": [{"id": "f-1111", "name": "Approvals", "env": "e1", "envName": "Prod", "state": "Suspended", "ownerId": "id-4", "owner": "Person 4", "modified": "2026-01-01T00:00:00Z", "connectors": ["sharepointonline"]},
                      {"id": "f-2222", "name": "Notify", "env": "e1", "envName": "Prod", "state": "Started", "ownerId": "id-1", "owner": "Person 1", "modified": "2026-11-01T00:00:00Z", "connectors": []}],
            "apps": [{"id": "a-1", "name": "Intake", "env": "e1", "envName": "Prod", "type": "Canvas", "owner": "Person 4", "ownerUpn": "user4@example.com", "ownerId": "id-4", "sharedUsers": 7, "premium": True}],
            "environments": [{"id": "e1", "name": "Prod", "type": "Production", "region": "unitedstates", "state": "Ready", "hasDataverse": True}]}
AUDIT = {"user1@example.com": {"Copilot": {"count": 5, "last": "2026-11-10T00:00:00Z"}, "SharePoint": {"count": 2, "last": "2026-11-12T00:00:00Z"}}}


def tenant():
    return C.Tenant(directory(), [{"upn": "user1@example.com", "tier": "Premium", "lastSignIn": None}], {}, AUDIT, {}, None, PLATFORM, TODAY)


def staff(extra_dept=None):
    rows = []
    for i in range(12):
        rows.append([f"User{i}@example.com", ["IT", "Claims"][i % 2] if extra_dept is None else extra_dept, "Enabled", f"2026-11-{15 - i % 3:02d}", 10 + i])
    rows += [["stranger@other.org", "IT", "Enabled", "2026-11-01", 1], ["ghost@elsewhere.net", "IT", "Enabled", "2026-11-01", 1]]
    return {"columns": ["UPN", "Department", "Status", "Last Activity", "Messages"], "rows": rows}


class DetectAndEnrichTests(unittest.TestCase):
    def setUp(self):
        self.tn = tenant()
        self.t = A.Table("Users", staff(), TODAY)

    def test_the_people_column_is_found_and_plain_categories_are_not(self):
        joins = C.detect(self.t, self.tn)
        self.assertEqual((joins[0]["column"], joins[0]["entity"]), ("UPN", "person"))
        self.assertGreaterEqual(joins[0]["matchPct"], 80)
        self.assertNotIn("Department", [j["column"] for j in joins])

    def test_flows_apps_and_environments_are_found_by_id_or_name(self):
        for col, vals, entity in (("Flow", ["f-1111", "f-2222", "F-1111"], "flow"), ("App", ["a-1", "A-1", "Intake"], "app"), ("Env", ["Prod", "prod", "e1"], "environment")):
            t = A.Table("x", {"columns": [col], "rows": [[v] for v in vals]}, TODAY)
            self.assertEqual([(j["column"], j["entity"]) for j in C.detect(t, self.tn) if j["entity"] == entity][:1], [(col, entity)])

    def test_enrich_adds_the_tenant_columns_with_the_right_values(self):
        e, stats = C.enrich(self.t, "UPN", "person", self.tn)
        row = dict(zip(e.columns, e.rows[1]))  # User1: licensed, Copilot and SharePoint use, owns a flow
        self.assertEqual((row["Tenant Match"], row["Tenant Found"], row["Tenant Account Enabled"], row["Tenant Licences"], row["Tenant Power Platform Tier"]), ("Exact", "Yes", "Enabled", "ENTERPRISEPACK", "Premium"))
        self.assertEqual((row["Tenant Copilot Last Used"], row["Tenant SharePoint Last Used"], row["Tenant Activity Events"], row["Tenant Flows Owned"]), ("2026-11-10", "2026-11-12", 7, 1))
        self.assertEqual((row["Tenant Last Sign-In"], row["Tenant Days Since Sign-In"]), ("2026-11-18", 2))
        gone = dict(zip(e.columns, e.rows[0]))  # User0 is disabled
        self.assertEqual((gone["Tenant Account Enabled"], gone["Tenant Licence Count"]), ("Disabled", 0))
        self.assertEqual(dict(zip(e.columns, e.rows[12]))["Tenant Match"], "Not found")
        self.assertEqual((stats["matched"], stats["notFound"], stats["exact"]), (12, 2, 12))
        self.assertEqual(sorted(d for d, _ in stats["outsideDomains"]), ["elsewhere.net", "other.org"])
        self.assertEqual(self.t.columns, ["UPN", "Department", "Status", "Last Activity", "Messages"])  # the original is untouched

    def test_weaker_matches_by_alias_account_name_or_display_name_say_so(self):
        t = A.Table("x", {"columns": ["Who"], "rows": [["x@somewhere.org"], ["user2"], ["CORP\\user3"], ["Dana Cole"], ["Cole, Dana"], ["nobody"], ["user9@example.com"]]}, TODAY)
        e, stats = C.enrich(t, "Who", "person", self.tn)
        self.assertEqual([r[1] for r in e.rows], ["Not found", "Alias", "Alias", "Name", "Name", "Not found", "Exact"])
        self.assertEqual((stats["alias"], stats["name"], stats["exact"]), (2, 2, 1))

    def test_an_ambiguous_alias_is_not_guessed(self):
        d = directory()
        d["dup"] = {"name": "Twin", "upn": "user2@other.com", "mail": "", "enabled": True, "skus": []}
        tn = C.Tenant(d, [], {}, {}, {}, None, PLATFORM, TODAY)
        self.assertEqual(tn.person("user2")[1], "")
        self.assertEqual(tn.person("user2@example.com")[1], "Exact")

    def test_flows_apps_and_environments_get_their_own_columns(self):
        t = A.Table("x", {"columns": ["Flow"], "rows": [["f-1111"], ["Notify"], ["zzz"]]}, TODAY)
        e, stats = C.enrich(t, "Flow", "flow", self.tn)
        d = dict(zip(e.columns, e.rows[0]))
        self.assertEqual((d["Tenant Flow State"], d["Tenant Flow Owner Enabled"], d["Tenant Flow Environment"], d["Tenant Flow Connector Count"]), ("Suspended", "Disabled", "Prod", 1))
        self.assertEqual(dict(zip(e.columns, e.rows[1]))["Tenant Match"], "Name")
        env, _ = C.enrich(A.Table("x", {"columns": ["E"], "rows": [["Prod"]]}, TODAY), "E", "environment", self.tn)
        self.assertEqual(dict(zip(env.columns, env.rows[0]))["Tenant Flows In Environment"], 2)
        with self.assertRaises(ValueError):
            C.enrich(t, "Nope", "flow", self.tn)
        with self.assertRaises(ValueError):
            C.enrich(t, "Flow", "person", C.Tenant({}, None, None, None, None, None, PLATFORM, TODAY))


class InsightTests(unittest.TestCase):
    def setUp(self):
        self.tn = tenant()
        self.plain = A.Table("Users", staff(), TODAY)
        self.e, self.stats = C.enrich(self.plain, "UPN", "person", self.tn)
        self.found = C.insights(self.e, self.stats, self.tn, self.plain)
        self.titles = " | ".join(i["title"] for i in self.found)

    def test_coverage_accounts_activity_and_ownership_are_reported(self):
        self.assertIn("12 of 14 rows (86%) match people in your tenant, using 'UPN'", self.titles)
        self.assertIn("3 of the matched people have a disabled account in your tenant and 1 are guests", self.titles)
        self.assertIn("have not signed in to your tenant in 90 days", self.titles)
        self.assertIn("own Power Automate flows", self.titles)
        self.assertIn("another tenant", " ".join(i["detail"] for i in self.found))

    def test_columns_that_disagree_with_the_tenant_are_called_out(self):
        agree = [i for i in self.found if "different" in i["title"]]
        self.assertTrue(any("Status" in i["title"] and "account status" in i["title"] for i in agree))
        plain = A.Table("Users", staff("Marketing"), TODAY)
        e, stats = C.enrich(plain, "UPN", "person", self.tn)
        dept = next(i for i in C.insights(e, stats, self.tn, plain) if "different department" in i["title"])
        self.assertIn("12 of 12 matched rows", dept["title"])
        self.assertIn("'Marketing' in the file, 'IT' in the tenant", dept["detail"])
        same = next(i for i in agree if "department" in i["title"])
        self.assertEqual((same["level"], same["detail"]), ("info", "They agree."))

    def test_the_file_and_the_tenant_can_disagree_about_activity(self):
        self.assertTrue(any("disagree on activity" in i["title"] for i in self.found))

    def test_every_suggested_question_can_be_answered_over_the_enriched_table(self):
        for i in self.found:
            if i.get("question"):
                r = A.ask(self.e, i["question"])
                self.assertTrue(r["interpreted"], i["question"])
                self.assertNotIn("no column", r["text"].lower(), i["question"])

    def test_questions_can_mix_the_file_with_tenant_columns(self):
        self.assertEqual(A.ask(self.e, "how many rows where Tenant Account Enabled is Disabled")["matched"], 3)
        self.assertEqual(A.ask(self.e, "how many rows where Tenant Found is No")["matched"], 2)
        r = A.ask(self.e, "number of rows by Tenant Department")
        self.assertEqual({x[0]: x[1] for x in r["rows"] if x[0] != "(blank)"}, {"IT": 6, "Claims": 6})
        self.assertEqual(A.ask(self.e, "how many rows where Tenant Flows Owned over 0")["matched"], 2)

    def test_a_flow_list_is_summarised_by_state_and_owner(self):
        t = A.Table("x", {"columns": ["Flow"], "rows": [["f-1111"], ["f-2222"]]}, TODAY)
        e, stats = C.enrich(t, "Flow", "flow", self.tn)
        found = C.insights(e, stats, self.tn, t)
        self.assertTrue(any("State of the matched flows" in i["title"] and "Suspended 1" in i["title"] for i in found))
        self.assertIn("owned by a disabled account", found[1]["detail"])

    def test_tenant_columns_are_marked_and_only_the_names_are_personal(self):
        prof = {c["name"]: c for c in self.e.profile()}
        self.assertTrue(prof["Tenant Department"]["tenant"] and not prof["Tenant Department"]["personal"])
        self.assertTrue(prof["Tenant Name"]["personal"])
        self.assertFalse(prof["Status"]["tenant"])


class HubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub({}, self.tmp.name, demo=True)
        self.hub.data["_directory"] = directory()
        self.hub.data["platform"] = PLATFORM
        self.hub.data["_audit_users"] = AUDIT
        csv = "UPN,Department,Messages\n" + "\n".join(f"user{i}@example.com,{'IT' if i % 2 == 0 else 'Claims'},{i}" for i in range(12))
        self.id = self.hub.analyzer_upload("export.csv", csv.encode())["id"]

    def test_the_best_match_is_applied_by_default_and_can_be_switched_off_or_set(self):
        v = self.hub.analyzer_view(self.id)
        self.assertEqual((v["tenant"]["join"], v["tenant"]["applied"]["matched"]), ("UPN::person", 12))
        self.assertIn("Tenant Account Enabled", [c["name"] for c in v["columns"]])
        self.assertTrue(any("match people in your tenant" in i["title"] for i in v["tenant"]["insights"]))
        n = self.hub.analyzer_view(self.id, None, "none")
        self.assertEqual((n["tenant"]["join"], n["tenant"]["applied"], len(n["columns"])), ("none", None, 3))
        self.assertTrue(n["tenant"]["joins"])
        with self.assertRaises(ApiError) as e:
            self.hub.analyzer_view(self.id, None, "Nope::person")
        self.assertEqual(e.exception.status, 400)
        self.assertEqual(self.hub.analyzer_view(self.id, None, "UPN::person")["tenant"]["join"], "UPN::person")

    def test_ask_rows_and_columns_see_the_tenant_columns(self):
        self.assertEqual(self.hub.analyzer_ask(self.id, None, "how many rows where Tenant Account Enabled is Disabled")["matched"], 3)
        self.assertEqual(self.hub.analyzer_ask(self.id, None, "how many rows where Tenant Account Enabled is Disabled", "none")["matched"], 0)
        self.assertIn("Tenant Found", self.hub.analyzer_rows(self.id, None, 0, 5)["columns"])
        self.assertTrue(self.hub.analyzer_column(self.id, None, "Tenant Department")["bars"])

    def test_without_tenant_data_the_file_is_still_analysed_and_says_why(self):
        self.hub.data.clear()
        v = self.hub.analyzer_view(self.id)
        self.assertFalse(v["tenant"]["available"])
        self.assertIn("sync", v["tenant"]["reason"])
        self.assertEqual(len(v["columns"]), 3)

    def test_the_ai_can_use_tenant_columns_and_never_sees_tenant_names(self):
        ai = FakeAI([{"title": "By licence", "groupBy": ["Tenant Licences"], "metrics": [{"agg": "count", "col": None}]}, {"title": "Who", "groupBy": ["Tenant Name"], "metrics": [{"agg": "sum", "col": "Messages"}], "limit": 3}])
        _, plain, t, info = self.hub._an_joined(self.id, None, "")
        out = A.ai_analyze(ai, ppm_ai, t, "who is using what?", {"people": {}, "own": []}, False, False, plain, info["insights"])
        self.assertEqual([q["title"] for q in out["queries"]], ["By licence", "Who"])
        self.assertEqual(out["queries"][1]["rows"][0][0], "Person 11")
        sent = json.dumps(ai.calls[1][1])
        self.assertNotIn("Person 11", sent)
        self.assertIn("person-1", sent)
        self.assertIn("match people in your tenant", sent)  # the tenant findings go to the model as counts
        self.assertIn("fromTenant", ai.calls[0][1])
        self.assertNotIn("user3@", ai.calls[0][1])


if __name__ == "__main__":
    unittest.main()
