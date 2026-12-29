import base64
import http.client
import ipaddress
import json
import os
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import server  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

TENANT, CLIENT = "11111111-2222-3333-4444-555555555555", "66666666-7777-8888-9999-000000000000"


def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return enc({"alg": "none"}) + "." + enc(claims) + "."


def id_token(upn="pat.lee@example.com", **over):
    return jwt({"aud": CLIENT, "tid": TENANT, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "exp": time.time() + 3600, "preferred_username": upn, "name": "Pat Lee",
                "oid": "aaaaaaaa-0000-0000-0000-000000000001", **over})


class Microsoft:
    """Stands in for Microsoft's device-code endpoints: pending until told to finish."""

    def __init__(self):
        self.state, self.token, self.calls = "pending", None, []

    def __call__(self, path, form):
        self.calls.append((path, dict(form)))
        if path == "devicecode":
            return {"device_code": "DEVICE-SECRET", "user_code": "ABCD1234", "verification_uri": "https://login.microsoft.com/device", "expires_in": 900, "interval": 5}
        if self.state == "pending":
            raise ApiError(400, "authorization_pending: the user has not finished")
        if self.state == "declined":
            raise ApiError(400, "authorization_declined: the user declined")
        return {"id_token": self.token or id_token()}


def sso_for(ms, tmp=None, **roles):
    cfg = {"tenant": {"tenantId": TENANT, "clientId": CLIENT}, "sso": {"enabled": True, "publicUrl": "http://localhost:8780", "microsoftCode": True, "defaultRole": "user", **roles}}
    return ppm_auth.Sso(ppm_auth.Settings(cfg, lambda k: "s" * 30), tmp, code_post=ms)


def unlock(s, ticket):
    s._codes[ticket]["last"] = 0.0  # let the next poll through without waiting the interval


class CodeSignInTests(unittest.TestCase):
    def test_it_is_off_unless_switched_on_and_configured(self):
        cfg = {"tenant": {"tenantId": TENANT, "clientId": CLIENT}, "sso": {"enabled": True, "publicUrl": "http://localhost:8780"}}
        off = ppm_auth.Sso(ppm_auth.Settings(cfg, lambda k: "s" * 30), None)
        self.assertFalse(off.code_enabled)
        with self.assertRaises(ppm_auth.AuthError):
            off.start_code("1.1.1.1")
        cfg["sso"]["microsoftCode"] = True
        self.assertFalse(ppm_auth.Sso(ppm_auth.Settings(cfg, lambda k: ""), None).code_enabled)  # no client secret
        self.assertTrue(ppm_auth.Sso(ppm_auth.Settings(cfg, lambda k: "s" * 30), None).code_enabled)

    def test_start_hands_out_the_code_but_keeps_the_device_code_on_the_server(self):
        ms = Microsoft()
        s = sso_for(ms)
        ticket, info = s.start_code("10.0.0.5")
        self.assertEqual((info["userCode"], info["verificationUri"], info["interval"]), ("ABCD1234", "https://login.microsoft.com/device", 5))
        self.assertNotIn("DEVICE-SECRET", json.dumps(info) + ticket)
        self.assertEqual(ms.calls[0][1]["scope"], "openid profile")

    def test_polling_waits_then_signs_in_with_the_role_the_person_has(self):
        ms = Microsoft()
        s = sso_for(ms, roles={"contracts": {"users": ["pat.lee@example.com"]}})
        ticket, _ = s.start_code("10.0.0.5")
        self.assertIsNone(s.poll_code(ticket, "10.0.0.5"))  # pending
        self.assertIsNone(s.poll_code(ticket, "10.0.0.5"))  # too soon: Microsoft is not asked again
        self.assertEqual(sum(1 for c in ms.calls if c[0] == "token"), 1)
        ms.state = "done"
        unlock(s, ticket)
        sid, user = s.poll_code(ticket, "10.0.0.5")
        self.assertEqual((user["upn"], user["role"]), ("pat.lee@example.com", "contracts"))
        self.assertIn("Microsoft sign-in (code)", user["how"])
        self.assertEqual(s.session_user(f"{s.cookie}={sid}")["role"], "contracts")
        self.assertEqual(s.recent()[0]["event"], "signin")
        self.assertEqual(ms.calls[-1][1]["client_secret"], "s" * 30)  # redeemed server-side, with the app's secret
        with self.assertRaises(ppm_auth.AuthError):  # a ticket works once
            s.poll_code(ticket, "10.0.0.5")

    def test_a_declined_or_blocked_sign_in_is_refused_and_audited(self):
        ms = Microsoft()
        s = sso_for(ms)
        ticket, _ = s.start_code("10.0.0.5")
        ms.state = "declined"
        unlock(s, ticket)
        with self.assertRaises(ppm_auth.AuthError) as e:
            s.poll_code(ticket, "10.0.0.5")
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(s.recent()[0]["event"], "denied")

    def test_a_token_for_another_app_tenant_or_with_no_name_is_refused(self):
        for bad in ({"aud": "someone-else"}, {"tid": "99999999-0000-0000-0000-000000000000"}, {"iss": "https://evil.example.com/v2.0"}, {"exp": time.time() - 4000},
                    {"preferred_username": "", "upn": "", "email": ""}):
            ms = Microsoft()
            s = sso_for(ms)
            ticket, _ = s.start_code("10.0.0.5")
            ms.state, ms.token = "done", id_token(**bad)
            unlock(s, ticket)
            with self.assertRaises(ppm_auth.AuthError, msg=str(bad)):
                s.poll_code(ticket, "10.0.0.5")
            self.assertEqual(s.active_sessions(), [])

    def test_nobody_without_a_role_gets_in_when_there_is_no_default(self):
        ms = Microsoft()
        s = sso_for(ms, defaultRole=None)
        ticket, _ = s.start_code("10.0.0.5")
        ms.state = "done"
        unlock(s, ticket)
        with self.assertRaises(ppm_auth.AuthError) as e:
            s.poll_code(ticket, "10.0.0.5")
        self.assertIn("pat.lee@example.com", str(e.exception))

    def test_an_expired_or_unknown_ticket_and_an_unreachable_microsoft_are_reported(self):
        ms = Microsoft()
        s = sso_for(ms)
        for bad in ("", "nope", None):
            with self.assertRaises(ppm_auth.AuthError) as e:
                s.poll_code(bad, "10.0.0.5")
            self.assertEqual(e.exception.status, 410)
        ticket, _ = s.start_code("10.0.0.5")
        s._codes[ticket]["expires"] = time.time() - 1
        with self.assertRaises(ppm_auth.AuthError):
            s.poll_code(ticket, "10.0.0.5")

        def down(path, form):
            raise ApiError(0, "network error")
        s2 = sso_for(down)
        with self.assertRaises(ppm_auth.AuthError) as e:
            s2.start_code("10.0.0.5")
        self.assertEqual(e.exception.status, 502)

    def test_a_separate_sign_in_app_is_a_public_client_with_no_secret(self):
        code_client = "12345678-1234-1234-1234-123456789012"
        cfg = {"tenant": {"tenantId": TENANT, "clientId": CLIENT}, "sso": {"enabled": True, "publicUrl": "http://localhost:8780", "microsoftCode": True, "codeClientId": code_client, "defaultRole": "user"}}
        ms = Microsoft()
        s = ppm_auth.Sso(ppm_auth.Settings(cfg, lambda k: ""), None, code_post=ms)  # no client secret is set at all
        self.assertTrue(s.code_enabled)
        ticket, _ = s.start_code("10.0.0.5")
        self.assertEqual(ms.calls[0][1]["client_id"], code_client)
        ms.state, ms.token = "done", id_token(aud=code_client)
        unlock(s, ticket)
        sid, user = s.poll_code(ticket, "10.0.0.5")
        self.assertEqual(user["upn"], "pat.lee@example.com")
        self.assertEqual(ms.calls[-1][1]["client_id"], code_client)
        self.assertNotIn("client_secret", ms.calls[-1][1])
        ticket, _ = s.start_code("10.0.0.5")  # a token for the main app is not accepted here
        ms.token = id_token()
        unlock(s, ticket)
        with self.assertRaises(ppm_auth.AuthError):
            s.poll_code(ticket, "10.0.0.5")

    def test_one_address_cannot_open_unlimited_codes(self):
        s = sso_for(Microsoft())
        for _ in range(10):
            s.start_code("10.0.0.9")
        with self.assertRaises(ppm_auth.AuthError) as e:
            s.start_code("10.0.0.9")
        self.assertEqual(e.exception.status, 429)
        s.start_code("10.0.0.10")  # another address is unaffected


class CodeRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ms = Microsoft()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.sso = sso_for(cls.ms, cls.tmp.name)
        server.Handler.hub = Hub({}, cls.tmp.name, demo=True)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        server.Handler.sso = cls.sso
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        server.Handler.sso = None
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def req(self, path, method="GET", cookie=None, ppm=False):
        headers = {"Cookie": cookie} if cookie else {}
        if ppm:
            headers["X-PPM"] = "1"
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request(method, path, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data, r

    def test_the_page_and_its_script_open_without_signing_in(self):
        st, body, _ = self.req("/auth/code")
        self.assertEqual(st, 200)
        self.assertIn(b"/assets/js/devicelogin.js", body)
        self.assertNotIn(b"<script>", body)  # no inline script: the content security policy forbids it
        self.assertEqual(self.req("/assets/js/devicelogin.js")[0], 200)
        self.assertEqual(self.req("/api/me")[0], 401)

    def test_the_whole_round_trip_ends_with_a_session_cookie_bound_to_the_browser(self):
        self.assertEqual(self.req("/auth/code/start", "POST")[0], 403)  # needs the request header
        st, body, r = self.req("/auth/code/start", "POST", ppm=True)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["userCode"], "ABCD1234")
        ticket = next(c for c in r.msg.get_all("Set-Cookie") if c.startswith("ppm_code=")).split(";")[0]
        self.assertIn("HttpOnly", next(c for c in r.msg.get_all("Set-Cookie") if c.startswith("ppm_code=")))
        self.assertEqual(self.req("/auth/code/poll", "POST", ppm=True)[0], 410)  # another browser has no ticket
        st, body, _ = self.req("/auth/code/poll", "POST", cookie=ticket, ppm=True)
        self.assertEqual((st, json.loads(body)["state"]), (200, "pending"))
        self.ms.state = "done"
        unlock(self.sso, ticket.split("=", 1)[1])
        st, body, r = self.req("/auth/code/poll", "POST", cookie=ticket, ppm=True)
        self.assertEqual((st, json.loads(body)["state"]), (200, "done"))
        session = next(c for c in r.msg.get_all("Set-Cookie") if c.startswith("ppm_session=") and "Max-Age=0" not in c).split(";")[0]
        st, body, _ = self.req("/api/me", cookie=session)
        self.assertEqual((st, json.loads(body)["upn"]), (200, "pat.lee@example.com"))

    def test_the_refusal_text_points_at_the_code_sign_in(self):
        hint = server.Handler._code_hint.__get__(type("H", (), {"sso": self.sso, "headers": {"Host": "server:8780"}})())
        self.assertIn("http://server:8780/auth/code", hint())


if __name__ == "__main__":
    unittest.main()
