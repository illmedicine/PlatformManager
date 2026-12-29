import io
import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_flowrepair as F  # noqa: E402
from ppm_http import ApiError  # noqa: E402

ENV, FLOW, APP = "Default-env1", "11111111-2222-3333-4444-555555555555", "app-sp-object-id"
DEFN = {"$schema": "x", "contentVersion": "1.0.0.0", "triggers": {"manual": {"type": "Request", "kind": "Button"}},
        "actions": {"Call": {"type": "Http", "inputs": {"method": "GET", "uri": "https://example.invalid"}, "runAfter": {}},
                    "Mail": {"type": "OpenApiConnection", "inputs": {"host": {"apiId": "/providers/Microsoft.PowerApps/apis/shared_office365", "operationId": "SendEmail"}}, "runAfter": {"Call": ["Succeeded"]}}}}
ANA = {"upn": "ana@x.com", "oid": "oid-ana", "role": "user"}
BOB = {"upn": "bob@x.com", "oid": "oid-bob", "role": "admin"}  # an admin who owns nothing


def owner(oid, role, kind="User", email=""):
    return {"properties": {"roleName": role, "principal": {"id": oid, "type": kind, "email": email}}}


class FakeApi:
    def __init__(self):
        self.owners_list = [owner("oid-ana", "Owner", email="ana@x.com"), owner(APP, "CanEdit", "ServicePrincipal")]
        self.definition = json.loads(json.dumps(DEFN))
        self.writes, self.refuse, self.corrupt = [], None, False

    def owners(self, env, flow):
        return self.owners_list

    def get_flow(self, env, flow):
        return {"properties": {"displayName": "Exit flow", "state": "Started", "definition": json.loads(json.dumps(self.definition))}}

    def failed_runs(self, env, flow):
        return [{"properties": {"startTime": "2026-11-18T10:00:00Z", "error": {"code": "ActionFailed", "message": "boom"}}}]

    def put_definition(self, env, flow, definition):
        if self.refuse:
            raise ApiError(403, self.refuse)
        self.writes.append(definition)
        self.definition = {**definition, "contentVersion": "9"} if self.corrupt and len(self.writes) == 1 else json.loads(json.dumps(definition))


class FakeProvider:
    name = "fake"

    def __init__(self, answer):
        self.answer = answer

    def complete(self, system, user, json_mode=True):
        self.sent = user
        return json.dumps(self.answer)


class FakeHub:
    demo = False
    auth = None

    def __init__(self, ai=None, flow_repair=None):
        self.data_dir = tempfile.mkdtemp()
        self.cfg = {"tenant": {"clientId": "client-id"}, "flowRepair": {"enabled": True, "appPrincipalIds": [APP], **(flow_repair or {})}}
        self.data = {"platform": {"flows": [{"id": FLOW, "env": ENV, "envName": "Default", "name": "Exit flow", "state": "Started", "ownerUpn": "ana@x.com", "ownerId": "oid-ana"},
                                            {"id": "99999999-2222-3333-4444-555555555555", "env": ENV, "envName": "Default", "name": "Not Ana's", "state": "Started", "ownerUpn": "zed@x.com", "ownerId": "oid-zed"}],
                                 "connections": []}}
        self._ai = ai

    def provider(self, who=None, agent=None):
        return self._ai


def make(ai=None, **kw):
    api = FakeApi()
    hub = FakeHub(ai, **kw)
    return F.Service(hub, api), api, hub


