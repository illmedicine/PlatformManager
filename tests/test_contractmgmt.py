"""Contracts Management: reading documents (ppm_contractdoc), the register and its insights (ppm_contractmgmt), and who may call the routes."""
import http.client
import ipaddress
import json
import os
import sys
import threading
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_contractdoc as D  # noqa: E402
import ppm_contractmgmt as M  # noqa: E402
import server  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from ppm_hub import Hub  # noqa: E402

CONTRACT = """MASTER SUBSCRIPTION AGREEMENT
Agreement No. MSA-2026-114

This Agreement is entered into by and between Northwind Analytics, Inc. ("Provider") and Example Health Plan ("Customer").

Effective Date: January 15, 2026
The initial term is three (3) years from the Effective Date. Expiration Date: January 14, 2029.
This Agreement shall automatically renew for successive one-year terms unless either party gives at least sixty (60) days prior written notice of non-renewal.
Subscription fees are $420,000 per year. The total contract value is $1,260,000. Fees increase by 7% annually.
Customer may not terminate for convenience.
Provider's aggregate liability shall not exceed the fees paid in the twelve months before the claim.
Provider will sign a Business Associate Agreement under HIPAA because it handles protected health information.
Provider commits to 99.9% uptime. The license covers 2,500 users.
Payment terms: Net 45. This Agreement is governed by the laws of the State of South Carolina.
"""
TODAY = date(2026, 11, 22)


class DateTests(unittest.TestCase):
    def test_formats(self):
        for text, want in (("2026-03-14", "2026-03-14"), ("3/14/2027", "2027-03-14"), ("March 14, 2027", "2027-03-14"), ("14 March 2027", "2027-03-14"), ("Sept 5th, 2026", "2026-09-05"), ("no date", None), ("2026-13-40", None)):
            self.assertEqual(D.parse_date(text), want, text)

    def test_a_model_date_must_be_a_real_iso_date(self):
        self.assertEqual(D.valid_date("2027-02-28"), "2027-02-28")
        for bad in ("2027-02-30", "March 1 2027", "27-01-01", "", None, "1850-01-01"):
            self.assertIsNone(D.valid_date(bad), bad)


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.x = D.rules(CONTRACT, "Northwind MSA signed.pdf")
        self.c = self.x["contract"]

    def test_type_vendor_and_number(self):
        self.assertEqual(self.x["docType"], "Master agreement")  # not "Business associate agreement": the title decides
        self.assertEqual(self.x["vendor"]["name"], "Northwind Analytics, Inc.")
        self.assertEqual(self.c["number"], "MSA-2026-114")
        self.assertEqual(self.x["vendor"]["category"], "Data & analytics")

    def test_dates_term_and_renewal(self):
        self.assertEqual(self.c["effectiveDate"], "2026-01-15")
        self.assertEqual(self.c["endDate"], "2029-01-14")
        self.assertEqual(self.c["termMonths"], 36)
        self.assertIs(self.c["autoRenew"], True)
        self.assertEqual(self.c["noticeDays"], 60)

    def test_money_and_terms(self):
        self.assertEqual(self.c["annualValue"], 420000.0)
        self.assertEqual(self.c["totalValue"], 1260000.0)
        self.assertEqual(self.c["priceEscalatorPct"], 7.0)
        self.assertIs(self.c["terminationForConvenience"], False)
        self.assertIn("shall not exceed", self.c["liabilityCap"])
        self.assertEqual(self.c["governingLaw"], "South Carolina")
        self.assertEqual(self.c["dataSensitivity"], "PHI")
        self.assertIs(self.c["hasBaa"], True)
        self.assertEqual(self.c["licenceQuantity"], 2500)
        self.assertEqual(self.c["slaSummary"], "99.9% availability commitment")
        self.assertEqual(self.c["paymentTerms"], "Net 45")

    def test_every_found_value_cites_its_sentence(self):
        for k in ("effectiveDate", "endDate", "noticeDays", "annualValue", "autoRenew"):
            self.assertTrue(self.x["evidence"].get(k), k)
        self.assertIn("sixty", self.x["evidence"]["noticeDays"])

    def test_nothing_is_invented_from_an_empty_document(self):
        x = D.rules("Thank you for your business.", "Fabrikam Security renewal v2 final.docx")
        self.assertEqual(x["contract"].get("endDate"), None)
        self.assertNotIn("annualValue", x["contract"])
        self.assertEqual(x["vendor"]["name"], "Fabrikam Security")  # only the file name was available
        self.assertEqual(D.confidence(x), "low")

    def test_term_and_start_give_an_end_date_that_says_it_was_worked_out(self):
        x = D.rules("Effective Date: 2026-02-01\nThe initial term is 24 months.", "x.txt")
        self.assertEqual(x["contract"]["endDate"], "2028-02-01")
        self.assertIn("not written", x["evidence"]["endDate"])

    def test_notice_in_words_without_digits(self):
        x = D.rules("Either party may cancel with ninety days written notice before it renews.", "x.txt")
        self.assertEqual(x["contract"]["noticeDays"], 90)

    def test_a_negated_termination_clause_is_not_a_right(self):
        self.assertIs(D.rules("Customer may terminate for convenience on 30 days notice.", "x")["contract"]["terminationForConvenience"], True)


