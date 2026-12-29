"""Who has signed in: the per-person summary and the address-to-person map (ppm_auth.Sso.people_summary, people_by_ip)."""
import collections
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402


def sso(rows, sessions=()):
    s = ppm_auth.Sso.__new__(ppm_auth.Sso)
    s.audit_path, s._signin_cache = None, None
    s._recent = collections.deque(rows)
    s.active_sessions = lambda: list(sessions)
    return s


ROWS = [  # newest first, as the audit keeps them
    {"time": "2026-11-25T14:36:20Z", "event": "signin", "upn": "tomas.perez@example.com", "role": "admin", "ip": "10.1.1.2", "name": "Tomas Perez", "pc": "aa-jp99wk4"},
    {"time": "2026-11-25T13:51:58Z", "event": "signin", "upn": "Aaron.Soto@example.com", "role": "contracts", "ip": "10.1.1.1", "name": "AARON SOTO", "pc": "AA-JHXHQW3"},
    {"time": "2026-11-25T13:00:00Z", "event": "signin", "upn": "aaron.soto@example.com", "role": "contracts", "ip": "10.1.1.1", "name": "AARON SOTO", "pc": ""},
    {"time": "2026-11-25T12:00:00Z", "event": "denied", "upn": "", "ip": "10.9.9.9"},
    {"time": "2026-11-25T11:00:00Z", "event": "signout", "upn": "aaron.soto@example.com", "ip": "10.1.1.1"},
]


class PeopleTests(unittest.TestCase):
    def test_one_row_per_person_newest_first(self):
        rows = sso(ROWS, [{"upn": "tomas.perez@example.com"}, {"upn": "tomas.perez@example.com"}]).people_summary()
        self.assertEqual([r["upn"] for r in rows], ["tomas.perez@example.com", "aaron.soto@example.com"])
        aaron = rows[1]
        self.assertEqual((aaron["name"], aaron["role"], aaron["count"], aaron["first"], aaron["last"], aaron["now"]), ("AARON SOTO", "contracts", 2, "2026-11-25T13:00:00Z", "2026-11-25T13:51:58Z", 0))
        self.assertEqual(aaron["pcs"], ["AA-JHXHQW3"])
        self.assertEqual(rows[0]["now"], 2)  # two open sessions, one person

    def test_refusals_and_sign_outs_are_not_people(self):
        self.assertEqual({r["upn"] for r in sso(ROWS).people_summary()}, {"tomas.perez@example.com", "aaron.soto@example.com"})

    def test_an_address_names_who_signed_in_from_it(self):
        m = sso(ROWS).people_by_ip()
        self.assertEqual(m, {"10.1.1.2": ["Tomas Perez"], "10.1.1.1": ["AARON SOTO"]})

    def test_nobody_yet(self):
        self.assertEqual(sso([]).people_summary(), [])


if __name__ == "__main__":
    unittest.main()
