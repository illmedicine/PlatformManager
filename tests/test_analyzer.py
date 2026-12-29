import json
import os
import sys
import tempfile
import unittest
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_ai  # noqa: E402
import ppm_analyzer as A  # noqa: E402
import ppm_auth  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

TODAY = datetime(2026, 11, 20)
COLS = ["UPN", "Display Name", "Department", "License", "Account Enabled", "Last Sign-In", "Messages Sent", "Employee ID"]


def staff():
    rows = []
    for i in range(60):
        dept = ["Finance", "Claims", "IT"][i % 3]
        lic = "E5" if i % 4 == 0 else "E3"
        enabled = "Disabled" if i % 10 == 0 else "Enabled"
        last = "" if i % 15 == 0 else (f"2026-11-{19 - i % 18:02d}" if i % 2 else f"2026-0{1 + i % 5}-10")
        rows.append([f"user{i}@example.com", f"User {i}", dept, lic, enabled, last, 1000 if i == 0 else 10 + i, 100000 + i])
    return {"columns": COLS, "rows": rows}


def table():
    return A.Table("Users", staff(), TODAY)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.t = table()
        self.c = {c["name"]: c for c in self.t.profile()}

    def test_types_and_roles_are_inferred_from_the_values_and_the_headings(self):
        c = self.c
        self.assertEqual([c[k]["type"] for k in ("UPN", "Department", "Account Enabled", "Last Sign-In", "Messages Sent", "Employee ID")], ["email", "category", "category", "date", "number", "id"])
        self.assertEqual((c["Last Sign-In"]["role"], c["Account Enabled"]["role"], c["License"]["role"], c["Department"]["role"]), ("activity", "status", "license", "department"))

    def test_people_columns_are_marked_personal_and_business_columns_are_not(self):
        c = self.c
        self.assertTrue(c["UPN"]["personal"] and c["Display Name"]["personal"])
        self.assertFalse(c["Department"]["personal"] or c["License"]["personal"])

    def test_stats_and_blanks(self):
        s = self.c["Messages Sent"]["stats"]
        self.assertEqual((s["max"], s["min"]), (1000, 11))
        self.assertGreaterEqual(s["outliers"], 1)
        self.assertEqual(self.c["Last Sign-In"]["empty"], 4)
        self.assertEqual(self.c["Last Sign-In"]["stats"]["max"], "2026-11-18")

    def test_dates_in_several_shapes_and_the_active_directory_never_are_read(self):
        self.assertEqual(A.to_date("2026-11-03T10:15:00"), datetime(2026, 11, 3, 10, 15))
        self.assertEqual(A.to_date("11/3/2026 4:30 PM"), datetime(2026, 11, 3, 16, 30))
        self.assertIsNone(A.to_date("1/1/1601"))
        self.assertIsNone(A.to_date("hello"))
        self.assertEqual(A.to_num("$1,200"), 1200.0)
        self.assertIsNone(A.to_num("12ab"))


