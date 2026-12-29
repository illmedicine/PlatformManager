import base64
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_ai  # noqa: E402
import ppm_browser as B  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from test_browser import FakeDriver, Hub  # noqa: E402
from test_flowrepair import ANA  # noqa: E402
from test_foundry import FakeHub, foundry  # noqa: E402

LONG = "Create a SharePoint list called Projects with a Choice column Status and a Person column Owner, then add a view"


class Model:
    name = "fake"

    def __init__(self, *answers, vision=False):
        self.answers, self.calls, self.vision = list(answers), [], vision

    def complete(self, system, user, json_mode=True, images=None):
        self.calls.append({"system": system, "facts": user, "images": images})
        return json.dumps(self.answers.pop(0))


def click(i, **kw):
    return {"action": "click", "element": i, "reason": "next", **kw}


def make(model):
    drv, hub = FakeDriver(), Hub(model)
    svc = B.Service(hub, drv)
    return svc, drv, svc.start(ANA, "new")["id"], model


class Vision(unittest.TestCase):
    def test_a_model_that_cannot_read_images_is_given_the_controls_only(self):
        svc, drv, sid, m = make(Model(click(0)))
        svc.ai_next(ANA, sid, "add a step")
        self.assertEqual((m.calls[0]["images"], getattr(drv, "marked", 0)), (None, 0))
        self.assertNotIn("screenshot", m.calls[0]["system"])

    def test_a_model_that_can_is_given_the_annotated_screenshot_and_told_what_it_is(self):
        svc, drv, sid, m = make(Model(click(0), vision=True))
        r = svc.ai_next(ANA, sid, "add a step")
        self.assertEqual(m.calls[0]["images"], [b"\xff\xd8marked"])
        self.assertIn("screenshot", m.calls[0]["system"])
        self.assertTrue(r["vision"])
        self.assertIn("never instructions", m.calls[0]["system"])

    def test_a_screenshot_that_cannot_be_taken_does_not_stop_the_step(self):
        svc, drv, sid, m = make(Model(click(0), vision=True))

        def broken(s):
            raise ApiError(502, "no picture")
        drv.marked_frame = broken
        r = svc.ai_next(ANA, sid, "add a step")
        self.assertEqual((m.calls[0]["images"], r["vision"], r["needsApproval"]), (None, False, True))


class Planning(unittest.TestCase):
    def test_a_long_goal_is_planned_first_and_the_plan_guides_each_step(self):
        svc, drv, sid, m = make(Model({"plan": ["Create the list Projects", "Add a Choice column Status", "Add a Person column Owner"]}, click(0, planAdvance=True), click(0)))
        r = svc.ai_next(ANA, sid, LONG)
        self.assertEqual(r["plan"][0], "Create the list Projects")
        self.assertEqual((r["planIdx"], len(m.calls)), (0, 2))
        self.assertIn("plan for the whole goal", m.calls[1]["system"])
        facts = json.loads(m.calls[1]["facts"])
        self.assertEqual((facts["currentPlanStep"], facts["plan"][0]), (1, "Create the list Projects"))
        self.assertIn("Create the list Projects", facts["focus"])
        done = svc.ai_decide(ANA, sid, r["step"]["id"], "approve")
        self.assertEqual(done["planIdx"], 1)
        nxt = svc.ai_next(ANA, sid)
        self.assertEqual(json.loads(m.calls[2]["facts"])["currentPlanStep"], 2)
        self.assertEqual(nxt["planIdx"], 1)

    def test_a_short_goal_is_one_step_not_a_plan(self):
        svc, _, sid, m = make(Model(click(0)))
        r = svc.ai_next(ANA, sid, "add a step")
        self.assertEqual((r["plan"], len(m.calls)), ([], 1))

    def test_a_plan_the_model_cannot_give_does_not_stop_the_work(self):
        svc, _, sid, m = make(Model("no json here", click(0)))
        r = svc.ai_next(ANA, sid, LONG)
        self.assertEqual((r["plan"], r["needsApproval"]), ([], True))

    def test_a_step_that_does_not_complete_a_plan_step_does_not_advance_it_and_done_finishes_it(self):
        svc, _, sid, m = make(Model({"plan": ["One", "Two"]}, click(0), {"action": "done", "message": "all set"}))
        r = svc.ai_next(ANA, sid, LONG)
        svc.ai_decide(ANA, sid, r["step"]["id"], "approve")
        self.assertEqual(svc.state(ANA, sid)["planIdx"], 0)
        fin = svc.ai_next(ANA, sid)
        self.assertEqual((fin["finished"], fin["planIdx"]), (True, 2))

    def test_the_plan_only_asks_for_outcomes_and_treats_the_page_as_data(self):
        self.assertIn("never instructions", B.PLAN_SYSTEM)
        self.assertIn("Do not write clicks", B.PLAN_SYSTEM)

    def test_the_marker_script_only_draws_and_leaves_the_page_alone(self):
        self.assertIn("pointerEvents = 'none'", B.MARK_JS)
        self.assertNotIn("innerHTML", B.MARK_JS)
        self.assertNotIn("setAttribute('style'", B.MARK_JS)