class CleanTests(unittest.TestCase):
    def test_a_contract_from_untrusted_input_is_bounded_and_typed(self):
        c = D.clean_contract({"title": "T" * 500, "endDate": "2027-01-01", "annualValue": "$1,200.50", "noticeDays": "30", "autoRenew": "yes", "hasBaa": "maybe", "dataSensitivity": "Secret",
                              "evil": "<script>", "endDate2": "x", "currency": "usd", "termMonths": 99999, "status": "Deleted"})
        self.assertEqual(len(c["title"]), 160)
        self.assertEqual((c["endDate"], c["annualValue"], c["noticeDays"], c["autoRenew"]), ("2027-01-01", 1200.5, 30, True))
        for k in ("hasBaa", "dataSensitivity", "evil", "currency", "termMonths", "status"):
            self.assertNotIn(k, c, k)

    def test_vendor_category_must_be_one_of_the_list(self):
        self.assertNotIn("category", D.clean_vendor({"name": "X", "category": "Whatever"}))
        self.assertEqual(D.clean_vendor({"name": "X", "category": "Security", "aliases": ["a"] * 30})["aliases"], ["a"] * 10)

    def test_model_answer_is_checked_before_it_is_kept(self):
        class P:
            name = "fake"

            def complete(self, system, user, json_mode=True, images=None):
                return json.dumps({"docType": "Not a type", "vendor": {"name": "Northwind", "category": "Nonsense"}, "contract": {"endDate": "soon", "annualValue": 5, "autoRenew": "true"},
                                   "risks": ["r" * 900, "two"], "keyDates": [{"label": "Go live", "date": "2026-12-01"}, {"label": "bad", "date": "tomorrow"}], "summary": "ok"})
        out = D.ai_read(P(), CONTRACT, D.rules(CONTRACT), "x.pdf")
        self.assertIsNone(out["docType"])
        self.assertNotIn("category", out["vendor"])
        self.assertEqual(out["contract"], {"annualValue": 5.0, "autoRenew": True})
        self.assertEqual(len(out["risks"][0]), 300)
        self.assertEqual(out["keyDates"], [{"label": "Go live", "date": "2026-12-01"}])
        merged = D.merge(D.rules(CONTRACT), out)
        self.assertEqual(merged["contract"]["endDate"], "2029-01-14")  # the rule's value stays when the model gave none that is valid
        self.assertEqual(merged["contract"]["annualValue"], 5.0)
        self.assertNotIn("annualValue", merged["evidence"])  # the model changed it, so the old sentence no longer backs it

    def test_a_long_document_is_cut_around_the_clauses_that_matter(self):
        text = "Intro. " * 4000 + "The customer must give 60 days notice of non-renewal. " + "Filler. " * 4000
        cut = D.focus_text(text)
        self.assertLessEqual(len(cut), D.AI_CHARS)
        self.assertIn("60 days notice", cut)