class InsightTests(unittest.TestCase):
    def setUp(self):
        people = {f"user{i}@example.com": {"enabled": i % 10 != 0, "guest": False} for i in range(50)}
        self.ins = A.insights(table(), {"people": people, "own": ["example.com"]})
        self.titles = " | ".join(i["title"] for i in self.ins)

    def test_staleness_status_licences_and_directory_are_called_out(self):
        self.assertIn("no 'Last Sign-In' in the last 90 days", self.titles)
        self.assertIn("Account Enabled:", self.titles)
        self.assertIn("Licences on rows with no recent", self.titles)
        self.assertIn("in the directory", self.titles)
        d = next(i for i in self.ins if "in the directory" in i["title"])
        self.assertTrue(d["personal"])
        self.assertIn("5 of them disabled", d["title"])

    def test_every_suggested_question_can_be_answered(self):
        t = table()
        for i in self.ins:
            if i.get("question"):
                r = A.ask(t, i["question"])
                self.assertTrue(r["interpreted"], i["question"])
                self.assertNotIn("no column", r["text"].lower())

    def test_quality_findings(self):
        rows = staff()["rows"] + [staff()["rows"][3]]
        t = A.Table("x", {"columns": COLS, "rows": rows}, TODAY)
        self.assertTrue(any("repeat an earlier row" in i["title"] for i in A.insights(t)))
        self.assertTrue(any("employee" in i["title"].lower() or "Employee ID" in i["title"] for i in A.insights(t)))
        self.assertEqual(A.insights(A.Table("e", {"columns": ["a"], "rows": []}, TODAY))[0]["level"], "warn")


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.t = table()

    def ask(self, q):
        return A.ask(self.t, q)

    def test_counting_with_values_named_in_the_question(self):
        r = self.ask("how many rows where Account Enabled is Disabled")
        self.assertEqual(r["matched"], 6)
        r = self.ask("how many disabled accounts in finance")
        self.assertEqual(r["matched"], 2)
        self.assertIn("Department is 'finance'", r["interpreted"])
        self.assertEqual(self.ask("finance not disabled")["matched"], 18)

    def test_staleness_questions(self):
        r = self.ask("how many rows have not signed in for 90 days")
        self.assertEqual(r["matched"], sum(1 for x in staff()["rows"] if not x[5] or A.to_date(x[5]) < datetime(2026, 8, 22)))
        self.assertEqual(self.ask("never signed in")["matched"], 4)
        self.assertEqual(self.ask("rows with Last Sign-In in the last 7 days")["matched"], sum(1 for x in staff()["rows"] if x[5] and (TODAY - A.to_date(x[5])).days <= 7))

    def test_grouping_aggregates_and_top_n(self):
        r = self.ask("number of rows by Department")
        self.assertEqual([x[1] for x in r["rows"]], [20, 20, 20])
        r = self.ask("total Messages Sent by Department")
        self.assertEqual(sum(x[1] for x in r["rows"]), sum(x[6] for x in staff()["rows"]))
        self.assertEqual(self.ask("average Messages Sent")["rows"][0][0], round(sum(x[6] for x in staff()["rows"]) / 60, 4))
        top = self.ask("top 3 UPN by Messages Sent")
        self.assertEqual((len(top["rows"]), top["rows"][0][0]), (3, "user0@example.com"))
        self.assertEqual(self.ask("which departments have the most disabled accounts")["rows"][0][1], 2)

    def test_numbers_and_text(self):
        self.assertEqual(self.ask("rows where Messages Sent over 500")["matched"], 1)
        self.assertEqual(self.ask("user7@example.com")["matched"], 1)
        self.assertIn("No rows match", self.ask("zzzzqq")["text"])
        self.assertEqual(self.ask("")["rows"], [])

    def test_a_spec_is_validated_against_the_real_columns(self):
        for bad in ({"filters": [{"col": "Nope", "op": "eq", "value": "x"}]}, {"filters": [{"col": "License", "op": "drop"}]}, {"metrics": [{"agg": "sum", "col": "License"}]}, {"groupBy": ["Nope"]}, {"filters": [{"col": "Last Sign-In", "op": "older", "value": "soon"}]}, "x"):
            with self.assertRaises(ValueError, msg=str(bad)):
                A.normalize_spec(self.t, bad)
        ok = A.normalize_spec(self.t, {"title": "t", "filters": [{"col": "department", "op": "EQ", "value": "IT"}], "groupBy": ["license"], "metrics": [{"agg": "sum", "col": "messages sent"}], "limit": 99999})
        self.assertEqual((ok["groupBy"], ok["metrics"][0]["col"], ok["limit"]), (["License"], "Messages Sent", A.MAX_LIMIT))
        res = A.run(self.t, ok)
        self.assertEqual(res["matched"], 20)

    def test_column_views_and_row_paging(self):
        self.assertEqual(A.column_view(self.t, "Department")["bars"][0]["value"], 20)
        self.assertEqual(len(A.column_view(self.t, "Messages Sent")["bars"]), 10)
        self.assertTrue(A.column_view(self.t, "Last Sign-In")["bars"])
        self.assertEqual(A.column_view(self.t, "UPN")["kind"], "values")
        with self.assertRaises(ValueError):
            A.column_view(self.t, "Nope")
        page = A.rows_page(self.t, 10, 5, "claims")
        self.assertEqual((len(page["rows"]), page["matched"], page["total"]), (5, 20, 60))


class FakeAI(ppm_ai.Provider):
    name = "fake"

    def __init__(self, plan):
        self.plan, self.calls = plan, []

    def complete(self, system, user, json_mode=True):
        self.calls.append((system, user))
        if system == ppm_ai.ANALYZER_PLAN_SYSTEM:
            return json.dumps({"queries": self.plan})
        return json.dumps({"answer": "person-1 sends the most.", "findings": ["f"], "recommendations": [{"title": "t", "why": "person-1"}], "followUps": ["q"]})