def audit(hub):
    p = os.path.join(hub.data_dir, "flow-repair-audit.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh]


class AccessTests(unittest.TestCase):
    def test_nothing_works_when_switched_off_or_nobody_is_signed_in(self):
        svc, _, hub = make()
        for user in (None, {}, {"upn": "", "role": "admin", "local": True}, {"upn": "x@x.com", "local": True}):
            with self.assertRaises(ApiError) as e:
                svc.check(user, ENV, FLOW)
            self.assertEqual(e.exception.status, 403)
        hub.cfg["flowRepair"]["enabled"] = False
        with self.assertRaises(ApiError):
            svc.check(ANA, ENV, FLOW)
        self.assertFalse(svc.status(ANA)["available"])
        self.assertTrue(svc.status(None)["why"])

    def test_only_an_owner_or_co_owner_may_even_assess_and_an_admin_role_does_not_change_that(self):
        svc, api, hub = make()
        self.assertFalse(svc.check(BOB, ENV, FLOW)["you"]["ok"])
        for call in (lambda: svc.assess(BOB, ENV, FLOW), lambda: svc.start_session(BOB, ENV, FLOW)):
            with self.assertRaises(ApiError) as e:
                call()
            self.assertEqual(e.exception.status, 403)
        self.assertIn("refused: not an owner or co-owner", [a["result"] for a in audit(hub)])
        api.owners_list.append(owner("oid-bob", "CanView"))  # a viewer is not enough
        self.assertFalse(svc.check(BOB, ENV, FLOW)["you"]["ok"])
        api.owners_list.append(owner("some-group", "CanEdit", "Group"))  # access through a group is not counted
        self.assertFalse(svc.check(BOB, ENV, FLOW)["you"]["ok"])
        api.owners_list.append(owner("oid-bob", "CanEdit"))
        self.assertEqual(svc.check(BOB, ENV, FLOW)["you"]["role"], "Co-owner")

    def test_a_person_is_matched_by_address_when_the_owner_entry_has_no_object_id_match(self):
        svc, api, _ = make()
        api.owners_list = [owner("other-id", "Owner", email="Ana@X.com"), owner(APP, "CanEdit", "ServicePrincipal")]
        self.assertTrue(svc.check({"upn": "ana@x.com", "oid": ""}, ENV, FLOW)["you"]["ok"])

    def test_the_live_owner_list_names_principals_without_a_role_and_still_counts(self):
        svc, api, _ = make()
        live = lambda oid, kind="User": {"name": oid, "properties": {"permissionType": "Principal", "principal": {"id": oid, "type": kind}}}
        api.owners_list = [live("oid-ana"), live(APP, "ServicePrincipal")]
        c = svc.check(ANA, ENV, FLOW)
        self.assertEqual((c["you"]["ok"], c["you"]["role"], c["app"]["ok"]), (True, "Owner or co-owner", True))
        self.assertFalse(svc.check(BOB, ENV, FLOW)["you"]["ok"])
        api.owners_list = [live("some-group", "Group")]  # a group is still not a person
        self.assertFalse(svc.check(ANA, ENV, FLOW)["you"]["ok"])

    def test_windows_sign_in_has_no_object_id_so_it_is_found_in_the_directory(self):
        svc, api, hub = make()
        api.owners_list = [owner("oid-ana", "Owner"), owner(APP, "CanEdit", "ServicePrincipal")]  # the owner list carries only the ID
        hub.data["_directory"] = {"oid-ana": {"upn": "ana@x.com", "mail": "Ana.Smith@x.com"}}
        for who in ("ana@x.com", "Ana.Smith@x.com"):
            c = svc.check({"upn": who, "oid": ""}, ENV, FLOW)
            self.assertTrue(c["you"]["ok"], who)
            self.assertTrue(c["idKnown"])
        c = svc.check({"upn": "nobody@x.com", "oid": ""}, ENV, FLOW)
        self.assertFalse(c["idKnown"])
        self.assertFalse(c["you"]["ok"])

    def test_the_access_check_returns_a_power_automate_link_for_the_flow(self):
        svc, _, _ = make()
        self.assertEqual(svc.check(ANA, ENV, FLOW)["link"], f"https://make.powerautomate.com/environments/{ENV}/flows/{FLOW}/details")

    def test_every_flow_the_person_can_edit_is_listed_whether_or_not_it_is_failing(self):
        svc, api, hub = make()
        svc.index_async = False
        other, healthy, viewonly = "88888888-2222-3333-4444-555555555555", "77777777-2222-3333-4444-555555555555", "66666666-2222-3333-4444-555555555555"
        hub.data["platform"]["flows"] += [
            {"id": other, "env": ENV, "envName": "Default", "name": "Shared with Ana", "state": "Started", "failed28": 5, "ownerUpn": "zed@x.com", "ownerId": "oid-zed"},
            {"id": healthy, "env": ENV, "envName": "Default", "name": "Healthy", "state": "Started", "failed28": 0, "ownerUpn": "zed@x.com", "ownerId": "oid-zed"},
            {"id": viewonly, "env": ENV, "envName": "Default", "name": "View only", "state": "Started", "failed28": 0, "ownerUpn": "zed@x.com", "ownerId": "oid-zed"}]
        lists = {FLOW: [owner("oid-ana", "Owner")], other: [owner("oid-ana", "CanEdit"), owner("oid-zed", "Owner")], healthy: [owner("oid-ana", "CanEdit"), owner("oid-zed", "Owner")],
                 viewonly: [owner("oid-ana", "CanView"), owner("oid-zed", "Owner")], "99999999-2222-3333-4444-555555555555": [owner("oid-zed", "Owner")]}
        asked = []
        api.owners = lambda env, flow: (asked.append(flow), lists[flow])[1]
        r = svc.flows(ANA)
        self.assertEqual({f["name"]: f["via"] for f in r["flows"]}, {"Exit flow": "creator", "Shared with Ana": "co-owner", "Healthy": "co-owner"})  # a healthy flow counts; view-only does not
        self.assertEqual((len(asked), r["indexing"]["building"], r["indexing"]["unread"]), (5, False, 0))
        self.assertTrue(os.path.exists(os.path.join(hub.data_dir, F.INDEX_FILE)))
        asked.clear()
        svc.flows(ANA)
        self.assertEqual(asked, [])  # the owner lists are not read again until the index is old
        lists[other] = [owner("oid-zed", "Owner")]
        svc.index["at"] -= 600
        r = svc.flows(ANA, scan=True)  # a refresh asked for after five minutes reads them again
        self.assertEqual(sorted(f["name"] for f in r["flows"]), ["Exit flow", "Healthy"])

    def test_the_index_survives_a_restart_and_unreadable_flows_are_counted_not_hidden(self):
        svc, api, hub = make()
        svc.index_async = False
        calls = []
        real = api.owners
        api.owners = lambda env, flow: (calls.append(flow), (_ for _ in ()).throw(ApiError(429, "slow down")) if flow.startswith("9999") else real(env, flow))[1]
        r = svc.flows(ANA)
        self.assertEqual([f["name"] for f in r["flows"]], ["Exit flow"])
        self.assertEqual(r["indexing"]["unread"], 1)
        svc2 = F.Service(hub, api)
        calls.clear()
        self.assertEqual([f["name"] for f in svc2.flows(ANA)["flows"]], ["Exit flow"])
        self.assertEqual(calls, [])

    def test_a_flow_shared_through_a_group_or_the_whole_organisation_counts(self):
        class WithGroups(FakeApi):
            def groups_of(self, oid):
                return ["g-editors"] if oid == "oid-ana" else []
        hub = FakeHub()
        api = WithGroups()
        svc = F.Service(hub, api)
        svc.index_async = False
        api.owners_list = [owner("g-editors", "CanEdit", "Group"), owner("oid-zed", "Owner")]
        self.assertEqual(svc.check(ANA, ENV, FLOW)["you"]["role"], "Co-owner (through a group)")
        self.assertFalse(svc.check(BOB, ENV, FLOW)["you"]["ok"])  # not in the group
        api.owners_list = [owner("g-viewers", "CanView", "Group"), owner("oid-zed", "Owner")]
        self.assertFalse(svc.check(ANA, ENV, FLOW)["you"]["ok"])
        api.owners_list = [{"properties": {"roleName": "CanEdit", "principal": {"id": "t", "type": "Tenant"}}}, owner("oid-zed", "Owner")]
        self.assertEqual(svc.check(BOB, ENV, FLOW)["you"]["role"], "Co-owner (shared with the whole organisation)")
        hub.data["platform"]["flows"].append({"id": "55555555-2222-3333-4444-555555555555", "env": ENV, "envName": "Default", "name": "Via group", "state": "Started", "ownerUpn": "zed@x.com", "ownerId": "oid-zed"})
        lists = {FLOW: [owner("oid-zed", "Owner")], "55555555-2222-3333-4444-555555555555": [owner("g-editors", "CanEdit", "Group")], "99999999-2222-3333-4444-555555555555": [owner("oid-zed", "Owner")]}
        api.owners = lambda env, flow: lists[flow]
        self.assertEqual({f["name"]: f["via"] for f in svc.flows(ANA)["flows"]}, {"Exit flow": "creator", "Via group": "through a group"})

    def test_a_group_list_that_cannot_be_read_counts_nothing(self):
        class Broken(FakeApi):
            def groups_of(self, oid):
                raise ApiError(403, "no permission")
        svc = F.Service(FakeHub(), Broken())
        svc.api(ANA).owners_list = [owner("g-editors", "CanEdit", "Group"), owner("oid-zed", "Owner")]
        self.assertFalse(svc.check(ANA, ENV, FLOW)["you"]["ok"])

    def test_the_app_counts_as_allowed_to_edit_when_power_automate_says_it_is_an_owner(self):
        class Managed(FakeApi):
            role = "owner"

            def my_role(self, env, flow):
                return self.role
        svc = F.Service(FakeHub(), Managed())
        svc.api(ANA).owners_list = [owner("oid-ana", "Owner")]  # the app is not on the list
        c = svc.check(ANA, ENV, FLOW)
        self.assertEqual((c["app"]["ok"], c["canApply"]), (True, True))
        svc.api(ANA).role = "canview"
        self.assertFalse(svc.check(ANA, ENV, FLOW)["app"]["ok"])

    def test_the_app_must_be_a_co_owner_to_change_but_not_to_assess(self):
        svc, api, _ = make()
        api.owners_list = [owner("oid-ana", "Owner", email="ana@x.com")]
        c = svc.check(ANA, ENV, FLOW)
        self.assertEqual((c["canAssess"], c["canApply"], bool(c["steps"])), (True, False, True))
        a = svc.assess(ANA, ENV, FLOW)  # read-only: allowed without the grant
        self.assertFalse(a["app"]["ok"])
        with self.assertRaises(ApiError) as e:
            svc.start_session(ANA, ENV, FLOW)
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, a["proposal"]["id"], "Exit flow")
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(api.writes, [])

    def test_only_the_flows_a_person_created_are_listed_and_ids_are_checked(self):
        svc, _, _ = make()
        self.assertEqual([f["name"] for f in svc.flows(ANA)["flows"]], ["Exit flow"])
        for env, flow in (("../x", FLOW), (ENV, "not-a-guid"), (ENV, FLOW + "/../..")):
            with self.assertRaises(ApiError) as e:
                svc.check(ANA, env, flow)
            self.assertEqual(e.exception.status, 400)
        self.assertEqual(F.parse_link("https://make.powerautomate.com/environments/Default-env1/flows/11111111-2222-3333-4444-555555555555/details"), (ENV, FLOW))
        self.assertEqual(F.parse_link("nonsense"), (None, None))