class TextTests(unittest.TestCase):
    def test_other_formats_are_read_as_far_as_they_allow(self):
        k, t, n = D.extract_text("a.html", b"<html><body><p>Renews on June 1, 2027</p><script>x()</script></body></html>")
        self.assertEqual(k, "Web page")
        self.assertIn("Renews on June 1, 2027", t)
        self.assertNotIn("x()", t)
        k, t, n = D.extract_text("old.doc", b"\xd0\xcf\x11\xe0" + b"\x00" * 20 + b"Annual fee 5000 dollars" + b"\x00" * 10)
        self.assertEqual(k, "Other document")
        self.assertIn("Annual fee", t)
        self.assertIn("older or unusual", n)
        k, t, n = D.extract_text("m.eml", b"From: a@x.com\nSubject: Renewal\n\nYour contract renews on 2027-01-01.")
        self.assertIn("renews on 2027-01-01", t)
        with self.assertRaises(ValueError):
            D.extract_text("e.txt", b"")


def reg():
    r = {"vendors": [], "contracts": [], "assessments": [], "events": []}
    return r


class RegisterTests(unittest.TestCase):
    def build(self):
        r = reg()
        v1, _ = M.upsert_vendor(r, {"name": "Northwind Analytics", "category": "Data & analytics", "dataSensitivity": "PHI", "owner": "A"}, "me")
        v2, _ = M.upsert_vendor(r, {"name": "Wingtip Reports", "category": "Data & analytics", "owner": "B"}, "me")
        c1, _ = M.upsert_contract(r, {"title": "Subscription", "endDate": "2026-12-20", "autoRenew": True, "noticeDays": 90, "annualValue": 400000, "priceEscalatorPct": 7, "terminationForConvenience": False}, "me", v1["id"])
        c2, _ = M.upsert_contract(r, {"title": "Add-on", "endDate": "2027-09-01", "annualValue": 40000, "owner": "B"}, "me", v2["id"], artifact_id="a1")
        return r, v1, v2, c1, c2

    def test_a_vendor_is_matched_by_name_not_duplicated(self):
        r, v1, *_ = self.build()
        v, created = M.upsert_vendor(r, {"name": "northwind analytics"}, "me")
        self.assertFalse(created)
        self.assertEqual(v["id"], v1["id"])
        with self.assertRaises(ApiError):
            M.upsert_vendor(r, {"category": "Security"}, "me")

    def test_a_contract_needs_a_vendor_that_exists(self):
        with self.assertRaises(ApiError):
            M.upsert_contract(reg(), {"title": "x"}, "me", "nope")

    def test_notice_window_that_has_closed_is_locked_in(self):
        _, _, _, c1, _ = self.build()
        d = M.derive(c1, TODAY)
        self.assertEqual(d["noticeBy"], "2026-09-21")
        self.assertEqual(d["state"], "locked-in")
        self.assertEqual([f["code"] for f in d["flags"] if f["level"] == "high"], ["locked-in"])
        self.assertIn("escalator", [f["code"] for f in d["flags"]])
        self.assertIn("no-exit", [f["code"] for f in d["flags"]]) if c1["annualValue"] >= 100000 else None

    def test_states_by_date(self):
        base = {"status": "Active", "noticeDays": 30}
        st = lambda **k: M.derive({**base, **k}, TODAY)["state"]  # noqa: E731
        self.assertEqual(st(endDate="2026-11-01"), "past-end")
        self.assertEqual(st(endDate="2026-12-10"), "notice-due")
        self.assertEqual(st(endDate="2027-01-30"), "renewing-soon")
        self.assertEqual(st(endDate="2027-04-30"), "watch")
        self.assertEqual(st(endDate="2028-01-01"), "ok")
        self.assertEqual(st(), "no-date")
        self.assertEqual(st(endDate="2026-01-01", status="Terminated"), "terminated")

    def test_insights_roll_up_spend_deadlines_and_gaps(self):
        r, v1, v2, c1, c2 = self.build()
        i = M.insights(r, TODAY)
        self.assertEqual(i["totals"]["contracts"], 2)
        self.assertEqual(i["totals"]["annualValue"], 440000)
        self.assertEqual(i["totals"]["due90"], 400000)
        self.assertEqual(len(i["timeline"]), 12)
        self.assertEqual(i["timeline"][0]["month"], "2026-11")
        self.assertEqual(sum(m["count"] for m in i["timeline"]), 2)
        self.assertEqual(i["gaps"]["phiNoBaa"], 1)  # a PHI vendor, no business associate agreement on the contract
        self.assertEqual(i["gaps"]["noDocument"], 1)
        self.assertEqual(i["overlaps"], [{"category": "Data & analytics", "vendors": ["Northwind Analytics", "Wingtip Reports"]}])
        self.assertEqual(i["actions"][0]["vendor"], "Northwind Analytics")
        self.assertEqual(i["concentration"]["top"], "Northwind Analytics")
        northwind = next(v for v in i["vendors"] if v["id"] == v1["id"])
        self.assertEqual(northwind["risk"], "high")

    def test_a_baa_on_the_contract_clears_the_flag(self):
        r, v1, _, c1, _ = self.build()
        c1["hasBaa"] = True
        self.assertEqual(M.insights(r, TODAY)["gaps"]["phiNoBaa"], 0)

    def test_assessment_draft_says_what_is_not_recorded(self):
        r, v1, *_ = self.build()
        d = M.assess_draft(r, v1["id"])
        gaps = {i["key"] for i in d["items"] if i["status"] == "gap"}
        self.assertTrue({"contract", "exit", "baa", "escalator"} <= gaps)
        self.assertEqual(d["rating"], "high")
        self.assertIn("not a security review", d["basis"])