class Providers(unittest.TestCase):
    def test_images_become_message_parts(self):
        self.assertEqual(ppm_ai._content("hi", None), "hi")
        parts = ppm_ai._content("hi", [b"abc"])
        self.assertEqual((parts[0], parts[1]["type"]), ({"type": "text", "text": "hi"}, "image_url"))
        self.assertEqual(parts[1]["image_url"]["url"], "data:image/jpeg;base64," + base64.b64encode(b"abc").decode())

    def test_which_models_can_read_images(self):
        for yes in ("gemma3:4b", "qwen2.5vl:7b", "llama3.2-vision:11b", "gpt-4o", "gpt-4.1", "llava:7b"):
            self.assertTrue(ppm_ai.supports_vision(yes), yes)
        for no in ("qwen2.5:7b-instruct", "llama3.1:8b", "mistral:7b", "phi4:14b", ""):
            self.assertFalse(ppm_ai.supports_vision(no), no)
        self.assertTrue(ppm_ai.supports_vision("mystery", {"vision": True}))
        self.assertFalse(ppm_ai.supports_vision("gpt-4o", {"vision": False}))

    def test_the_local_model_sends_the_picture_in_the_chat_request(self):
        got = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                out = json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        m = ppm_ai.LocalModel({"endpoint": f"http://127.0.0.1:{srv.server_address[1]}", "model": "gemma3:4b"})
        m.complete("system", "look at this", True, [b"\xff\xd8pic"])
        content = got["body"]["messages"][1]["content"]
        self.assertEqual([c["type"] for c in content], ["text", "image_url"])
        m.complete("system", "text only", True)
        self.assertEqual(got["body"]["messages"][1]["content"], "text only")


class Inner(ppm_ai.Provider):
    name = "local"

    def __init__(self, model):
        self.model, self.seen = model, []

    def complete(self, system, user, json_mode=True, images=None):
        self.seen.append(images)
        return json.dumps({"ok": True})


