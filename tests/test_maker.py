import json
import os
import sys
import tempfile
import unittest
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_maker as M  # noqa: E402
from ppm_http import ApiError  # noqa: E402

ENV = "Default-1234"
ANA = {"upn": "ana@example.com"}
SCHEMA = "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#"
BASIC = {"$schema": SCHEMA, "contentVersion": "1.0.0.0", "parameters": {}, "outputs": {}, "triggers": {"manual": {"type": "Request", "kind": "Button", "inputs": {"schema": {"type": "object", "properties": {}}}}},
         "actions": {"Compose": {"type": "Compose", "inputs": "hello", "runAfter": {}}}}


def with_connector(name="shared_office365users"):
    d = json.loads(json.dumps(BASIC))
    d["actions"]["Profile"] = {"type": "OpenApiConnection", "inputs": {"host": {"connectionName": name, "operationId": "MyProfile_V2"}, "parameters": {}}, "runAfter": {"Compose": ["Succeeded"]}}
    return d


class FakeDv:
    """Stands in for Dataverse: records every call and keeps workflows and connection references in memory."""

    def __init__(self):
        self.calls, self.flows, self.refs, self.fail_workflow_post = [], {}, {}, False
        self.users = [{"systemuserid": "u-ana", "isdisabled": False, "domainname": "ana@example.com"}]

    def instance(self, env):
        return "https://org.crm.dynamics.com", "Default"

    def call(self, method, inst, path, caller=None, body=None, headers=None, retries=0):
        base = path.split("?")[0]
        self.calls.append((method, base, caller, body, headers or {}))
        if base == "systemusers" and method == "GET":
            return 200, {"value": self.users}, {}
        if base.startswith("systemusers("):
            return 200, {"fullname": "Ana", "domainname": "ana@example.com"}, {}
        if base == "solutions":
            return 200, {"value": [{"uniquename": "Default", "friendlyname": "Default"}, {"uniquename": "Team", "friendlyname": "Team flows"}]}, {}
        if base == "connectionreferences":
            if method == "POST":
                rid = str(uuid.uuid4())
                self.refs[rid] = body
                return 201, {"connectionreferenceid": rid}, {}
            return 200, {"value": [{"connectionreferenceid": r} for r, b in self.refs.items()]}, {}
        if base.startswith("connectionreferences("):
            self.refs.pop(base[len("connectionreferences("):-1], None)
            return 204, {}, {}
        if base == "workflows" and method == "POST":
            if self.fail_workflow_post:
                raise ApiError(400, "HTTP 400: nope")
            fid = str(uuid.uuid4())
            self.flows[fid] = {"workflowid": fid, "statecode": 0, "modifiedon": "2026-11-23T00:00:00Z", "createdon": "2026-11-23T00:00:00Z", **body}
            return 201, dict(self.flows[fid]), {}
        if base == "workflows" and method == "GET":
            return 200, {"value": [f for f in self.flows.values()]}, {}
        if base.startswith("workflows("):
            fid = base[len("workflows("):-1]
            if method == "GET":
                return 200, dict(self.flows[fid]), {}
            if method == "PATCH":
                self.flows[fid].update(body)
                return 204, {}, {}
            if method == "DELETE":
                self.flows.pop(fid)
                return 204, {}, {}
        raise AssertionError(f"unexpected call {method} {path}")


class Provider:
    name = "fake"

    def __init__(self, answer):
        self.answer, self.sent = answer, []

    def complete(self, system, user, json_mode=True):
        self.sent.append(user)
        return json.dumps(self.answer)


class Hub:
    demo = False

    def __init__(self, provider=None, **cfg):
        self.data_dir = tempfile.mkdtemp()
        self.cfg = {"makerApi": {"enabled": True, "environments": [ENV], **cfg}}
        self.data = {"platform": {"environments": [{"id": ENV, "name": "Default"}], "connections": [
            {"id": "c1", "env": ENV, "connector": "shared_office365users", "name": "ana", "createdByUpn": "Ana@example.com", "status": "Connected"},
            {"id": "c2", "env": ENV, "connector": "shared_teams", "name": "bob", "createdByUpn": "bob@example.com", "status": "Connected"}]}}
        self._p = provider

    def provider(self, who=None, agent=None):
        if self._p is None:
            raise ApiError(400, "AI is off.")
        return self._p


def make(provider=None, **cfg):
    hub, dv = Hub(provider, **cfg), FakeDv()
    return M.Service(hub, dv), dv, hub


