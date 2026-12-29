import io
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_browser as B  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from test_browser import FakeDriver, Hub, make  # noqa: E402
from test_flowrepair import ANA, BOB  # noqa: E402
from test_foundry import FakeHub, foundry  # noqa: E402


def studio(**kw):
    svc, drv, hub = make(browser=kw.pop("browser", None))
    hub.cfg["copilotWorkspace"] = {"enabled": True, **kw}
    return svc, drv, hub


class Opening(unittest.TestCase):
    def test_it_is_off_unless_switched_on_and_does_not_need_the_flow_editor(self):
        svc, drv, hub = make()
        with self.assertRaises(ApiError) as e:
            svc.start(ANA, "studio")
        self.assertEqual(e.exception.status, 403)
        hub.cfg["copilotWorkspace"] = {"enabled": True}
        hub.cfg["browserAssist"]["enabled"] = False
        self.assertTrue(svc.start(ANA, "studio")["id"])
        with self.assertRaises(ApiError):
            svc.start(ANA, "new")
        self.assertEqual(len(drv.opened), 1)

    def test_it_opens_microsoft_365_copilot_on_microsoft_hosts_only_at_its_own_size(self):
        svc, drv, _ = studio(extraHosts=["sts.example.com"])
        s = svc.start(ANA, "studio")
        self.assertEqual(drv.opened[0][1], B.STUDIO_URL)
        self.assertEqual((s["viewport"], drv.viewport), ([1440, 860], [1440, 860]))
        for host in ("cloud.microsoft", "sharepoint.com", "office.net", "sts.example.com"):
            self.assertIn(host, drv.extra)
        self.assertTrue(B.host_ok("https://m365.cloud.microsoft/chat", drv.extra))
        self.assertTrue(B.host_ok("https://login.microsoftonline.com/x", drv.extra))
        for bad in ("https://github.com/login", "https://vscode.dev/", "https://evil.example.com/", "https://cloud.microsoft.evil.com/"):
            self.assertFalse(B.host_ok(bad, drv.extra), bad)

    def test_a_studio_and_a_flow_window_live_side_by_side_and_each_is_replaced_by_its_own_kind(self):
        svc, drv, _ = studio()
        flow = svc.start(ANA, "new")["id"]
        one = svc.start(ANA, "studio")["id"]
        self.assertEqual(drv.closed, [])
        two = svc.start(ANA, "studio")["id"]
        self.assertEqual(drv.closed, [one])
        self.assertTrue(svc.frame(ANA, flow) and svc.frame(ANA, two))
        self.assertEqual(svc.status(ANA)["session"], flow)
        self.assertEqual(svc.studio(ANA)["session"], two)

    def test_the_studio_has_its_own_pool_and_its_own_idle_limit(self):
        svc, drv, _ = studio(maxSessions=1, idleMinutes=1)
        a = svc.start(ANA, "studio")["id"]
        with self.assertRaises(ApiError) as e:
            svc.start(BOB, "studio")
        self.assertEqual(e.exception.status, 429)
        self.assertTrue(svc.start(BOB, "new")["id"])  # the flow editor's pool is separate
        svc.sessions[a]["last"] -= 120
        with self.assertRaises(ApiError):
            svc.frame(ANA, a)
        self.assertIn(a, drv.closed)


class Working(unittest.TestCase):
    def test_input_is_checked_against_the_studios_own_size_and_editor_keys_are_studio_only(self):
        svc, drv, _ = studio()
        st = svc.start(ANA, "studio")["id"]
        svc.input(ANA, st, {"kind": "click", "x": 1400, "y": 800})
        svc.input(ANA, st, {"kind": "dblclick", "x": 10, "y": 10})
        svc.input(ANA, st, {"kind": "context", "x": 10, "y": 10})
        svc.input(ANA, st, {"kind": "key", "key": "Control+s"})
        self.assertEqual(drv.input, [("click", 1400, 800), ("double", 10, 10), ("right", 10, 10), ("key", "Control+s")])
        with self.assertRaises(ApiError):
            svc.input(ANA, st, {"kind": "click", "x": 1500, "y": 10})
        flow = svc.start(ANA, "new")["id"]
        for bad in ({"kind": "click", "x": 1400, "y": 800}, {"kind": "dblclick", "x": 1, "y": 1}, {"kind": "key", "key": "Control+s"}):
            with self.assertRaises(ApiError):
                svc.input(ANA, flow, bad)

    def test_the_assistant_never_drives_the_studio(self):
        svc, _, _ = studio()
        st = svc.start(ANA, "studio")["id"]
        with self.assertRaises(ApiError) as e:
            svc.ai_next(ANA, st, "do things")
        self.assertEqual(e.exception.status, 409)

    def test_a_studio_belongs_to_one_person(self):
        svc, _, _ = studio()
        st = svc.start(ANA, "studio")["id"]
        with self.assertRaises(ApiError) as e:
            svc.frame(BOB, st)
        self.assertEqual(e.exception.status, 404)


