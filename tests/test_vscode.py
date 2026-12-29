"""Triage through VS Code (ppm_vscode): the question queue, the read step, the answer, the knowledge base and who may call the bridge."""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_vscode as V  # noqa: E402
import server  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

TEXT = "Does Jane Doe have recording and transcription rights in Teams? Is she in the group?"


class FakeAuth:
    def token(self, scope):
        return "t"


def make(tmp, enabled=True):
    hub = Hub({"triage": {"vscode": {"enabled": enabled}}, "tenant": {}}, tmp)
    hub.error = None
    hub.auth = FakeAuth()
    return hub


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.hub = make(self.tmp)
        self.b = self.hub.vscode

    def tearDown(self):
        self._tmp.cleanup()

    def saved(self):
        return self.hub.triage(TEXT, who="admin@example.com")["saved"]["id"]

    def test_the_question_is_saved_and_nothing_is_guessed_before_vscode_answers(self):
        out = self.hub.triage(TEXT, who="admin@example.com")
        self.assertEqual((out["engine"], out["hypotheses"], out["state"]), ("vscode", [], "done"))
        self.assertEqual(self.hub.triage_store.get(out["saved"]["id"])["person"]["name"], TEXT[:60])

    def test_a_question_is_queued_claimed_read_and_answered(self):
        rid = self.saved()
        self.assertEqual(self.hub.investigate(rid)["state"], "queued")
        job = self.b.claim()
        self.assertEqual((job["id"], self.hub.investigation(rid)["state"]), (rid, "running"))
        self.assertIn(TEXT, job["request"])
        self.assertIsNone(self.b.claim())  # a question is handed out once
        with mock.patch("ppm_read.read", return_value={"value": [{"displayName": "G"}]}):
            r = self.b.read(rid, {"url": "https://graph.microsoft.com/v1.0/groups", "say": "find the group"})
        self.assertEqual(r["state"], "ok")
        self.b.finish(rid, {"summary": "No. She is not in the group.", "confidence": "high", "areas": [{"title": "Not a member", "verdict": "likely", "why": "x", "evidence": [1]}]})
        v = self.hub.investigation(rid)
        self.assertEqual((v["state"], v["final"]["areas"][0]["evidence"], len(v["steps"])), ("done", [1], 1))
        self.assertEqual(self.hub.triage_store.get(rid)["result"]["agent"]["state"], "done")  # kept with the saved triage

    def test_a_read_outside_the_microsoft_hosts_is_refused_and_recorded(self):
        rid = self.saved()
        self.hub.investigate(rid)
        self.b.claim()
        r = self.b.read(rid, {"url": "https://evil.example/x"})
        self.assertEqual(r["state"], "error")
        self.assertIn("allowed", r["text"])

    def test_the_model_can_read_what_platform_manager_has_already_collected(self):
        rid = self.saved()
        self.hub.investigate(rid)
        self.b.claim()
        self.hub.data["platform"] = {"flows": [{"id": "f1", "name": "Invoice approval", "envName": "Sales", "state": "Started", "ownerId": "u1", "connectors": ["shared_office365"], "failed28": 3},
                                               {"id": "f2", "name": "Quiet flow", "envName": "Sales", "state": "Stopped", "ownerId": "u2", "connectors": []}],
                                     "connections": [{"id": "c1", "connector": "shared_sql", "status": "Error", "createdByUpn": "jane@example.com"}, {"id": "c2", "connector": "shared_sql", "status": "Connected"}]}
        with mock.patch.object(self.hub, "_directory", return_value={"u1": {"upn": "jane@example.com", "name": "Jane"}}), mock.patch("ppm_read.read", side_effect=AssertionError("no Microsoft call")):
            r = self.b.read(rid, {"url": "pm://flows?owner=jane@example.com&failing=1"})
            out = json.loads(r["text"])
            self.assertEqual((r["state"], out["matched"], out["rows"][0]["name"], out["rows"][0]["ownerUpn"]), ("ok", 1, "Invoice approval", "jane@example.com"))
            self.assertEqual(json.loads(self.b.read(rid, {"url": "pm://connections?status=Error&connector=sql"})["text"])["matched"], 1)
            self.assertEqual(self.b.read(rid, {"url": "pm://flows?contains=nothing+like+this"})["state"], "none")
            self.assertEqual(self.b.read(rid, {"url": "pm://secrets"})["state"], "error")
            self.assertEqual(self.b.read(rid, {"url": "pm://sources"})["state"], "ok")
        with mock.patch.object(self.hub, "person_profile", return_value={"upn": "jane@example.com", "licences": ["E5"], "workbook": ["x"]}):
            p = self.b.read(rid, {"url": "pm://person?upn=jane@example.com"})
        self.assertEqual(p["state"], "ok")
        self.assertNotIn("workbook", p["text"])
        self.hub.data.pop("platform")
        self.assertEqual(self.b.read(rid, {"url": "pm://apps"})["state"], "none")  # nothing collected yet is said, not guessed

    def test_a_confident_answer_adds_to_the_knowledge_base_but_never_a_person(self):
        rid = self.saved()
        self.hub.investigate(rid)
        self.b.claim()
        with mock.patch("ppm_read.read", return_value={}):
            self.b.read(rid, {"url": "https://graph.microsoft.com/v1.0/groups"})
            self.b.read(rid, {"url": "https://graph.microsoft.com/v1.0/users"})
        k = {"topic": "Teams recording rights", "found": ["Rights come from a group named for recording", "A Teams licence alone does not grant them"], "how": "group search", "unreadable": "policy assignment"}
        self.b.finish(rid, {"summary": "Yes", "confidence": "high", "areas": [], "learn": k})
        kb = self.b.kb.entries()
        self.assertEqual([e["topic"] for e in kb], ["Teams recording rights"])
        self.assertEqual(self.hub.investigation(rid)["final"]["knowledge"], "Teams recording rights")
        self.assertEqual(self.hub.triage_store.get(rid)["cause"], "Teams recording rights")
        rid2 = self.saved()
        self.hub.investigate(rid2)
        self.b.claim()
        with mock.patch("ppm_read.read", return_value={}):
            self.b.read(rid2, {"url": "https://graph.microsoft.com/v1.0/groups"})
            self.b.read(rid2, {"url": "https://graph.microsoft.com/v1.0/users"})
        self.b.finish(rid2, {"summary": "Yes", "confidence": "high", "learn": {"topic": "About a person", "found": ["jane.doe@example.com has the right"]}})
        self.assertEqual(len(self.b.kb.entries()), 1)  # a finding that names a person is refused

    def test_a_low_confidence_answer_adds_nothing(self):
        rid = self.saved()
        self.hub.investigate(rid)
        self.b.claim()
        self.b.finish(rid, {"summary": "Unclear", "confidence": "low", "learn": {"topic": "Some topic here", "found": ["a finding that is long enough"]}})
        self.assertEqual(self.b.kb.entries(), [])

    def test_hints_share_wording_with_the_question_and_only_then(self):
        self.b.kb.add({"topic": "Teams recording rights", "found": ["Rights come from a group named for transcription and recording"], "how": "", "unreadable": "", "confidence": "high", "date": "2026-12-08"})
        self.assertTrue(self.b.hints(TEXT))
        self.assertEqual(self.b.hints("Flow suspended in the Sales environment"), [])

    def test_an_unanswered_question_times_out_and_says_what_to_do(self):
        rid = self.saved()
        self.hub.investigate(rid)
        self.b.wait = 0
        v = self.hub.investigation(rid)
        self.assertEqual(v["state"], "failed")
        self.assertIn("VS Code", v["error"])

    def test_the_old_cause_matching_no_longer_pulls_in_unrelated_earlier_triages(self):
        a = self.saved()
        self.hub.triage_store.update(a, {"cause": "Guest re-authentication", "note": "lengthen the sign-in frequency"})
        self.assertEqual(self.hub.triage_store.similar({"hypotheses": [], "person": {}}, text="Flow suspended in the Sales environment"), [])

    def test_off_by_default_and_not_in_demo(self):
        self.assertFalse(make(self.tmp, enabled=False).vscode.enabled)
        self.assertFalse(Hub({"triage": {"vscode": {"enabled": True}}}, self.tmp, demo=True).vscode.enabled)