class WordingTests(unittest.TestCase):
    TEXT = "<p>All GCCH users see this.</p><p>GCCH guests sign in.</p>"

    def ready(self):
        svc, api, hub = make()
        api.definition["actions"]["Intro"] = {"type": "Compose", "inputs": self.TEXT, "runAfter": {}}
        svc.start_session(ANA, ENV, FLOW)
        return svc, api, hub

    def test_links_to_shared_flows_and_flows_in_solutions_are_understood(self):
        base = f"https://make.powerautomate.com/environments/{ENV}"
        for tail in (f"/flows/shared/{FLOW}/details?v3=false", f"/flows/{FLOW}", f"/solutions/22222222-2222-3333-4444-555555555555/flows/{FLOW}/details", f"/cloudflows/{FLOW}"):
            self.assertEqual(F.parse_link(base + tail), (ENV, FLOW), tail)
        self.assertEqual(F.parse_link(base + "/flows"), (None, None))

    def test_only_the_first_match_is_replaced_by_default_and_every_match_on_request(self):
        defn = {"actions": {"Intro": {"type": "Compose", "inputs": self.TEXT}, "Bcc": {"type": "Compose", "inputs": "gcch.impact@x.com"}}}
        new, places = F.replace_text(defn, "GCCH", "GCCH (Government Community Cloud High)")
        self.assertEqual(new["actions"]["Intro"]["inputs"], "<p>All GCCH (Government Community Cloud High) users see this.</p><p>GCCH guests sign in.</p>")
        self.assertEqual((len(places), places[0]["count"]), (1, 1))
        new, places = F.replace_text(defn, "GCCH ", "GCCH! ", "all")
        self.assertEqual(new["actions"]["Intro"]["inputs"].count("GCCH!"), 2)
        self.assertEqual(new["actions"]["Bcc"]["inputs"], "gcch.impact@x.com")  # different case and no trailing space: not a match
        self.assertEqual(defn["actions"]["Intro"]["inputs"], self.TEXT)  # the original is not touched

    def test_a_wording_change_is_refused_when_it_is_not_exact_or_would_add_dynamic_content(self):
        defn = {"actions": {"A": {"type": "Compose", "inputs": "hello"}}}
        for find, new, status in (("", "x", 400), ("   ", "x", 400), ("hello", "hello", 400), ("hello", "hi @{triggerBody()}", 400), ("absent", "x", 404), ("x" * 401, "y", 400)):
            with self.assertRaises(ApiError) as e:
                F.replace_text(defn, find, new)
            self.assertEqual(e.exception.status, status, find[:10])

    def test_structure_and_connection_values_are_never_touched(self):
        defn = {"$schema": "GCCH", "actions": {"A": {"type": "OpenApiConnection", "inputs": {"host": {"apiId": "GCCH"}, "parameters": {"body": "GCCH"}}, "runAfter": {}}}}
        new, places = F.replace_text(defn, "GCCH", "Z", "all")
        self.assertEqual((new["$schema"], new["actions"]["A"]["inputs"]["host"]["apiId"], new["actions"]["A"]["inputs"]["parameters"]["body"]), ("GCCH", "GCCH", "Z"))

    def test_a_wording_change_goes_through_the_same_review_session_backup_and_read_back(self):
        svc, api, hub = self.ready()
        a = svc.assess(ANA, ENV, FLOW, {"find": "All GCCH users", "with": "All GCCH (Government Community Cloud High) users"})
        self.assertEqual((a["mode"], a["issues"], a["failedRuns"], a["proposal"]["diff"]["changed"], a["proposal"]["source"]), ("replace", [], [], ["Intro"], "wording change you typed"))
        self.assertIn("Government Community Cloud High", a["proposal"]["after"])
        self.assertEqual(api.writes, [])
        with self.assertRaises(ApiError):
            svc.apply(ANA, a["proposal"]["id"], "not the name")
        r = svc.apply(ANA, a["proposal"]["id"], "Exit flow")
        self.assertTrue(r["verified"])
        self.assertEqual(api.definition["actions"]["Intro"]["inputs"], "<p>All GCCH (Government Community Cloud High) users see this.</p><p>GCCH guests sign in.</p>")
        self.assertEqual(api.definition["actions"]["Call"], DEFN["actions"]["Call"])  # nothing else changed: no retry policy was added
        self.assertIn("wording change, 1 place(s)", [x["result"] for x in audit(hub)])

    def test_only_an_owner_can_preview_a_wording_change(self):
        svc, _, _ = self.ready()
        with self.assertRaises(ApiError) as e:
            svc.assess(BOB, ENV, FLOW, {"find": "GCCH", "with": "x"})
        self.assertEqual(e.exception.status, 403)