class Handler:
    def __init__(self):
        self.status, self.headers, self.wfile, self.close_connection = None, {}, io.BytesIO(), False

    def send_response(self, status):
        self.status = status

    def send_header(self, k, v):
        self.headers[k] = v

    def end_headers(self):
        pass


class Streaming(unittest.TestCase):
    def test_frames_are_streamed_until_the_window_closes(self):
        svc, drv, _ = studio()
        sid = svc.start(ANA, "studio")["id"]
        n = {"frames": 0}
        original = drv.frame

        def frame(s):
            n["frames"] += 1
            if n["frames"] > 3:
                svc.sessions.clear()  # the window closes
            return original(s)
        drv.frame = frame
        h = Handler()
        B.stream(h, svc, ANA, sid)
        body = h.wfile.getvalue()
        self.assertEqual(h.status, 200)
        self.assertIn("multipart/x-mixed-replace", h.headers["Content-Type"])
        self.assertGreaterEqual(body.count(b"--frame"), 2)
        self.assertIn(b"image/jpeg", body)

    def test_someone_elses_window_is_refused_before_any_header(self):
        svc, _, _ = studio()
        sid = svc.start(ANA, "studio")["id"]
        h = Handler()
        with self.assertRaises(ApiError):
            B.stream(h, svc, BOB, sid)
        self.assertIsNone(h.status)


class SelectedByAnAdministrator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        class H(FakeHub):
            cfg = {"ai": {"enabled": True, "provider": "local", "model": "qwen2.5:7b-instruct"}}
        self.hub = H()
        self.f = foundry(self.tmp.name, self.hub)

    def model(self):
        return next(m for m in self.f.models() if m["id"] == "workspace")

    def test_the_model_can_be_chosen_only_as_ready_once_the_studio_is_on(self):
        self.assertEqual(self.model()["status"], "needsetup")
        self.hub.cfg = {**self.hub.cfg, "copilotWorkspace": {"enabled": True}}
        self.assertEqual(self.model()["status"], "ready")

    def test_an_agent_set_to_it_opens_the_studio_and_does_not_call_a_model(self):
        self.hub.cfg = {**self.hub.cfg, "copilotWorkspace": {"enabled": True}}
        self.assertFalse(self.f.workspace_agent("m365"))
        self.f.save_config("m365", {"model": "workspace"})
        self.assertTrue(self.f.workspace_agent("m365"))
        self.assertFalse(self.f.workspace_agent("powerbi"))
        with self.assertRaises(ApiError) as e:
            self.f.check("m365", "ana@x.com")
        self.assertEqual(e.exception.status, 409)
        self.f.check("powerbi", "ana@x.com")

    def test_the_page_is_told_which_agents_work_in_the_studio(self):
        svc, _, hub = studio()
        hub.foundry = self.f
        self.hub.cfg = {**self.hub.cfg, "copilotWorkspace": {"enabled": True}}
        hub.cfg["copilotWorkspace"] = {"enabled": True}
        self.f.save_config("m365", {"model": "workspace"})
        self.assertTrue(svc.studio(ANA, "m365")["workspace"])
        self.assertFalse(svc.studio(ANA, "powerbi")["workspace"])
        self.assertFalse(svc.studio(ANA, None)["workspace"])


if __name__ == "__main__":
    unittest.main()