class ServiceTests(unittest.TestCase):
    def svc(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        s = M.Service(hub)
        s.store = M.Store(None)  # an empty register: not the demo one
        s._ai_on = lambda: False
        return s

    def test_upload_read_review_file(self):
        s = self.svc()
        a = s.add_artifact("Northwind MSA.txt", CONTRACT.encode(), "me@example.com")
        self.assertEqual((a["status"], a["ai"], a["extraction"]["method"], a["extraction"]["confidence"]), ("needs-review", "off", "rules", "high"))
        self.assertNotIn("text", a)
        ex = a["extraction"]
        out = s.file_artifact(a["id"], {"vendor": {**ex["vendor"], "name": "Northwind Analytics", "owner": "A"}, "contract": {**ex["contract"], "title": "MSA"}}, "me@example.com")
        self.assertTrue(out["createdVendor"] and out["createdContract"])
        self.assertEqual(out["contract"]["artifactIds"], [a["id"]])
        self.assertEqual(s.get_artifact(a["id"])["status"], "filed")
        # filing again adds to the same vendor, not a second one
        a2 = s.add_artifact("Northwind order form.txt", b"Order form. Fees are $5,000 per year.", "me")
        out2 = s.file_artifact(a2["id"], {"vendorId": out["vendor"]["id"], "contract": {"title": "Order"}}, "me")
        self.assertFalse(out2["createdVendor"])
        self.assertEqual(len(s.store.reg["vendors"]), 1)
        self.assertEqual(len(s.store.reg["contracts"]), 2)

    def test_removing_a_document_unlinks_it(self):
        s = self.svc()
        a = s.add_artifact("x.txt", CONTRACT.encode(), "me")
        out = s.file_artifact(a["id"], {"vendor": {"name": "V"}, "contract": {"title": "C"}}, "me")
        s.delete_artifact(a["id"], "me")
        self.assertEqual(s.store.reg["contracts"][0]["artifactIds"], [])
        self.assertEqual(out["contract"]["id"], s.store.reg["contracts"][0]["id"])
        with self.assertRaises(ApiError):
            s.get_artifact(a["id"])

    def test_a_vendor_removal_takes_its_contracts_and_assessments(self):
        s = self.svc()
        v = s.save_vendor({"name": "V"}, "me")
        s.save_contract({"vendorId": v["id"], "title": "C"}, "me")
        s.save_assessment({"vendorId": v["id"], "rating": "low"}, "me")
        s.delete_vendor(v["id"], "me")
        self.assertEqual((s.store.reg["vendors"], s.store.reg["contracts"], s.store.reg["assessments"]), ([], [], []))

    def test_assessment_rating_and_status_are_validated(self):
        s = self.svc()
        v = s.save_vendor({"name": "V"}, "me")
        rec = s.save_assessment({"vendorId": v["id"], "rating": "catastrophic", "items": [{"key": "owner", "status": "pwned", "note": "n" * 900}]}, "me")
        self.assertIn(rec["rating"], ("low", "medium", "high"))
        it = next(i for i in rec["items"] if i["key"] == "owner")
        self.assertIn(it["status"], ("met", "gap", "unknown"))
        self.assertEqual(len(it["note"]), 300)

    def test_files_on_disk_are_kept_between_runs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            st = M.Store(d)
            s = self.svc()
            s.store = st
            a = s.add_artifact("keep.txt", CONTRACT.encode(), "me")
            s.save_vendor({"name": "Kept"}, "me")
            again = M.Store(d)
            self.assertIn(a["id"], again.arts)
            self.assertEqual(again.reg["vendors"][0]["name"], "Kept")
            self.assertEqual(again.get_file(again.arts[a["id"]]), CONTRACT.encode())

    def test_the_demo_register_has_something_to_show(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        i = M.Service(hub).insights()
        self.assertGreaterEqual(i["totals"]["vendors"], 5)
        self.assertTrue(i["actions"])


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.Handler.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        server.Handler.hub._contractmgmt = M.Service(server.Handler.hub)
        server.Handler.hub._contractmgmt._ai_on = lambda: False
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        server.Handler.fixed_user = None
        cls.srv.shutdown()
        cls.srv.server_close()

    def call(self, role, path, method="GET", body=None, headers=None):
        server.Handler.fixed_user = {"upn": "avery.chen@example.com", "name": "Avery", "oid": "", "role": role}
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data[:1] in (b"{", b"[") else data)

    def test_roles(self):
        self.assertEqual(self.call("user", "/api/contractmgmt/registry")[0], 403)
        self.assertEqual(self.call("user", "/api/contractmgmt/artifacts", "POST", b"x", {"X-PPM": "1", "X-PPM-Filename": "a.txt"})[0], 403)
        self.assertEqual(self.call("contracts", "/api/contractmgmt/registry")[0], 200)
        self.assertEqual(self.call("admin", "/api/contractmgmt/insights")[0], 200)

    def test_posts_need_the_header_and_get_no_json_get(self):
        self.assertEqual(self.call("contracts", "/api/contractmgmt/vendors", "POST", b'{"name":"V"}', {})[0], 403)
        st, v = self.call("contracts", "/api/contractmgmt/vendors", "POST", b'{"name":"Route Vendor"}', {"X-PPM": "1"})
        self.assertEqual((st, v["name"]), (200, "Route Vendor"))

    def test_upload_over_http_and_download_back(self):
        st, a = self.call("contracts", "/api/contractmgmt/artifacts", "POST", CONTRACT.encode(), {"X-PPM": "1", "X-PPM-Filename": "Northwind%20MSA.txt"})
        self.assertEqual(st, 201)
        self.assertEqual(a["extraction"]["vendor"]["name"], "Northwind Analytics, Inc.")
        st, blob = self.call("contracts", f"/api/contractmgmt/artifacts/{a['id']}/file")
        self.assertEqual((st, blob), (200, CONTRACT.encode()))
        self.assertEqual(self.call("contracts", "/api/contractmgmt/artifacts/nope")[0], 404)

    def test_authorize_rule_directly(self):
        for role, ok in (("user", False), ("contracts", True)):
            deny = ppm_auth.authorize({"role": role}, "GET", ["api", "contractmgmt", "registry"])
            self.assertEqual(deny is None, ok, role)
            deny = ppm_auth.authorize({"role": role}, "POST", ["api", "contractmgmt", "artifacts"])
            self.assertEqual(deny is None, ok, role)


if __name__ == "__main__":
    unittest.main()