class RepairTests(unittest.TestCase):
    def ready(self, **kw):
        svc, api, hub = make(**kw)
        svc.start_session(ANA, ENV, FLOW)
        return svc, api, hub

    def test_assess_then_apply_changes_only_what_was_reviewed_and_keeps_a_backup(self):
        svc, api, hub = self.ready()
        a = svc.assess(ANA, ENV, FLOW)
        p = a["proposal"]
        self.assertEqual((p["source"], p["diff"]["changed"], p["diff"]["added"], p["diff"]["trigger"]), ("built-in rules", ["Call"], [], False))
        self.assertTrue(any(i["id"] == "noretry" for i in a["issues"]) and a["failedRuns"][0]["error"] == "ActionFailed: boom")
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "wrong name")
        self.assertEqual(e.exception.status, 400)
        self.assertEqual(api.writes, [])
        r = svc.apply(ANA, p["id"], "Exit flow")
        self.assertTrue(r["applied"] and r["verified"])
        self.assertEqual(api.definition["actions"]["Call"]["inputs"]["retryPolicy"], F.RETRY)
        with open(os.path.join(hub.data_dir, "flow-backups", r["backup"] + ".json"), encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["definition"], DEFN)
        self.assertEqual([x["action"] for x in audit(hub) if x["action"] in ("assess", "apply")], ["assess", "apply"])
        self.assertEqual(audit(hub)[-1]["result"], "applied and verified")
        with self.assertRaises(ApiError):  # the session and the proposal are used up
            svc.apply(ANA, p["id"], "Exit flow")

    def test_apply_needs_an_open_session_the_same_person_and_a_fresh_proposal(self):
        svc, api, _ = make()
        p = svc.assess(ANA, ENV, FLOW)["proposal"]
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "Exit flow")
        self.assertEqual(e.exception.status, 403)  # no repair session
        svc.start_session(ANA, ENV, FLOW)
        with self.assertRaises(ApiError) as e:
            svc.apply({"upn": "zed@x.com", "oid": "oid-zed"}, p["id"], "Exit flow")
        self.assertEqual(e.exception.status, 404)  # someone else's proposal
        svc.sessions[("ana@x.com", ENV, FLOW)] = time.time() - 1
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "Exit flow")
        self.assertEqual(e.exception.status, 403)  # the session expired
        svc.start_session(ANA, ENV, FLOW)
        svc.proposals[p["id"]]["expires"] = time.time() - 1
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "Exit flow")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(api.writes, [])

    def test_losing_ownership_or_the_grant_after_assessing_stops_the_write(self):
        svc, api, _ = self.ready()
        p = svc.assess(ANA, ENV, FLOW)["proposal"]
        api.owners_list = [owner(APP, "CanEdit", "ServicePrincipal")]  # the person was removed as owner
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "Exit flow")
        self.assertEqual(e.exception.status, 403)
        api.owners_list = [owner("oid-ana", "Owner", email="ana@x.com")]  # the app was removed as co-owner
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "Exit flow")
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(api.writes, [])

    def test_an_edit_made_by_someone_else_since_the_assessment_is_not_overwritten(self):
        svc, api, _ = self.ready()
        p = svc.assess(ANA, ENV, FLOW)["proposal"]
        api.definition["actions"]["Call"]["inputs"]["uri"] = "https://changed.invalid"
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "Exit flow")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(api.writes, [])

    def test_a_refused_write_leaves_the_flow_alone_and_a_write_that_does_not_read_back_is_undone(self):
        svc, api, hub = self.ready()
        p = svc.assess(ANA, ENV, FLOW)["proposal"]
        api.refuse = "Forbidden"
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "Exit flow")
        self.assertEqual(e.exception.status, 502)
        self.assertEqual(api.definition, DEFN)
        api.refuse, api.corrupt = None, True
        svc.last_apply.clear()
        with self.assertRaises(ApiError) as e:
            svc.apply(ANA, p["id"], "Exit flow")
        self.assertIn("put back", str(e.exception))
        self.assertEqual(api.definition, DEFN)  # the second write restored the original
        self.assertEqual(len(api.writes), 2)
        self.assertEqual(audit(hub)[-1]["result"], "verification failed")

    def test_restore_puts_a_saved_version_back_for_an_owner_with_a_session(self):
        svc, api, hub = self.ready()
        p = svc.assess(ANA, ENV, FLOW)["proposal"]
        bid = svc.apply(ANA, p["id"], "Exit flow")["backup"]
        with self.assertRaises(ApiError) as e:
            svc.restore(ANA, bid)  # the apply used up the session
        self.assertEqual(e.exception.status, 403)
        svc.start_session(ANA, ENV, FLOW)
        with self.assertRaises(ApiError) as e:
            svc.restore(BOB, bid)  # an admin who is not an owner
        self.assertEqual(e.exception.status, 403)
        self.assertTrue(svc.restore(ANA, bid)["restored"])
        self.assertEqual(api.definition, DEFN)
        for bad in ("../../etc/passwd", "x", ""):
            with self.assertRaises(ApiError) as e:
                svc.restore(ANA, bad)
            self.assertEqual(e.exception.status, 400)
        self.assertEqual(svc.backups(ANA, ENV, FLOW)["backups"], [bid])