class RouteTests(unittest.TestCase):
    """The bridge answers only with the token, and only to this PC."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        hub = make(self._tmp.name)
        server.Handler.hub, server.Handler.networks, server.Handler.sso, server.Handler.sso_error, server.Handler.fixed_user = hub, [__import__("ipaddress").ip_network("0.0.0.0/0")], None, None, None
        self.hub = hub
        self.srv = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def call(self, method, path, token=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = "Bearer " + token
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def test_no_token_or_a_wrong_token_is_refused_and_the_right_one_works(self):
        self.assertEqual(self.call("GET", "/bridge/next")[0], 401)
        self.assertEqual(self.call("GET", "/bridge/next", "wrong")[0], 401)
        self.assertEqual(self.call("GET", "/bridge/next", self.hub.vscode.token), (200, {"job": None}))

    def test_a_question_goes_through_the_routes(self):
        rid = self.hub.triage(TEXT)["saved"]["id"]
        self.hub.investigate(rid)
        t = self.hub.vscode.token
        s, j = self.call("GET", "/bridge/next", t)
        self.assertEqual(j["job"]["id"], rid)
        self.assertEqual(self.call("POST", f"/bridge/{rid}/result", t, {"summary": "No.", "confidence": "low"})[0], 200)
        self.assertEqual(self.hub.investigation(rid)["state"], "done")
        self.assertEqual(self.call("POST", "/bridge/not-an-id/read", t, {"url": "https://graph.microsoft.com/x"})[0], 404)

    def test_it_is_not_there_when_switched_off(self):
        server.Handler.hub = make(self._tmp.name, enabled=False)
        self.assertEqual(self.call("GET", "/bridge/next", "x")[0], 404)


if __name__ == "__main__":
    unittest.main()
