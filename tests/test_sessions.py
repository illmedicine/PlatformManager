import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import ppm_auth  # noqa: E402

T, C = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


def make(d, **kw):
    cfg = {"tenant": {"tenantId": T, "clientId": C}, "sso": {"enabled": True, "publicUrl": "http://localhost:8780", "mode": "windows", **kw}}
    return ppm_auth.Sso(ppm_auth.Settings(cfg, lambda k: "s" * 30), d)


USER = {"upn": "avery.chen@example.com", "name": "Avery", "oid": "", "role": "admin"}


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def cookie(self, s, sid):
        return f"{s.cookie}={sid}"

    def test_a_restart_does_not_sign_people_out(self):
        a = make(self.tmp.name)
        sid = a._new_session(dict(USER))
        b = make(self.tmp.name)  # the service restarted
        self.assertEqual(b.session_user(self.cookie(b, sid))["upn"], USER["upn"])

    def test_the_file_is_encrypted_and_ending_a_session_removes_it(self):
        a = make(self.tmp.name)
        sid = a._new_session(dict(USER))
        raw = open(os.path.join(self.tmp.name, "sessions.dat"), "rb").read()
        self.assertTrue(raw.startswith(a.SESSION_MAGIC))
        self.assertNotIn(sid.encode(), raw)
        a.end_session(sid)
        self.assertIsNone(make(self.tmp.name).session_user(self.cookie(a, sid)))

    def test_expired_and_unreadable_sessions_are_not_restored(self):
        a = make(self.tmp.name, idleMinutes=1)
        sid = a._new_session(dict(USER))
        a._sessions[sid]["seen"] = time.time() - 3600
        a._persist(force=True)
        self.assertIsNone(make(self.tmp.name, idleMinutes=1).session_user(self.cookie(a, sid)))
        with open(os.path.join(self.tmp.name, "sessions.dat"), "wb") as f:
            f.write(a.SESSION_MAGIC + b"not encrypted data")
        self.assertEqual(make(self.tmp.name)._sessions, {})
        with open(os.path.join(self.tmp.name, "sessions.dat"), "wb") as f:
            f.write(b"garbage")
        self.assertEqual(make(self.tmp.name)._sessions, {})


if __name__ == "__main__":
    unittest.main()
