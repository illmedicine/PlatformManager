import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ppm_auth  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from test_roster import ADMIN, make_sso  # noqa: E402


def block(sso, ip, typed="CORP\\JW40", pc="PC-1"):
    for _ in range(ppm_auth.FAIL_LIMIT):
        sso.note_failure(ip, typed, pc)


class UnblockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sso = make_sso(self.tmp.name, defaultRole=None, roles={"admin": {"users": [ADMIN["upn"]]}})

    def test_the_list_names_who_was_refused_and_when_the_block_ends(self):
        self.sso.note_failure("10.9.9.9", "CORP\\OTHER", "PC-2")  # not blocked yet: not listed
        block(self.sso, "10.1.1.1")
        (b,) = self.sso.blocked_list()
        self.assertEqual((b["ip"], b["accounts"], b["pc"], b["attempts"]), ("10.1.1.1", ["CORP\\JW40"], "PC-1", ppm_auth.FAIL_LIMIT))
        self.assertTrue(b["until"].endswith("Z"))

    def test_an_administrator_unblocks_at_once_and_it_is_audited(self):
        block(self.sso, "10.1.1.1")
        self.assertTrue(self.sso.throttled("10.1.1.1"))
        self.sso.unblock({**ADMIN}, "10.1.1.1", "10.0.0.5")
        self.assertFalse(self.sso.throttled("10.1.1.1"))
        self.assertEqual(self.sso.blocked_list(), [])
        row = self.sso.recent()[0]
        self.assertEqual((row["event"], row["upn"], row["target"], row["ip"]), ("unblocked", ADMIN["upn"], "10.1.1.1", "10.0.0.5"))
        self.assertIn("JW40", row["detail"])
        with self.assertRaises(ApiError) as e:  # nothing left to unblock
            self.sso.unblock({**ADMIN}, "10.1.1.1", "10.0.0.5")
        self.assertEqual(e.exception.status, 404)

    def test_nobody_but_an_administrator_can_unblock_and_the_attempt_is_audited(self):
        block(self.sso, "10.1.1.1")
        for actor in ({"upn": "desk@example.com", "role": "contracts"}, {"upn": "x@example.com", "role": "user"}, {"upn": "", "role": "admin"}, None):
            with self.assertRaises(ApiError) as e:
                self.sso.unblock(actor, "10.1.1.1", "10.0.0.5")
            self.assertEqual(e.exception.status, 403)
        self.assertTrue(self.sso.throttled("10.1.1.1"))
        self.assertEqual(self.sso.recent()[0]["event"], "role-change-refused")


class UnblockApiTests(unittest.TestCase):
    def test_the_routes_need_an_administrator(self):
        with tempfile.TemporaryDirectory() as tmp:
            sso = make_sso(tmp, defaultRole="user", roles={"admin": {"users": [ADMIN["upn"]]}})
            block(sso, "10.1.1.1")
            user = {"upn": "plain@example.com", "role": "user"}
            self.assertIsNotNone(ppm_auth.authorize(user, "GET", ["api", "roster", "blocked"]))
            self.assertIsNotNone(ppm_auth.authorize(user, "POST", ["api", "roster", "unblock"], body={"ip": "10.1.1.1"}))
            self.assertIsNone(ppm_auth.authorize({**ADMIN}, "POST", ["api", "roster", "unblock"]))


if __name__ == "__main__":
    unittest.main()