class Access(unittest.TestCase):
    def test_it_is_off_unless_switched_on_and_needs_a_signed_in_person_and_a_connected_environment(self):
        svc, _, hub = make()
        hub.cfg["makerApi"]["enabled"] = False
        with self.assertRaises(ApiError):
            svc.flows(ANA, ENV)
        hub.cfg["makerApi"]["enabled"] = True
        for who in ({}, {"upn": "ana@example.com", "local": True}, {"upn": "not a name"}):
            with self.assertRaises(ApiError):
                svc.flows(who, ENV)
        with self.assertRaises(ApiError):
            svc.flows(ANA, "Other-env")
        hub.demo = True
        with self.assertRaises(ApiError):
            svc.flows(ANA, ENV)

    def test_the_environments_default_to_the_dataverse_modules(self):
        svc, _, hub = make()
        hub.cfg = {"makerApi": {"enabled": True}, "modules": {"dataverse": {"environments": [ENV]}}}
        self.assertEqual([e["id"] for e in svc.status(ANA)["environments"]], [ENV])


class Acting(unittest.TestCase):
    def test_every_call_is_made_on_behalf_of_the_person_and_the_person_in_the_sign_in_name_is_preferred(self):
        svc, dv, _ = make()
        dv.users = [{"systemuserid": "u-cloud", "isdisabled": False, "domainname": "ana@other.onmicrosoft.com"}, {"systemuserid": "u-ana", "isdisabled": False, "domainname": "Ana@example.com"}]
        svc.flows(ANA, ENV)
        self.assertEqual(svc.whoami(ANA, ENV)["userId"], "u-ana")
        calls = [c for c in dv.calls if c[1] != "systemusers" or c[2]]
        self.assertTrue(calls and all(c[2] == "u-ana" for c in calls))

    def test_a_person_with_no_user_in_the_environment_cannot_build_there(self):
        svc, dv, _ = make()
        dv.users = [{"systemuserid": "u-x", "isdisabled": True, "domainname": "ana@example.com"}]
        with self.assertRaises(ApiError) as e:
            svc.flows(ANA, ENV)
        self.assertEqual(e.exception.status, 403)


class Creating(unittest.TestCase):
    def test_a_flow_is_created_off_as_a_cloud_flow_and_the_audit_names_the_person(self):
        svc, dv, hub = make()
        r = svc.create(ANA, ENV, "Notify me", BASIC, solution="Team")
        self.assertEqual((r["on"], r["connections"]), (False, []))
        post = next(c for c in dv.calls if c[0] == "POST" and c[1] == "workflows")
        self.assertEqual((post[3]["category"], post[3]["statecode"], post[2], post[4]["MSCRM.SolutionUniqueName"]), (5, 0, "u-ana", "Team"))
        data = json.loads(post[3]["clientdata"])
        self.assertEqual(data["properties"]["definition"]["parameters"]["$connections"]["type"], "Object")
        with open(os.path.join(hub.data_dir, "maker-audit.jsonl"), encoding="utf-8") as fh:
            rec = json.loads(fh.readline())
        self.assertEqual((rec["who"], rec["action"], rec["name"]), ("ana@example.com", "create", "Notify me"))

    def test_a_connector_gets_an_empty_connection_reference_and_says_whether_the_person_has_a_connection(self):
        svc, dv, _ = make()
        r = svc.create(ANA, ENV, "Profile", with_connector())
        self.assertEqual(r["connections"], [{"connector": "shared_office365users", "yours": True}])
        ref = next(iter(dv.refs.values()))
        self.assertNotIn("connectionid", ref)
        self.assertEqual(ref["connectorid"], "/providers/Microsoft.PowerApps/apis/shared_office365users")
        data = json.loads(next(iter(dv.flows.values()))["clientdata"])
        logical = data["properties"]["connectionReferences"]["shared_office365users"]["connection"]["connectionReferenceLogicalName"]
        self.assertEqual(logical, ref["connectionreferencelogicalname"])
        self.assertFalse(svc.create(ANA, ENV, "Teams", with_connector("shared_teams"))["connections"][0]["yours"])  # the only Teams connection is Bob's

    def test_a_connection_reference_is_removed_when_the_flow_cannot_be_created(self):
        svc, dv, _ = make()
        dv.fail_workflow_post = True
        with self.assertRaises(ApiError):
            svc.create(ANA, ENV, "Profile", with_connector())
        self.assertEqual(dv.refs, {})

    def test_bad_definitions_names_and_too_many_flows_are_refused(self):
        svc, _, _ = make(createPerHour=2)
        for bad in (None, {"actions": {}}, {**BASIC, "triggers": {}}):
            with self.assertRaises(ApiError):
                svc.create(ANA, ENV, "x", bad)
        for name in ("", "a\nb", "x" * 101):
            with self.assertRaises(ApiError):
                svc.create(ANA, ENV, name, BASIC)
        svc.create(ANA, ENV, "one", BASIC)
        svc.create(ANA, ENV, "two", BASIC)
        with self.assertRaises(ApiError) as e:
            svc.create(ANA, ENV, "three", BASIC)
        self.assertEqual(e.exception.status, 429)

    def test_prepare_definition_names_the_connection_reference_and_leaves_the_original_alone(self):
        orig = with_connector()
        d = M.prepare_definition(orig)
        host = d["actions"]["Profile"]["inputs"]["host"]
        self.assertEqual(host["apiId"], "/providers/Microsoft.PowerApps/apis/shared_office365users")
        self.assertNotIn("apiId", orig["actions"]["Profile"]["inputs"]["host"])
        self.assertEqual(M.used_connectors(d), {"shared_office365users"})


