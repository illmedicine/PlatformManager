"""The Triage investigator (ppm_agent): aliases, tool arguments, the loop and what it accepts from a model."""
import json
import os
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_agent as A  # noqa: E402
from ppm_hub import Hub  # noqa: E402


class Scripted:
    """A model that answers from a list and remembers what it was sent."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    def complete(self, system, user, json_mode=True, images=None):
        self.sent.append(user)
        a = self.answers.pop(0) if self.answers else "{}"
        return a if isinstance(a, str) else json.dumps(a)


def call(tool, args=None, thought="why"):
    return {"thought": thought, "action": {"tool": tool, "args": args or {}}}


FINAL = {"final": {"summary": "Guests are refused for sign-in frequency.", "confidence": "medium", "askUser": ["Since when?"],
                   "areas": [{"title": "Sign-in frequency", "verdict": "likely", "why": "Step 1.", "evidence": [1, 9], "investigate": ["Open the policy"]},
                             {"title": "Idle timeout", "verdict": "likely", "why": "Guess.", "evidence": [], "investigate": []}]}}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)

    def env(self, text="Show me guests that keep being asked to sign in again"):
        return A.Env(self.hub, None, self.hub.triage_store, text, "x")

    def run_loop(self, model, text="Show me guests that keep being asked to sign in again", seconds=30):
        env = self.env(text)
        return A.investigate(env, model, {"hypotheses": []}, time.time() + seconds, lambda j: None, {}), env


class AliasTests(unittest.TestCase):
    def test_names_in_every_spelling_and_addresses_never_reach_the_model(self):
        a = A.Aliases()
        al = a.add(name="Brandon Shultz")
        a.fill(a.people[al], "id1", "Brandon Schultz", "brandon.schultz_x#EXT#@t.com", "brandon@x.com")
        text = a.scrub("Brandon Shultz and Brandon Schultz (brandon@x.com, brandon.schultz_x#EXT#@t.com) wrote to someone@else.org")
        self.assertEqual(text, f"{al} and {al} ({al}, {al}) wrote to an address")
        self.assertEqual(a.shown(), {al: "Brandon Schultz"})


class ToolTests(Base):
    def test_the_report_is_scrubbed_before_the_model_reads_it(self):
        e = self.env("Brandon Shultz and dana@x.com cannot sign in; the Invoice Approval flow fails")
        self.assertNotIn("Brandon", e.report)
        self.assertNotIn("dana@x.com", e.report)
        self.assertIn("person-1", e.report)

    def test_arguments_are_checked_not_trusted(self):
        e = self.env()
        bad = [{"user_type": "everyone"}, {"kind": "all"}, {"error_code": "70043; drop"}, {"error_code": True}, {"app": "x' or 1 eq 1 or appDisplayName eq '"}]
        for args in bad:
            self.assertEqual(A.t_signin_search(e, args)[0], "error", args)
        self.assertEqual(A.t_signin_search(e, {"hours": 9999, "limit": 10 ** 9})[0], "ok")  # out-of-range numbers are clamped
        self.assertEqual(A.t_platform_inventory(e, {"focus": "secrets"})[0], "error")
        self.assertEqual(A.t_find_person(e, {"query": "ab"})[0], "error")

    def test_the_demo_tools_return_text_with_no_addresses(self):
        e = self.env("Brandon Shultz cannot open Teams")
        for tool, args in (("find_person", {"query": "Brandon Shultz"}), ("person_signins", {"person": "person-1"}), ("guest_signin_frequency", {}), ("conditional_access_policies", {}),
                           ("idle_session_settings", {}), ("service_health", {"product": "powerautomate"}), ("platform_inventory", {"focus": "flows"}), ("data_sources", {}), ("past_cases", {"query": "flows keep failing"})):
            state, text = A.FUNCS[tool](e, args)
            self.assertIn(state, ("ok", "none"), tool)
            self.assertNotIn("@", e.aliases.scrub(text), tool)

    def test_a_person_is_found_through_their_alias(self):
        e = self.env("Brandon Shultz cannot open Teams")
        state, text = A.t_person_signins(e, {"person": "person-1"})
        self.assertEqual(state, "ok")
        self.assertNotIn("Brandon", e.aliases.scrub(text))
        self.assertEqual(A.t_person_signins(e, {"person": "person-9"})[0], "error")


class LoopTests(Base):
    def test_it_runs_a_check_then_finishes_and_unsupported_evidence_is_downgraded(self):
        model = Scripted(call("guest_signin_frequency"), FINAL)
        job, _ = self.run_loop(model)
        self.assertEqual(job["state"], "done")
        self.assertEqual([(s["n"], s["tool"], s["state"]) for s in job["steps"]], [(1, "guest_signin_frequency", "ok")])
        a, b = job["final"]["areas"]
        self.assertEqual((a["verdict"], a["evidence"]), ("likely", [1]))  # step 9 does not exist
        self.assertEqual((b["verdict"], b["evidence"]), ("unverified", []))  # a guess with no check behind it
        self.assertIn("stepsLeft", model.sent[1])
        self.assertIn('"n": 1', model.sent[1])

    def test_a_conclusion_before_any_evidence_is_sent_back_once(self):
        model = Scripted(FINAL, call("guest_signin_frequency"), FINAL)
        job, _ = self.run_loop(model)
        self.assertEqual([s["tool"] for s in job["steps"]], ["guest_signin_frequency"])
        self.assertIn("Not accepted yet", model.sent[1])
        self.assertEqual((job["state"], job["final"]["confidence"]), ("done", "medium"))
        again, _ = self.run_loop(Scripted(FINAL, FINAL))  # asked once only: a model that insists is heard
        self.assertEqual((again["state"], again["final"]["confidence"], again["steps"]), ("done", "low", []))

    def test_an_unknown_tool_and_a_repeat_are_answered_not_run(self):
        model = Scripted(call("drop_tables"), call("data_sources"), call("data_sources"), FINAL)
        job, _ = self.run_loop(model)
        self.assertEqual([s["state"] for s in job["steps"]], ["error", "ok", "error"])
        self.assertIn("Already run in step 2", job["steps"][2]["summary"])
        self.assertEqual(job["state"], "done")

    def test_a_model_that_never_answers_validly_ends_the_investigation_without_breaking_it(self):
        job, _ = self.run_loop(Scripted("not json", "still not json", "nope"))
        self.assertEqual(job["state"], "failed")
        self.assertTrue(job["error"])

    def test_it_stops_at_the_step_limit_and_asks_for_a_final_answer(self):
        model = Scripted(*[call("platform_inventory", {"focus": f}) for f in ("flows", "connections", "environments", "dlp", "apps")], call("data_sources"), call("service_health"), call("conditional_access_policies"), FINAL)
        job, _ = self.run_loop(model)
        self.assertEqual(len(job["steps"]), A.MAX_STEPS)
        self.assertEqual(job["state"], "done")
        self.assertIn('"stepsLeft": 0', model.sent[-1])

    def test_the_model_is_never_sent_a_name_or_an_address(self):
        model = Scripted(call("person_signins", {"person": "person-1"}), FINAL)
        _, env = self.run_loop(model, "Brandon Shultz (brandon.schultz@partner.example) cannot open Teams")
        blob = "\n".join(model.sent)
        for secret in ("Brandon", "Schultz", "Shultz", "brandon.schultz"):
            self.assertNotIn(secret, blob)
        self.assertIn("person-1", blob)
        self.assertEqual(list(env.aliases.shown().values())[0], "Brandon Schultz")  # the page shows the real name

    def test_the_time_limit_is_honoured(self):
        model = Scripted(call("data_sources"), FINAL)
        job, _ = self.run_loop(model, seconds=-1)
        self.assertEqual(job["steps"], [])


class FinalTests(unittest.TestCase):
    def test_only_the_expected_shape_survives(self):
        steps = [{"n": 1, "state": "ok"}, {"n": 2, "state": "forbidden"}]
        f = A.clean_final({"summary": "s", "confidence": "certain", "extra": 1, "areas": [{"title": "t", "verdict": "confirmed", "why": "w", "evidence": [1, 2], "investigate": ["a"] * 9, "x": 1}, "junk", {"verdict": "likely"}]}, steps)
        self.assertEqual(f["confidence"], "")
        self.assertEqual(len(f["areas"]), 1)
        self.assertEqual((f["areas"][0]["verdict"], f["areas"][0]["evidence"], len(f["areas"][0]["investigate"])), ("unverified", [1], 4))  # the model may not say confirmed
        self.assertNotIn("extra", f)


if __name__ == "__main__":
    unittest.main()
