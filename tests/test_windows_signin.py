"""Windows sign-in end to end: a real NTLM handshake through SSPI between this process (as the browser) and the server, as the logged-on Windows user."""
import base64
import ctypes
import http.client
import ipaddress
import json
import os
import sys
import threading
import unittest
from ctypes import POINTER, byref, c_long, c_size_t, c_ulong, c_void_p, c_wchar_p

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_sspi  # noqa: E402
import server  # noqa: E402
from ppm_hub import Hub  # noqa: E402

WINDOWS = sys.platform == "win32"


class Client:
    """What a browser does for NTLM: type 1, then type 3 answering the server's challenge, as the signed-in Windows user."""

    def __init__(self):
        class Handle(ctypes.Structure):
            _fields_ = [("a", c_size_t), ("b", c_size_t)]

        class Buf(ctypes.Structure):
            _fields_ = [("cb", c_ulong), ("type", c_ulong), ("pv", c_void_p)]

        class Desc(ctypes.Structure):
            _fields_ = [("ver", c_ulong), ("n", c_ulong), ("p", POINTER(Buf))]

        class Stamp(ctypes.Structure):
            _fields_ = [("lo", c_ulong), ("hi", c_long)]

        self.H, self.B, self.D, self.T = Handle, Buf, Desc, Stamp
        self.lib = ctypes.WinDLL("secur32")
        for fn in ("AcquireCredentialsHandleW", "InitializeSecurityContextW", "FreeContextBuffer"):
            getattr(self.lib, fn).restype = c_long
        self.cred, self.ctx, self.started = Handle(), Handle(), False
        status = self.lib.AcquireCredentialsHandleW(None, c_wchar_p("NTLM"), 2, None, None, None, None, byref(self.cred), byref(Stamp()))
        assert status & 0xFFFFFFFF == 0, hex(status)

    def step(self, token=None):
        out = self.B(0, 2, None)
        out_desc = self.D(0, 1, ctypes.pointer(out))
        args = [byref(self.cred), byref(self.ctx) if self.started else None, None, 0x100 | 0x800, 0, 0x10]
        if token is not None:
            data = ctypes.create_string_buffer(token, len(token))
            inp = self.B(len(token), 2, ctypes.cast(data, c_void_p))
            args.append(byref(self.D(0, 1, ctypes.pointer(inp))))
        else:
            args.append(None)
        status = self.lib.InitializeSecurityContextW(*args, 0, byref(self.ctx), byref(out_desc), byref(c_ulong()), byref(self.T()))
        assert status & 0xFFFFFFFF in (0, 0x90312, 0x90313), hex(status & 0xFFFFFFFF)
        self.started = True
        reply = ctypes.string_at(out.pv, out.cb) if out.pv else b""
        if out.pv:
            self.lib.FreeContextBuffer(c_void_p(out.pv))
        return reply


def who():
    return f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}".lower()


