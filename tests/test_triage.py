"""Issue triage (ppm_triage): reading a typed report, finding the person, ranking causes from the evidence, and who may run it."""
import http.client
import ipaddress
import json
import os
import sys
import threading
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_triage as T  # noqa: E402
import server  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from ppm_hub import Hub  # noqa: E402

REPORT = ("Brandon Shultz is having problems accessing Teams from their corporate guest account. User attempted Teams on the web, but the page never loads when switching to the corporate guest account. "
          "User has been missing Teams meetings on the corporate side due to this issue.")


class ParseTests(unittest.TestCase):
    def test_the_reported_case(self):
        p = T.parse(REPORT)
        self.assertEqual(p["names"], ["Brandon Shultz"])
        self.assertEqual(p["products"], ["teams"])
        self.assertTrue({"guest", "never-loads", "switch", "missing"} <= set(p["symptoms"]))

    def test_addresses_and_other_products(self):
        p = T.parse("Can't open the Power BI report, Dana.Lee@example.com gets access denied")
        self.assertEqual(p["emails"], ["dana.lee@example.com"])
        self.assertEqual(p["products"], ["powerbi"])
        self.assertIn("denied", p["symptoms"])
        self.assertEqual(p["names"], [])  # product names are not people


def user(i, name, typ="Member", mail=""):
    return {"id": i, "displayName": name, "userPrincipalName": mail or name.lower().replace(" ", ".") + "@x.com", "mail": mail, "userType": typ, "companyName": ""}


class FindTests(unittest.TestCase):
    def fake(self, users):
        calls = []

        def fetch(url, tok, headers=None):
            calls.append(url)
            return {"value": users}
        return fetch, calls

    def test_a_misspelt_surname_still_finds_the_person(self):
        fetch, calls = self.fake([user("1", "Brandon Schultz", "Guest"), user("2", "Brandon Mason", "Guest"), user("3", "Brandon Houser", "Guest")])
        c = T.find_people("t", T.parse(REPORT), fetch)
        self.assertEqual([x["displayName"] for x in c][:1], ["Brandon Schultz"])
        self.assertEqual(T.pick(c)["id"], "1")  # a clear lead: no question asked
        self.assertTrue(any("displayName" in u for u in calls))

    def test_two_equally_good_accounts_are_left_to_the_administrator(self):
        fetch, _ = self.fake([user("1", "Brandon Schultz", "Guest"), user("2", "Brandon Schultz", "Member")])
        c = T.find_people("t", T.parse(REPORT), fetch)
        self.assertIsNone(T.pick(c))
        self.assertEqual(c[0]["userType"], "Member")

    def test_nobody_is_not_a_guess(self):
        fetch, _ = self.fake([user("9", "Someone Else")])
        self.assertEqual(T.find_people("t", T.parse(REPORT), fetch), [])
        self.assertIsNone(T.pick([]))


def ev(t, app, res, err=0, inter=False, ca="", policies=()):
    return {"t": t, "app": app, "resource": res, "err": err, "reason": "", "interactive": inter, "ca": ca or ("success" if not err else "failure"), "policies": list(policies), "browser": "Edge", "os": "Windows10",
            "managed": False, "compliant": True, "country": "US", "home": "", "resourceTenant": "", "cross": ""}


def evidence(events, **p):
    prof = {"id": "1", "name": "Brandon Schultz", "upn": "b.s_x#EXT#@t.com", "mail": "Brandon.Schultz@x.com", "type": "Guest", "enabled": True, "inviteState": "Accepted", "inviteChanged": "2025-12-08", "created": "2025-12-06",
            "company": "X", "licences": 0, "homeIssuer": "ExternalAzureADGovernment", "lastSignIn": "2026-11-20T14:00:00Z", "lastSuccess": ""}
    prof.update(p)
    return {"profile": prof, "groups": {"count": 2, "teams": ["B2B Collaboration"], "names": []}, "events": sorted(events, key=lambda e: e["t"], reverse=True), "days": 30,
            "reads": [{"name": "Account", "state": "ok"}, {"name": "Conditional access policies", "state": "forbidden"}, {"name": "Cross-tenant access settings", "state": "forbidden"}]}