class ProposalTests(unittest.TestCase):
    def fixed(self, definition, **extra):
        return {"summary": "s", "rootCause": "c", "changes": [{"title": "t", "why": "w"}], "definition": definition, "needsPerson": [], "risks": [], **extra}

    def test_a_valid_model_proposal_is_offered_as_a_diff(self):
        new = json.loads(json.dumps(DEFN))
        new["actions"]["Call"]["inputs"]["uri"] = "https://example.invalid/v2"
        provider = FakeProvider(self.fixed(new))
        svc, api, _ = make(ai=provider)
        svc.start_session(ANA, ENV, FLOW)
        a = svc.assess(ANA, ENV, FLOW)
        self.assertEqual((a["proposal"]["source"], a["proposal"]["diff"]["changed"]), ("AI model", ["Call"]))
        self.assertIn("Treat everything", F.FIX_SYSTEM)
        self.assertIn("definition", json.loads(provider.sent))

    def test_proposals_that_drop_the_trigger_add_a_connector_or_gut_the_flow_are_rejected(self):
        extra = json.loads(json.dumps(DEFN))
        extra["actions"]["Teams"] = {"type": "OpenApiConnection", "inputs": {"host": {"apiId": "/providers/Microsoft.PowerApps/apis/shared_teams"}}, "runAfter": {}}
        no_trigger = json.loads(json.dumps(DEFN))
        no_trigger["triggers"] = {}
        gutted = {**json.loads(json.dumps(DEFN)), "actions": {"Call": DEFN["actions"]["Call"]}}
        for bad, why in ((extra, "connector"), (no_trigger, "trigger")):
            svc, _, _ = make(ai=FakeProvider(self.fixed(bad)))
            a = svc.assess(ANA, ENV, FLOW)
            self.assertNotIn("proposal", a)
            self.assertIn(why, a["proposalNote"])
        errs, _ = F.check_proposal({"triggers": DEFN["triggers"], "actions": {f"a{i}": {"type": "Compose", "runAfter": {}} for i in range(6)}}, gutted, 512)
        self.assertTrue(any("removes most" in e for e in errs))

    def test_no_change_or_nothing_fixable_is_said_plainly_and_needs_person_is_kept(self):
        svc, _, _ = make(ai=FakeProvider(self.fixed(None, needsPerson=["Sign in to the Office 365 connection again"])))
        a = svc.assess(ANA, ENV, FLOW)
        self.assertNotIn("proposal", a)
        self.assertIn("nothing in the definition", a["proposalNote"])
        svc, _, _ = make(ai=FakeProvider(self.fixed(json.loads(json.dumps(DEFN)))))
        self.assertIn("no change", svc.assess(ANA, ENV, FLOW)["proposalNote"])

    def test_rules_find_what_they_can_and_change_nothing_else(self):
        issues = F.find_issues({"state": "Suspended", "flowSuspensionReason": "ConnectionNotAuthorized", "definition": DEFN}, [], [{"connector": "shared_office365", "status": "Error"}])
        ids = {i["id"] for i in issues}
        self.assertTrue({"suspended", "connection", "nohandling", "noretry"} <= ids)
        self.assertTrue(next(i for i in issues if i["id"] == "connection")["needsPerson"])
        new, changed = F.rules_patch(DEFN)
        self.assertEqual(len(changed), 1)
        self.assertEqual(F.rules_patch(new), (None, []))  # already has a retry policy
        self.assertEqual(F.diff(DEFN, new)["changed"], ["Call"])
        self.assertEqual(DEFN["actions"]["Call"]["inputs"].get("retryPolicy"), None)  # the original is untouched