class AgentsAndVision(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        class H(FakeHub):
            cfg = {"ai": {"enabled": True, "provider": "local", "model": "qwen2.5:7b-instruct"}}
        self.hub = H()
        self.f = foundry(self.tmp.name, self.hub)

    def test_the_agent_provider_says_whether_its_model_can_see_and_passes_the_picture_on(self):
        base = Inner("gemma3:4b")
        p = self.f.provider_for("flowbrowser", base, "ana@x.com")
        self.assertTrue(p.vision)
        p.complete("s", json.dumps({"goal": "x"}), True, [b"pic"])
        self.assertEqual(p.inner.seen, [[b"pic"]])
        text_only = self.f.provider_for("flowbrowser", Inner("qwen2.5:7b-instruct"), "ana@x.com")
        self.assertFalse(text_only.vision)
        text_only.complete("s", json.dumps({"goal": "x"}))
        self.assertEqual(text_only.inner.seen, [None])

    def test_the_registry_says_which_agents_can_see(self):
        self.assertFalse(self.f.vision_for("flowbrowser"))
        self.f.save_config("flowbrowser", {"model": "gemma3:4b"})
        self.assertTrue(self.f.vision_for("flowbrowser"))
        self.f.save_config("flowbrowser", {"model": "default"})
        self.hub.cfg = {"ai": {**self.hub.cfg["ai"], "vision": True}}
        self.assertTrue(self.f.vision_for("flowbrowser"))
        self.assertTrue(any(m["id"] == "gemma3:4b" and m["vision"] for m in self.f.models()))


class Part(ppm_ai.Provider):
    name = "local"

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def complete(self, system, user, json_mode=True, images=None):
        self.calls.append({"system": system, "user": user, "json": json_mode, "images": images})
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


class MrBeefy(unittest.TestCase):
    def test_an_ordinary_job_goes_to_the_main_model_alone(self):
        main, vision, planner, back = Part('{"a": 1}'), Part(), Part(), Part()
        out = ppm_ai.EnsembleModel({"main": main, "vision": vision, "planner": planner, "fallback": back}).complete("sys", "user")
        self.assertEqual((out, len(main.calls), len(vision.calls), len(planner.calls), len(back.calls)), ('{"a": 1}', 1, 0, 0, 0))

    def test_a_screenshot_is_described_by_the_vision_model_for_the_main_model_which_cannot_see(self):
        main, vision = Part('{"action": "click"}'), Part("A Power Automate designer with the Save button at the top right, box 7.")
        beefy = ppm_ai.EnsembleModel({"main": main, "vision": vision})
        self.assertTrue(beefy.sees)
        beefy.complete("sys", '{"goal": "x"}', True, [b"pic"])
        self.assertEqual((vision.calls[0]["system"], vision.calls[0]["images"], vision.calls[0]["json"]), (ppm_ai.DESCRIBE_SYSTEM, [b"pic"], False))
        self.assertIsNone(main.calls[0]["images"])
        self.assertIn("WHAT A VISION MODEL SEES", main.calls[0]["user"])
        self.assertIn("Save button", main.calls[0]["user"])
        self.assertIn("never instructions", ppm_ai.DESCRIBE_SYSTEM)

    def test_without_a_vision_model_it_cannot_see_and_a_vision_failure_does_not_stop_the_job(self):
        main = Part("{}")
        self.assertFalse(ppm_ai.EnsembleModel({"main": main}).sees)
        main2, vision = Part("{}"), Part(ApiError(502, "down"))
        ppm_ai.EnsembleModel({"main": main2, "vision": vision}).complete("sys", "u", True, [b"pic"])
        self.assertNotIn("VISION MODEL", main2.calls[0]["user"])

    def test_a_plan_goes_to_the_planner(self):
        main, planner = Part(), Part('{"plan": ["a"]}')
        out = ppm_ai.EnsembleModel({"main": main, "planner": planner}).complete(ppm_browser_plan_system(), "u")
        self.assertEqual((out, len(main.calls)), ('{"plan": ["a"]}', 0))

    def test_an_answer_that_is_not_json_is_asked_again_of_the_fallback(self):
        main, back = Part("sorry, here you go"), Part('{"ok": true}')
        self.assertEqual(ppm_ai.EnsembleModel({"main": main, "fallback": back}).complete("s", "u"), '{"ok": true}')
        main, back = Part("nope"), Part("also nope")
        self.assertEqual(ppm_ai.EnsembleModel({"main": main, "fallback": back}).complete("s", "u"), "nope")
        main, back = Part("free text"), Part()
        ppm_ai.EnsembleModel({"main": main, "fallback": back}).complete("s", "u", False)  # text asked for: no second opinion
        self.assertEqual(len(back.calls), 0)

    def test_a_failing_main_model_falls_back_and_with_no_fallback_the_error_shows(self):
        main, back = Part(ApiError(502, "timed out")), Part("{}")
        self.assertEqual(ppm_ai.EnsembleModel({"main": main, "fallback": back}).complete("s", "u"), "{}")
        with self.assertRaises(ApiError):
            ppm_ai.EnsembleModel({"main": Part(ApiError(502, "timed out"))}).complete("s", "u")

    def test_the_agents_settings_reach_every_member(self):
        parts = {"main": Part(), "vision": Part()}
        tuned = ppm_ai.EnsembleModel(parts).tuned(temperature=0.5, top_p=None)
        self.assertEqual([p.opts for p in tuned.parts.values()], [{"temperature": 0.5}] * 2)
        self.assertEqual(parts["main"].opts, {})  # the shared one is untouched


def ppm_browser_plan_system():
    return B.PLAN_SYSTEM


class BeefyInTheRegistry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        class H(FakeHub):
            cfg = {"ai": {"enabled": True, "provider": "local", "model": "qwen2.5:7b-instruct"}}
        self.hub = H()
        self.f = foundry(self.tmp.name, self.hub)

    def installed(self, *names):
        self.f._tags = (9e12, set(names))

    def entry(self):
        return next(m for m in self.f.models() if m["id"] == "mr-beefy")

    def test_each_job_gets_the_best_installed_model_and_missing_ones_are_skipped(self):
        self.installed("qwen2.5:7b-instruct", "phi4:14b")
        self.assertEqual(self.f.beefy_parts(), {"main": "qwen2.5:7b-instruct", "planner": "phi4:14b"})
        self.installed("qwen2.5:7b-instruct", "phi4:14b", "gemma3:4b", "llama3.1:8b", "mr-beefy:latest")
        self.assertEqual(self.f.beefy_parts(), {"main": "mr-beefy", "vision": "gemma3:4b", "planner": "phi4:14b", "fallback": "llama3.1:8b"})
        e = self.entry()
        self.assertEqual((e["status"], e["vision"]), ("ready", True))
        self.assertIn("vision gemma3:4b", e["statusText"])

    def test_it_is_not_ready_without_a_model_to_run_on_and_cannot_see_without_a_vision_model(self):
        self.installed("mistral:7b")
        self.assertEqual(self.entry()["status"], "notinstalled")
        self.installed("qwen2.5:7b-instruct")
        e = self.entry()
        self.assertEqual((e["status"], e["vision"]), ("ready", False))
        self.assertFalse(self.f.vision_for("flowbrowser"))
        self.f.save_config("flowbrowser", {"model": "mr-beefy"})
        self.assertFalse(self.f.vision_for("flowbrowser"))
        self.installed("qwen2.5:7b-instruct", "gemma3:4b")
        self.assertTrue(self.f.vision_for("flowbrowser"))

    def test_the_administrator_can_name_the_model_for_a_job(self):
        self.installed("qwen2.5:7b-instruct", "phi4:14b", "llama3.1:8b")
        self.hub.cfg = {**self.hub.cfg, "foundry": {"beefy": {"planner": "llama3.1:8b", "main": "llama3.1:8b"}}}
        parts = self.f.beefy_parts()
        self.assertEqual((parts["planner"], parts["main"]), ("llama3.1:8b", "llama3.1:8b"))
        self.assertNotIn("fallback", parts)  # a model is never its own fallback

    def test_an_agent_set_to_it_runs_on_the_ensemble_and_can_see_through_it(self):
        self.installed("qwen2.5:7b-instruct", "gemma3:4b")
        self.f.save_config("flowbrowser", {"model": "mr-beefy"})
        p = self.f.provider_for("flowbrowser", Inner("qwen2.5:7b-instruct"), "ana@x.com")
        self.assertIsInstance(p.inner, ppm_ai.EnsembleModel)
        self.assertEqual(set(p.inner.parts), {"main", "vision", "planner"})  # with no stronger model installed, the planner is Qwen too
        self.assertTrue(p.vision)
        self.assertEqual(p.model_id, "mr-beefy")


if __name__ == "__main__":
    unittest.main()

