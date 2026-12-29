import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_setup as S  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

TID = "11111111-2222-3333-4444-555555555555"
CID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


class Sources(unittest.TestCase):
    def test_every_source_says_what_it_reads_who_can_grant_it_and_how_to_check(self):
        for s in S.SOURCES:
            self.assertTrue(s["reads"] and s["verify"], s["id"])
            self.assertTrue(s["global"], s["id"])
            self.assertIn("can", s["limited"])
            self.assertIn("ask", s["limited"])

    def test_every_collector_module_has_a_source(self):
        mods = {s["module"] for s in S.SOURCES if s["module"]}
        self.assertTrue({"licensing", "platform", "powerbi", "purview", "costmgmt"} <= mods)


class Requests(unittest.TestCase):
    def test_a_request_lists_permissions_and_fills_in_the_ids(self):
        t = S.request_pack({"sources": ["powerbi", "purview"], "clientId": CID, "tenantId": TID, "contact": "Alex, IT"})
        self.assertIn("Tenant.Read.All", t)
        self.assertIn("ActivityFeed.Read", t)
        self.assertIn(CID, t)
        self.assertIn("Alex, IT", t)
        self.assertNotIn("Licences, people and groups", t)

    def test_an_unfilled_id_stays_a_visible_placeholder(self):
        self.assertIn("<client-id>", S.request_pack({"sources": ["platform"]}))

    def test_a_malformed_id_is_refused(self):
        with self.assertRaises(ApiError):
            S.request_pack({"clientId": "not-a-guid"})
        with self.assertRaises(ApiError):
            S.sso_request({"tenantId": "nope"})

    def test_the_request_never_asks_for_the_secret_by_email(self):
        self.assertIn("Do not send the client secret by email", S.request_pack({}))

    def test_ticket_fields_and_sso_request(self):
        f = S.ticket_fields({"appName": "Admin Hub", "contact": "Sam"})
        self.assertIn("Admin Hub", f["Short description"])
        self.assertEqual(f["Requested by"], "Sam")
        r = S.sso_request({"publicUrl": "https://pm.example.com/", "appName": "Admin Hub"})
        self.assertIn("https://pm.example.com/auth/callback", r)


class Config(unittest.TestCase):
    def test_a_config_carries_the_answers_and_no_secret(self):
        out = S.build_config({"tenantId": TID, "clientId": CID, "sso": "entra", "publicUrl": "https://pm.example.com", "admins": "a@example.com, b@example.com", "modules": ["licensing", "platform"]})
        cfg = json.loads(out["json"])
        self.assertEqual(cfg["tenant"]["tenantId"], TID)
        self.assertTrue(cfg["sso"]["enabled"])
        self.assertEqual(cfg["sso"]["roles"]["admin"]["users"], ["a@example.com", "b@example.com"])
        self.assertTrue(cfg["modules"]["licensing"]["enabled"])
        self.assertFalse(cfg["modules"]["purview"]["enabled"])
        self.assertNotIn("secret\":", out["json"].lower().replace("secretenv", ""))
        self.assertEqual(out["warnings"], [])

    def test_missing_ids_and_admins_are_warned_about(self):
        w = " ".join(S.build_config({"sso": "windows"})["warnings"])
        self.assertIn("tenant ID", w)
        self.assertIn("administrator", w)

    def test_entra_over_plain_http_is_warned_about(self):
        w = " ".join(S.build_config({"tenantId": TID, "clientId": CID, "sso": "entra", "publicUrl": "http://pm.example.com", "admins": "a@example.com"})["warnings"])
        self.assertIn("https", w)

    def test_a_hosted_site_needs_entra_sign_in(self):
        out = S.build_config({"tenantId": TID, "clientId": CID, "sso": "none", "hosted": True})
        self.assertTrue(any("hosted" in w.lower() for w in out["warnings"]))

    def test_no_sign_in_warns_and_keeps_sso_off(self):
        out = S.build_config({"tenantId": TID, "clientId": CID, "sso": "none"})
        self.assertFalse(out["config"]["sso"]["enabled"])
        self.assertTrue(any("anyone" in w.lower() for w in out["warnings"]))

    def test_a_bad_guid_or_secret_name_is_cleaned_or_refused(self):
        with self.assertRaises(ApiError):
            S.build_config({"tenantId": "x"})
        self.assertEqual(S.build_config({"tenantId": TID, "clientId": CID, "secretEnv": "MY SECRET; rm"})["secretEnv"], "MYSECRETrm")

    def test_an_unknown_module_is_ignored_with_a_note(self):
        out = S.build_config({"tenantId": TID, "clientId": CID, "modules": ["licensing", "bogus"]})
        self.assertTrue(any("bogus" in w for w in out["warnings"]))

    def test_delegated_auth_is_carried(self):
        self.assertEqual(S.build_config({"tenantId": TID, "clientId": CID, "auth": "delegated"})["config"]["tenant"]["auth"], "delegated")


class Guide(unittest.TestCase):
    def test_the_demo_guide_lists_each_source_with_its_state(self):
        g = S.guide(Hub({}, tempfile.mkdtemp(), demo=True))
        self.assertTrue(g["demo"])
        self.assertFalse(g["connected"])
        self.assertEqual([s["id"] for s in g["sources"]], [s["id"] for s in S.SOURCES])
        self.assertIn("entra", g["sso"])
        self.assertIn("windows", g["sso"])


if __name__ == "__main__":
    unittest.main()