@unittest.skipUnless(WINDOWS and os.environ.get("USERDOMAIN") and os.environ.get("USERNAME"), "needs a Windows session")
class WindowsSignInTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)

    def serve(self, **roles):
        cfg = {"sso": {"enabled": True, "mode": "windows", "defaultRole": "user", "roles": roles}}
        sso, error = ppm_auth.make(cfg, None)
        self.assertIsNone(error)
        handler = type("H", (server.Handler,), {"sso": sso, "hub": self.hub, "networks": [ipaddress.ip_network("127.0.0.0/8")], "sso_error": None, "fixed_user": None})
        srv = server.Server(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return srv.server_address[1], sso

    def sign_in(self, port, path="/auth/login"):
        """(status, Set-Cookie) of the finished handshake, all on one connection like a browser."""
        conn = http.client.HTTPConnection("127.0.0.1", port)
        conn.request("GET", path)
        r = conn.getresponse()
        r.read()
        self.assertEqual((r.status, r.getheader("WWW-Authenticate")), (401, "NTLM"))
        client = Client()
        conn.request("GET", path, headers={"Authorization": "NTLM " + base64.b64encode(client.step()).decode()})
        r = conn.getresponse()
        r.read()
        self.assertEqual(r.status, 401)
        challenge = base64.b64decode(r.getheader("WWW-Authenticate").split(" ", 1)[1])
        conn.request("GET", path, headers={"Authorization": "NTLM " + base64.b64encode(client.step(challenge)).decode()})
        r = conn.getresponse()
        r.read()
        conn.close()
        return r

    def api_me(self, port, cookie):
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request("GET", "/api/me", headers={"Cookie": cookie.split(";")[0]})
        r = c.getresponse()
        body = json.loads(r.read())
        c.close()
        return r.status, body

    def test_a_listed_windows_account_signs_in_with_its_role(self):
        port, sso = self.serve(admin={"users": [who()]})
        r = self.sign_in(port)
        self.assertEqual((r.status, r.getheader("Location")), (302, "/"))
        status, me = self.api_me(port, r.getheader("Set-Cookie"))
        self.assertEqual((status, me["role"]), (200, "admin"))
        self.assertIn("Windows sign-in", me["how"])
        self.assertEqual(sso.recent()[0]["event"], "signin")

    def test_an_unlisted_account_is_a_basic_user(self):
        port, _ = self.serve(admin={"users": ["someone.else@example.com"]})
        r = self.sign_in(port)
        status, me = self.api_me(port, r.getheader("Set-Cookie"))
        self.assertEqual(me["role"], "user")
        self.assertIn("renewal", me["caps"])

    def test_an_unsigned_visitor_to_renewal_gets_the_windows_sign_in_and_comes_back(self):
        port, _ = self.serve(admin={"users": [who()]})
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request("GET", "/renewal/sites/corporate.html?k=1234")
        r = c.getresponse()
        r.read()
        want = "/auth/login?next=%2Frenewal%2Fsites%2Fcorporate.html%3Fk%3D1234"
        self.assertEqual((r.status, r.getheader("Location")), (302, want))
        done = self.sign_in(port, want)
        self.assertEqual((done.status, done.getheader("Location")), (302, "/renewal/sites/corporate.html?k=1234"))

    def test_the_return_address_can_only_be_a_path_on_this_server(self):
        port, _ = self.serve(admin={"users": [who()]})
        for bad in ("//evil.example/x", "https://evil.example/", "/auth/login", "/a\\b"):
            r = self.sign_in(port, "/auth/login?next=" + bad.replace("\\", "%5C"))
            self.assertEqual(r.getheader("Location"), "/", bad)

    def test_no_default_role_refuses_an_unlisted_account(self):
        cfg = {"sso": {"enabled": True, "mode": "windows", "defaultRole": None, "roles": {}}}
        sso, _ = ppm_auth.make(cfg, None)
        handler = type("H", (server.Handler,), {"sso": sso, "hub": self.hub, "networks": [ipaddress.ip_network("127.0.0.0/8")], "sso_error": None, "fixed_user": None})
        srv = server.Server(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        self.assertEqual(self.sign_in(srv.server_address[1]).status, 403)

    def test_nothing_is_served_without_signing_in_except_the_home_page(self):
        port, _ = self.serve()
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request("GET", "/api/me")
        self.assertEqual(c.getresponse().status, 401)
        for path, want in (("/", 200), ("/assets/js/main.js", 401)):
            c = http.client.HTTPConnection("127.0.0.1", port)
            c.request("GET", path)
            self.assertEqual(c.getresponse().status, want, path)

    def test_a_garbage_token_is_refused(self):
        port, _ = self.serve()
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request("GET", "/auth/login", headers={"Authorization": "NTLM " + base64.b64encode(b"NTLMSSP\x00\x01\x00\x00\x00junk").decode()})
        self.assertIn(c.getresponse().status, (401, 403))


class TypedNameTests(unittest.TestCase):
    @staticmethod
    def type3(domain, user, unicode_names=True):
        enc = "utf-16-le" if unicode_names else "latin-1"
        d, u = domain.encode(enc), user.encode(enc)
        base = 64
        head = bytearray(b"NTLMSSP\x00" + (3).to_bytes(4, "little") + bytes(52))
        head[28:36] = len(d).to_bytes(2, "little") + len(d).to_bytes(2, "little") + base.to_bytes(4, "little")
        head[36:44] = len(u).to_bytes(2, "little") + len(u).to_bytes(2, "little") + (base + len(d)).to_bytes(4, "little")
        head[60:64] = (1 if unicode_names else 0).to_bytes(4, "little")
        return bytes(head) + d + u

    def test_the_typed_name_is_read_from_a_type_3_message(self):
        self.assertEqual(ppm_sspi.typed_name(self.type3("CORP", "JI53")), "CORP\\JI53")
        self.assertEqual(ppm_sspi.typed_name(self.type3("", "Tomas.Perez@example.com")), "Tomas.Perez@example.com")
        self.assertEqual(ppm_sspi.typed_name(self.type3("Your organization", "12345", unicode_names=False)), "Your organization\\12345")

    def test_the_client_description_shows_name_pc_and_password_proof_but_no_password(self):
        enc = "utf-16-le"
        d, u, w = "CORP".encode(enc), "PE35".encode(enc), "AA-LAPTOP1".encode(enc)
        nt = bytes(142)
        base = 64
        head = bytearray(b"NTLMSSP\x00" + (3).to_bytes(4, "little") + bytes(52))
        pos = base
        for at, blob in ((20, nt), (28, d), (36, u), (44, w)):
            head[at:at + 8] = len(blob).to_bytes(2, "little") * 2 + pos.to_bytes(4, "little")
            pos += len(blob)
        head[60:64] = (1).to_bytes(4, "little")
        info = ppm_sspi.describe_type3(bytes(head) + nt + d + u + w)
        self.assertEqual((info["domain"], info["user"], info["workstation"], info["nt"], info["v2"], info["anonymous"]), ("CORP", "PE35", "AA-LAPTOP1", 142, True, False))
        self.assertNotIn("password", " ".join(str(v) for v in info.values()).lower())
        empty = bytearray(head)
        empty[20:22] = (0).to_bytes(2, "little")
        self.assertEqual(ppm_sspi.describe_type3(bytes(empty) + nt + d + u + w)["nt"], 0)  # a browser with no password to send
        for token in (b"", b"junk", b"NTLMSSP\x00\x01\x00\x00\x00" + bytes(60), bytes(head)[:40]):
            self.assertEqual(ppm_sspi.describe_type3(token), {})

    def test_anything_else_gives_no_name(self):
        for token in (b"", b"junk", b"NTLMSSP\x00\x01\x00\x00\x00" + bytes(60), self.type3("A", "B")[:40]):
            self.assertEqual(ppm_sspi.typed_name(token), "")


if __name__ == "__main__":
    unittest.main()