NOW = datetime(2026, 11, 20, 16, 0, tzinfo=timezone.utc)


def diag(evd, parsed, now=None):
    return T.diagnose(evd, parsed, now or NOW)


class DiagnoseTests(unittest.TestCase):
    def test_the_reported_case_points_at_the_client_not_the_account(self):
        events = [ev("2026-11-19T18:08:12Z", "Microsoft Teams Web Client", "Microsoft Teams Services", 0, True)] + [ev(f"2026-11-20T0{i}:00:00Z", "Microsoft Teams", "IC3 Gateway") for i in range(6)]
        events += [ev("2026-11-20T14:52:47Z", "Secret Server SSO", "Windows Azure Active Directory", 50158, True), ev("2026-11-20T14:53:02Z", "Secret Server SSO", "Windows Azure Active Directory", 0, True)]
        d = diag(evidence(events), T.parse(REPORT))
        v = {h["id"]: h["verdict"] for h in d["hypotheses"]}
        self.assertEqual(v["blocked"], "ruled-out")
        self.assertEqual(v["account"], "ruled-out")
        self.assertEqual(v["external-challenge"], "ruled-out")  # followed by a success 15 seconds later
        self.assertEqual(v["team-membership"], "ruled-out")
        self.assertEqual((v["client-side"], v["cross-cloud"]), ("likely", "likely"))
        self.assertEqual({h["verdict"] for h in d["hypotheses"][:2]}, {"likely"})  # likely causes come before ruled-out ones
        self.assertEqual({n["what"] for n in d["notChecked"]} >= {"Conditional access policies", "Cross-tenant access settings", "Teams guest access and meeting settings"}, True)
        self.assertEqual(d["summary"]["blocking"], 0)
        self.assertEqual(d["summary"]["relevant"], 7)

    def test_a_conditional_access_block_is_confirmed_and_first(self):
        events = [ev("2026-11-20T10:00:00Z", "Microsoft Teams Web Client", "Microsoft Teams Services", 53003, True, policies=["Block guests"])]
        d = diag(evidence(events), T.parse(REPORT))
        top = d["hypotheses"][0]
        self.assertEqual((top["id"], top["verdict"]), ("blocked", "confirmed"))
        self.assertIn("conditional access", top["why"][1].lower())
        self.assertIn("Block guests", top["evidence"][0])
        self.assertNotIn("client-side", [h["id"] for h in d["hypotheses"]])  # not offered while the service is rejecting the sign-in

    def test_no_sign_ins_for_the_product_means_it_never_reached_the_tenant(self):
        events = [ev("2026-11-20T10:00:00Z", "Secret Server SSO", "Windows Azure Active Directory")]
        d = diag(evidence(events), T.parse(REPORT))
        self.assertEqual(d["hypotheses"][0]["id"], "no-attempts")
        self.assertEqual(d["hypotheses"][0]["verdict"], "likely")

    def test_a_disabled_account_and_an_unredeemed_invitation(self):
        d = diag(evidence([], enabled=False, inviteState="PendingAcceptance"), T.parse(REPORT))
        self.assertEqual((d["hypotheses"][0]["id"], d["hypotheses"][0]["verdict"]), ("account", "confirmed"))
        self.assertEqual(len(d["hypotheses"][0]["why"]), 2)

    def test_an_unfollowed_mfa_step_is_not_waved_through(self):
        events = [ev("2026-11-20T10:00:00Z", "Microsoft Teams Web Client", "Microsoft Teams Services", 50076, True)]
        d = diag(evidence(events), T.parse(REPORT))
        self.assertEqual((d["hypotheses"][0]["id"], d["hypotheses"][0]["verdict"]), ("reauth", "confirmed"))  # no success ever followed it

    def test_repeated_reauthentication_is_found_with_the_time_it_cost(self):
        events = [ev("2026-11-19T14:53:08Z", "Microsoft Teams", "IC3 Gateway", 70043), ev("2026-11-19T16:23:08Z", "Microsoft Teams", "IC3 Gateway"),
                  ev("2026-11-20T09:00:00Z", "Microsoft Teams", "IC3 Gateway", 70043), ev("2026-11-20T09:05:00Z", "Microsoft Teams", "IC3 Gateway")]
        d = diag(evidence(events), T.parse(REPORT))
        r = next(h for h in d["hypotheses"] if h["id"] == "reauth")
        self.assertEqual(r["verdict"], "likely")
        self.assertEqual((d["summary"]["reauth"]["count"], d["summary"]["reauth"]["over30"], d["summary"]["reauth"]["longestMinutes"]), (2, 1, 90))
        self.assertIn("1 h 30 min", " ".join(r["why"]))
        self.assertEqual(d["summary"]["blocking"], 0)  # sign-in prompts are not rejections

    def test_an_account_that_has_gone_quiet_is_called_out(self):
        events = [ev("2026-11-15T10:00:00Z", "Microsoft Teams", "IC3 Gateway")]
        d = diag(evidence(events), T.parse(REPORT), datetime(2026, 11, 20, 16, 0, tzinfo=timezone.utc))
        v = {h["id"]: h["verdict"] for h in d["hypotheses"]}
        self.assertEqual(v["silent"], "likely")
        self.assertEqual(v["client-side"], "unverified")  # cannot be confirmed for an attempt that left no trace
        self.assertEqual(d["summary"]["silentHours"], 126)

    def test_a_member_with_no_licence(self):
        d = diag(evidence([ev("2026-11-20T10:00:00Z", "Microsoft Teams", "IC3 Gateway")], type="Member", homeIssuer="", licences=0), T.parse("Dana Lee cannot open Teams chat"))
        self.assertIn("licence", {h["id"] for h in d["hypotheses"]})

    def test_error_codes_are_explained(self):
        for code in (50158, 53003, 50076, 50057):
            self.assertTrue(T.CODES[code][0])


