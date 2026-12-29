"""ServiceNow as a read-only source (ppm_snow): the account, the requests it makes, what it keeps, and what is offered to the contract register."""
import base64
import json
import os
import sys
import unittest
import urllib.parse
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_contractmgmt as M  # noqa: E402
import ppm_snow as S  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from ppm_hub import Hub  # noqa: E402

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)
CFG = {"servicenow": {"instance": "https://example.service-now.com", "days": 90}}
ENV = {"PPM_SNOW_USER": "avery.chen", "PPM_SNOW_PASSWORD": "s3cret-pw"}.get


def f(v, d=None):
    return {"value": v, "display_value": d if d is not None else v}


class FakeSnow:
    """A stand-in Table API. Records every request. `deny` lists tables that answer 403, `missing` tables that answer 400."""

    def __init__(self, deny=(), missing=()):
        self.calls, self.deny, self.missing = [], set(deny), set(missing)

    def __call__(self, url, headers):
        sp = urllib.parse.urlsplit(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(sp.query).items()}
        table = sp.path.rsplit("/", 1)[-1]
        self.calls.append({"url": url, "table": table, "q": q, "headers": headers})
        if table in self.deny:
            raise ApiError(403, "HTTP 403: User Not Authorized")
        if table in self.missing:
            raise ApiError(400, "HTTP 400: Invalid table")
        rows = {
            "sys_user": [{"sys_id": f("u1"), "name": f("Avery Chen"), "department": f("IT"), "title": f("Analyst")}],
            "sys_user_grmember": [{"group": f("g1", "Power Platform Support")}, {"group": f("g2", "Collaboration Support")}],
            "incident": [
                {"number": f("INC1"), "state": f("2", "In Progress"), "priority": f("2", "2 - High"), "opened_at": f("2026-11-10 10:00:00"), "resolved_at": f(""), "closed_at": f(""), "category": f("software", "Software"),
                 "assignment_group": f("g1", "Power Platform Support"), "business_service": f("s1", "Power Platform"), "cmdb_ci": f(""), "short_description": f("Power Automate flow stopped for J. Smith SSN 123-45-6789")},
                {"number": f("INC2"), "state": f("6", "Resolved"), "priority": f("3", "3 - Moderate"), "opened_at": f("2026-11-01 08:00:00"), "resolved_at": f("2026-11-03 08:00:00"), "closed_at": f(""), "category": f("access", "Access"),
                 "assignment_group": f("g2", "Collaboration Support"), "business_service": f("s2", "Teams"), "cmdb_ci": f(""), "short_description": f("Need a Power BI licence")},
                {"number": f("INC3"), "state": f("6", "Resolved"), "priority": f("3", "3 - Moderate"), "opened_at": f("2026-10-01 08:00:00"), "resolved_at": f("2026-10-02 20:00:00"), "closed_at": f(""), "category": f("access", "Access"),
                 "assignment_group": f("g2", "Collaboration Support"), "business_service": f("s2", "Teams"), "cmdb_ci": f(""), "short_description": f("Copilot missing in Teams")}],
            "ast_contract": [{"sys_id": f("c1"), "number": f("CNTR1"), "short_description": f("Backup service"), "vendor": f("v1", "Tailspin Backup"), "starts": f("2025-01-01"), "ends": f("2027-12-31"), "state": f("active", "Active"), "payment_amount": f("210000")}],
            "core_company": [{"sys_id": "v1", "name": "Tailspin Backup", "website": "https://tailspin.example"}, {"sys_id": "v2", "name": "Litware", "website": ""}],
        }.get(table, [])
        off, lim = int(q.get("sysparm_offset", 0)), int(q.get("sysparm_limit", 10))
        return 200, json.dumps({"result": rows[off:off + lim]}).encode(), {"X-Total-Count": str(len(rows))}


class Ctx:
    cfg = CFG


class SettingsTests(unittest.TestCase):
    def test_instance_must_be_a_servicenow_https_address(self):
        for bad in ("", "http://x.service-now.com", "https://evil.example.com", "https://x.service-now.com.evil.com", "service-now.com"):
            with self.assertRaises(ApiError, msg=bad):
                S.settings({"servicenow": {"instance": bad}}, ENV)
        self.assertEqual(S.settings(CFG, ENV)[0], "https://example.service-now.com")

    def test_without_a_saved_account_the_message_says_what_to_run(self):
        with self.assertRaises(ApiError) as e:
            S.settings(CFG, {}.get)
        self.assertIn("Save-ServiceNowCredential.ps1", str(e.exception))

    def test_a_user_name_cannot_inject_into_a_query(self):
        with self.assertRaises(ApiError):
            S.settings(CFG, {"PPM_SNOW_USER": "a^ORactive=true", "PPM_SNOW_PASSWORD": "x"}.get)


