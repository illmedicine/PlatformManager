import base64
import io
import json
import os
import sys
import threading
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_browser as B  # noqa: E402
import ppm_edge as E  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from test_browser import ELEMENTS, FakeDriver, Hub, Provider, click  # noqa: E402
from test_flowrepair import ANA, BOB  # noqa: E402

SNAP = {"url": "https://make.powerautomate.com/home", "title": "Power Automate", "text": "Home", "elements": [e for e in ELEMENTS if e["type"] != "password"]}


def make(*answers, remote=True):
    hub = Hub(Provider(*answers) if answers else None, browser={"remote": remote})
    return B.Service(hub, FakeDriver()), E.service_for(hub), hub


def pair(edge, user=ANA):
    return edge.pair_finish(edge.pair_start(user)["code"], "10.0.0.1")["token"]


class Laptop:
    """Stands in for the extension: reports in, then answers each command it is handed."""

    def __init__(self, edge, upn, answers=None):
        self.edge, self.upn, self.seen, self.stop = edge, upn, [], threading.Event()
        self.answers = {"open": {}, "info": {"url": SNAP["url"], "title": "Power Automate"}, "snapshot": SNAP, "mark": {"jpeg": base64.b64encode(b"\xff\xd8pic").decode()}, "act": {}, "close": {}, **(answers or {})}
        edge.hello(upn, "0.1.0")
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while not self.stop.is_set():
            job = self.edge.poll(self.upn, 0.2)
            if job:
                self.seen.append(job)
                a = self.answers[job["op"]]
                if isinstance(a, str):
                    self.edge.result(self.upn, job["id"], False, None, a)
                else:
                    self.edge.result(self.upn, job["id"], True, a, "")


class Pairing(unittest.TestCase):
    def test_a_code_works_once_and_the_token_is_kept_hashed(self):
        _, edge, hub = make()
        code = edge.pair_start(ANA)["code"]
        token = edge.pair_finish(code, "10.0.0.1")["token"]
        with self.assertRaises(ApiError):
            edge.pair_finish(code, "10.0.0.1")
        self.assertEqual(edge.authenticate(token, "10.0.0.1"), ANA["upn"].lower())
        with open(os.path.join(hub.data_dir, "edge.json"), encoding="utf-8") as fh:
            self.assertNotIn(token, fh.read())

    def test_a_new_pairing_replaces_the_old_one_and_a_wrong_token_is_refused_and_throttled(self):
        _, edge, _ = make()
        old = pair(edge)
        new = pair(edge)
        with self.assertRaises(ApiError):
            edge.authenticate(old, "10.0.0.1")
        self.assertEqual(edge.authenticate(new, "10.0.0.1"), ANA["upn"].lower())
        with self.assertRaises(ApiError) as e:
            for _ in range(15):
                try:
                    edge.authenticate("nope", "10.0.0.9")
                except ApiError as x:
                    if x.status == 429:
                        raise
        self.assertEqual(e.exception.status, 429)

    def test_it_is_off_unless_switched_on(self):
        _, edge, _ = make(remote=False)
        with self.assertRaises(ApiError):
            edge.pair_start(ANA)


class Commands(unittest.TestCase):
    def test_a_command_goes_to_that_persons_extension_and_comes_back(self):
        _, edge, _ = make()
        lap = Laptop(edge, ANA["upn"].lower())
        self.addCleanup(lap.stop.set)
        self.assertEqual(edge.call(ANA["upn"], "snapshot", {"sid": "x"})["title"], "Power Automate")
        self.assertEqual(lap.seen[0]["op"], "snapshot")

    def test_nobody_else_can_have_the_command_and_an_unknown_one_is_refused(self):
        _, edge, _ = make()
        lap = Laptop(edge, ANA["upn"].lower())
        self.addCleanup(lap.stop.set)
        with self.assertRaises(ApiError) as e:
            edge.call(BOB["upn"], "snapshot", {})  # Bob's browser is not connected
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(ApiError):
            edge.call(ANA["upn"], "eval", {"code": "alert(1)"})
        self.assertEqual(lap.seen, [])

    def test_a_closed_tab_is_a_gone_window_and_other_errors_carry_the_reason(self):
        _, edge, _ = make()
        lap = Laptop(edge, ANA["upn"].lower(), {"info": "closed: You closed the tab in Edge.", "snapshot": "The control is no longer on the page."})
        self.addCleanup(lap.stop.set)
        with self.assertRaises(ApiError) as e:
            edge.call(ANA["upn"], "info", {})
        self.assertEqual((e.exception.status, str(e.exception)), (410, "You closed the tab in Edge."))
        with self.assertRaises(ApiError) as e:
            edge.call(ANA["upn"], "snapshot", {})
        self.assertEqual(e.exception.status, 409)

    def test_an_extension_that_does_not_answer_times_out_and_removing_it_ends_the_wait(self):
        _, edge, hub = make()
        hub.cfg["browserAssist"]["edge"] = {"callSeconds": 1}
        edge.hello(ANA["upn"].lower(), "0.1.0")  # connected, but nobody takes the job
        with self.assertRaises(ApiError) as e:
            edge.call(ANA["upn"], "snapshot", {})
        self.assertEqual(e.exception.status, 504)
        self.assertEqual(edge.jobs.get(ANA["upn"].lower()), [])