class RunTests(unittest.TestCase):
    def test_choose_none_and_done(self):
        none = T.run("t", REPORT, None, lambda tok, p: [])
        self.assertEqual(none["state"], "none")
        two = T.run("t", REPORT, None, lambda tok, p: [user("1", "Brandon Schultz") | {"score": 0.9}, user("2", "Brandon Schultz", "Guest") | {"score": 0.9}])
        self.assertEqual((two["state"], len(two["candidates"])), ("choose", 2))
        done = T.run("t", REPORT, "1", gather_fn=lambda tok, uid: evidence([ev("2026-11-20T10:00:00Z", "Microsoft Teams", "IC3 Gateway")]))
        self.assertEqual((done["state"], done["person"]["name"]), ("done", "Brandon Schultz"))

    def test_the_model_never_sees_the_person(self):
        done = T.run("t", REPORT, "1", gather_fn=lambda tok, uid: evidence([ev("2026-11-20T10:00:00Z", "Microsoft Teams", "IC3 Gateway")], why="x"))
        blob = json.dumps(T.redacted(done))
        for secret in ("Brandon", "Schultz", "Brandon.Schultz@x.com"):
            self.assertNotIn(secret, blob)

    def test_reads_that_fail_are_reported_not_hidden(self):
        from ppm_http import ApiError as E

        def paged_fn(url, tok, limit=None):
            raise E(403, "nope")
        got = T.gather("t", "1", fetch=paged_fn, get=lambda url, tok: (_ for _ in ()).throw(E(403, "no")))
        self.assertEqual({r["state"] for r in got["reads"]}, {"forbidden"})
        self.assertEqual(got["events"], [])


class HubAndRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.Handler.hub = cls.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        server.Handler.fixed_user = None
        cls.srv.shutdown()
        cls.srv.server_close()

    def post(self, role, body, headers=None):
        server.Handler.fixed_user = {"upn": "avery.chen@example.com", "name": "Avery", "oid": "", "role": role}
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request("POST", "/api/triage/run", body=json.dumps(body).encode(), headers={"X-PPM": "1", **(headers or {})})
        r = c.getresponse()
        data = json.loads(r.read() or b"{}")
        c.close()
        return r.status, data

    def test_the_demo_runs_the_whole_thing(self):
        out = self.hub.triage(REPORT)
        self.assertEqual(out["state"], "done")
        self.assertEqual((out["hypotheses"][0]["id"], out["hypotheses"][0]["verdict"]), ("guest-reauth", "confirmed"))  # a guest's report now comes with the tenant-wide evidence
        self.assertIn("likely", {h["verdict"] for h in out["hypotheses"]})
        self.assertTrue(out["notChecked"])

    def test_the_report_must_be_a_sensible_size(self):
        for bad in ("", "short", "x" * 4001):
            with self.assertRaises(ApiError):
                self.hub.triage(bad)

    def test_only_administrators_may_run_it(self):
        self.assertEqual(self.post("contracts", {"text": REPORT})[0], 403)
        self.assertEqual(self.post("user", {"text": REPORT})[0], 403)
        st, out = self.post("admin", {"text": REPORT})
        self.assertEqual((st, out["state"]), (200, "done"))
        self.assertEqual(ppm_auth.authorize({"role": "contracts"}, "POST", ["api", "triage", "run"]) is None, False)

    def call(self, method, path, body=None):
        server.Handler.fixed_user = {"upn": "avery.chen@example.com", "name": "Avery", "oid": "", "role": "admin"}
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers={"X-PPM": "1"})
        r = c.getresponse()
        data = json.loads(r.read() or b"{}")
        c.close()
        return r.status, data

    def test_every_triage_is_saved_and_can_be_annotated_found_and_deleted(self):
        st, out = self.call("POST", "/api/triage/run", {"text": REPORT})
        rid = out["saved"]["id"]
        self.assertEqual(out["saved"]["status"], "open")
        st, hist = self.call("GET", "/api/triage/history")
        self.assertIn(rid, [r["id"] for r in hist["records"]])
        self.assertTrue(hist["library"])
        st, rec = self.call("POST", f"/api/triage/{rid}/update", {"status": "resolved", "cause": "Guest sign-in frequency", "note": "Use a dedicated Edge profile.", "ticket": "INC0012345"})
        self.assertEqual((st, rec["status"], rec["note"]), (200, "resolved", "Use a dedicated Edge profile."))
        self.assertNotIn("result", rec)
        self.assertEqual(self.call("POST", f"/api/triage/{rid}/update", {"status": "bogus"})[0], 400)
        # the same cause again shows what worked last time, and a re-run keeps the notes
        st, again = self.call("POST", "/api/triage/run", {"text": REPORT})
        self.assertTrue(any(s["id"] == rid and s["note"] for s in again["similar"]))
        st, redo = self.call("POST", "/api/triage/run", {"text": REPORT, "saveId": rid})
        self.assertEqual((redo["saved"]["id"], redo["saved"]["note"]), (rid, "Use a dedicated Edge profile."))
        st, full = self.call("GET", f"/api/triage/{rid}")
        self.assertEqual((st, full["result"]["state"]), (200, "done"))
        self.assertEqual(self.call("POST", f"/api/triage/{rid}/delete", {})[0], 200)
        self.assertEqual(self.call("GET", f"/api/triage/{rid}")[0], 404)

    def test_saved_triages_are_administrators_only(self):
        for role in ("user", "contracts"):
            server.Handler.fixed_user = {"upn": "a@b.c", "name": "A", "oid": "", "role": role}
            c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
            c.request("GET", "/api/triage/history", headers={"X-PPM": "1"})
            self.assertEqual(c.getresponse().status, 403)
            c.close()

    def test_a_post_needs_the_header(self):
        server.Handler.fixed_user = {"upn": "a@b.c", "name": "A", "oid": "", "role": "admin"}
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request("POST", "/api/triage/run", body=b"{}", headers={})
        self.assertEqual(c.getresponse().status, 403)
        c.close()

    def test_a_report_about_no_person_is_triaged_like_any_other_and_saved(self):
        st, out = self.call("POST", "/api/triage/run", {"text": "Our Power Automate flows keep failing since this morning and nobody knows why"})
        self.assertEqual((st, out["state"]), (200, "done"))
        self.assertEqual(out["person"], {})
        self.assertIn("incident", {h["id"] for h in out["hypotheses"]})  # the demo has an open Power Automate issue
        rid = out["saved"]["id"]
        st, rec = self.call("GET", f"/api/triage/{rid}")
        self.assertEqual(rec["person"]["type"], "System")
        self.call("POST", f"/api/triage/{rid}/delete", {})

    def test_a_question_about_guest_reauthentication_is_answered_with_the_policy_and_who(self):
        st, out = self.call("POST", "/api/triage/run", {"text": "Show me all error logs related to guest accounts conditional access policy reauthentication"})
        self.assertEqual((st, out["state"], out["person"]), (200, "done", {}))
        self.assertEqual(out["hypotheses"][0]["id"], "guest-reauth")
        self.assertTrue(out["population"]["list"] and out["policies"][0]["signInFrequency"] == "every 8 hours")
        self.call("POST", f"/api/triage/{out['saved']['id']}/delete", {})

    def test_an_html_export_is_recorded_for_administrators_only(self):
        st, out = self.call("POST", "/api/export/audit", {"section": "Power BI & Fabric", "pages": ["fabric", "pbipeople"]})
        self.assertEqual((st, out), (200, {"ok": True}))
        server.Handler.fixed_user = {"upn": "a@b.c", "name": "A", "oid": "", "role": "contracts"}
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request("POST", "/api/export/audit", body=b"{}", headers={"X-PPM": "1"})
        self.assertEqual(c.getresponse().status, 403)
        c.close()
        server.Handler.fixed_user = {"upn": "a@b.c", "name": "A", "oid": "", "role": "admin"}
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request("POST", "/api/export/audit", body=b"{}", headers={})
        self.assertEqual(c.getresponse().status, 403)  # no X-PPM header
        c.close()

    def test_the_ai_investigates_a_saved_triage_and_the_result_is_kept(self):
        import time
        st, out = self.call("POST", "/api/triage/run", {"text": "Our Power Automate flows keep failing since this morning and nobody knows why"})
        rid = out["saved"]["id"]
        st, job = self.call("POST", f"/api/triage/{rid}/investigate", {})
        self.assertEqual(st, 200)
        for _ in range(100):
            st, job = self.call("GET", f"/api/triage/{rid}/investigation")
            if job["state"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(job["state"], "done")
        self.assertEqual((job["steps"][0]["tool"], job["steps"][0]["state"]), ("guest_signin_frequency", "ok"))
        self.assertEqual((job["final"]["areas"][0]["verdict"], job["final"]["areas"][0]["evidence"]), ("likely", [1]))
        st, rec = self.call("GET", f"/api/triage/{rid}")
        self.assertEqual(rec["result"]["agent"]["final"]["summary"], job["final"]["summary"])  # kept on the record
        self.call("POST", f"/api/triage/{rid}/delete", {})
        self.assertEqual(self.call("POST", f"/api/triage/{rid}/investigate", {})[0], 404)

    def test_only_administrators_may_investigate(self):
        server.Handler.fixed_user = {"upn": "a@b.c", "name": "A", "oid": "", "role": "contracts"}
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request("POST", "/api/triage/abc/investigate", body=b"{}", headers={"X-PPM": "1"})
        self.assertEqual(c.getresponse().status, 403)
        c.close()


PLATFORM = {
    "environments": [{"id": "env-1", "name": "Sales Production", "isDefault": False, "state": "Ready"}, {"id": "env-2", "name": "Finance Test", "isDefault": False, "state": "Disabled"}],
    "flows": [{"id": "f1", "env": "env-1", "envName": "Sales Production", "name": "Invoice Approval", "state": "Started", "connectors": ["shared_sharepointonline"], "ownerState": "disabled",
               "failed28": 9, "failed28Capped": False, "lastFailed": "2026-12-01T10:00:00Z", "lastError": "ConnectionAuthorizationFailed: connection 11111111-1111-1111-1111-111111111111 is not authorised", "runHealth": "Has failures", "modified": "2026-11-01"},
              {"id": "f2", "env": "env-1", "envName": "Sales Production", "name": "Lead Router", "state": "Started", "connectors": ["shared_sharepointonline"], "ownerState": "active",
               "failed28": 4, "lastFailed": "2026-12-01T09:00:00Z", "lastError": "ConnectionAuthorizationFailed: connection 22222222-2222-2222-2222-222222222222 is not authorised", "runHealth": "Has failures"},
              {"id": "f3", "env": "env-2", "envName": "Finance Test", "name": "Month End", "state": "Suspended", "suspensionReason": "TenantSuspended", "connectors": [], "ownerState": "active", "runHealth": "No failures"}],
    "apps": [], "dlp": [],
    "connections": [{"id": "c1", "env": "env-1", "envName": "Sales Production", "connector": "shared_sharepointonline", "status": "Error", "errorKind": "inactive-token", "createdBy": "Pat Doe"}],
}


class SystemTests(unittest.TestCase):
    def diag(self, text, health=None, person=False, data=None):
        return T.system_diagnose(T.parse(text), data or {"platform": PLATFORM}, {}, health or {"issues": [], "read": {"name": "Microsoft service health", "state": "ok"}}, NOW, person)

    def ids(self, d):
        return {h["id"]: h["verdict"] for h in d["hypotheses"]}

    def test_a_named_flow_with_a_broken_connection_is_traced_to_the_connection(self):
        d = self.diag("The Invoice Approval flow keeps failing with a sharepoint error")
        v = self.ids(d)
        self.assertEqual(v["flow-f1"], "confirmed")
        self.assertEqual(v["connections"], "confirmed")
        self.assertIn("Invoice Approval", d["targets"])
        flow = next(h for h in d["hypotheses"] if h["id"] == "flow-f1")
        self.assertIn("owner's account is disabled", " ".join(flow["why"]))

    def test_one_error_shared_by_several_flows_is_called_out(self):
        d = self.diag("Flows in Sales Production fail")
        self.assertEqual(self.ids(d)["shared-error"], "likely")
        self.assertNotIn("suspended", self.ids(d))  # the suspended flow is in another environment

    def test_a_disabled_environment_and_a_suspended_flow_are_found_without_being_named(self):
        v = self.ids(self.diag("Power Automate is not working"))
        self.assertEqual((v["environment-state"], v["suspended"]), ("likely", "likely"))

    def test_microsoft_incidents_are_matched_to_the_product_in_the_report(self):
        issue = {"id": "PP999", "title": "Flows delayed", "service": "Power Automate", "status": "serviceDegradation", "classification": "incident", "start": "2026-12-01T08:00:00Z", "impact": "Delays."}
        health = {"issues": [issue], "read": {"name": "Microsoft service health", "state": "ok"}}
        self.assertEqual(self.ids(self.diag("Power Automate is slow", health))["incident"], "likely")
        self.assertEqual(self.ids(self.diag("Teams chat is slow", health))["incident"], "ruled-out")

    def test_a_refused_health_read_is_not_checked_not_guessed(self):
        health = {"issues": None, "read": {"name": "Microsoft service health", "state": "forbidden", "detail": "HTTP 403"}}
        d = self.diag("Power Automate is slow", health)
        self.assertNotIn("incident", self.ids(d))
        self.assertIn("Microsoft service health", [n["what"] for n in d["notChecked"]])

    def test_a_report_about_a_person_does_not_drag_in_the_whole_tenant(self):
        v = self.ids(self.diag("Dana Lee cannot open Teams chat", person=True))
        self.assertNotIn("suspended", v)
        self.assertNotIn("failing", v)
        self.assertNotIn("environment-state", v)

    def test_a_product_word_alone_is_not_a_connector(self):
        plat = {**PLATFORM, "connections": [{**PLATFORM["connections"][0], "connector": "shared_teams"}]}
        self.assertEqual(T.targets("Dana Lee cannot open Teams chat", plat)["connectors"], [])
        self.assertEqual(T.targets("The Teams connection in our flows is broken", plat)["connectors"], ["shared_teams"])

    def test_run_merges_the_person_and_the_systems_and_survives_nobody_being_found(self):
        sysfn = lambda parsed, person: T.system_diagnose(parsed, {"platform": PLATFORM}, {}, {"issues": [], "read": {"name": "Microsoft service health", "state": "ok"}}, NOW, person)  # noqa: E731
        none = T.run("t", "The Invoice Approval flow keeps failing", None, lambda tok, p: [], system_fn=sysfn, known=["Invoice Approval"])
        self.assertEqual((none["state"], none["person"], none["note"]), ("done", {}, ""))
        self.assertTrue(none["system"]["flows"])
        nobody = T.run("t", "Dana Lee says flows keep failing", None, lambda tok, p: [], system_fn=sysfn)
        self.assertIn("only the systems were checked", nobody["note"])
        both = T.run("t", REPORT, "1", gather_fn=lambda tok, uid: evidence([ev("2026-11-20T10:00:00Z", "Microsoft Teams", "IC3 Gateway")]), system_fn=sysfn)
        self.assertEqual(both["person"]["name"], "Brandon Schultz")
        self.assertTrue(both["hypotheses"] and both["system"])

    def test_the_model_sees_no_names_of_people_or_who_made_a_connection(self):
        sysfn = lambda parsed, person: T.system_diagnose(parsed, {"platform": PLATFORM}, {}, {"issues": [], "read": {"name": "Microsoft service health", "state": "ok"}}, NOW, person)  # noqa: E731
        out = T.run("t", "The Invoice Approval flow keeps failing with a sharepoint error", None, lambda tok, p: [], system_fn=sysfn, known=["Invoice Approval"])
        blob = json.dumps(T.redacted(out, [{"cause": "Expired connection", "status": "resolved", "note": "Re-sign in as Pat Doe's service account"}]))
        self.assertNotIn("Pat Doe", blob.split("whatFixedIt")[0])
        self.assertIn("earlierCases", blob)
        self.assertIn("keeps failing", blob)  # a report that names nobody can be quoted

    def test_similar_earlier_cases_are_found_by_what_was_typed(self):
        import ppm_triagestore as S
        st = S.Store()
        r = st.add("a", "Flows in Sales Production fail with ConnectionAuthorizationFailed since Monday", {"hypotheses": [], "person": {}, "targets": []})
        st.update(r["id"], {"note": "Re-authenticate the SharePoint connection", "status": "resolved"})
        hit = st.similar({"hypotheses": [], "person": {}}, text="Flows in Sales Production fail again with ConnectionAuthorizationFailed")
        self.assertEqual([(h["id"], h["alike"]) for h in hit], [(r["id"], True)])
        self.assertEqual(st.similar({"hypotheses": [], "person": {}}, text="Teams chat is slow for one guest"), [])


if __name__ == "__main__":
    unittest.main()