class Changing(unittest.TestCase):
    def flow(self, svc, definition=BASIC):
        return svc.create(ANA, ENV, "My flow", definition)["id"]

    def test_turning_on_and_changing_need_the_flows_name_and_a_changed_flow_is_backed_up_and_read_back(self):
        svc, dv, hub = make()
        fid = self.flow(svc)
        with self.assertRaises(ApiError):
            svc.set_state(ANA, ENV, fid, True, "wrong")
        self.assertTrue(svc.set_state(ANA, ENV, fid, True, "My flow")["on"])
        new = json.loads(json.dumps(BASIC))
        new["actions"]["Two"] = {"type": "Compose", "inputs": "2", "runAfter": {"Compose": ["Succeeded"]}}
        with self.assertRaises(ApiError) as e:
            svc.update(ANA, ENV, fid, new, "My flow")  # on: not accepted until it is turned off
        self.assertEqual(e.exception.status, 409)
        out = svc.update(ANA, ENV, fid, new, "My flow", turn_off=True)
        self.assertEqual((out["verified"], out["wasOn"]), (True, True))
        self.assertEqual(dv.flows[fid]["statecode"], 0)
        self.assertTrue(os.path.exists(os.path.join(hub.data_dir, "flow-backups", out["backup"] + ".json")))
        self.assertIn("Two", svc.get_flow(ANA, ENV, fid)["definition"]["actions"])

    def test_a_change_that_brings_in_a_connector_the_flow_does_not_have_is_refused(self):
        svc, _, _ = make()
        fid = self.flow(svc)
        with self.assertRaises(ApiError) as e:
            svc.update(ANA, ENV, fid, with_connector(), "My flow")
        self.assertIn("shared_office365users", str(e.exception))

    def test_the_ai_proposes_the_person_reviews_and_the_apply_is_bound_to_that_person_and_that_version(self):
        changed = json.loads(json.dumps(BASIC))
        changed["actions"]["Note"] = {"type": "Compose", "inputs": "added", "runAfter": {"Compose": ["Succeeded"]}}
        prov = Provider({"summary": "Adds a note", "changes": [{"title": "Add Note", "why": "asked"}], "definition": changed, "needsPerson": [], "risks": []})
        svc, dv, _ = make(prov)
        fid = self.flow(svc)
        r = svc.propose(ANA, ENV, fid, "add a note step")
        self.assertEqual(r["proposal"]["diff"]["added"], ["Note"])
        self.assertIn("add a note step", prov.sent[0])
        with self.assertRaises(ApiError):
            svc.apply({"upn": "bob@example.com"}, r["proposal"]["id"], "My flow")  # not Bob's proposal
        dv.flows[fid]["clientdata"] = json.dumps({"properties": {"connectionReferences": {}, "definition": {**BASIC, "contentVersion": "9.9.9.9"}}})
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, r["proposal"]["id"], "My flow")  # someone edited the flow after the proposal
        self.assertEqual(e.exception.status, 409)
        dv.flows[fid]["clientdata"] = json.dumps({"properties": {"connectionReferences": {}, "definition": M.prepare_definition(BASIC)}})
        r = svc.propose(ANA, ENV, fid, "add a note step")
        out = svc.apply(ANA, r["proposal"]["id"], "My flow")
        self.assertTrue(out["verified"])
        with self.assertRaises(ApiError):
            svc.apply(ANA, r["proposal"]["id"], "My flow")  # used once

    def test_a_proposal_that_adds_a_connector_or_removes_the_trigger_is_rejected_and_without_a_model_there_is_no_proposal(self):
        bad = Provider({"summary": "x", "changes": [], "definition": with_connector(), "needsPerson": [], "risks": []})
        svc, _, _ = make(bad)
        fid = self.flow(svc)
        with self.assertRaises(ApiError) as e:
            svc.propose(ANA, ENV, fid, "read my profile")
        self.assertEqual(e.exception.status, 422)
        svc2, _, _ = make(None)
        fid2 = self.flow(svc2)
        with self.assertRaises(ApiError):
            svc2.propose(ANA, ENV, fid2, "anything")

    def test_a_flow_that_is_not_in_dataverse_gets_a_clear_message(self):
        svc, dv, _ = make(Provider({}))
        orig = dv.call

        def missing(method, inst, path, **kw):
            if path.startswith("workflows(") and method == "GET":
                raise ApiError(404, "HTTP 404: Does not exist")
            return orig(method, inst, path, **kw)
        dv.call = missing
        with self.assertRaises(ApiError) as e:
            svc.propose(ANA, ENV, str(uuid.uuid4()), "change it")
        self.assertIn("not in a solution", str(e.exception))