class RouteTests(unittest.TestCase):
    class Req:
        def __init__(self, path, body=None, header="1"):
            self.path = path
            raw = json.dumps(body).encode() if body is not None else b""
            self.headers = {"X-PPM": header, "Content-Length": str(len(raw))} if header else {"Content-Length": str(len(raw))}
            self.rfile = io.BytesIO(raw)
            self.sent = None

        def _json(self, status, obj):
            self.sent = (status, obj)

    def setUp(self):
        self.hub = FakeHub()
        self.hub._flowrepair = F.Service(self.hub, FakeApi())

    def call(self, method, path, body=None, user=ANA, header="1"):
        r = self.Req(path, body, header)
        F.handle(r, self.hub, method, [p for p in path.split("?")[0].split("/") if p], user)
        return r.sent

    def test_status_is_open_but_everything_else_needs_a_signed_in_person_and_the_header(self):
        self.assertEqual(self.call("GET", "/api/flowrepair/status", user=None)[0], 200)
        self.assertEqual(self.call("GET", "/api/flowrepair/flows", user=None)[0], 403)
        self.assertEqual(self.call("POST", "/api/flowrepair/check", {"env": ENV, "flow": FLOW}, header=None)[0], 403)
        self.assertEqual(self.call("POST", "/api/flowrepair/check", {"env": ENV, "flow": FLOW}, user={"upn": "", "local": True})[0], 403)
        status, body = self.call("POST", "/api/flowrepair/check", {"link": f"https://make.powerautomate.com/environments/{ENV}/flows/{FLOW}"})
        self.assertEqual((status, body["you"]["ok"], body["app"]["ok"]), (200, True, True))
        self.assertEqual(self.call("POST", "/api/flowrepair/nope", {})[0], 404)

    def test_the_demo_flow_works_end_to_end_for_a_preview(self):
        hub = FakeHub()
        hub.demo = True
        svc = F.Service(hub)
        user = {"upn": "avery@example.com", "oid": "", "role": "user"}
        self.assertTrue(svc.check(user, ENV, FLOW)["canApply"])
        svc.start_session(user, ENV, FLOW)
        p = svc.assess(user, ENV, FLOW)["proposal"]
        self.assertTrue(svc.apply(user, p["id"], "Employee exit notifications")["verified"])


if __name__ == "__main__":
    unittest.main()
