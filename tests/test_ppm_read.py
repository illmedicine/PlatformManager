"""The read-only probe used for triage in VS Code chat: GET only, an allowlist of Microsoft hosts, next-page links held to the same list."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import ppm_read as R  # noqa: E402


class FakeAuth:
    def token(self, scope):
        return "t:" + scope


class ReadTests(unittest.TestCase):
    def test_only_https_microsoft_admin_hosts_are_reachable(self):
        self.assertTrue(R.scope_for("https://graph.microsoft.com/v1.0/users").startswith("https://graph.microsoft.com"))
        self.assertIn("powerplatform.com", R.scope_for("https://api.powerplatform.com/licensing/tenantCapacity"))
        for bad in ("http://graph.microsoft.com/v1.0/users", "https://evil.example/v1.0/users", "https://graph.microsoft.com.evil.example/x", "ftp://graph.microsoft.com/x"):
            with self.assertRaises(ValueError):
                R.scope_for(bad)

    def test_pages_are_merged_and_only_the_requested_number_is_read(self):
        calls = []

        def fake_http(method, url, tok, **kw):
            calls.append((method, url))
            nxt = "https://graph.microsoft.com/p2" if url.endswith("/p1") else "https://graph.microsoft.com/p3"
            return 200, json.dumps({"value": [url[-2:]], "@odata.nextLink": nxt}).encode(), {}
        with mock.patch.object(R, "http", fake_http):
            out = R.read(FakeAuth(), "https://graph.microsoft.com/p1", pages=2)
        self.assertEqual((out["value"], out.get("morePagesAvailable"), [c[0] for c in calls]), (["p1", "p2"], True, ["GET", "GET"]))

    def test_a_next_link_to_another_host_is_refused(self):
        def fake_http(method, url, tok, **kw):
            return 200, json.dumps({"value": [1], "@odata.nextLink": "https://evil.example/steal"}).encode(), {}
        with mock.patch.object(R, "http", fake_http), self.assertRaises(ValueError):
            R.read(FakeAuth(), "https://graph.microsoft.com/p1", pages=3)

    def test_text_is_returned_as_is(self):
        with mock.patch.object(R, "http", lambda *a, **k: (200, b"170", {})):
            self.assertEqual(R.read(FakeAuth(), "https://graph.microsoft.com/v1.0/groups/x/members/$count", text=True), "170")


if __name__ == "__main__":
    unittest.main()