class ClientTests(unittest.TestCase):
    def test_requests_are_gets_with_basic_auth_and_a_checked_table_name(self):
        fake = FakeSnow()
        c = S.Client("https://example.service-now.com", "avery.chen", "pw", fake)
        c.get("incident", "active=true", "number", 5)
        call = fake.calls[0]
        self.assertTrue(call["url"].startswith("https://example.service-now.com/api/now/table/incident?"))
        self.assertEqual(call["headers"]["Authorization"], "Basic " + base64.b64encode(b"avery.chen:pw").decode())
        self.assertEqual((call["q"]["sysparm_query"], call["q"]["sysparm_limit"], call["q"]["sysparm_exclude_reference_link"]), ("active=true", "5", "true"))
        for bad in ("incident/../sys_user", "a b", "x;y", ""):
            with self.assertRaises(ApiError):
                c.get(bad)

    def test_paging_stops_at_the_cap(self):
        fake = FakeSnow()
        rows = S.Client("https://example.service-now.com", "u", "p", fake).pages("incident", cap=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(fake.calls[0]["q"]["sysparm_limit"], "2")


class AnalyticsTests(unittest.TestCase):
    def test_summary_numbers(self):
        rows = [{"number": "A", "state": "In progress", "priority": "2 - High", "opened": "2026-11-10 10:00:00", "resolved": "", "category": "Software", "group": "G", "service": "Teams"},
                {"number": "B", "state": "Resolved", "priority": "3 - Moderate", "opened": "2026-11-01 08:00:00", "resolved": "2026-11-03 08:00:00", "category": "Access", "group": "G", "service": "Teams"},
                {"number": "C", "state": "Resolved", "priority": "3 - Moderate", "opened": "2026-10-01 08:00:00", "resolved": "2026-10-02 20:00:00", "category": "Access", "group": "G", "service": ""}]
        s = S.summarize(rows, NOW, 90, {"A": "Power Automate flow", "B": "Need Power BI licence", "C": "x"})
        self.assertEqual((s["open"], s["openedRecent"], s["resolvedRecent"]), (1, 3, 2))
        self.assertEqual(s["medianDaysToResolve"], 1.8)  # (2.0 and 1.5 days)
        self.assertEqual(s["oldestOpenDays"], 12)
        self.assertEqual({t["name"] for t in s["topics"]}, {"Power Automate", "Power BI", "Licence request"})
        self.assertEqual(s["byCategory"][0], {"name": "Access", "count": 2})
        self.assertTrue(all(set(w) == {"week", "opened", "resolved"} for w in s["weekly"]))

    def test_register_candidates(self):
        out = S.register_candidates([{"sys_id": "c1", "number": "CNTR1", "short_description": "Backup", "vendor": "Tailspin", "starts": "2025-01-01", "ends": "not a date", "state": "Expired", "payment_amount": "$1,200.50"}],
                                    [{"sys_id": "v1", "name": "Tailspin"}, {"sys_id": "v2", "name": ""}])
        c = out["contracts"][0]["contract"]
        self.assertEqual((c["effectiveDate"], c["annualValue"], c["status"]), ("2025-01-01", 1200.5, "Terminated"))
        self.assertNotIn("endDate", c)
        self.assertEqual([v["name"] for v in out["vendors"]], ["Tailspin"])


class CollectTests(unittest.TestCase):
    def run_collect(self, **kw):
        fake = FakeSnow(**kw)
        return S.collect(Ctx(), fake, NOW, ENV), fake

    def test_a_full_read(self):
        out, fake = self.run_collect()
        self.assertEqual(out["groups"], ["Power Platform Support", "Collaboration Support"])
        self.assertEqual(out["tickets"]["incident"]["open"], 1)
        self.assertEqual(out["tickets"]["incident"]["rowsRead"], 3)
        self.assertEqual(out["candidates"]["contracts"][0]["vendor"], "Tailspin Backup")
        self.assertEqual([v["name"] for v in out["candidates"]["vendors"]], ["Tailspin Backup", "Litware"])
        self.assertEqual(out["counts"]["groups"], 2)
        q = next(c for c in fake.calls if c["table"] == "incident" and "sysparm_query" in c["q"])["q"]["sysparm_query"]
        self.assertTrue(q.startswith("assignment_groupINg1,g2^active=true^ORsys_created_on>=2026-08-24"))

    def test_nothing_but_gets_and_no_ticket_text_or_password_is_kept(self):
        out, fake = self.run_collect()
        blob = json.dumps(out)
        for secret in ("SSN 123-45-6789", "J. Smith", "stopped for", "s3cret-pw", "Need a Power BI licence"):
            self.assertNotIn(secret, blob, secret)
        self.assertTrue(all("/api/now/table/" in c["url"] for c in fake.calls))

    def test_tables_the_account_cannot_read_are_reported_not_worked_around(self):
        out, fake = self.run_collect(deny=("ast_contract", "problem"), missing=("alm_license",))
        states = {t["table"]: t["state"] for t in out["tables"]}
        self.assertEqual((states["ast_contract"], states["problem"], states["alm_license"], states["incident"]), ("no access", "no access", "not available", "readable"))
        self.assertEqual(out["candidates"]["contracts"], [])
        self.assertFalse(any(c["table"] == "ast_contract" and c["q"].get("sysparm_limit") != "1" for c in fake.calls))  # after the probe said no, it was not asked again

    def test_nothing_readable_is_an_error(self):
        with self.assertRaises(ApiError):
            self.run_collect(deny=tuple(t for t, _ in S.PROBE))


class RegisterImportTests(unittest.TestCase):
    def test_servicenow_rows_are_offered_then_added_once(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        s = M.Service(hub)
        s.store = M.Store(None)
        cand = s.snow_candidates()
        self.assertTrue(cand["connected"])
        self.assertEqual(len(cand["contracts"]), 2)
        ids = [c["snowId"] for c in cand["contracts"]]
        added = s.snow_import({"contracts": ids, "vendors": [v["snowId"] for v in cand["vendors"]]}, "me")
        self.assertEqual(added["contracts"], 2)
        names = {v["name"] for v in s.store.reg["vendors"]}
        self.assertEqual(names, {"Tailspin Backup", "Litware"})
        self.assertTrue(all(c["source"] == "servicenow" and c["snowId"] for c in s.store.reg["contracts"]))
        again = s.snow_import({"contracts": ids}, "me")
        self.assertEqual(again, {"vendors": 0, "contracts": 0})
        self.assertTrue(all(c["inRegister"] for c in s.snow_candidates()["contracts"]))


if __name__ == "__main__":
    unittest.main()