class Window(unittest.TestCase):
    def test_a_window_in_the_persons_own_edge_runs_the_whole_ai_loop(self):
        svc, edge, _ = make(click(0))
        lap = Laptop(edge, ANA["upn"].lower())
        self.addCleanup(lap.stop.set)
        s = svc.start(ANA, "new")
        self.assertTrue(s["remote"])
        r = svc.ai_next(ANA, s["id"], "add a step")
        self.assertTrue(r["needsApproval"])
        d = svc.ai_decide(ANA, s["id"], r["step"]["id"], "approve")
        self.assertEqual(d["result"], "Done.")
        ops = [j["op"] for j in lap.seen]
        self.assertEqual(ops[0], "open")
        self.assertIn("snapshot", ops)
        act = next(j for j in lap.seen if j["op"] == "act")
        self.assertEqual(act["args"]["step"], {"action": "click", "element": 0, "typed": "", "key": "", "direction": ""})
        self.assertEqual(svc.driver.opened, [])  # the server's own browser was never used
        svc.stop(ANA, s["id"])
        self.assertEqual(lap.seen[-1]["op"], "close")

    def test_it_will_not_start_when_the_persons_edge_is_not_connected(self):
        svc, _, _ = make()
        with self.assertRaises(ApiError) as e:
            svc.start(ANA, "new")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(svc.driver.opened, [])

    def test_hand_input_is_refused_and_the_status_reports_the_extension(self):
        svc, edge, _ = make()
        lap = Laptop(edge, ANA["upn"].lower())
        self.addCleanup(lap.stop.set)
        st = svc.status(ANA)
        self.assertEqual((st["remote"], st["extension"]["connected"], st["visible"]), (True, True, False))
        sid = svc.start(ANA, "new")["id"]
        with self.assertRaises(ApiError):
            svc.input(ANA, sid, {"kind": "click", "x": 1, "y": 1})

    def test_the_sign_in_guard_applies_in_the_persons_own_edge_too(self):
        svc, edge, _ = make(click(0))
        lap = Laptop(edge, ANA["upn"].lower(), {"snapshot": {**SNAP, "url": "https://login.microsoftonline.com/x"}})
        self.addCleanup(lap.stop.set)
        sid = svc.start(ANA, "new")["id"]
        r = svc.ai_next(ANA, sid, "go")
        self.assertEqual(r["kind"], "ask")


class Handler:
    def __init__(self, host="pm.example:8780", headers=None):
        self.headers = {"Host": host, "X-PPM": "1", **(headers or {})}
        self.server = type("S", (), {})()
        self.out = None

    def _json(self, status, obj, head=False):
        self.out = (status, obj)

    def _send(self, status, body, ctype, head=False, extra=None):
        self.out = (status, body, ctype, extra)


class Extension(unittest.TestCase):
    def build(self, origin="http://pm.example:8780", extra=("corp.example",)):
        z = zipfile.ZipFile(io.BytesIO(E.extension_zip(origin, extra)))
        return z, json.loads(z.read("manifest.json"))

    def test_the_manifest_limits_the_extension_to_this_server_and_microsoft_hosts(self):
        _, m = self.build()
        self.assertEqual(m["manifest_version"], 3)
        perms = m["host_permissions"]
        self.assertIn("http://pm.example:8780/*", perms)
        self.assertIn("https://*.microsoftonline.com/*", perms)
        self.assertIn("https://*.corp.example/*", perms)
        self.assertFalse([p for p in perms if "<all_urls>" in p or p == "*://*/*" or p == "https://*/*"])
        self.assertEqual(m["content_scripts"][0]["matches"], ["http://pm.example:8780/*"])

    def test_the_page_readers_come_from_the_servers_own_browser_code_and_nothing_is_left_to_fill(self):
        z, _ = self.build()
        bg = z.read("background.js").decode()
        self.assertIn(B.SNAPSHOT_JS, bg)
        self.assertIn(B.MARK_JS, bg)
        self.assertIn("http://pm.example:8780", bg)
        for name in ("background.js", "content.js", "popup.js"):
            self.assertNotIn("/*CONFIG*/", z.read(name).decode())
        self.assertNotIn("/*SNAPSHOT*/", bg)
        self.assertNotIn("eval(", bg)
        self.assertIn("pm.example:8780", z.read("INSTALL.txt").decode())

    def test_an_address_that_is_not_a_plain_host_is_refused(self):
        for bad in ("http://pm.example/\"><script>", "javascript:alert(1)", "http://", "ftp://x"):
            with self.assertRaises(ApiError):
                E.extension_zip(bad)

    def test_the_download_and_pairing_routes_need_the_feature_and_the_header(self):
        _, edge, hub = make()
        h = Handler()
        E.handle_api(h, hub, "GET", "extension", ANA)
        self.assertEqual((h.out[0], h.out[2]), (200, "application/zip"))
        h = Handler(headers={"X-PPM": ""})
        E.handle_api(h, hub, "POST", "pair", ANA)
        self.assertEqual(h.out[0], 403)
        h = Handler()
        E.handle_api(h, hub, "POST", "pair", ANA)
        self.assertEqual(h.out[0], 200)
        self.assertEqual(len(h.out[1]["code"]), 8)
        off = Handler()
        E.handle_api(off, make(remote=False)[2], "GET", "extension", ANA)
        self.assertEqual(off.out[0], 404)


if __name__ == "__main__":
    unittest.main()
