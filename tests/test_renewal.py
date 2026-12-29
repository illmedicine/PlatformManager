"""The Microsoft Renewal tool hosted under /renewal/ (ppm_renewal): address rewriting, cookies, the real client address, and who may open it."""
import http.client
import ipaddress
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_renewal as R  # noqa: E402
import server  # noqa: E402
from ppm_hub import Hub  # noqa: E402

LAUNCHER = ('<html><a href="/privacy">p</a><a href="/report">r</a><script>const BASE=location.origin;'
            'fetch("/api/launcher");const u=`${BASE}/sites/${s.file}`;fetch(BASE+"/api/live");</script>'
            '<a href="/apiary">keep</a><link href="/favicon.ico"></html>')
SEEN = []


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _reply(self, status, body, ctype, headers=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        SEEN.append({"method": method, "path": self.path, "headers": dict(self.headers), "body": body})
        p = self.path.split("?")[0]
        if p == "/":
            return self._reply(200, LAUNCHER.encode(), "text/html; charset=utf-8", [("Set-Cookie", "eaip_vid=abc; Path=/; HttpOnly; SameSite=Lax"), ("Set-Cookie", "other=1; Domain=x.example; Path=/")])
        if p == "/demo":
            return self._reply(302, b"", "text/plain", [("Location", "/")])
        if p == "/away":
            return self._reply(302, b"", "text/plain", [("Location", "http://elsewhere.example.com/phish")])
        if p == "/sites/corporate.html":
            return self._reply(401, b'<script src="/sites/app.js?v=3"></script><form method="post"><input name="pin"></form>', "text/html; charset=utf-8")
        if p == "/sites/app.js":
            return self._reply(200, b"fetch('/api/records?limit=1');const x='/privacy';", "application/javascript")
        if p == "/api/records":
            return self._reply(200, b'{"note":"see /api/records and /privacy"}', "application/json", [("Content-Disposition", 'attachment; filename="x.json"')])
        self._reply(404, b"nope", "text/plain")

    def do_GET(self): self._handle("GET")
    def do_POST(self): self._handle("POST")


class Base(unittest.TestCase):
    role = "contracts"

    @classmethod
    def setUpClass(cls):
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cfg = {"renewalTool": {"enabled": True, "upstream": f"http://127.0.0.1:{cls.up.server_address[1]}", "host": "tool.example.com:8765", "cookiePrefix": "eaip_"}}
        server.Handler.hub = Hub(cfg, os.path.join(ROOT, "data"), demo=True)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        server.Handler.fixed_user = {"upn": "avery.chen@example.com", "name": "Avery Chen", "oid": "", "role": cls.role}
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        server.Handler.fixed_user = None
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.up.shutdown()
        cls.up.server_close()

    def req(self, path, method="GET", body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        out = (r.status, data, r.getheaders())
        c.close()
        return out


class RewriteTests(unittest.TestCase):
    def test_addresses_in_text_move_under_renewal(self):
        out = R.rewrite_text(LAUNCHER)
        for want in ('href="/renewal/privacy"', 'href="/renewal/report"', 'fetch("/renewal/api/launcher")', "${BASE}/renewal/sites/${s.file}", 'BASE+"/renewal/api/live"', 'href="/renewal/favicon.ico"'):
            self.assertIn(want, out)
        self.assertIn('href="/apiary"', out)  # a different word is not the tool's page
        self.assertEqual(R.rewrite_text(R.rewrite_text("x='/api/a'")), "x='/renewal/api/a'")  # moving an address twice changes nothing more

    def test_redirects_stay_on_this_server(self):
        st = R.settings({"renewalTool": {"enabled": True, "upstream": "http://127.0.0.1:8765", "host": "tool.example.com:8765"}})
        self.assertEqual(R.rewrite_location("/", st), "/renewal/")
        self.assertEqual(R.rewrite_location("/sites/a.html?x=1", st), "/renewal/sites/a.html?x=1")
        self.assertEqual(R.rewrite_location("http://tool.example.com:8765/report", st), "/renewal/report")
        self.assertEqual(R.rewrite_location("http://127.0.0.1:8765/privacy", st), "/renewal/privacy")
        self.assertEqual(R.rewrite_location("http://elsewhere.example.com/x", st), "/renewal/")
        self.assertEqual(R.rewrite_location("//elsewhere.example.com/x", st), "/renewal/")

    def test_cookies_are_kept_to_the_mirror(self):
        out = R.rewrite_set_cookie("eaip_scope=abc; Domain=x.example; Path=/; HttpOnly; SameSite=Lax")
        self.assertEqual(out, "eaip_scope=abc; HttpOnly; SameSite=Lax; Path=/renewal/")

    def test_only_the_tools_pages_can_be_asked_for(self):
        for ok in ("/renewal/", "/renewal", "/renewal/sites/corporate.html", "/renewal/api/records?x=1", "/renewal/report", "/renewal/favicon.ico"):
            self.assertIsNotNone(R.safe_target(ok), ok)
        for bad in ("/renewal/admin", "/renewal/../api/status", "/renewal/sites/../x", "/renewal/%2e%2e/x", "/renewal//evil.example.com/x", "/renewal/sites%5c..", "/renewal/x", "/other"):
            self.assertIsNone(R.safe_target(bad), bad)

    def test_settings_need_a_plain_http_address(self):
        self.assertIsNone(R.settings({}))
        self.assertIsNone(R.settings({"renewalTool": {"enabled": False, "upstream": "http://127.0.0.1:8765"}}))
        self.assertIsNone(R.settings({"renewalTool": {"enabled": True, "upstream": "https://x.example.com"}}))
        self.assertIsNone(R.settings({"renewalTool": {"enabled": True, "upstream": "http://127.0.0.1:99999"}}))
        self.assertIsNone(R.settings({"renewalTool": {"enabled": True, "upstream": "ftp://127.0.0.1"}}))
        self.assertEqual(R.settings({"renewalTool": {"enabled": True, "upstream": "http://127.0.0.1:8765"}})["hostHeader"], "127.0.0.1:8765")

    def test_the_page_map_covers_every_page_the_tool_serves(self):
        mirrors = {m["mirror"] for m in R.PAGE_MAP}
        for want in ("/renewal/", "/renewal/report", "/renewal/privacy", "/renewal/offline", "/renewal/sites/corporate.html", "/renewal/api/*"):
            self.assertIn(want, mirrors)
        for m in R.PAGE_MAP:
            self.assertTrue(m["mirror"].startswith("/renewal/") and m["original"].startswith("/"))


class MirrorTests(Base):
    def setUp(self):
        SEEN.clear()

    def test_launcher_is_served_with_addresses_moved(self):
        st, body, hdrs = self.req("/renewal/", headers={"Cookie": "ppm_session=SECRET; eaip_scope=s1; other=2", "Referer": "http://x/renewal/", "Origin": "http://x"})
        self.assertEqual(st, 200)
        self.assertIn(b'href="/renewal/privacy"', body)
        seen = SEEN[-1]["headers"]
        self.assertEqual(seen["Cookie"], "eaip_scope=s1")  # only the tool's own cookie, never Platform Manager's
        self.assertEqual(seen["Host"], "tool.example.com:8765")
        self.assertEqual(seen["X-Forwarded-For"], "127.0.0.1")
        self.assertNotIn("Referer", seen)
        self.assertNotIn("Origin", seen)
        cookies = [v for k, v in hdrs if k.lower() == "set-cookie"]
        self.assertEqual(cookies, ["eaip_vid=abc; HttpOnly; SameSite=Lax; Path=/renewal/", "other=1; Path=/renewal/"])
        self.assertIn("'unsafe-inline'", dict(hdrs)["Content-Security-Policy"])

    def test_a_forged_forwarded_address_is_not_passed_on(self):
        self.req("/renewal/", headers={"X-Forwarded-For": "10.9.9.9"})
        self.assertEqual(SEEN[-1]["headers"]["X-Forwarded-For"], "127.0.0.1")

    def test_pin_gate_status_and_assets_pass_through(self):
        st, body, _ = self.req("/renewal/sites/corporate.html")
        self.assertEqual(st, 401)
        self.assertIn(b'src="/renewal/sites/app.js?v=3"', body)
        st, js, hdrs = self.req("/renewal/sites/app.js")
        self.assertEqual(st, 200)
        self.assertIn(b"fetch('/renewal/api/records?limit=1')", js)
        self.assertIn("javascript", dict(hdrs)["Content-Type"])

    def test_pin_post_is_forwarded(self):
        st, _, _ = self.req("/renewal/sites/corporate.html", "POST", b"pin=1234", {"Content-Type": "application/x-www-form-urlencoded", "X-PPM": "1"})
        self.assertEqual(st, 401)  # the stand-in tool answers this page with its PIN gate; what matters is that the post arrived
        self.assertEqual((SEEN[-1]["method"], SEEN[-1]["body"]), ("POST", b"pin=1234"))

    def test_data_is_not_rewritten_and_downloads_keep_their_name(self):
        st, body, hdrs = self.req("/renewal/api/records?limit=1")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["note"], "see /api/records and /privacy")
        self.assertEqual(dict(hdrs)["Content-Disposition"], 'attachment; filename="x.json"')
        self.assertEqual(SEEN[-1]["path"], "/api/records?limit=1")

    def test_redirects_stay_here(self):
        st, _, hdrs = self.req("/renewal/demo")
        self.assertEqual((st, dict(hdrs)["Location"]), (302, "/renewal/"))

    def test_other_paths_and_methods_never_reach_the_tool(self):
        n = len(SEEN)
        self.assertEqual(self.req("/renewal/admin")[0], 404)
        self.assertEqual(self.req("/renewal/../api/status")[0], 404)
        self.assertEqual(len(SEEN), n)

    def test_bare_prefix_goes_to_the_launcher(self):
        st, _, hdrs = self.req("/renewal")
        self.assertEqual((st, dict(hdrs)["Location"]), (302, "/renewal/"))

    def test_the_tool_being_down_is_said_plainly(self):
        h = server.Handler.hub
        old = h.cfg
        h.cfg = {"renewalTool": {"enabled": True, "upstream": "http://127.0.0.1:9", "host": "x"}}
        try:
            st, body, _ = self.req("/renewal/")
            self.assertEqual(st, 502)
            self.assertIn(b"not answering", body)
        finally:
            h.cfg = old

    def test_switched_off_is_a_plain_page(self):
        h = server.Handler.hub
        old = h.cfg
        h.cfg = {}
        try:
            st, body, _ = self.req("/renewal/")
            self.assertEqual(st, 404)
            self.assertIn(b"not connected", body)
        finally:
            h.cfg = old


class UserRoleTests(Base):
    role = "user"

    def test_a_plain_user_can_open_it(self):
        self.assertEqual(self.req("/renewal/")[0], 200)


class AdminRoleTests(Base):
    role = "admin"

    def test_an_administrator_can_open_it(self):
        self.assertEqual(self.req("/renewal/")[0], 200)


if __name__ == "__main__":
    unittest.main()