class SmallModelSlips(unittest.TestCase):
    def bad(self):
        d = json.loads(json.dumps(BASIC))
        d["actions"]["Note"] = {"type": "Compose", "inputs": "n", "runAfter": {"Compose": {"Name": "Compose"}}}
        return d

    def test_a_runafter_that_is_not_a_list_of_states_is_a_structural_error_and_is_repaired_before_it_is_stored(self):
        import ppm_ai
        errs, _ = ppm_ai.validate_definition(self.bad())
        self.assertTrue(any("runAfter" in e for e in errs))
        fixed = M.normalize_run_after(self.bad())
        self.assertEqual(fixed["actions"]["Note"]["runAfter"], {"Compose": ["Succeeded"]})
        self.assertEqual(ppm_ai.validate_definition(fixed)[0], [])
        self.assertEqual(self.bad()["actions"]["Note"]["runAfter"], {"Compose": {"Name": "Compose"}})  # the original is untouched
        svc, dv, _ = make()
        svc.create(ANA, ENV, "Repaired", fixed)  # the prepared definition is what is stored

    def test_a_proposal_that_also_changes_an_action_the_request_did_not_mention_carries_a_warning(self):
        changed = self.bad()
        changed["actions"]["Compose"]["inputs"] = "tampered"
        prov = Provider({"summary": "s", "changes": [], "definition": changed, "needsPerson": [], "risks": []})
        svc, _, _ = make(prov)
        fid = svc.create(ANA, ENV, "My flow", BASIC)["id"]
        r = svc.propose(ANA, ENV, fid, "add a Note step")
        self.assertTrue(any("Compose" in w and "did not mention" in w for w in r["proposal"]["warnings"]))
        self.assertEqual(r["proposal"]["diff"]["added"], ["Note"])  # the malformed runAfter was repaired, so it was not rejected


class Routes(unittest.TestCase):
    class H:
        def __init__(self, path, body=None, header="1"):
            import io
            raw = json.dumps(body or {}).encode()
            self.path, self.headers, self.rfile, self.out = path, {"X-PPM": header, "Content-Length": str(len(raw))}, io.BytesIO(raw), None

        def _json(self, st, obj, head=False):
            self.out = (st, obj)

    def test_routes_answer_for_the_signed_in_person_and_posts_need_the_header(self):
        svc, dv, hub = make()
        hub._maker = svc
        h = self.H(f"/api/maker/flows?env={ENV}")
        M.handle(h, hub, "GET", ["api", "maker", "flows"], ANA)
        self.assertEqual((h.out[0], h.out[1]["flows"]), (200, []))
        h = self.H("/api/maker/create", {"env": ENV, "name": "Via route", "definition": BASIC}, header="")
        M.handle(h, hub, "POST", ["api", "maker", "create"], ANA)
        self.assertEqual(h.out[0], 403)
        h = self.H("/api/maker/create", {"env": ENV, "name": "Via route", "definition": BASIC})
        M.handle(h, hub, "POST", ["api", "maker", "create"], ANA)
        self.assertEqual((h.out[0], h.out[1]["on"]), (200, False))
        h = self.H("/api/maker/nothing")
        M.handle(h, hub, "GET", ["api", "maker", "nothing"], ANA)
        self.assertEqual(h.out[0], 404)


if __name__ == "__main__":
    unittest.main()