class AiTests(unittest.TestCase):
    def test_the_model_plans_the_code_runs_it_and_only_labels_reach_the_model(self):
        plan = [{"title": "Top senders", "groupBy": ["UPN"], "metrics": [{"agg": "sum", "col": "Messages Sent"}], "limit": 3},
                {"title": "Bad", "filters": [{"col": "Missing", "op": "eq", "value": "x"}]}, {"title": "Depts", "groupBy": ["Department"]}]
        ai = FakeAI(plan)
        out = A.ai_analyze(ai, ppm_ai, table(), "who sends most?", {"people": {}, "own": []})
        self.assertEqual([q["title"] for q in out["queries"]], ["Top senders", "Depts"])
        self.assertEqual(out["queries"][0]["rows"][0][0], "user0@example.com")  # the page gets real values
        self.assertEqual(len(out["skipped"]), 1)
        sent = ai.calls[1][1]
        self.assertNotIn("user0@example.com", sent)
        self.assertIn("person-1", sent)
        self.assertEqual(out["answer"], "user0@example.com sends the most.")
        self.assertNotIn("user0@", ai.calls[0][1])
        self.assertNotIn("User 3", ai.calls[0][1])  # column values of personal columns are not in the schema

    def test_a_general_review_skips_planning_and_personal_findings_stay_out(self):
        ai = FakeAI([])
        out = A.ai_analyze(ai, ppm_ai, table(), "", {"people": {"user1@example.com": {"enabled": False}}, "own": []}, review=True)
        self.assertEqual(len(ai.calls), 1)
        self.assertNotIn("in the directory", ai.calls[0][1])
        self.assertEqual(out["queries"], [])
        with_personal = FakeAI([])
        A.ai_analyze(with_personal, ppm_ai, table(), "", {"people": {"user1@example.com": {"enabled": False}}, "own": []}, include_personal=True, review=True)
        self.assertIn("in the directory", with_personal.calls[0][1])


class HubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub({}, self.tmp.name, demo=True)
        self.hub.data["_directory"] = {"1": {"name": "User 1", "upn": "user1@example.com", "mail": "", "enabled": False, "guest": False, "dept": "IT", "title": ""}}
        self.csv = ("UPN,Department,Messages\n" + "\n".join(f"u{i}@example.com,{'A' if i % 2 else 'B'},{i}" for i in range(30))).encode()

    def test_upload_profile_ask_ai_rows_and_delete(self):
        out = self.hub.analyzer_upload("export.csv", self.csv)
        self.assertEqual(out["sheets"][0], {"name": "Sheet1", "rows": 30, "columns": 3})
        self.assertEqual([f["id"] for f in self.hub.analyzer_list()], [out["id"]])
        v = self.hub.analyzer_view(out["id"])
        self.assertEqual((v["rows"], [c["name"] for c in v["columns"]]), (30, ["UPN", "Department", "Messages"]))
        self.assertEqual(self.hub.analyzer_ask(out["id"], "Sheet1", "how many rows where Department is A")["matched"], 15)
        self.assertEqual(self.hub.analyzer_rows(out["id"], None, 0, 5)["total"], 30)
        self.assertTrue(self.hub.analyzer_column(out["id"], None, "Department")["bars"])
        ai = self.hub.analyzer_ai(out["id"], None, "what stands out?", False, "me")
        self.assertIn("answer", ai)
        self.assertIn("answer", self.hub.analyzer_ai(out["id"], None, "", True, "me2"))
        self.hub.analyzer_delete(out["id"])
        with self.assertRaises(ApiError) as e:
            self.hub.analyzer_view(out["id"])
        self.assertEqual(e.exception.status, 404)
        with self.assertRaises(ApiError):
            self.hub.analyzer_column("nope", None, "x")

    def test_bad_files_are_refused_and_sign_in_logs_are_kept_whole(self):
        for name, blob in (("x.pdf", b"%PDF"), ("empty.csv", b"")):
            with self.assertRaises(ApiError) as e:
                self.hub.analyzer_upload(name, blob)
            self.assertEqual(e.exception.status, 400)
        self.assertEqual(self.hub.analyzer_list(), [])
        self.assertEqual(self.hub.datasets(), [])  # kept apart from the renewal uploads

    def test_only_an_administrator_can_reach_the_analyzer_routes(self):
        for role in ("user", "contracts"):
            for method, parts in (("GET", ["api", "analyzer"]), ("GET", ["api", "analyzer", "x"]), ("GET", ["api", "analyzer", "x", "rows"]), ("POST", ["api", "analyzer"]), ("POST", ["api", "analyzer", "x", "ai"]), ("POST", ["api", "analyzer", "x", "delete"])):
                self.assertIsNotNone(ppm_auth.authorize({"upn": "x@example.com", "role": role}, method, parts), (role, method, parts))
        self.assertIsNone(ppm_auth.authorize({"upn": "boss@example.com", "role": "admin"}, "POST", ["api", "analyzer", "x", "ask"]))


if __name__ == "__main__":
    unittest.main()
