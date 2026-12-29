import http.client
import ipaddress
import json
import os
import sys
import threading
import unittest
import urllib.parse
from datetime import timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_collect as C  # noqa: E402
import ppm_flowhistory  # noqa: E402
import ppm_http  # noqa: E402
import server  # noqa: E402
from ppm_hub import Hub  # noqa: E402


class FakeAuth:
    tenant_id = "11111111-1111-1111-1111-111111111111"

    def token(self, scope):
        return "t"


def ctx(modules=None):
    return C.Ctx(FakeAuth(), {"modules": modules or {}})


class HttpTests(unittest.TestCase):
    def test_refuses_plain_http(self):
        with self.assertRaises(ppm_http.ApiError):
            ppm_http.http("GET", "http://example.com")

    def test_error_text_is_trimmed_and_structured(self):
        t = ppm_http._error_text(json.dumps({"error": {"code": "Forbidden", "message": "x" * 900}}).encode(), 403)
        self.assertTrue(t.startswith("HTTP 403: Forbidden: xxx"))
        self.assertLessEqual(len(t), 320)

    def test_paged_follows_next_link(self):
        pages = {"https://a/1": {"value": [1, 2], "@odata.nextLink": "https://a/2"}, "https://a/2": {"value": [3]}}
        with mock.patch.object(ppm_http, "get_json", lambda url, tok=None, **kw: pages[url]):
            self.assertEqual(list(ppm_http.paged("https://a/1", "t")), [1, 2, 3])
            self.assertEqual(list(ppm_http.paged("https://a/1", "t", limit=2)), [1, 2])

    def test_retries_on_429(self):
        import urllib.error
        calls = []

        class Resp:
            status = 200
            headers = {}
            def read(self): return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake(req, timeout=0, context=None):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "x", {"Retry-After": "1"}, None)
            return Resp()
        with mock.patch("urllib.request.urlopen", fake), mock.patch.object(ppm_http, "SLEEP", lambda s: None):
            self.assertEqual(ppm_http.http("GET", "https://x.test")[0], 200)
        self.assertEqual(len(calls), 2)

    def test_a_response_cut_off_part_way_is_retried_then_reported(self):
        calls = []

        class Resp:
            status = 200
            headers = {}
            def __init__(self, broken): self.broken = broken
            def read(self):
                if self.broken:
                    raise http.client.IncompleteRead(b"x" * 10, 500)
                return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def flaky(req, timeout=0, context=None):
            calls.append(1)
            return Resp(len(calls) == 1)
        with mock.patch("urllib.request.urlopen", flaky), mock.patch.object(ppm_http, "SLEEP", lambda s: None):
            self.assertEqual(ppm_http.http("GET", "https://x.test")[0], 200)
        self.assertEqual(len(calls), 2)
        with mock.patch("urllib.request.urlopen", lambda *a, **k: Resp(True)), mock.patch.object(ppm_http, "SLEEP", lambda s: None):
            with self.assertRaises(ppm_http.ApiError) as cm:
                ppm_http.http("GET", "https://x.test", retries=1)
        self.assertIn("cut off", str(cm.exception))

    def test_one_broken_audit_blob_is_lost_not_fatal(self):
        c = ctx()
        c.tok = lambda name: "t"
        good = [{"Operation": "a"}]

        def fake_get_json(uri, token=None, **kw):
            if uri.endswith("bad"):
                raise http.client.IncompleteRead(b"", 10)
            if uri.endswith("garbled"):
                raise ValueError("not json")
            return good
        seen = []
        with mock.patch.object(C, "get_json", fake_get_json):
            lost, first = C._read_blobs(c, ["https://o/ok", "https://o/bad", "https://o/garbled", "https://o/ok2"], 2, seen.append, lambda d, t: None)
        self.assertEqual((lost, len(seen)), (2, 2))
        self.assertIn("blob unreadable", first)


class CollectorTests(unittest.TestCase):
    def test_user_groups_reads_direct_and_nested_and_rejects_bad_ids(self):
        calls = []

        def fake_paged(url, tok, **kw):
            calls.append(url)
            return iter([{"id": "g1"}, {"id": "g2"}] if "transitiveMemberOf" in url else [{"id": "g1"}])
        uid = "11111111-2222-3333-4444-555555555555"
        with mock.patch.object(C, "paged", fake_paged):
            found, direct = C.user_groups(ctx(), uid)
            with self.assertRaises(ppm_http.ApiError):
                C.user_groups(ctx(), "../evil")
        self.assertEqual(([g["id"] for g in found], direct), (["g1", "g2"], {"g1"}))
        self.assertTrue(all(f"/users/{uid}/" in u and u.split("?")[0].endswith("microsoft.graph.group") for u in calls))
    def _audit(self, module):
        host, started = C.HOSTS["o365"], []
        by_type = {
            "Audit.General": [{"Workload": "MicrosoftTeams", "Operation": "MessageSent", "UserId": "a@x", "CreationTime": "2026-11-10T10:00:00Z"},
                              {"Workload": "CRM", "Operation": "ViewRecord", "UserId": "b@x", "CreationTime": "2026-11-10T11:00:00Z"},
                              {"Workload": "MicrosoftFlow", "Operation": "EditFlow", "UserId": "a@x", "CreationTime": "2026-11-10T12:00:00Z"}],
            "Audit.Exchange": [{"Workload": "Exchange", "Operation": "Send", "UserId": "a@x", "CreationTime": "2026-11-10T13:00:00Z"}],
            "Audit.SharePoint": [{"Workload": "SharePoint", "Operation": "FileAccessed", "UserId": "c@x", "CreationTime": "2026-11-10T14:00:00Z"},
                                 {"Workload": "OneDrive", "Operation": "FileModified", "UserId": "c@x", "CreationTime": "2026-11-10T15:00:00Z"}]}

        def fake_http(method, url, tok=None, **kw):
            if method == "POST":
                started.append(url.split("contentType=")[1].split("&")[0])
                return 200, b"", {}
            ct = url.split("contentType=")[1].split("&")[0]
            return 200, json.dumps([{"contentUri": f"{host}/blob/{ct}"}]).encode(), {}

        def fake_get_json(url, tok=None, **kw):
            if "subscriptions/list" in url:
                return [{"contentType": "Audit.General", "status": "enabled"}]
            return by_type[url.rsplit("/", 1)[1]]
        with mock.patch.object(C, "http", fake_http), mock.patch.object(C, "get_json", fake_get_json):
            out = C._audit_feed(ctx({"purview": module}), module)
        return out, started

    def test_audit_feed_covers_every_microsoft_365_app(self):
        out, started = self._audit({"auditDays": 1, "workloads": []})
        self.assertEqual(sorted(started), ["Audit.Exchange", "Audit.SharePoint"])  # General was already on
        by = {w["workload"]: w for w in out["byWorkload"]}
        self.assertEqual(set(by), {"MicrosoftTeams", "CRM", "MicrosoftFlow", "Exchange", "SharePoint", "OneDrive"})
        self.assertEqual((by["OneDrive"]["events"], by["OneDrive"]["users"]), (1, 1))
        self.assertEqual(out["events"], 6)
        self.assertEqual({r["workload"] for r in out["recent"]}, set(by))

    def test_audit_feed_workload_filter_still_applies_to_detail_only(self):
        out, _ = self._audit({"auditDays": 1, "workloads": ["Exchange"]})
        self.assertEqual({o["workload"] for o in out["byOperation"]}, {"Exchange"})
        self.assertIn("MicrosoftTeams", {w["workload"] for w in out["byWorkload"]})  # the per-app totals stay complete

    def test_plan_tier(self):
        self.assertEqual(C.plan_tier(["FLOW_O365_P2", "POWERAPPS_O365_P2"]), "Microsoft 365 included")
        self.assertEqual(C.plan_tier(["FLOW_PER_USER"]), "Premium / add-on")
        self.assertEqual(C.plan_tier(["FLOW_P2_VIRAL"]), "Free / trial")

    def test_licensing_maps_plans_and_disabled_plans(self):
        skus = [{"skuId": "s1", "skuPartNumber": "ENTERPRISEPACK", "consumedUnits": 2, "prepaidUnits": {"enabled": 10},
                 "servicePlans": [{"servicePlanId": "p1", "servicePlanName": "FLOW_O365_P2"},
                                  {"servicePlanId": "p2", "servicePlanName": "POWERAPPS_O365_P2"},
                                  {"servicePlanId": "p3", "servicePlanName": "EXCHANGE_S_ENTERPRISE"}]},
                {"skuId": "s2", "skuPartNumber": "OTHER", "consumedUnits": 1, "prepaidUnits": {"enabled": 1},
                 "servicePlans": [{"servicePlanId": "p9", "servicePlanName": "TEAMS1"}]}]
        users = [
            {"id": "u1", "displayName": "A", "userPrincipalName": "a@x", "assignedLicenses": [{"skuId": "s1", "disabledPlans": []}],
             "signInActivity": {"lastSignInDateTime": "2020-01-01T00:00:00Z"}},
            {"id": "u2", "displayName": "B", "userPrincipalName": "b@x", "assignedLicenses": [{"skuId": "s1", "disabledPlans": ["p1"]}],
             "signInActivity": {"lastSignInDateTime": C.iso(C.now())}},
            {"id": "u3", "displayName": "C", "userPrincipalName": "c@x", "assignedLicenses": [{"skuId": "s2", "disabledPlans": []}]},
        ]

        def fake_paged(url, tok, **kw):
            return iter(skus if "subscribedSkus" in url else users)
        with mock.patch.object(C, "paged", fake_paged), mock.patch.object(C, "get_json", lambda *a, **k: {}):
            c = ctx({"licensing": {}})
            out = C.collect_licensing(c)
        self.assertEqual([s["sku"] for s in out["skus"]], ["ENTERPRISEPACK"])
        # the Entra user list covers everyone, including users with no Power Platform plan
        self.assertEqual({v["upn"] for v in c.data["_directory"].values()}, {"a@x", "b@x", "c@x"})
        by = {u["upn"]: u for u in out["users"]}
        self.assertEqual(set(by), {"a@x", "b@x"})
        self.assertTrue(by["a@x"]["flow"] and by["a@x"]["apps"] and by["a@x"]["inactive"])
        self.assertFalse(by["b@x"]["flow"])
        self.assertFalse(by["b@x"]["inactive"])
        self.assertEqual(out["totalUsers"], 3)

    def test_licensing_falls_back_without_sign_in_activity(self):
        def fake_get(url, tok=None, **kw):
            if "signInActivity" in url:
                raise ppm_http.ApiError(403, "no")
            return {}
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter([])), mock.patch.object(C, "get_json", fake_get):
            out = C.collect_licensing(ctx({"licensing": {}}))
        self.assertFalse(out["signInActivity"])

    def test_platform_normalises_and_flags_orphans(self):
        env = {"name": "e1", "location": "unitedstates", "properties": {"displayName": "Prod", "environmentSku": "Production"}}
        flow = {"name": "f1", "properties": {"displayName": "F", "state": "Suspended", "creator": {"userId": "22222222-2222-2222-2222-222222222222"},
                "connectionReferences": {"a": {"id": "/providers/Microsoft.PowerApps/apis/shared_office365"}}}}
        app = {"name": "a1", "properties": {"displayName": "A", "owner": {"id": "33333333-3333-3333-3333-333333333333", "displayName": "Z"}}}
        conn = {"name": "c1", "properties": {"apiId": "/x/apis/shared_sql", "displayName": "d", "statuses": [{"status": "Error"}]}}

        def fake_paged(url, tok, **kw):
            if "environments?api-version" in url and "scopes/admin/environments?" in url:
                return iter([env])
            if "/flows?" in url: return iter([flow])
            if "/apps?" in url: return iter([app])
            if "/connections?" in url: return iter([conn])
            if "policies" in url: return iter([{"name": "p", "displayName": "Tenant", "environmentType": "AllEnvironments", "connectorGroups": [{"classification": "Blocked", "connectors": [{"id": "/p/apis/shared_a"}, {"id": "/p/apis/shared_b"}]}]}])
            return iter([])
        with mock.patch.object(C, "paged", fake_paged), \
                mock.patch.object(C, "post_json", lambda *a, **k: {"value": [{"id": "33333333-3333-3333-3333-333333333333", "displayName": "Z", "accountEnabled": False}]}):
            out = C.collect_platform(ctx({"platform": {"parallel": 1, "flowDetails": "off"}}))
        self.assertEqual(out["flows"][0]["connectors"], ["shared_office365"])
        self.assertEqual(out["flows"][0]["ownerState"], "missing")
        self.assertEqual(out["apps"][0]["ownerState"], "disabled")
        self.assertEqual(out["connections"][0]["status"], "Error")
        self.assertEqual(out["dlp"][0]["connectorsByClass"], {"Blocked": 2})
        self.assertEqual(out["dlp"][0]["groups"]["Blocked"], ["shared_a", "shared_b"])
        self.assertEqual(out["dlp"][0]["groups"]["Blocked"], ["shared_a", "shared_b"])

    def test_platform_collects_warnings_instead_of_failing(self):
        def fake_paged(url, tok, **kw):
            if "scopes/admin/environments?" in url:
                return iter([{"name": "e1", "properties": {"displayName": "E"}}])
            raise ppm_http.ApiError(403, "HTTP 403: nope")
        with mock.patch.object(C, "paged", fake_paged), mock.patch.object(C, "post_json", lambda *a, **k: {"value": []}):
            out = C.collect_platform(ctx({"platform": {"parallel": 1, "flowDetails": "off"}}))
        self.assertTrue(out["warnings"])
        self.assertEqual(out["flows"], [])

    def test_powerbi_401_says_what_the_token_carries(self):
        import base64
        claims = base64.urlsafe_b64encode(json.dumps({"aud": "https://analysis.windows.net/powerbi/api", "roles": ["Tenant.Read.All"]}).encode()).decode().rstrip("=")

        class A(FakeAuth):
            def token(self, scope):
                return f"h.{claims}.s"

        def refuse(url, tok, **kw):
            raise ppm_http.ApiError(401, "HTTP 401")
        c = C.Ctx(A(), {"modules": {"powerbi": {}}})
        with mock.patch.object(C, "paged", refuse):
            with self.assertRaises(ppm_http.ApiError) as cm:
                C.collect_powerbi(c)
        self.assertIn("Tenant.Read.All", str(cm.exception))
        self.assertNotIn(claims, str(cm.exception))

    def test_platform_asks_for_solution_flows_and_falls_back_when_refused(self):
        seen = []

        def fake_paged(url, tok, **kw):
            if "scopes/admin/environments?" in url:
                return iter([{"name": "e1", "properties": {"displayName": "E"}}])
            if "/flows?" in url:
                seen.append(url)
                if "includeSolutionCloudFlows" in url:
                    raise ppm_http.ApiError(400, "HTTP 400: bad include")
                return iter([{"name": "f1", "properties": {"displayName": "F", "state": "Started"}}])
            return iter([])
        with mock.patch.object(C, "paged", fake_paged), mock.patch.object(C, "post_json", lambda *a, **k: {"value": []}):
            out = C.collect_platform(ctx({"platform": {"parallel": 1, "flowDetails": "off"}}))
        self.assertEqual(len(seen), 2)
        self.assertIn("includeSolutionCloudFlows", seen[0])
        self.assertEqual([f["id"] for f in out["flows"]], ["f1"])

    def test_directory_marks_disabled_and_missing_owners_and_reads_flow_tier(self):
        uid_on, uid_off, uid_gone = ("%032x" % i for i in (1, 2, 3))
        fmt = lambda s: f"{s[:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:]}"  # noqa: E731
        on, off, gone = fmt(uid_on), fmt(uid_off), fmt(uid_gone)
        env = {"name": "e1", "properties": {"displayName": "E"}}
        mk = lambda n, oid, state: {"name": n, "properties": {"displayName": n, "state": state, "creator": {"userId": oid}}}  # noqa: E731
        flows = [mk("f-on", on, "Started"), mk("f-off", off, "Started"), mk("f-gone", gone, "Stopped")]
        conn = {"name": "c", "properties": {"apiId": "/x/apis/shared_sql", "statuses": [{"status": "Error", "target": "token", "error": {"code": "Unauthorized", "message": "AADSTS700082 refresh token expired due to inactivity"}}]}}

        def fake_paged(url, tok, **kw):
            if "scopes/admin/environments?" in url: return iter([env])
            if "/flows?" in url: return iter(flows)
            if "/connections?" in url: return iter([conn])
            if "/users?" in url:
                return iter([{"id": on, "displayName": "On", "userPrincipalName": "on@x", "accountEnabled": True},
                             {"id": off, "displayName": "Off", "userPrincipalName": "off@x", "accountEnabled": False}])
            return iter([])

        def fake_get(url, tok=None, **kw):
            return {"properties": {"connectionReferences": {"a": {"id": "/p/apis/shared_sql", "tier": "Premium"}, "b": {"id": "/p/apis/shared_office365", "tier": "Standard"}}}}
        with mock.patch.object(C, "paged", fake_paged), mock.patch.object(C, "get_json", fake_get), mock.patch.object(C, "post_json", lambda *a, **k: {"value": []}):
            out = C.collect_platform(ctx({"platform": {"parallel": 1, "detailParallel": 2}}))
        by = {f["name"]: f for f in out["flows"]}
        self.assertEqual([by[n]["ownerState"] for n in ("f-on", "f-off", "f-gone")], ["active", "disabled", "missing"])
        self.assertEqual(by["f-on"]["connectors"], ["shared_office365", "shared_sql"])
        self.assertTrue(by["f-on"]["premium"])
        self.assertIsNone(by["f-gone"]["premium"])  # stopped flows are skipped by default
        self.assertEqual(out["connections"][0]["errorKind"], "inactive-token")

    def test_datalake_rejects_bad_names(self):
        for bad in ({"account": "A_B", "filesystem": "ok-fs", "path": "x"}, {"account": "abc", "filesystem": "ok-fs", "path": "../x"}):
            with self.assertRaises(ppm_http.ApiError):
                C.collect_datalake(ctx({"datalake": bad}))

    def test_dataverse_runs_are_matched_to_flow_ids_and_names(self):
        env = {"id": "Default-x", "name": "Default", "instanceUrl": "https://org1.crm.dynamics.com/"}
        runs = [{"workflowid": "DV-1", "name": "run-a", "status": "Failed", "starttime": "2026-11-10T00:00:00Z", "errormessage": "boom"},
                {"workflowid": "DV-1", "name": "run-b", "status": "Succeeded", "starttime": "2026-11-11T00:00:00Z"}]
        flows = [{"workflowid": "dv-1", "name": "Nightly load", "resourceid": "AAAA-1", "workflowidunique": "bbbb-2"}]

        def fake_paged(url, tok, **kw):
            return iter(runs if "flowruns" in url else flows)
        c = ctx({"dataverse": {"environments": ["Default-x"]}})
        c.data["platform"] = {"environments": [env]}
        with mock.patch.object(C, "paged", fake_paged):
            out = C.collect_dataverse(c)
        self.assertEqual(out["environments"][0]["topFlows"][0]["name"], "Nightly load")
        self.assertEqual(out["environments"][0]["topFlows"][0]["flowId"], "aaaa-1")
        for key in ("aaaa-1", "bbbb-2", "dv-1"):
            self.assertEqual((c.data["_flowruns"][key]["runs"], c.data["_flowruns"][key]["failed"], c.data["_flowruns"][key]["lastError"]), (2, 1, "boom"))

    def test_dataverse_still_returns_runs_when_the_workflow_table_is_unreadable(self):
        env = {"id": "Default-x", "name": "Default", "instanceUrl": "https://org1.crm.dynamics.com/"}

        def fake_paged(url, tok, **kw):
            if "flowruns" in url:
                return iter([{"workflowid": "DV-1", "name": "run-a", "status": "Succeeded", "starttime": "2026-11-10T00:00:00Z"}])
            raise ppm_http.ApiError(403, "no")
        c = ctx({"dataverse": {"environments": ["Default-x"]}})
        c.data["platform"] = {"environments": [env]}
        with mock.patch.object(C, "paged", fake_paged):
            out = C.collect_dataverse(c)
        self.assertEqual(out["counts"]["runs"], 1)
        self.assertTrue(any("cannot be matched" in w for w in out["warnings"]))


class FlowHistoryTests(unittest.TestCase):
    @staticmethod
    def run_(days_ago, status="Failed", code="ActionFailed", msg="An action failed."):
        t = C.iso(C.now() - timedelta(days=days_ago))
        return {"name": f"r{days_ago}", "properties": {"status": status, "startTime": t, "code": code, "error": {"code": code, "message": msg} if status == "Failed" else None}}

    def test_summarize_counts_only_the_window_and_keeps_the_latest_error(self):
        since = C.iso(C.now() - timedelta(days=28))
        s = ppm_flowhistory.summarize([self.run_(2, msg="newest"), self.run_(9), self.run_(40)], [self.run_(1, "Succeeded"), self.run_(2)], since)
        self.assertEqual((s["failed"], s["failedCapped"], s["runsSampled"]), (2, False, 2))
        self.assertEqual(s["lastError"], "ActionFailed: newest")
        self.assertGreater(s["lastRun"], s["lastFailed"])

    def test_summarize_marks_a_flow_at_the_cap_and_names_clean_flows(self):
        since = C.iso(C.now() - timedelta(days=28))
        s = ppm_flowhistory.summarize([self.run_(1)] * 25, None, since)
        self.assertTrue(s["failedCapped"])
        clean = ppm_flowhistory.summarize([], None, since)
        self.assertEqual((ppm_flowhistory.health(clean), ppm_flowhistory.health(s), ppm_flowhistory.health(None)), ("No failures", "Has failures", "Not checked"))

    def test_error_falls_back_to_the_run_code(self):
        self.assertEqual(ppm_flowhistory.run_error({"properties": {"code": "Terminated"}}), "Terminated")
        self.assertEqual(ppm_flowhistory.run_error({"properties": {"error": {"code": "A", "message": "x\n  y"}}}), "A: x y")

    def test_combine_keeps_dataverse_counts_and_adds_the_28_day_view(self):
        dv = {"f1": {"runs": 40, "failed": 2, "lastRun": "2026-11-10T00:00:00Z", "lastFailed": "2026-11-09T00:00:00Z", "lastError": "old"}}
        hist = {"f1": {"failed": 5, "failedCapped": False, "lastFailed": "2026-11-16T00:00:00Z", "lastError": "new", "lastRun": "2026-11-16T09:00:00Z"},
                "f2": {"failed": 1, "failedCapped": False, "lastFailed": "2026-11-12T00:00:00Z", "lastError": "e", "lastRun": None}}
        out = ppm_flowhistory.combine(dv, hist)
        self.assertEqual((out["f1"]["runs"], out["f1"]["failed"], out["f1"]["failed28"], out["f1"]["lastError"]), (40, 2, 5, "new"))
        self.assertEqual((out["f2"]["runs"], ppm_flowhistory.failures(out["f2"])), (None, 1))
        self.assertEqual(ppm_flowhistory.failures(out["f1"]), 5)
        self.assertIsNone(ppm_flowhistory.combine(None, None))
        self.assertEqual(dv["f1"]["lastError"], "old")  # the Dataverse index is not altered

    def _platform(self):
        mk = lambda i, state: {"id": i, "env": "e1", "name": i, "envName": "E", "state": state}  # noqa: E731
        return {"flows": [mk("bad", "Started"), mk("good", "Started"), mk("off", "Stopped")]}

    def test_collector_reads_failures_for_flows_outside_solutions_and_skips_stopped_ones(self):
        calls = []
        failed_runs = [self.run_(2), self.run_(3)]

        def fake_get(url, tok=None, **kw):
            calls.append(url)
            if "/flows/bad/" in url:
                return {"value": failed_runs if "Failed" in url else failed_runs + [self.run_(1, "Succeeded")]}
            return {"value": []}
        c = ctx({"flowhistory": {"parallel": 1}})
        c.data["platform"] = self._platform()
        with mock.patch.object(C, "get_json", fake_get):
            out = C.collect_flowhistory(c)
        by = {f["id"]: f for f in c.data["platform"]["flows"]}
        self.assertEqual((by["bad"]["runHealth"], by["bad"]["failed28"]), ("Has failures", 2))
        self.assertEqual(by["bad"]["lastError"], "ActionFailed: An action failed.")
        self.assertEqual((by["good"]["runHealth"], by["good"]["failed28"]), ("No failures", 0))
        self.assertEqual((by["off"]["runHealth"], by["off"]["failed28"]), ("Not checked", None))
        self.assertEqual((out["checked"], out["failing"], out["skipped"]), (2, 1, 1))
        self.assertEqual(set(c.data["_flowhistory"]), {"bad", "good"})
        self.assertEqual(len([u for u in calls if "/flows/good/" in u]), 1)  # a clean flow costs one call
        self.assertEqual(len([u for u in calls if "/flows/bad/" in u]), 2)
        self.assertTrue(all(u.startswith("https://api.flow.microsoft.com/") and "scopes/admin" in u for u in calls))
        self.assertIn("%27Failed%27", calls[0])

    def test_collector_warns_when_some_flows_cannot_be_read_and_fails_when_none_can(self):
        def flaky(url, tok=None, **kw):
            if "/flows/bad/" in url:
                raise ppm_http.ApiError(403, "HTTP 403: no")
            return {"value": []}
        c = ctx({"flowhistory": {"parallel": 1}})
        c.data["platform"] = self._platform()
        with mock.patch.object(C, "get_json", flaky):
            out = C.collect_flowhistory(c)
        self.assertIn("1 of 2 flows could not be read", out["warnings"][0])
        self.assertEqual(out["checked"], 1)
        c2 = ctx({"flowhistory": {"parallel": 1}})
        c2.data["platform"] = self._platform()
        with mock.patch.object(C, "get_json", lambda *a, **k: (_ for _ in ()).throw(ppm_http.ApiError(403, "HTTP 403: no"))):
            with self.assertRaises(ppm_http.ApiError):
                C.collect_flowhistory(c2)
        with self.assertRaises(ppm_http.ApiError):
            C.collect_flowhistory(ctx({"flowhistory": {}}))  # no flows read yet

    def test_insights_split_recent_and_older_failures(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        mk = lambda i, days: {"id": i, "env": "e", "envName": "E", "name": i, "state": "Started", "owner": "Pat", "ownerUpn": "p@x", "ownerId": "o", "ownerState": "active",  # noqa: E731
                              "suspensionReason": "", "modified": C.iso(C.now()), "failed28": 3, "failed28Capped": False, "lastFailed": C.iso(C.now() - timedelta(days=days)),
                              "lastError": "boom", "connectors": [], "created": C.iso(C.now())}
        hub.data["platform"] = {**hub.data["platform"], "flows": [mk("recent", 2), mk("older", 15)]}
        by = {i["id"]: i for i in hub.insights()}
        self.assertEqual([x["name"] for x in by["failing-flows"]["items"]], ["recent"])
        self.assertEqual([x["name"] for x in by["failed-before"]["items"]], ["older"])
        self.assertIn("Pat: 3 failed runs", by["failing-flows"]["items"][0]["info"])

    def test_demo_flows_carry_run_health_and_the_module_is_listed(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        self.assertTrue({f["runHealth"] for f in hub.data["platform"]["flows"]} <= {"Has failures", "No failures", "Not checked"})
        self.assertIn("flowhistory", {m["id"] for m in hub.describe()["modules"]})


class HubTests(unittest.TestCase):
    def test_demo_insights_and_history(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        ids = {i["id"] for i in hub.insights()}
        self.assertIn("suspended", ids)
        self.assertEqual(hub.describe()["mode"], "demo")
        self.assertGreater(len(hub.history()["points"]), 1)

    def test_invalid_config_reports_error(self):
        hub = Hub({"tenant": {"tenantId": "x", "clientId": "y"}}, os.path.join(ROOT, "data"), env_get=lambda k: None)
        self.assertIn("GUID", hub.describe()["tenant"]["configError"])

    def test_sync_records_module_errors(self):
        import tempfile
        cfg = {"tenant": {"tenantId": "11111111-1111-1111-1111-111111111111", "clientId": "22222222-2222-2222-2222-222222222222"},
               "modules": {"licensing": {"enabled": False}, "usage": {"enabled": False}, "powerbi": {"enabled": False}, "flowhistory": {"enabled": False}}}
        hub = Hub(cfg, tempfile.mkdtemp(), env_get=lambda k: "secret")
        with mock.patch.dict(C.COLLECTORS, {"platform": lambda c: (_ for _ in ()).throw(ppm_http.ApiError(401, "HTTP 401: bad"))}):
            hub.sync()
        st = {m["id"]: m for m in hub.describe()["modules"]}
        self.assertEqual(st["platform"]["state"], "error")
        self.assertIn("401", st["platform"]["detail"])


class ScheduleTests(unittest.TestCase):
    def utc(self, *a):
        from datetime import datetime, timezone
        return datetime(*a, tzinfo=timezone.utc)

    def test_daily_run_is_one_am_eastern_and_follows_daylight_saving(self):
        import ppm_schedule as S
        # 00:30 EST on 11 Nov is 05:30 UTC: due half an hour later, at 06:00 UTC.
        self.assertEqual(S.next_daily(self.utc(2026, 11, 11, 5, 30)), self.utc(2026, 11, 11, 6, 0))
        # Exactly on the minute it moves to the next day.
        self.assertEqual(S.next_daily(self.utc(2026, 11, 11, 6, 0)), self.utc(2026, 11, 12, 6, 0))
        # Clocks go forward on 8 Mar 2026: 01:00 is then EDT, which is 05:00 UTC.
        self.assertEqual(S.next_daily(self.utc(2026, 3, 7, 12, 0)), self.utc(2026, 3, 8, 6, 0))
        self.assertEqual(S.next_daily(self.utc(2026, 3, 8, 6, 0)), self.utc(2026, 3, 9, 5, 0))

    def test_bad_settings_fall_back_instead_of_failing(self):
        import ppm_schedule as S
        self.assertEqual(S.next_daily(self.utc(2026, 11, 11, 5, 30), "25:99"), self.utc(2026, 11, 11, 6, 0))
        self.assertEqual(S.next_daily(self.utc(2026, 11, 11, 5, 30), "02:15"), self.utc(2026, 11, 11, 7, 15))
        self.assertIsNotNone(S.next_daily(self.utc(2026, 11, 11, 5, 30), "01:00", "Not/AZone"))

    def test_next_due_picks_the_earlier_one_and_allows_either_to_be_off(self):
        import ppm_schedule as S
        self.assertEqual(S.next_due(100, 50), (50, "daily"))
        self.assertEqual(S.next_due(40, 50), (40, "interval"))
        self.assertEqual(S.next_due(40, None), (40, "interval"))


class SnapshotTests(unittest.TestCase):
    TENANT = {"tenantId": "11111111-1111-1111-1111-111111111111", "clientId": "22222222-2222-2222-2222-222222222222"}

    def hub(self, d, tenant=None):
        cfg = {"tenant": tenant or self.TENANT, "refreshMinutes": 60,
               "modules": {"licensing": {"enabled": False}, "usage": {"enabled": False}, "powerbi": {"enabled": False}, "flowhistory": {"enabled": False}}}
        return Hub(cfg, d, env_get=lambda k: "secret")

    def synced(self, d):
        hub = self.hub(d)
        platform = {"flows": [], "apps": [], "connections": [], "environments": [], "counts": {"flows": 0}, "marker": "hello"}

        def collect(c):
            c.data["_directory"] = {"1": {"name": "Ana", "upn": "ana@x.com"}}
            return platform
        with mock.patch.dict(C.COLLECTORS, {"platform": collect}):
            hub.sync()
        return hub

    def test_a_synced_snapshot_loads_instantly_with_its_timestamp(self):
        import tempfile
        import ppm_snapshot
        d = tempfile.mkdtemp()
        with mock.patch.object(ppm_snapshot, "protect", lambda b: b[::-1]), mock.patch.object(ppm_snapshot, "unprotect", lambda b: b[::-1]):
            first = self.synced(d)
            self.assertTrue(first.snapshot["savedAt"])
            again = self.hub(d)
        self.assertEqual(again.data["platform"]["marker"], "hello")
        self.assertEqual(again.data["_directory"]["1"]["name"], "Ana")
        st = {m["id"]: m for m in again.describe()["modules"]}["platform"]
        self.assertTrue(st["fromSnapshot"] and st["lastSync"] and st["state"] == "ok")
        self.assertEqual(again.describe()["snapshot"]["savedAt"], first.snapshot["savedAt"])
        self.assertGreater(again.next_sync_in(60), 3000)  # fresh: served until it is due
        self.assertEqual(again.next_sync_in(0), 0)

    def test_it_is_not_stored_in_the_clear_and_foreign_or_old_snapshots_are_ignored(self):
        import tempfile
        import ppm_snapshot
        d = tempfile.mkdtemp()
        with mock.patch.object(ppm_snapshot, "protect", lambda b: b[::-1]), mock.patch.object(ppm_snapshot, "unprotect", lambda b: b[::-1]):
            self.synced(d)
            with open(ppm_snapshot.path(d), "rb") as f:
                self.assertNotIn(b"ana@x.com", f.read())
            other = self.hub(d, {**self.TENANT, "tenantId": "33333333-3333-3333-3333-333333333333"})
            self.assertEqual((other.data.get("platform"), other.snapshot), (None, None))
            with mock.patch("ppm_hub.COLLECT_REV", 99):
                stale = self.hub(d)
            self.assertEqual((stale.data["platform"]["marker"], stale.next_sync_in(60)), ("hello", 0))  # shown, but refreshed at once

    def test_a_snapshot_that_cannot_be_decrypted_is_ignored(self):
        import tempfile
        import ppm_snapshot

        def refuse(b):
            raise OSError("not your key")
        d = tempfile.mkdtemp()
        with mock.patch.object(ppm_snapshot, "protect", lambda b: b), mock.patch.object(ppm_snapshot, "unprotect", lambda b: b):
            self.synced(d)
        with mock.patch.object(ppm_snapshot, "unprotect", refuse):
            self.assertIsNone(self.hub(d).snapshot)

    def test_a_module_switched_on_after_the_snapshot_is_the_only_one_left_to_sync(self):
        import tempfile
        import ppm_snapshot
        d = tempfile.mkdtemp()
        with mock.patch.object(ppm_snapshot, "protect", lambda b: b), mock.patch.object(ppm_snapshot, "unprotect", lambda b: b):
            self.synced(d)
            cfg = {"tenant": self.TENANT, "refreshMinutes": 60,
                   "modules": {"licensing": {"enabled": False}, "usage": {"enabled": False}, "powerbi": {"enabled": True}, "flowhistory": {"enabled": False}}}
            hub = Hub(cfg, d, env_get=lambda k: "secret")
        self.assertEqual(hub.missing_modules(), ["powerbi"])  # platform came back from the snapshot
        self.assertEqual(self.hub(tempfile.mkdtemp()).missing_modules(), ["platform"])  # nothing saved: everything enabled is missing

    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows only")
    def test_dpapi_round_trip(self):
        import tempfile
        import ppm_snapshot
        d = tempfile.mkdtemp()
        saved = ppm_snapshot.save(d, {"data": {"upn": "ana@x.com"}})
        self.assertTrue(saved)
        with open(ppm_snapshot.path(d), "rb") as f:
            self.assertNotIn(b"ana@x.com", f.read())
        self.assertEqual(ppm_snapshot.load(d)["data"]["upn"], "ana@x.com")


class AnalyticsAiTests(unittest.TestCase):
    def test_demo_analytics_has_priced_recommendations(self):
        import ppm_analytics as A
        import ppm_demo
        a = A.analyze(ppm_demo.generate(), {"skus": {"FLOW_PER_USER": 15}, "defaultPremiumUser": 15})
        self.assertTrue(a["recommendations"])
        self.assertGreater(a["savingsMonthly"], 0)
        self.assertEqual(a["savingsAnnual"], a["savingsMonthly"] * 12)
        self.assertTrue(a["byDepartment"] and a["byConnector"])

    def test_ai_payload_excludes_names_by_default(self):
        import ppm_analytics as A
        import ppm_demo
        a = A.analyze(ppm_demo.generate())
        self.assertNotIn("topOwners", A.ai_payload(a))
        self.assertIn("topOwners", A.ai_payload(a, include_personal=True))

    def test_validate_definition(self):
        import ppm_ai
        good = {"triggers": {"t": {"type": "Request"}}, "actions": {"a": {"type": "Compose", "runAfter": {}}, "b": {"type": "Http", "runAfter": {"a": ["Succeeded"]}}}}
        errs, warns = ppm_ai.validate_definition(good)
        self.assertEqual(errs, [])
        self.assertTrue(any("HTTP" in w for w in warns))
        bad = {"triggers": {"t": {}, "u": {}}, "actions": {"a": {"type": "Compose", "runAfter": {"zzz": []}}}}
        errs, _ = ppm_ai.validate_definition(bad)
        self.assertEqual(len(errs), 2)

    def test_generate_flow_validates_input_and_connectors(self):
        import ppm_ai

        class Stub:
            name = "stub"
            def complete(self, system, user, json_mode=True):
                return json.dumps({"name": "N", "connectors": ["shared_sql", "evil;drop", 5], "steps": ["x"],
                                   "definition": {"triggers": {"t": {"type": "Request"}}, "actions": {"a": {"type": "Compose"}}}})
        env = {"id": "e1", "name": "E", "type": "Sandbox"}
        r = ppm_ai.generate_flow(Stub(), "do a thing", env)
        self.assertEqual(r["connectors"], ["shared_sql"])
        self.assertTrue(r["validation"]["ok"])
        self.assertTrue(any("premium" in w for w in r["validation"]["warnings"]))
        with self.assertRaises(ppm_http.ApiError):
            ppm_ai.generate_flow(Stub(), "x" * 2001, env)
        with self.assertRaises(ppm_http.ApiError):
            ppm_ai.generate_flow(Stub(), "", env)

    def test_non_json_model_output_is_rejected(self):
        import ppm_ai
        with self.assertRaises(ppm_http.ApiError):
            ppm_ai._loads("sorry, I cannot do that")

    def test_azure_endpoint_must_be_azure_host(self):
        import ppm_ai
        with self.assertRaises(ppm_http.ApiError):
            ppm_ai.AzureOpenAI({"endpoint": "https://evil.example.com", "deployment": "d"}, None, lambda k: None)
        ppm_ai.AzureOpenAI({"endpoint": "https://res.openai.azure.com", "deployment": "d", "auth": "entra"}, None, lambda k: None)


class DlpRemediationTests(unittest.TestCase):
    def platform(self):
        mk = lambda i, env, conns, owner="active": {"id": i, "env": env, "envName": env, "name": i, "state": "Started", "connectors": conns,  # noqa: E731
                                                     "owner": "O", "ownerState": owner, "ownerId": "x"}
        return {
            "environments": [{"id": "e1", "name": "E1", "type": "Production"}, {"id": "e2", "name": "E2", "type": "Sandbox"}, {"id": "e3", "name": "E3", "type": "Sandbox"}],
            "flows": [mk("f1", "e1", ["shared_sql"]), mk("f2", "e1", ["shared_office365", "shared_outlook"]), mk("f3", "e2", ["shared_sql"]), mk("f4", "e1", ["shared_teams"], "missing")],
            "apps": [], "connections": [{"id": "c1", "env": "e1", "envName": "E1", "connector": "shared_sql", "createdBy": "U", "status": "Error", "errorKind": "inactive-token"},
                                         {"id": "c2", "env": "e1", "envName": "E1", "connector": "shared_sql", "createdBy": "U", "status": "Error", "errorKind": "other"}],
            "dlp": [{"id": "p1", "name": "Base", "scope": "ExceptEnvironments", "environments": 1, "environmentIds": ["e3"], "default": "General", "connectorsByClass": {}, "createdBy": "A", "modified": None,
                     "groups": {"Confidential": ["shared_office365", "shared_teams"], "General": ["shared_outlook"], "Blocked": ["shared_sql"]}}]}

    def test_dlp_scope_violations_and_coverage(self):
        import ppm_dlp
        r = ppm_dlp.analyze(self.platform())
        self.assertEqual([u["id"] for u in r["coverage"]["uncovered"]], ["e3"])
        reasons = {(v["id"], v["reason"]) for v in r["violations"]}
        self.assertIn(("f1", "Uses a blocked connector"), reasons)
        self.assertIn(("f2", "Mixes Business and Non-business connectors"), reasons)
        self.assertIn("f3", {v["id"] for v in r["violations"]})  # e2 is covered and sql is blocked
        p = self.platform()
        p["flows"].append({"id": "f5", "env": "e3", "envName": "E3", "name": "f5", "state": "Started", "connectors": ["shared_sql"], "owner": "O", "ownerState": "active", "ownerId": "x"})
        self.assertNotIn("f5", {v["id"] for v in ppm_dlp.analyze(p)["violations"]})  # e3 has no policy
        p["flows"].append({"id": "f6", "env": "e1", "envName": "E1", "name": "f6", "state": "Started", "connectors": ["shared_logicflows"], "owner": "O", "ownerState": "active", "ownerId": "x"})
        after = ppm_dlp.analyze(p)
        self.assertNotIn("f6", {v["id"] for v in after["violations"]})  # unlisted system connector is not judged
        self.assertEqual(after["unlistedConnectors"][0]["connector"], "shared_logicflows")
        self.assertEqual(r["violatingItems"], len({v["id"] for v in r["violations"]}))

    def test_remediation_script_is_safe_and_whatif_capable(self):
        import ppm_remediate as R
        p = self.platform()
        p["flows"][3]["name"] = "evil'@\n$(Remove-Item C:\\ -Recurse) \u00e9"
        out = R.build(p, "orphaned-flows", None, "11111111-1111-1111-1111-111111111111")
        s = out["script"]
        self.assertIn("SupportsShouldProcess", s)
        self.assertIn("Set-AdminFlowOwnerRole", s)
        self.assertEqual(out["count"], 1)
        data_line = s.split("@'\n", 1)[1].split("\n'@", 1)[0]
        self.assertNotIn("\n", data_line)
        self.assertTrue(data_line.isascii())
        self.assertEqual(json.loads(data_line)[0]["id"], "f4")
        with self.assertRaises(ValueError):
            R.build(p, "orphaned-flows", None, "not-a-guid")
        with self.assertRaises(ValueError):
            R.build(p, "nope", None, None)

    def test_remediation_skips_unusual_ids_and_filters_environments(self):
        import ppm_remediate as R
        p = self.platform()
        p["connections"].append({"id": "bad id;rm", "env": "e1", "envName": "E1", "connector": "shared_sql", "createdBy": "U", "status": "Error", "errorKind": "inactive-token"})
        out = R.build(p, "stale-connections")
        self.assertEqual((out["count"], out["skipped"]), (1, 1))
        self.assertIn("Remove-AdminPowerAppConnection", out["script"])
        with self.assertRaises(ValueError):
            R.build(p, "stale-connections", ["e2"])

    def test_directory_search_and_script_route(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        self.assertTrue(hub.directory_search("a"[:1]) == [])
        hits = hub.directory_search("avery")
        self.assertTrue(hits)
        script = hub.remediation_script("orphaned-flows", [], hits[0]["id"])
        self.assertGreater(script["count"], 0)
        with self.assertRaises(ppm_http.ApiError):
            hub.remediation_script("orphaned-flows", [], "99999999-9999-9999-9999-999999999999")


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.Handler.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path, method="GET", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request(method, path, headers=headers or {})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body, r

    def test_static_allowlist(self):
        self.assertEqual(self.get("/")[0], 200)
        self.assertEqual(self.get("/assets/js/main.js")[0], 200)
        for p in ("/tools/server.py", "/config/powerplatform.example.json", "/assets/../tools/server.py", "/assets/%2e%2e/tools/server.py", "/.git/config"):
            self.assertEqual(self.get(p)[0], 404, p)

    def test_security_headers(self):
        _, _, r = self.get("/")
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")

    def test_post_requires_header(self):
        self.assertEqual(self.get("/api/sync", "POST")[0], 403)

    def test_static_gzip_etag_and_keepalive(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", "/assets/js/main.js", headers={"Accept-Encoding": "gzip"})
        r = c.getresponse()
        raw = r.read()
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        self.assertIn(b"__ppmReady", __import__("gzip").decompress(raw))
        etag = r.getheader("ETag")
        self.assertTrue(etag)
        self.assertEqual(r.getheader("Cache-Control"), "no-cache")
        c.request("GET", "/assets/js/main.js", headers={"If-None-Match": etag})  # same connection: keep-alive
        r2 = c.getresponse()
        self.assertEqual((r2.status, r2.read()), (304, b""))
        c.request("GET", "/api/status")
        r3 = c.getresponse()
        r3.read()
        self.assertEqual(r3.getheader("Cache-Control"), "no-store")
        c.close()

    def test_post_closes_connection(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("POST", "/api/sync")
        r = c.getresponse()
        r.read()
        self.assertEqual(r.getheader("Connection"), "close")
        c.close()

    def test_access_list_counts_clients(self):
        self.get("/")
        self.get("/healthz")
        st, body, _ = self.get("/api/access")
        self.assertEqual(st, 200)
        ips = {c["ip"]: c for c in json.loads(body)["clients"]}
        self.assertIn("127.0.0.1", ips)
        self.assertGreaterEqual(ips["127.0.0.1"]["visits"], 1)

    def test_people_endpoints(self):
        st, body, _ = self.get("/api/people?q=avery")
        self.assertEqual(st, 200)
        upn = json.loads(body)["results"][0]["upn"]
        st, body, _ = self.get("/api/people/profile?upn=" + upn)
        prof = json.loads(body)
        self.assertEqual((st, prof["upn"]), (200, upn))
        self.assertTrue(prof["licences"] and prof["usage"])
        self.assertTrue(prof["groups"]["available"] and prof["groups"]["total"] >= 3)
        g = prof["groups"]
        self.assertEqual(sum(c["count"] for c in g["categories"]), g["total"])
        self.assertTrue(all(i["tier"] in {c["key"] for c in g["categories"]} for i in g["items"]))
        self.assertIn("default", {i["tier"] for i in g["items"]})
        self.assertTrue(g["insights"] and g["peers"]["compared"] >= 0)
        for product in ("powerplatform", "m365", "powerbi", "dynamics"):
            st, body, _ = self.get("/api/people/usage?product=" + product)
            self.assertEqual((st, json.loads(body)["available"]), (200, True), product)
        self.assertEqual(self.get("/api/people/usage?product=nope")[0], 400)
        st, body, _ = self.get("/api/people/usage?product=copilot")
        cop = json.loads(body)
        self.assertEqual(st, 200)
        self.assertGreater(cop["spend"]["licensed"], 0)
        self.assertEqual(cop["spend"]["monthly"], cop["spend"]["licensed"] * cop["spend"]["pricePerLicence"])
        self.assertTrue(cop["artifacts"]["recorded"] and cop["artifacts"]["artifacts"] > 0)
        self.assertEqual(self.get("/api/people/profile?upn=nobody@nowhere")[0], 404)

    def test_api_data(self):
        st, body, _ = self.get("/api/data/platform")
        self.assertEqual(st, 200)
        self.assertIn("flows", json.loads(body))
        self.assertEqual(self.get("/api/data/nope")[0], 404)

    def test_analytics_and_builder_routes(self):
        st, body, _ = self.get("/api/analytics")
        self.assertEqual(st, 200)
        self.assertIn("recommendations", json.loads(body))
        env_id = server.Handler.hub.data["platform"]["environments"][0]["id"]
        server.Handler.hub._last_ai = 0
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("POST", "/api/builder/generate", body=json.dumps({"description": "notify me", "environmentId": env_id}),
                  headers={"X-PPM": "1", "Content-Type": "application/json"})
        r = c.getresponse()
        out = json.loads(r.read())
        self.assertEqual(r.status, 200)
        self.assertEqual(out["provider"], "demo")
        self.assertTrue(out["validation"]["ok"])
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("POST", "/api/builder/generate", body=json.dumps({"description": "x", "environmentId": "nope"}),
                  headers={"X-PPM": "1", "Content-Type": "application/json"})
        server.Handler.hub._last_ai = 0
        self.assertEqual(c.getresponse().status, 400)

    def test_disallowed_client_is_refused(self):
        server.Handler.networks = [ipaddress.ip_network("10.255.255.0/24")]
        try:
            self.assertEqual(self.get("/api/status")[0], 403)
        finally:
            server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]


class AccessLogTests(unittest.TestCase):
    def test_records_name_counts_and_persists(self):
        import tempfile
        import ppm_access
        path = os.path.join(tempfile.mkdtemp(), "access.json")
        done = threading.Event()

        def resolver(ip):
            done.set()
            return "AA-TEST01.corp.example"
        log = ppm_access.AccessLog(path, resolver)
        log.record("10.1.2.3", page_load=True)
        log.record("10.1.2.3")
        self.assertTrue(done.wait(2))
        for _ in range(50):
            if log.snapshot()["clients"][0]["host"]:
                break
            threading.Event().wait(0.05)
        c = log.snapshot()["clients"][0]
        self.assertEqual((c["ip"], c["visits"], c["requests"], c["short"]), ("10.1.2.3", 1, 2, "AA-TEST01"))
        log.flush()
        again = ppm_access.AccessLog(path, resolver).snapshot()["clients"][0]
        self.assertEqual((again["host"], again["requests"]), ("AA-TEST01.corp.example", 2))

    def test_unresolvable_address_is_kept_without_a_name(self):
        import ppm_access
        log = ppm_access.AccessLog(None, lambda ip: "")
        log.record("10.9.9.9")
        self.assertEqual(log.snapshot()["clients"][0]["host"], "")


class PeopleTests(unittest.TestCase):
    def setUp(self):
        import ppm_people
        self.p = ppm_people
        self.directory = {
            "1": {"name": "Ana Reyes", "upn": "ana@x.com", "enabled": True, "dept": "Claims", "skus": ["SPE_E5", "POWER_BI_PRO"],
                  "last": "2026-11-01T00:00:00Z", "lastInteractive": "2026-11-01T00:00:00Z"},
            "2": {"name": "Ben Ortiz", "upn": "ben@x.com", "enabled": False, "dept": "IT", "skus": ["SPE_E5"], "last": None},
            "3": {"name": "Ann Lee", "upn": "annlee@x.com", "enabled": True, "dept": "", "skus": []}}
        self.audit = {"ana@x.com": {"MicrosoftTeams": {"count": 5, "last": "2026-11-10T00:00:00Z"}, "CRM": {"count": 2, "last": "2026-11-09T00:00:00Z"},
                                    "Endpoint": {"count": 9, "last": "2026-11-10T00:00:00Z"}}}
        self.args = (self.directory, [], {"ana@x.com": {"Power Apps": {"count": 3, "last": "2026-11-08T00:00:00Z"}}}, self.audit,
                     {"ana@x.com": {"count": 7, "last": "2026-11-07T00:00:00Z"}}, {})

    def test_tenant_counts_separate_accounts_from_licensed_people(self):
        d = {**self.directory, "4": {"name": "Guest", "upn": "g@y.com", "enabled": True, "guest": True, "skus": ["SPE_E5"]},
             "5": {"name": "Room", "upn": "room@x.com", "enabled": True, "skus": []}}
        c = self.p.tenant_counts(d)
        self.assertEqual((c["accounts"], c["guests"], c["licensed"]), (5, 1, 3))
        self.assertEqual((c["licensedEnabledMembers"], c["licensedDisabled"], c["licensedGuests"], c["unlicensedEnabledMembers"]), (1, 1, 1, 2))
        self.assertEqual(c["bySku"][0], {"sku": "SPE_E5", "users": 3})
        self.assertEqual(self.p.tenant_counts({})["accounts"], 0)
        staff = {"1": {"enabled": True, "dept": "Claims", "title": "Analyst"}, "2": {"enabled": True, "dept": "IT", "title": ""},
                 "3": {"enabled": False, "dept": "IT", "title": "Admin"}, "4": {"enabled": True, "guest": True, "dept": "X", "title": "Y"}}
        self.assertEqual(self.p.tenant_counts(staff)["employeesEstimate"], 1)

    def test_groups_view_orders_active_directory_first_and_classifies(self):
        groups = [{"id": "b", "displayName": "Cloud team", "groupTypes": ["Unified"]},
                  {"id": "a", "displayName": "SG-Claims", "securityEnabled": True, "onPremisesSyncEnabled": True},
                  {"id": "c", "displayName": "DL-All", "mailEnabled": True, "groupTypes": ["DynamicMembership"], "onPremisesSyncEnabled": True}]
        v = self.p.groups_view(groups, {"a"})
        self.assertEqual([i["name"] for i in v["items"]], ["DL-All", "SG-Claims", "Cloud team"])
        by = {i["name"]: i for i in v["items"]}
        self.assertEqual((by["SG-Claims"]["kind"], by["SG-Claims"]["direct"], by["DL-All"]["direct"]), ("Security", True, False))
        self.assertEqual((by["Cloud team"]["kind"], by["Cloud team"]["source"]), ("Microsoft 365 group", "Cloud"))
        self.assertTrue(by["DL-All"]["dynamic"])
        self.assertEqual((v["total"], v["adSynced"]), (3, 2))

    def test_group_tiers_separate_defaults_from_outlying_and_access_groups(self):
        import ppm_groups as G
        items = [{"id": k, "name": n} for k, n in (("a", "SG-Domain-Users"), ("b", "SG-Claims-Auditors"), ("c", "DL-Claims-Team"), ("d", "SG-PowerApps-Makers"),
                                                   ("e", "SG-E5-Licensed"), ("f", "Mystery"), ("g", "Bipolar Research"))]
        stats = {"a": {"size": 900}, "b": {"size": 5}, "c": {"size": 40}, "d": {"size": 12}, "e": {"size": 300, "licences": ["SPE_E5"]}, "g": {"size": 3}}
        G.classify(items, stats, 1000)
        tier = {i["name"]: i["tier"] for i in items}
        self.assertEqual(tier, {"SG-Domain-Users": "default", "SG-Claims-Auditors": "small", "DL-Claims-Team": "shared", "SG-PowerApps-Makers": "access",
                                "SG-E5-Licensed": "access", "Mystery": "unknown", "Bipolar Research": "small"})
        self.assertEqual([i["tier"] for i in items], ["access", "access", "small", "small", "shared", "default", "unknown"])
        self.assertEqual(G.hints_for("SG-PowerApps-Makers"), ["Power Platform"])
        self.assertEqual(G.hints_for("Bipolar Research"), [])
        self.assertEqual({c["key"]: c["count"] for c in G.categories(items)}["access"], 2)

    def test_peers_split_exact_from_close(self):
        import ppm_groups as G
        groups = [{"id": g, "name": g.upper()} for g in "abcd"]
        members = {"a": {"me", "x", "y", "z"}, "b": {"me", "x", "y"}, "c": {"me", "x", "y"}, "d": {"me", "x"}}
        directory = {u: {"name": u.upper(), "upn": u + "@x.com"} for u in ("x", "y", "z")}
        r = G.peers("me", groups, members, directory)
        self.assertEqual([p["id"] for p in r["exact"]], ["x"])
        self.assertEqual([(p["id"], p["shared"], p["missing"]) for p in r["close"]], [("y", 3, ["D"])])
        self.assertEqual((r["compared"], r["exactTotal"], r["closeTotal"]), (4, 1, 1))  # z shares 1 of 4: not close
        r2 = G.peers("me", groups, {"a": {"me", "x"}}, directory)
        self.assertEqual((r2["compared"], r2["skipped"]), (1, ["B", "C", "D"]))

    def test_group_stat_reads_size_licences_and_roles_and_keeps_errors(self):
        gid = "11111111-2222-3333-4444-555555555555"
        c = ctx()
        c.data["_sku_names"] = {"sku-1": "SPE_E5"}

        def fake_http(method, url, token=None, **kw):
            self.assertEqual(kw["headers"]["ConsistencyLevel"], "eventual")
            return 200, b"42", {}

        def fake_get(url, tok=None, **kw):
            return {"assignedLicenses": [{"skuId": "sku-1"}], "isAssignableToRole": True}
        with mock.patch.object(C, "http", fake_http), mock.patch.object(C, "get_json", fake_get), \
                mock.patch.object(C, "paged", lambda *a, **k: iter([{"roleDefinition": {"displayName": "Global Reader"}}])):
            s = C._group_stat(c, gid)
        self.assertEqual((s["size"], s["licences"], s["roles"], s["errors"]), (42, ["SPE_E5"], ["Global Reader"], []))

        def denied(*a, **k):
            raise ppm_http.ApiError(403, "no")
        with mock.patch.object(C, "http", denied), mock.patch.object(C, "get_json", denied):
            s = C._group_stat(c, gid)
        self.assertEqual((s["size"], len(s["errors"])), (None, 2))
        self.assertEqual(C.group_stats(c, ["../evil"]), {})

    def test_search_matches_the_mailbox_address(self):
        d = {"1": {"name": "Ana Reyes", "upn": "ana@corp.local", "mail": "ana.reyes@x.com", "enabled": True}}
        self.assertEqual(self.p.search(d, "ana.reyes@x")[0]["upn"], "ana@corp.local")

    def test_search_prefers_prefix_and_enabled(self):
        names = [r["name"] for r in self.p.search(self.directory, "an")]
        self.assertEqual(names, ["Ana Reyes", "Ann Lee"])
        self.assertEqual(self.p.search(self.directory, "a"), [])

    def test_profile_collects_latest_trace_per_application(self):
        prof = self.p.profile("ANA@x.com", *self.args)
        self.assertEqual(prof["licences"], ["SPE_E5", "POWER_BI_PRO"])
        apps = {u["app"]: u for u in prof["usage"]}
        self.assertEqual(set(apps), {"Power Apps", "MicrosoftTeams", "CRM", "Endpoint", "Power BI activity"})
        self.assertEqual(apps["CRM"]["product"], "Dynamics 365")
        self.assertEqual(prof["usage"][0]["app"], "MicrosoftTeams")  # newest first
        self.assertIsNone(self.p.profile("nobody@x.com", *self.args))

    def test_m365_table_lists_licensed_people_with_no_activity(self):
        t = self.p.usage_table("m365", *self.args[:1], [], None, self.audit, None, {})
        rows = {r["upn"]: r for r in t["rows"]}
        self.assertEqual(set(rows), {"ana@x.com", "ben@x.com"})  # licensed or active; Ann Lee has neither
        self.assertIsNone(rows["ben@x.com"]["last"])
        self.assertEqual(t["apps"], ["MicrosoftTeams"])  # Endpoint is plumbing, CRM belongs to Dynamics

    def test_tables_report_a_missing_source_instead_of_guessing(self):
        self.assertFalse(self.p.usage_table("m365", self.directory, [], None, None, None, {})["available"])
        self.assertFalse(self.p.usage_table("powerbi", self.directory, [], None, self.audit, None, {})["available"])
        self.assertTrue(self.p.usage_table("dynamics", self.directory, [], None, self.audit, None, {})["available"])  # audit CRM events
        with self.assertRaises(ValueError):
            self.p.usage_table("nope", self.directory, [], None, None, None, {})


class WorkspaceFigureTests(unittest.TestCase):
    def test_licence_spend_prefers_the_by_license_sheet_of_the_newest_workbook(self):
        import ppm_workspace as W
        old = {"id": "a", "name": "old.xlsx", "uploaded": "2026-11-01T00:00:00Z", "sheets": {
            "By license": {"columns": ["License", "Records", "Annual cost"], "rows": [["Microsoft 365 E5", 10, 6000]], "rowCount": 1}}}
        new = {"id": "b", "name": "new.xlsx", "uploaded": "2026-11-11T00:00:00Z", "sheets": {
            "Read me": {"columns": ["x"], "rows": [], "rowCount": 0},
            "By license": {"columns": ["License", "Records", "Annual cost", "Renewal (keep)"], "rowCount": 4, "rows": [
                ["Microsoft 365 E5", 100, 72000, 0], ["Microsoft 365 E5 - GCCHIGH", 25, 20592, 0], ["Total (follows filters)", "", "", ""], ["Visio Plan 2", 0, 5, 0]]}}}
        r = W.licence_spend([old, new])
        self.assertEqual(r["dataset"]["id"], "b")
        self.assertEqual(r["annualLicenceSpend"], 92592.0)
        e5, gov = r["licences"]
        self.assertEqual((e5["perUserMonth"], e5["gov"]), (60.0, False))
        self.assertEqual((gov["perUserMonth"], gov["gov"]), (68.64, True))

    def test_licence_spend_falls_back_to_decision_rows_and_reports_nothing_when_absent(self):
        import ppm_workspace as W
        ds = {"id": "c", "name": "c.xlsx", "uploaded": "x", "sheets": {"License detail": {
            "profile": "renewal-decisions", "rowCount": 3, "columns": ["UPN", "License", "Annual cost"],
            "rows": [["a", "Power BI Pro", 168], ["b", "Power BI Pro", 168], ["c", "Visio Plan 2", 180]]}}}
        r = W.licence_spend([ds])
        self.assertEqual({x["license"]: x["records"] for x in r["licences"]}, {"Power BI Pro": 2, "Visio Plan 2": 1})
        self.assertEqual(r["licences"][-1]["perUserMonth"], 15.0)
        self.assertIsNone(W.licence_spend([]))
        self.assertIsNone(W.licence_spend([{"id": "d", "name": "d", "uploaded": "", "sheets": {"s": {"columns": ["a"], "rows": [], "rowCount": 0}}}]))


class IngestTests(unittest.TestCase):
    def xlsx(self, rows):
        """Build a minimal .xlsx in memory so the stdlib reader is exercised for real."""
        import io
        import zipfile
        strings, sheet = [], []
        for r, row in enumerate(rows, start=1):
            cells = []
            for c, val in enumerate(row):
                ref = f"{chr(64 + c + 1)}{r}"
                if isinstance(val, str):
                    if val not in strings:
                        strings.append(val)
                    cells.append(f'<c r="{ref}" t="s"><v>{strings.index(val)}</v></c>')
                else:
                    cells.append(f'<c r="{ref}"><v>{val}</v></c>')
            sheet.append(f'<row r="{r}">{"".join(cells)}</row>')
        ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>')
            z.writestr("xl/_rels/workbook.xml.rels",
                       '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
            z.writestr("xl/sharedStrings.xml", f'<sst {ns}>' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>")
            z.writestr("xl/worksheets/sheet1.xml", f'<worksheet {ns}><sheetData>{"".join(sheet)}</sheetData></worksheet>')
        return buf.getvalue()

    def test_reads_xlsx_and_finds_the_header_below_a_title_block(self):
        import ppm_ingest
        blob = self.xlsx([["License spend report"], ["Generated today"], [],
                          ["UPN", "Employee", "License", "Decision", "Annual cost"],
                          ["a@x.com", "Ann", "E5", "Keep", 720],
                          ["b@x.com", "Bob", "Visio", "Remove", 180]])
        ds = ppm_ingest.ingest("report.xlsx", blob)
        sheet = ds["sheets"]["Data"]
        self.assertEqual(sheet["columns"], ["UPN", "Employee", "License", "Decision", "Annual cost"])
        self.assertEqual(sheet["rowCount"], 2)
        self.assertEqual(sheet["rows"][0], ["a@x.com", "Ann", "E5", "Keep", 720])
        self.assertEqual(sheet["profile"], "renewal-decisions")

    def test_reads_csv_and_rejects_other_types(self):
        import ppm_ingest
        ds = ppm_ingest.ingest("x.csv", b"UPN,Decision\na@x.com,Keep\n")
        self.assertEqual(ds["sheets"]["Sheet1"]["rows"], [["a@x.com", "Keep"]])
        with self.assertRaises(ValueError):
            ppm_ingest.ingest("x.pdf", b"%PDF")
        with self.assertRaises(ValueError):
            ppm_ingest.ingest("x.csv", b"")

    def test_column_refs_and_excel_dates(self):
        import ppm_ingest
        self.assertEqual(ppm_ingest._col_index("A1"), 1)
        self.assertEqual(ppm_ingest._col_index("AB12"), 28)
        self.assertEqual(ppm_ingest._excel_date(45000), "2023-03-15")

    def test_duplicate_headings_are_made_unique(self):
        import ppm_ingest
        cols, rows = ppm_ingest.split_header([["Name", "Name", "Cost"], ["a", "b", 1]])
        self.assertEqual(cols, ["Name", "Name 2", "Cost"])
        self.assertEqual(rows, [["a", "b", 1]])


class ReconcileTests(unittest.TestCase):
    sheet = {"columns": ["UPN", "Employee", "License", "Decision", "Annual cost", "Stage (saved vs final)"],
             "rows": [["keep.active@x.com", "A", "E5", "Keep", 720, "FINALIZED - locked"],
                      ["keep.stale@x.com", "B", "E5", "Keep", 720, "SAVED"],
                      ["remove.active@x.com", "C", "E5", "Remove", 720, "SAVED"],
                      ["ghost@x.com", "D", "E5", "Keep", 720, "SAVED"]]}

    def licensing(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        iso = lambda d: (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        return {"users": [
            {"upn": "keep.active@x.com", "enabled": True, "lastSignIn": iso(3), "flow": True},
            {"upn": "keep.stale@x.com", "enabled": True, "lastSignIn": iso(400), "flow": False},
            {"upn": "remove.active@x.com", "enabled": True, "lastSignIn": iso(2), "flow": False},
        ]}

    def test_votes_match_the_live_evidence(self):
        import ppm_reconcile as R
        res = R.reconcile(self.sheet, self.licensing())
        by = {r["upn"]: r for r in res["rows"]}
        self.assertEqual(by["keep.active@x.com"]["verdict"], R.AGREE)
        self.assertEqual(by["keep.stale@x.com"]["verdict"], R.DISAGREE)
        self.assertEqual(by["remove.active@x.com"]["verdict"], R.DISAGREE)
        self.assertEqual(by["ghost@x.com"]["verdict"], R.UNVERIFIED)
        self.assertGreater(by["keep.stale@x.com"]["confidence"], 40)
        self.assertEqual(by["keep.stale@x.com"]["expected"], "Remove")

    def test_summary_separates_saving_from_risk(self):
        import ppm_reconcile as R
        s = R.reconcile(self.sheet, self.licensing())["summary"]
        self.assertEqual(s["keepButUnused"]["count"], 1)
        self.assertEqual(s["potentialSaving"], 720)
        self.assertEqual(s["removeButActive"]["count"], 1)
        self.assertEqual(s["riskExposure"], 720)

    def test_directory_proves_a_disabled_account_without_licensing_data(self):
        import ppm_reconcile as R
        directory = {"1": {"upn": "ghost@x.com", "name": "D", "enabled": False}}
        res = R.reconcile(self.sheet, self.licensing(), directory=directory)
        ghost = next(r for r in res["rows"] if r["upn"] == "ghost@x.com")
        self.assertEqual(ghost["verdict"], R.DISAGREE)
        self.assertEqual(ghost["expected"], "Remove")
        self.assertEqual(ghost["evidence"][0]["signal"], "Entra account disabled")

    def test_sheet_without_the_needed_columns_is_refused(self):
        import ppm_reconcile as R
        with self.assertRaises(ValueError):
            R.reconcile({"columns": ["A", "B"], "rows": [["1", "2"]]}, self.licensing())

    def test_decision_wording_is_normalised(self):
        import ppm_reconcile as R
        self.assertEqual(R.classify_decision("Keep (required)"), "Keep")
        self.assertEqual(R.classify_decision("Reclaim licence"), "Remove")
        self.assertEqual(R.classify_decision(""), "")

    def test_big_sheets_return_only_the_rows_worth_reviewing(self):
        import ppm_reconcile as R
        res = R.reconcile(self.sheet, self.licensing(), top=2)
        self.assertTrue(res["truncated"])
        self.assertEqual(res["returned"], 2)
        self.assertEqual(res["checked"], 4)
        # the summary still covers every row, not just the ones returned
        self.assertEqual(res["summary"]["total"], 4)
        self.assertTrue(all(r["verdict"] == R.DISAGREE for r in res["rows"]))

    def test_untrimmed_runs_return_everything(self):
        import ppm_reconcile as R
        res = R.reconcile(self.sheet, self.licensing(), top=None)
        self.assertFalse(res["truncated"])
        self.assertEqual(res["returned"], 4)

    def test_background_sign_in_counts_as_activity(self):
        import ppm_reconcile as R
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        iso = lambda d: (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        live = {"upn": "keep.stale@x.com", "enabled": True, "lastSignIn": iso(2),
                "lastInteractive": iso(400), "lastNonInteractive": iso(2)}
        res = R.reconcile(self.sheet, {"users": [live]}, top=None)
        row = next(r for r in res["rows"] if r["upn"] == "keep.stale@x.com")
        self.assertEqual(row["verdict"], R.AGREE)
        self.assertIn("non-interactive", row["evidence"][0]["detail"])


class InsightTests(unittest.TestCase):
    cols = ["UPN", "Employee", "License", "Decision", "Annual cost", "Stage (saved vs final)",
            "Answer came from", "Copilot usage", "Days since use", "E5 account type"]

    def sheet(self, *rows):
        return {"columns": self.cols, "rows": [list(r) for r in rows]}

    def test_usage_state_never_treats_missing_data_as_idle(self):
        import ppm_reconcile as R
        self.assertEqual(R.usage_state("Entra: No activity", "")[0], R.IDLE)
        self.assertEqual(R.usage_state("", 500)[0], R.IDLE)
        self.assertEqual(R.usage_state("", 10)[0], R.ACTIVE)
        self.assertEqual(R.usage_state("Unused 365+ days", "")[0], R.IDLE)
        self.assertEqual(R.usage_state("Usage Data Unavailable", "")[0], R.UNKNOWN)
        self.assertEqual(R.usage_state("Not reported", "")[0], R.UNKNOWN)
        self.assertEqual(R.usage_state("", 200, idle_days=365)[0], R.LOW)

    def test_insights_split_good_from_bad_decisions(self):
        import ppm_insights as P
        s = self.sheet(
            ("a@x", "A", "E5", "Remove", 720, "SAVED", "Manager on the dashboard", "", 800, ""),
            ("b@x", "B", "E5", "Keep", 720, "SAVED", "Manager on the dashboard", "", 800, ""),
            ("c@x", "C", "E5", "Keep", 720, "FINALIZED - locked", "System rule - required E5 baseline", "Entra: No activity", "", ""),
            ("d@x", "D", "E5", "Keep", 720, "SAVED", "Manager on the dashboard", "Not reported", "", ""),
            ("e@x", "E", "E5", "Remove", 720, "SAVED", "Manager on the dashboard", "", 5, ""),
            ("f@x", "F", "E5", "Keep", 720, "SAVED", "Manager on the dashboard", "", 2, ""),
            ("g@x", "G", "E5", "Not yet decided", 720, "OPEN - no answer yet", "", "Entra: No activity", "", ""),
            ("h@x", "H", "E5", "Keep", 720, "SAVED", "Manager on the dashboard", "Entra: No activity", "", "Service / automation account"))
        r = P.analyse(s, 365)
        by = {i["id"]: i for i in r["insights"]}
        self.assertEqual(by["removed-idle"]["count"], 1)
        self.assertEqual(by["removed-idle"]["tone"], "good")
        self.assertEqual(by["removed-idle"]["trend"], "up")
        self.assertEqual(by["kept-human-idle"]["count"], 1)
        self.assertEqual(by["kept-human-idle"]["tone"], "bad")
        self.assertEqual(by["kept-human-idle"]["trend"], "down")
        self.assertEqual(by["kept-system-idle"]["count"], 1)
        self.assertEqual(by["kept-system-idle"]["finalized"], 1)
        self.assertEqual(by["kept-unknown"]["count"], 1)
        self.assertEqual(by["removed-active"]["count"], 1)
        self.assertEqual(by["kept-active"]["count"], 1)
        self.assertEqual(by["open-idle"]["count"], 1)
        # a service account that never signs in is not an argument against keeping it
        self.assertEqual(r["stats"]["nonPersonIdleExcluded"], 1)
        self.assertEqual(r["stats"]["securedSaving"], 720)
        self.assertEqual(r["recommendations"][0]["severity"], "high")

    def test_threshold_changes_what_counts_as_idle(self):
        import ppm_insights as P
        s = self.sheet(("b@x", "B", "E5", "Keep", 720, "SAVED", "Manager on the dashboard", "", 400, ""))
        self.assertEqual({i["id"]: i["count"] for i in P.analyse(s, 365)["insights"]}["kept-human-idle"], 1)
        self.assertEqual({i["id"]: i["count"] for i in P.analyse(s, 730)["insights"]}["kept-human-idle"], 0)

    def test_hub_drill_down_returns_only_the_rows_behind_a_tile(self):
        import tempfile
        import ppm_ingest
        from ppm_hub import ApiError
        csv = ("UPN,Employee,License,Decision,Annual cost,Answer came from,Days since use\n"
               "a@x,A,E5,Keep,720,Manager on the dashboard,800\n"
               "b@x,B,E5,Keep,720,Manager on the dashboard,3\n").encode()
        with tempfile.TemporaryDirectory() as d:
            hub = Hub({}, d, demo=False)
            ds = hub.ingest_upload("x.csv", csv)
            res = hub.check_decisions(ds["id"], None, None, "kept-human-idle", 365)
            self.assertEqual([r["upn"] for r in res["rows"]], ["a@x"])
            self.assertEqual(res["insight"]["id"], "kept-human-idle")
            self.assertFalse(res["liveData"])
            with self.assertRaises(ApiError):
                hub.check_decisions(ds["id"], None, None, "nope", 365)
            ins = hub.decision_insights(ds["id"], None, 365)
            self.assertEqual({i["id"]: i["count"] for i in ins["insights"]}["kept-active"], 1)


class QueryTests(unittest.TestCase):
    def table(self):
        import ppm_query
        return ppm_query.Table("d1", "export.xlsx", "Sheet1", {
            "columns": ["UPN", "Employee", "License", "Decision", "Annual cost", "Stage", "Days since use"],
            "rows": [["a@x.com", "Ann Lee", "Visio Plan 2", "Keep", 180, "FINALIZED - locked", 200],
                     ["b@x.com", "Bob Ray", "Microsoft 365 E5", "Remove", 720, "SAVED - awaiting", 5],
                     ["c@x.com", "Cara Diaz", "Microsoft 365 Copilot", "Keep", 360, "SAVED - awaiting", 10]],
            "profile": "renewal-decisions"})

    def test_plain_english_becomes_filters(self):
        import ppm_query
        p = ppm_query.parse("show me finalized keeps costing more than 100 unused for 90 days")
        self.assertEqual(p["filters"]["decision"], "Keep")
        self.assertEqual(p["filters"]["stage"], "finalized")
        self.assertEqual(p["filters"]["cost_min"], 100)
        self.assertEqual(p["filters"]["unused_days"], 90)
        self.assertEqual(p["terms"], [])

    def test_search_applies_every_filter(self):
        import ppm_query
        r = ppm_query.search([self.table()], "finalized keeps unused for 90 days")
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["results"][0]["values"]["Employee"], "Ann Lee")

    def test_free_text_terms_must_all_match(self):
        import ppm_query
        self.assertEqual(ppm_query.search([self.table()], "copilot")["total"], 1)
        self.assertEqual(ppm_query.search([self.table()], "copilot visio")["total"], 0)

    def test_person_lookup_matches_name_or_upn(self):
        import ppm_query
        self.assertEqual(ppm_query.people([self.table()], "bob")["total"], 1)
        self.assertEqual(ppm_query.people([self.table()], "c@x.com")["total"], 1)
        self.assertEqual(ppm_query.people([self.table()], "z")["total"], 0)

    def test_people_shows_each_record_once_as_its_latest_save(self):
        import ppm_query
        cols = ["Employee", "UPN", "License", "Decision", "Last saved (UTC)"]
        detail = {"profile": "renewal-decisions", "columns": cols, "rows": [
            ["Ann Lee", "ann@x.com", "Visio", "Keep", "2026-10-30 19:15"], ["Ann Lee", "ann@x.com", "E5", "Keep", "2026-10-30 19:16"],
            ["Ann Lee", "ann@x.com", "E5", "Remove", "2026-10-30 19:18"], ["Bob", "bob@x.com", "E5", "Keep", ""]]}
        tracking = {"profile": "renewal-decisions", "columns": cols, "rows": detail["rows"][:3]}
        every = {"profile": "people", "columns": ["Save #"] + cols, "rows": [[i] + detail["rows"][i % 3] for i in range(9)]}
        extra = {"profile": "renewal-decisions", "columns": cols, "rows": [["Ann Lee", "ann@x.com", "Planner", "Remove", ""]]}
        T = ppm_query.Table
        tables = [T("old", "w.xlsx", "License detail", detail, "2026-11-11T10:00:00Z"),
                  T("new", "w.xlsx", "License detail", detail, "2026-11-11T12:00:00Z"),
                  T("new", "w.xlsx", "Saved - machine tracking", tracking, "2026-11-11T12:00:00Z"),
                  T("new", "w.xlsx", "Every save", every, "2026-11-11T12:00:00Z"),
                  T("new", "w.xlsx", "Review", extra, "2026-11-11T12:00:00Z")]
        r = ppm_query.people(tables, "ann@x.com")
        self.assertEqual(sorted((x["dataset"], x["sheet"], x["values"]["License"]) for x in r["results"]),
                         [("new", "License detail", "E5"), ("new", "License detail", "E5"), ("new", "License detail", "Visio"),
                          ("new", "Review", "Planner")])  # two real E5 records stay; copies, older uploads and the save log go
        self.assertEqual(ppm_query.people(tables, "bob")["total"], 1)

    def test_empty_question_asks_for_something_to_match(self):
        import ppm_query
        r = ppm_query.search([self.table()], "show me the")
        self.assertEqual(r["total"], 0)
        self.assertIn("note", r)


if __name__ == "__main__":
    unittest.main()


class ProductUsageTests(unittest.TestCase):
    LOG = ("Date (UTC),User,Username,Application,Resource,Resource ID,Status,Client app,IP address\n"
           "2026-11-06T10:00:00Z,A,a@x.com,CS App,Dataverse,00000007-0000-0000-c000-000000000000,Success,Browser,1.1.1.1\n"
           "2026-10-08T10:00:00Z,A,a@x.com,CS App,Dataverse,00000007-0000-0000-c000-000000000000,Success,Browser,1.1.1.1\n"
           "2026-11-05T10:00:00Z,B,b@x.com,CS App,Dataverse,00000007-0000-0000-c000-000000000000,Failure,Browser,1.1.1.1\n"
           "2026-11-05T10:00:00Z,C,c@x.com,Outlook,Office 365 Exchange Online,00000002-0000-0ff1-ce00-000000000000,Success,Browser,1.1.1.1\n").encode()

    def test_upload_is_recognised_compacted_and_indexed(self):
        import ppm_ingest
        import ppm_signins
        ds = ppm_ingest.ingest("dv.csv", self.LOG)
        sheet = ds["sheets"]["Sheet1"]
        self.assertEqual(sheet["profile"], "signin-log")
        self.assertNotIn("IP address", sheet["columns"])
        ix = ppm_signins.finish(ppm_signins.from_sheet(sheet), "dv.csv")
        p = ix["dynamics"]
        # a failed sign-in is not use, and another resource is not Dynamics
        self.assertEqual(set(p["users"]), {"a@x.com"})
        self.assertEqual(p["users"]["a@x.com"]["count"], 2)
        self.assertEqual(p["users"]["a@x.com"]["last"], "2026-11-06T10:00:00Z")
        self.assertEqual(p["windowDays"], 30)

    def rows(self, license_name, upn, decision):
        sheet = {"columns": ["UPN", "Employee", "License", "Decision", "Annual cost"],
                 "rows": [[upn, "P", license_name, decision, 1260]]}
        return sheet

    def run_row(self, license_name, upn, decision, live=None, usage=None):
        import ppm_reconcile as R
        res = R.reconcile(self.rows(license_name, upn, decision), {"users": live or []}, usage_index=usage, top=None)
        return res["rows"][0]

    def index(self, last="2026-11-06T10:00:00Z", window_from="2026-10-07T00:00:00Z"):
        import ppm_signins
        ix = {}
        ppm_signins.add_event(ix, "dynamics", "a@x.com", last, "CS App")
        ppm_signins.add_event(ix, "dynamics", "other@x.com", window_from)
        ppm_signins.add_event(ix, "dynamics", "other@x.com", "2026-11-07T00:00:00Z")
        return ppm_signins.finish(ix, "dv.csv")

    def tenant_live(self, upn, days_ago=1, enabled=True):
        from datetime import datetime, timedelta, timezone
        t = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [{"upn": upn, "enabled": enabled, "lastSignIn": t, "lastNonInteractive": t}]

    def test_general_sign_in_is_not_a_keep_vote_for_a_product_licence(self):
        r = self.run_row("Dynamics 365 Customer Service Enterprise", "a@x.com", "Remove", live=self.tenant_live("a@x.com"))
        self.assertEqual(r["verdict"], "unverified")
        self.assertIn("not evidence of use", r["evidence"][0]["signal"])

    def test_product_sign_in_log_decides_dynamics_rows(self):
        from datetime import datetime, timezone
        now = datetime(2026, 11, 11, tzinfo=timezone.utc)
        import ppm_reconcile as R
        used = R.reconcile(self.rows("Dynamics 365 Customer Service Enterprise", "a@x.com", "Remove"),
                           {"users": self.tenant_live("a@x.com")}, now=now, usage_index=self.index(), top=None)["rows"][0]
        self.assertEqual(used["verdict"], "disagree")
        self.assertIn("Signed in to Dynamics 365 / Dataverse", used["evidence"][-1]["signal"])
        unused = R.reconcile(self.rows("Dynamics 365 Customer Service Enterprise", "z@x.com", "Remove"),
                             {"users": self.tenant_live("z@x.com")}, now=now, usage_index=self.index(), top=None)["rows"][0]
        self.assertEqual(unused["verdict"], "agree")
        self.assertIn("No Dynamics 365 / Dataverse sign-in", unused["evidence"][-1]["signal"])

    def test_dormant_account_still_counts_against_any_licence(self):
        r = self.run_row("Visio Plan 2", "a@x.com", "Keep", live=self.tenant_live("a@x.com", days_ago=400))
        self.assertEqual(r["verdict"], "disagree")
        self.assertEqual(r["expected"], "Remove")

    def test_suite_licences_still_use_the_general_sign_in(self):
        r = self.run_row("Microsoft 365 E5", "a@x.com", "Keep", live=self.tenant_live("a@x.com"))
        self.assertEqual(r["verdict"], "agree")

    def test_usage_shows_the_most_relevant_source_for_each_licence(self):
        import ppm_reconcile as R
        from datetime import datetime, timezone
        now = datetime(2026, 11, 11, tzinfo=timezone.utc)

        def usage(lic, upn, live=None):
            return R.reconcile(self.rows(lic, upn, "Keep"), {"users": live or []}, now=now, usage_index=self.index(), top=None)["rows"][0]["usage"]
        d = usage("Dynamics 365 Customer Service Enterprise", "a@x.com", self.tenant_live("a@x.com"))
        self.assertEqual((d["label"], d["source"]), ("Used 4 days ago", "Dynamics 365 / Dataverse sign-ins"))
        d = usage("Dynamics 365 Customer Service Enterprise", "z@x.com", self.tenant_live("z@x.com"))
        self.assertIn("No sign-in in the", d["label"])
        e5 = usage("Microsoft 365 E5", "a@x.com", self.tenant_live("a@x.com", days_ago=3))
        self.assertTrue(e5["label"].startswith("Last sign-in "))
        self.assertEqual(e5["source"], "Entra sign-in, interactive or not")
        # a tenant sign-in is not shown as usage of a product that has no source of its own
        v = usage("Visio Plan 2", "a@x.com", self.tenant_live("a@x.com"))
        self.assertEqual(v["source"], "Workbook")

    def test_copilot_use_in_90_days_is_keep_for_an_active_account(self):
        import ppm_reconcile as R
        cols = ["UPN", "Employee", "License", "Decision", "Annual cost", "Copilot usage", "Days since use", "Why (system reason)"]

        def vote(lic, decision, days, text, enabled=True, upn="a@x.com", directory=None):
            sheet = {"columns": cols, "rows": [[upn, "P", lic, decision, 360, text, days,
                                                "Source: Microsoft 365 usage report refreshed 2026-11-03."]]}
            live = self.tenant_live("a@x.com", enabled=enabled)
            return R.reconcile(sheet, {"users": live}, directory=directory, top=None)["rows"][0]
        r = vote("Microsoft 365 Copilot", "Keep", 76, "Light use")
        self.assertEqual(r["verdict"], "agree")
        self.assertEqual(r["entraState"], "Active")
        self.assertIn("usage report", r["usage"]["source"])
        # no use for 120 days is outside the 90-day window
        self.assertEqual(vote("Microsoft 365 Copilot", "Keep", 120, "Unused 90+ days")["verdict"], "disagree")
        # Visio keeps the 12-month window
        self.assertEqual(vote("Visio Plan 2", "Remove", 300, "Light use")["verdict"], "disagree")
        self.assertEqual(vote("Visio Plan 2", "Remove", 500, "Unused 365+ days")["verdict"], "agree")

    def test_disabled_or_missing_entra_accounts_are_remove_whatever_the_usage(self):
        import ppm_reconcile as R
        cols = ["UPN", "Employee", "License", "Decision", "Annual cost", "Copilot usage", "Days since use"]

        def vote(lic, upn, live, directory):
            sheet = {"columns": cols, "rows": [[upn, "P", lic, "Keep", 360, "Active", 3]]}
            return R.reconcile(sheet, {"users": live}, directory=directory, top=None)["rows"][0]
        # disabled in Entra, with Copilot used 3 days ago
        r = vote("Microsoft 365 Copilot", "a@x.com", self.tenant_live("a@x.com", enabled=False), None)
        self.assertEqual((r["verdict"], r["expected"], r["entraState"]), ("disagree", "Remove", "Disabled"))
        self.assertGreaterEqual(r["confidence"], 90)
        self.assertEqual(r["evidence"][0]["signal"], "Entra account disabled")
        self.assertTrue(all(e["weight"] == 0 for e in r["evidence"][1:]))
        self.assertIn("no longer with the company", r["suggested"])
        # no account in a full Entra user list
        directory = {"1": {"upn": "someone.else@x.com", "name": "S", "enabled": True}}
        r = vote("Microsoft 365 Copilot", "gone@x.com", [], directory)
        self.assertEqual((r["verdict"], r["entraState"]), ("disagree", "Not in Entra"))
        # GCC licences live in another tenant, so a missing account proves nothing
        r = vote("Microsoft 365 E5 - GCCHIGH", "gone@x.com", [], directory)
        self.assertEqual(r["entraState"], "Not visible")
        self.assertEqual(r["verdict"], "unverified")
        # without the Entra user list nothing is assumed
        self.assertEqual(vote("Microsoft 365 Copilot", "gone@x.com", [], None)["entraState"], "Not visible")

    def test_a_dormant_account_alone_does_not_force_remove(self):
        import ppm_reconcile as R
        sheet = {"columns": ["UPN", "Employee", "License", "Decision", "Annual cost", "Copilot usage", "Days since use"],
                 "rows": [["a@x.com", "P", "Microsoft 365 Copilot", "Keep", 360, "Active", 3]]}
        r = R.reconcile(sheet, {"users": self.tenant_live("a@x.com", days_ago=400)}, top=None)["rows"][0]
        self.assertEqual(r["entraState"], "Active")
        self.assertEqual(r["verdict"], "agree")

    def test_last_successful_sign_in_is_preferred_over_attempts(self):
        import ppm_reconcile as R
        last, note = R._last_activity({"lastSuccessful": "2026-11-01T00:00:00Z", "lastInteractive": "2026-11-10T00:00:00Z"})
        self.assertEqual(last, "2026-11-01T00:00:00Z")
        last, note = R._last_activity({"lastInteractive": "2026-11-10T00:00:00Z", "lastNonInteractive": None})
        self.assertIn("may include failed", note)

    def test_usage_sources_name_each_licences_source(self):
        import ppm_reconcile as R
        cols = ["UPN", "Employee", "License", "Decision", "Annual cost", "Copilot usage", "Days since use", "Why (system reason)"]
        sheet = {"columns": cols, "rows": [["a@x.com", "P", "Visio Plan 2", "Keep", 180, "Active", 5, "Source: Microsoft 365 usage report refreshed 2026-11-02."],
                                           ["b@x.com", "Q", "Visio Plan 2", "Keep", 180, "Usage Data Unavailable", "", ""]]}
        res = R.reconcile(sheet, {"users": []}, top=None)
        row = next(s for s in res["sources"] if s["license"] == "Visio Plan 2")
        self.assertEqual((row["rows"], row["withData"]), (2, 1))
        self.assertIn("Microsoft 365 usage report", row["source"])

    def test_collector_reads_both_kinds_of_sign_in(self):
        urls = []

        def fake_paged(url, tok, **kw):
            urls.append(url)
            ni = "nonInteractiveUser" in urllib_parse.unquote(url)
            return iter([{"createdDateTime": "2026-11-06T10:00:00Z", "userPrincipalName": "n@x.com" if ni else "i@x.com",
                          "appDisplayName": "App", "status": {"errorCode": 0}},
                         {"createdDateTime": "2026-11-06T11:00:00Z", "userPrincipalName": "bad@x.com", "status": {"errorCode": 50126}}])
        import urllib.parse as urllib_parse
        with mock.patch.object(C, "paged", fake_paged):
            out = C.collect_productusage(ctx({"productusage": {"days": 1, "sliceHours": 24}}))
        self.assertEqual(len(urls), 2)
        self.assertEqual(set(out["products"]["dynamics"]["users"]), {"i@x.com", "n@x.com"})
        self.assertEqual(out["counts"]["users"], 2)

    def _slices_run(self, behaviour, days=2):
        calls, seen = [], []

        def fake_paged(url, tok, **kw):
            calls.append(url)
            behaviour(len(calls), url)
            return iter([{"createdDateTime": "2026-11-06T10:00:00Z", "userPrincipalName": "a@x.com", "appDisplayName": "App", "status": {"errorCode": 0}}])
        c = C.Ctx(FakeAuth(), {"modules": {"productusage": {"days": days, "sliceHours": 24, "products": ["dynamics"]}}},
                  progress=lambda module, done, total, label: seen.append((done, total, label)))
        with mock.patch.object(C, "paged", fake_paged):
            return C.collect_productusage(c), calls, seen

    def test_sign_ins_are_read_in_time_slices_and_an_expired_page_is_retried(self):
        def expire_once(n, url):
            if n == 3:  # the first slice of the non-interactive pass
                raise ppm_http.ApiError(410, "Skip token has expired")
        out, calls, seen = self._slices_run(expire_once)
        self.assertEqual(len(calls), 5)  # 2 interactive slices, then 2 non-interactive slices plus the retry
        self.assertEqual((out["counts"]["signIns"], out["warnings"]), (4, []))
        self.assertTrue(all("createdDateTime lt" in urllib.parse.unquote_plus(u) for u in calls))
        self.assertEqual(seen[-1][:2], (4, 4))  # a real total, not the sign-in cap

    def test_a_slice_that_keeps_expiring_is_skipped_and_reported_not_fatal(self):
        def always_expire_first_ni(n, url):
            if "beta" in url and n in (3, 4, 5):  # every attempt at the first non-interactive slice
                raise ppm_http.ApiError(410, "Skip token has expired")
        out, calls, _ = self._slices_run(always_expire_first_ni)
        self.assertEqual(out["counts"]["signIns"], 3)  # 2 interactive + the one non-interactive slice that worked
        self.assertIn("1 of 2 time slices could not be read", out["warnings"][0])

    def test_a_permission_error_stops_that_pass_at_once(self):
        def denied(n, url):
            if "beta" in url:
                raise ppm_http.ApiError(403, "forbidden")
        out, calls, _ = self._slices_run(denied, days=3)
        self.assertEqual(len(calls), 3 + 1)  # 3 interactive slices, one non-interactive attempt, then stop
        self.assertIn("3 of 3 time slices could not be read", out["warnings"][0])


class SpendTests(unittest.TestCase):
    RESULT = {"properties": {"columns": [{"name": "PreTaxCost"}, {"name": "BillingMonth"}, {"name": "ServiceName"}, {"name": "MeterCategory"}, {"name": "Currency"}],
                             "rows": [[50.0, "2026-10-01T00:00:00", "Power Platform", "Copilot Studio", "USD"], [30.0, "2026-11-01T00:00:00", "Power Platform", "Copilot Studio", "USD"],
                                      [12.5, "2026-11-01T00:00:00", "Power Platform", "Dataverse", "USD"], [900.0, "2026-11-01T00:00:00", "Virtual Machines", "Virtual Machines", "USD"]]}}

    def test_cost_rows_become_power_platform_lines_and_implied_credits(self):
        import ppm_spend as S
        s = S.summarize(S.parse_query(self.RESULT))
        self.assertEqual((s["total"], s["matched"], s["currency"]), (992.5, 92.5, "USD"))
        self.assertEqual([(x["category"], x["cost"]) for x in s["lines"]], [("Copilot Studio", 80.0), ("Dataverse", 12.5)])  # the VM line is not Power Platform
        self.assertEqual((s["copilotStudio"]["cost"], s["copilotStudio"]["credits"]), (80.0, 8000))  # 0.01 a credit
        self.assertEqual([m["month"] for m in s["byMonth"]], ["2026-10", "2026-11"])
        self.assertEqual(S.summarize(S.parse_query(self.RESULT), "[bad", 0.02)["copilotStudio"]["credits"], 4000)  # a bad pattern falls back to the default

    def test_a_numeric_usage_date_is_a_month_and_text_is_not_a_cost(self):
        import ppm_spend as S
        s = S.summarize([{"PreTaxCost": 5, "UsageDate": 20261014, "ServiceName": "Power Apps", "MeterCategory": "Power Apps"}, {"PreTaxCost": "n/a", "ServiceName": "Power Apps"}])
        self.assertEqual(s["byMonth"], [{"month": "2026-10", "cost": 5.0}])

    def test_capacity_is_converted_to_gb_and_environments_without_figures_are_flagged(self):
        import ppm_spend as S
        envs = [{"name": "e1", "properties": {"displayName": "Prod", "capacity": [{"capacityType": "Database", "actualConsumption": 2048, "capacityUnit": "MB"},
                                                                                  {"capacityType": "File", "actualConsumption": 512, "capacityUnit": "MB"}, {"capacityType": "Other", "actualConsumption": 9}]}},
                {"name": "e2", "properties": {"displayName": "Empty"}}]
        rows = S.capacity_rows(envs)
        self.assertEqual((rows[0]["name"], rows[0]["database"], rows[0]["file"], rows[0]["total"], rows[0]["reported"]), ("Prod", 2.0, 0.5, 2.5, True))
        self.assertFalse(rows[1]["reported"])
        self.assertEqual(S.capacity_totals(rows), {"environments": 2, "reported": 1, "database": 2.0, "file": 0.5, "log": 0})

    def run_costs(self, modules, posts, subs=()):
        seen = []

        def fake_post(url, tok, body, **kw):
            seen.append((url, body))
            r = posts(url)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter(subs)), mock.patch.object(C, "post_json", fake_post):
            return C.collect_costmgmt(ctx({"costmgmt": modules})), seen

    def test_cost_management_reads_each_visible_subscription(self):
        out, seen = self.run_costs({"days": 30}, lambda url: self.RESULT, subs=[{"subscriptionId": "s1", "displayName": "Prod", "state": "Enabled"}, {"subscriptionId": "s2", "state": "Disabled"}])
        self.assertEqual(len(seen), 1)
        self.assertIn("/subscriptions/s1/providers/Microsoft.CostManagement/query", seen[0][0])
        self.assertEqual(seen[0][1]["timeframe"], "Custom")
        self.assertEqual((out["scopes"][0]["name"], out["counts"]["scopes"], out["copilotStudio"]["cost"]), ("Prod", 1, 80.0))

    def test_a_scope_that_fails_is_reported_and_all_failing_is_an_error(self):
        denied = ppm_http.ApiError(403, "HTTP 403: no Cost Management Reader")
        out, _ = self.run_costs({"scopes": ["subscriptions/a", "subscriptions/b"]}, lambda url: denied if "/subscriptions/b/" in url else self.RESULT)
        self.assertEqual((out["counts"]["scopes"], len(out["warnings"]), out["scopes"][1]["error"][:8]), (1, 1, "HTTP 403"))
        with self.assertRaises(ppm_http.ApiError):
            self.run_costs({"scopes": ["subscriptions/a"]}, lambda url: denied)
        with self.assertRaises(ppm_http.ApiError):
            self.run_costs({"scopes": ["../etc"]}, lambda url: self.RESULT)  # only a subscription or billing path is accepted
        with self.assertRaises(ppm_http.ApiError):
            self.run_costs({}, lambda url: self.RESULT, subs=[])

    def test_a_scope_can_carry_a_label(self):
        out, _ = self.run_costs({"scopes": ["subscriptions/a"], "labels": {"/subscriptions/a/": "Production"}}, lambda url: self.RESULT)
        self.assertEqual(out["scopes"][0]["label"], "Production")

    def test_a_throttled_scope_is_retried_not_dropped(self):
        calls = []

        def posts(url):
            calls.append(url)
            return ppm_http.ApiError(429, "HTTP 429: Too many requests") if len(calls) < 3 else self.RESULT
        with mock.patch.object(ppm_http, "SLEEP", lambda s: None):
            out, _ = self.run_costs({"scopes": ["subscriptions/a"]}, posts)
        self.assertEqual((len(calls), out["counts"]["scopes"], out["warnings"]), (3, 1, []))
        with mock.patch.object(ppm_http, "SLEEP", lambda s: None), self.assertRaises(ppm_http.ApiError):
            self.run_costs({"scopes": ["subscriptions/a"]}, lambda url: ppm_http.ApiError(429, "HTTP 429"))  # gives up after the waits

    def test_capacity_collector_warns_when_the_api_returns_no_figures(self):
        envs = [{"name": "e1", "properties": {"displayName": "Prod"}}]
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter(envs)), mock.patch.object(C, "get_json", lambda url, tok, **kw: {}):
            out = C.collect_capacity(ctx())
        self.assertEqual((out["counts"], len(out["warnings"]), out["tenant"]), ({"environments": 1, "reported": 0}, 1, None))

    TENANT_CAP = {"licenseModelType": "StorageDriven", "capacitySummary": {"status": "Available", "statusMessage": "ok"}, "tenantCapacities": [
        {"capacityType": "Database", "capacityUnits": "MB", "totalCapacity": 633607.0, "status": "Available",
         "consumption": {"actual": 451010.7, "rated": 469843.6, "actualUpdatedOn": "2026-12-06T14:18:33+00:00"},
         "capacityEntitlements": [
             {"capacitySubType": "DatabaseBase", "totalCapacity": 30720.0, "maxNextLifecycleDate": "2026-12-31T23:59:59+00:00",
              "licenses": [{"displayName": "Customer Service", "totalCapacity": 30720.0, "paid": {"enabled": 1013}}]},
             {"capacitySubType": "DatabaseAddOn", "totalCapacity": 226304.0, "maxNextLifecycleDate": "2026-12-31T23:59:59+00:00", "licenses": [{"displayName": "", "entitlementCode": "DB", "totalCapacity": 226304.0}]}]},
        {"capacityType": "ApiCallCount", "totalCapacity": 8045000.0}]}

    def test_tenant_capacity_reports_entitlement_against_use_in_gb(self):
        import ppm_spend as S
        t = S.tenant_capacity(self.TENANT_CAP)
        self.assertEqual([x["type"] for x in t["types"]], ["database"])  # only storage types, and only those present
        d = t["types"][0]
        self.assertEqual((d["entitled"], d["usedPct"], d["renews"], d["parts"]), (618.757, 71.2, "2026-12-31", {"base": 30.0, "addon": 221.0}))
        self.assertEqual(d["licences"][0]["name"], "DB")
        self.assertIsNone(S.tenant_capacity([]))
        self.assertIsNone(S.tenant_capacity({"tenantCapacities": []}))

    def test_capacity_collector_keeps_the_environment_figures_when_the_entitlement_is_refused(self):
        def refuse(url, tok, **kw):
            raise ppm_http.ApiError(403, "HTTP 403: forbidden")
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter([])), mock.patch.object(C, "get_json", refuse):
            out = C.collect_capacity(ctx())
        self.assertIsNone(out["tenant"])
        self.assertTrue(any("Tenant entitlement" in w for w in out["warnings"]))
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter([])), mock.patch.object(C, "get_json", lambda url, tok, **kw: self.TENANT_CAP):
            out = C.collect_capacity(ctx())
        self.assertEqual(out["counts"]["entitled_database_gb"], 618.757)


class FabricTests(unittest.TestCase):
    base = {"premiumSku": "P1", "peakUtilisationPct": 40, "viewers": 200, "creators": 10, "proHeld": 0,
            "growthPctPerYear": 20, "termYears": 3}

    def test_low_peak_is_right_sized_below_like_for_like(self):
        import ppm_fabric as F
        p = F.plan(self.base)
        by = {s["id"]: s for s in p["scenarios"]}
        self.assertEqual(by["equivalent"]["fSku"], "F64")
        self.assertLess(by["rightsized"]["cu"], 64)
        self.assertTrue(any(f["level"] == "save" for f in p["findings"]))
        self.assertEqual(p["requiredCuNow"], 32)

    def test_free_viewers_only_from_f64_and_pro_cost_follows(self):
        import ppm_fabric as F
        by = {s["id"]: s for s in F.plan(self.base)["scenarios"]}
        self.assertTrue(by["equivalent"]["freeViewers"])
        self.assertEqual(by["equivalent"]["proLicencesNeeded"], 10)
        self.assertGreater(by["rightsized"]["proLicencesNeeded"], 10)

    def test_discount_and_validation(self):
        import ppm_fabric as F
        full = F.plan(self.base)["scenarios"][0]["annualReservedUsd"]
        disc = F.plan(self.base, {"fabricDiscountPct": 10})["scenarios"][0]["annualReservedUsd"]
        self.assertAlmostEqual(disc / full, 0.9, places=2)
        with self.assertRaises(ValueError):
            F.plan({**self.base, "premiumSku": "P9"})

    def test_utilisation_reads_ratio_or_percent_and_matches_capacity(self):
        import ppm_fabric as F
        import ppm_query
        sheet = {"columns": ["Capacity name", "Utilization %"], "rows": [["Prod", 0.2], ["Prod", 0.5], ["Dev", 0.1]]}
        t = ppm_query.Table("d1", "metrics.csv", "Sheet1", sheet)
        u = {x["capacity"]: x for x in F.utilisation([t])}
        self.assertEqual(u["Prod"]["peak"], 50.0)
        ov = F.overview({"capacities": [{"name": "prod", "sku": "P1"}, {"name": "x", "sku": "F8"}]}, [t])
        self.assertEqual(ov["capacities"][0]["measured"]["peak"], 50.0)
        self.assertEqual(ov["capacities"][0]["fEquivalent"], "F64")
        self.assertEqual(ov["capacities"][1]["kind"], "fabric")

    def test_migration_risk_needs_an_overlap_window(self):
        import ppm_fabric as F
        self.assertEqual(F.estimate_migration(workspaces=50)["risk"], "unknown")
        self.assertEqual(F.estimate_migration(workspaces=50, overlap_days=10)["risk"], "high")

    def test_hub_and_server_endpoints(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        ov = hub.fabric_overview()
        self.assertEqual(ov["capacities"][0]["fEquivalent"], "F64")
        p = hub.fabric_plan({**self.base, "migration": {"workspaces": 312, "overlapDays": 90}})
        self.assertIn("migration", p)
        with self.assertRaises(server.ApiError):
            hub.fabric_plan({**self.base, "premiumSku": "nope"})

    def test_plan_uses_browser_rate_card_only_when_config_is_silent(self):
        base = {"premiumSku": "P1", "peakUtilisationPct": 40, "viewers": 10, "creators": 0, "proHeld": 0}
        plain = Hub({}, os.path.join(ROOT, "data"), demo=True).fabric_plan(dict(base))
        disc = Hub({}, os.path.join(ROOT, "data"), demo=True).fabric_plan({**base, "fabricDiscountPct": 10, "proPriceUsd": 20})
        self.assertAlmostEqual(disc["scenarios"][0]["annualReservedUsd"] / plain["scenarios"][0]["annualReservedUsd"], 0.9, places=2)
        self.assertEqual(disc["proUnitUsd"], 20)
        cfg = Hub({"pricing": {"fabricDiscountPct": 0, "skus": {"POWER_BI_PRO": 11}}}, os.path.join(ROOT, "data"), demo=True)
        self.assertEqual(cfg.fabric_plan({**base, "proPriceUsd": 20})["proUnitUsd"], 11)

    def test_exact_pro_counts_override_the_head_count_assumption(self):
        import ppm_fabric as F
        base = {"premiumSku": "P1", "peakUtilisationPct": 40, "viewers": 100, "creators": 10, "proHeld": 0}
        assumed = {s["id"]: s for s in F.plan(base)["scenarios"]}
        exact = {s["id"]: s for s in F.plan({**base, "creatorsWithPro": 10, "viewersWithPro": 100})["scenarios"]}
        self.assertEqual(exact["equivalent"]["proLicencesNeeded"], 0)
        self.assertEqual(exact["rightsized"]["proLicencesNeeded"], 0)
        self.assertGreater(assumed["equivalent"]["proLicencesNeeded"], 0)


class ProductViewTests(unittest.TestCase):
    def src(self, **over):
        flows = [
            {"id": "f1", "env": "e1", "envName": "Prod", "name": "Approve", "state": "Suspended", "suspensionReason": "ConnectionNotAuthorized", "ownerId": "u1",
             "ownerUpn": "ana@x.com", "connectors": ["shared_sql", "shared_servicebus"], "premium": True, "modified": "2026-11-10T00:00:00Z", "created": "2026-10-01T00:00:00Z", "trigger": "Button"},
            {"id": "f2", "env": "e1", "envName": "Prod", "name": "Other person", "state": "Started", "ownerId": "u9", "ownerUpn": "zed@x.com", "connectors": [], "modified": None}]
        plat = {"flows": flows, "apps": [], "customConnectors": [],
                "connections": [{"id": "c1", "env": "e1", "envName": "Prod", "connector": "shared_office365", "createdByUpn": "ana@x.com", "status": "Error", "errorKind": "inactive-token", "created": "2026-09-01T00:00:00Z"}],
                "dlp": [{"id": "d", "name": "Baseline", "scope": "AllEnvironments", "environmentIds": [], "groups": {"Confidential": ["shared_sql"], "General": ["shared_office365"], "Blocked": ["shared_servicebus"]}}]}
        base = {"directory": {"u1": {"name": "Ana", "upn": "ana@x.com", "enabled": True, "skus": ["POWER_BI_PRO", "Microsoft_365_Copilot"]}, "u9": {"name": "Zed", "upn": "zed@x.com", "enabled": True, "skus": []}},
                "lic": [], "usage": {"ana@x.com": {"Power Automate": {"count": 4, "last": "2026-11-11T00:00:00Z"}}},
                "usage_fail": {"ana@x.com": [{"time": "2026-11-11T01:00:00Z", "app": "Power Automate", "code": 53003, "reason": "Blocked by Conditional Access", "ca": "failure", "ip": "1.2.3.4"}]},
                "audit": {}, "audit_detail": None, "pbi": {}, "pbi_detail": None, "pbi_days": 3, "signins": {}, "platform": plat, "flowruns": None}
        base.update(over)
        return base

    def test_activity_accumulates_operations_objects_and_problems(self):
        import ppm_activity as A
        store = {}
        for i, (op, res) in enumerate([("CreateFlow", "Succeeded"), ("EditFlow", "Succeeded"), ("EditFlow", "Failed"), ("FlowSaveBlockedByDlp", "Succeeded")]):
            A.add(store, "ana@x.com", "powerplatform", {"CreationTime": f"2026-11-1{i}T00:00:00Z", "Workload": "MicrosoftFlow", "Operation": op, "ResultStatus": res,
                                                         "FlowDisplayName": "Approve", "EnvironmentName": "Prod", "FlowConnectorNames": "sql, teams"})
        A.finish(store)
        b = store["ana@x.com"]["powerplatform"]
        self.assertEqual((b["total"], b["ops"]["EditFlow"]["count"], b["last"]), (4, 2, "2026-11-13T00:00:00Z"))
        self.assertEqual(list(b["objects"].values())[0]["connectors"], "sql, teams")
        self.assertEqual(sorted(e["op"] for e in b["problems"]), ["EditFlow", "FlowSaveBlockedByDlp"])  # a failed result and a block-named operation
        self.assertEqual(A.group_of("OneDrive"), "sharepoint")
        self.assertIsNone(A.group_of("MicrosoftTeams"))

    def test_activity_is_bounded(self):
        import ppm_activity as A
        store = {}
        for i in range(200):
            A.add(store, "a@x.com", "sharepoint", {"CreationTime": f"2026-11-01T00:{i // 60:02d}:{i % 60:02d}Z", "Workload": "SharePoint", "Operation": "FileAccessed", "SiteUrl": f"https://s/{i}"})
        A.finish(store)
        b = store["a@x.com"]["sharepoint"]
        self.assertEqual((b["total"], len(b["objects"]), len(b["recent"])), (200, A.CAPS["objects"], A.CAPS["recent"]))

    def test_failed_signin_is_kept_and_success_is_not(self):
        import ppm_activity as A
        self.assertIsNone(A.failed_signin({"status": {"errorCode": 0}}, "Power Apps"))
        r = A.failed_signin({"createdDateTime": "t", "status": {"errorCode": 53003, "failureReason": "Blocked"}, "conditionalAccessStatus": "failure"}, "Power Apps")
        self.assertEqual((r["code"], r["ca"], r["app"]), (53003, "failure", "Power Apps"))

    def test_power_platform_view_lists_what_they_own_and_what_went_wrong(self):
        import ppm_peopleviews as V
        v = V.view("powerplatform", "ANA@x.com", self.src())
        sec = {s["id"]: s for s in v["sections"]}
        self.assertEqual([r["name"] for r in sec["flows"]["rows"]], ["Approve"])  # not Zed's flow
        self.assertEqual({p["kind"] for p in v["problems"]}, {"Suspended flow", "Breaks a DLP policy", "Connection in error", "Sign-in failed or interrupted"})
        self.assertEqual({r["connector"]: r["dlp"] for r in sec["connectors"]["rows"]}["servicebus"], "Blocked")
        self.assertIn("failedsignins", sec)
        self.assertTrue(any("purview" in n for n in v["notes"]))  # audit detail not collected yet: said so, not "no activity"
        self.assertFalse(next(s for s in v["sources"] if s["name"] == "Audit log detail")["ok"])

    def test_audit_problems_and_run_failures_are_added_when_collected(self):
        import ppm_activity as A
        import ppm_peopleviews as V
        detail = {}
        A.add(detail, "ana@x.com", "powerplatform", {"CreationTime": "2026-11-11T00:00:00Z", "Workload": "MicrosoftFlow", "Operation": "CreateFlow", "ResultStatus": "Failed", "FlowDisplayName": "New one"})
        v = V.view("powerplatform", "ana@x.com", self.src(audit_detail=A.finish(detail), flowruns={"f1": {"runs": 10, "failed": 3, "lastFailed": "2026-11-09T00:00:00Z", "lastError": "boom"}}))
        kinds = {p["kind"] for p in v["problems"]}
        self.assertTrue({"Failed", "Failed runs"} <= kinds)
        self.assertIn("touched", {s["id"] for s in v["sections"]})

    def test_copilot_view_flags_idle_licences_as_a_note_not_an_error(self):
        import ppm_peopleviews as V
        v = V.view("copilot", "ana@x.com", self.src(audit_detail={}))
        self.assertEqual(v["stats"][0]["value"], "Yes")
        self.assertEqual(v["problems"], [])  # holding an unused licence is not something that went wrong
        self.assertEqual([p["kind"] for p in v["observations"]], ["Licensed, no use seen"])
        self.assertEqual(V.view("copilot", "ana@x.com", self.src(audit_detail=None))["observations"], [])  # not collected: no claim either way

    def test_copilot_blocked_and_failed_requests_are_what_went_wrong(self):
        import ppm_activity as A
        import ppm_peopleviews as V
        detail = {}
        A.add(detail, "ana@x.com", "copilot", {"CreationTime": "2026-11-11T00:00:00Z", "Workload": "Copilot", "Operation": "CopilotInteraction",
                                               "CopilotEventData": {"AppHost": "Word", "AccessedResources": [{"Name": "Budget.xlsx", "Status": "failure", "PolicyDetails": "Blocked by a sensitivity label"}]}})
        A.add(detail, "ana@x.com", "copilot", {"CreationTime": "2026-11-12T00:00:00Z", "Workload": "Copilot", "Operation": "CopilotInteraction",
                                               "CopilotEventData": {"AppHost": "Teams", "Messages": [{"isPrompt": True, "JailbreakDetected": True}]}})
        A.add(detail, "ana@x.com", "copilot", {"CreationTime": "2026-11-13T00:00:00Z", "Workload": "Copilot", "Operation": "CopilotInteraction", "CopilotEventData": {"AppHost": "Excel"}})
        v = V.view("copilot", "ana@x.com", self.src(audit_detail=A.finish(detail)))
        texts = [p["text"] for p in v["problems"]]
        self.assertEqual(len(texts), 2)  # the third request was fine
        self.assertTrue(any("Budget.xlsx" in t and "sensitivity label" in t for t in texts))
        self.assertTrue(any("jailbreak" in t for t in texts))
        self.assertEqual(v["observations"], [])  # it is licensed and has used Copilot
        self.assertIn("recorded", v["problemsHelp"].replace("records", "recorded"))

    def test_unknown_person_and_product(self):
        import ppm_peopleviews as V
        self.assertIsNone(V.view("powerbi", "nobody@x.com", self.src()))
        with self.assertRaises(ValueError):
            V.view("nope", "ana@x.com", self.src())

    def test_summary_drops_the_tables_but_keeps_the_problem_count(self):
        import ppm_peopleviews as V
        s = V.summaries("ana@x.com", self.src())
        self.assertEqual(set(s), {"powerplatform", "powerbi", "dynamics", "sharepoint", "copilot"})
        self.assertNotIn("sections", s["powerplatform"])
        self.assertEqual(s["powerplatform"]["problemCount"], 4)
        self.assertLessEqual(len(s["powerplatform"]["problems"]), 4)


class ProductPeopleApiTests(ServerTests):
    def test_product_views_and_summaries(self):
        upn = next(iter(server.Handler.hub.data["_audit_detail"]))
        for product in ("powerplatform", "powerbi", "dynamics", "sharepoint", "copilot", "m365"):
            st, body, _ = self.get(f"/api/people/product?product={product}&upn={upn}")
            v = json.loads(body)
            self.assertEqual((st, v["product"]), (200, product))
            self.assertTrue(v["stats"] and isinstance(v["problems"], list) and isinstance(v["sections"], list), product)
        st, body, _ = self.get("/api/people/products?upn=" + upn)
        self.assertEqual((st, sorted(json.loads(body)["products"])), (200, ["copilot", "dynamics", "powerbi", "powerplatform", "sharepoint"]))
        self.assertEqual(self.get(f"/api/people/product?product=nope&upn={upn}")[0], 400)
        self.assertEqual(self.get("/api/people/product?product=powerbi&upn=nobody@nowhere")[0], 404)
        for product in ("sharepoint", "copilot"):
            st, body, _ = self.get("/api/people/usage?product=" + product)
            self.assertEqual((st, json.loads(body)["available"]), (200, True), product)


class AssistantTests(unittest.TestCase):
    class Stub:
        name = "stub"

        def __init__(self, out):
            self.out = out

        def complete(self, system, user, json_mode=True):
            self.system = system
            return json.dumps(self.out)

    def test_each_product_has_its_own_specialist_and_demo_draft(self):
        import ppm_ai
        self.assertEqual(set(ppm_ai.SPECIALISTS), {"m365", "powerbi", "dynamics", "sharepoint", "copilot", "contracts"})
        self.assertEqual(len({s["system"] for s in ppm_ai.SPECIALISTS.values()}), 6)
        for product in ppm_ai.SPECIALISTS:
            r = ppm_ai.assist(ppm_ai.DemoProvider(), product, "do a thing")
            self.assertEqual((r["product"], r["provider"]), (product, "demo"))
            self.assertTrue(r["artifacts"] and r["artifacts"][0]["language"] in ppm_ai.LANGUAGES)

    def test_the_agent_uses_the_products_own_persona(self):
        import ppm_ai
        stub = self.Stub({"artifacts": [{"title": "t", "language": "dax", "code": "x"}]})
        ppm_ai.assist(stub, "powerbi", "a measure")
        self.assertIn("DAX", stub.system)
        self.assertIn("Draft only", stub.system)

    def test_input_and_output_are_checked(self):
        import ppm_ai
        with self.assertRaises(ppm_ai.ApiError):
            ppm_ai.assist(self.Stub({}), "nope", "x")
        with self.assertRaises(ppm_ai.ApiError):
            ppm_ai.assist(self.Stub({}), "sharepoint", "")
        with self.assertRaises(ppm_ai.ApiError):
            ppm_ai.assist(self.Stub({}), "sharepoint", "x" * 2001)
        with self.assertRaises(ppm_ai.ApiError):  # no code to review
            ppm_ai.assist(self.Stub({"artifacts": [{"title": "t", "language": "powershell", "code": "  "}]}), "sharepoint", "x")

    def test_scripts_that_change_things_are_flagged(self):
        import ppm_ai
        out = {"artifacts": [{"title": "Cleanup", "language": "powershell", "code": "Remove-SPOSite -Identity x -Force\n$p = 'password123'"},
                             {"title": "Read", "language": "bogus", "code": "Get-SPOSite"}]}
        r = ppm_ai.assist(self.Stub(out), "sharepoint", "x")
        warns = " ".join(r["validation"]["warnings"])
        self.assertIn("Remove-SPOSite", warns)
        self.assertIn("no -WhatIf", warns)
        self.assertIn("-Force", warns)
        self.assertIn("credentials", warns)
        self.assertEqual([a["language"] for a in r["artifacts"]], ["powershell", "text"])  # an unknown language falls back to text
        self.assertNotIn("Read", warns)


class AssistApiTests(ServerTests):
    def test_assist_route(self):
        def post(body):
            server.Handler.hub._last_ai = 0
            c = http.client.HTTPConnection("127.0.0.1", self.port)
            c.request("POST", "/api/builder/assist", body=json.dumps(body), headers={"X-PPM": "1", "Content-Type": "application/json"})
            r = c.getresponse()
            out = (r.status, json.loads(r.read()))
            c.close()
            return out
        st, out = post({"product": "copilot", "description": "idle licences"})
        self.assertEqual((st, out["product"], out["provider"]), (200, "copilot", "demo"))
        self.assertEqual(post({"product": "nope", "description": "x"})[0], 400)
        self.assertEqual(post({"product": "copilot", "description": ""})[0], 400)


class PullTests(unittest.TestCase):
    class Auth:
        tenant_id = "t"

        def token(self, scope):
            return "tok"

    def ctx(self, cfg=None, progress=None):
        return C.Ctx(self.Auth(), cfg or {"modules": {"purview": {"pull": {"maxBlobs": 3, "parallel": 2}}}}, {}, progress=progress)

    EVENTS = {
        "u1": [{"Workload": "Copilot", "UserId": "Ana@x.com", "Operation": "CopilotInteraction", "CreationTime": "2026-11-10T10:00:00Z",
                "CopilotEventData": {"AppHost": "Word"}}, {"Workload": "MicrosoftTeams", "UserId": "ana@x.com", "Operation": "MessageSent", "CreationTime": "2026-11-10T10:01:00Z"}],
        "u2": [{"Workload": "Copilot", "UserId": "ben@x.com", "Operation": "CopilotInteraction", "CreationTime": "2026-11-11T10:00:00Z",
                "CopilotEventData": {"AppHost": "Teams", "Messages": [{"JailbreakDetected": True}]}}],
        "u3": [{"Workload": "Copilot", "UserId": "ana@x.com", "Operation": "CopilotInteraction", "CreationTime": "2026-11-12T10:00:00Z", "CopilotEventData": {"AppHost": "Excel"}}],
        "u4": [{"Workload": "Copilot", "UserId": "late@x.com", "Operation": "CopilotInteraction", "CreationTime": "2026-11-09T10:00:00Z"}],
    }

    def patched(self, fail=()):
        def get_json(uri, tok=None, **kw):
            if uri in fail:
                raise C.ApiError(429, "HTTP 429: slow down")
            return self.EVENTS[uri]
        return mock.patch.multiple(C, _ensure_feed=lambda *a: None, _list_blobs=lambda *a: list(self.EVENTS), get_json=get_json)

    def test_a_pull_keeps_only_its_products_events_and_stops_at_the_blob_limit(self):
        seen = []
        with self.patched():
            res = C.pull_audit(self.ctx(progress=lambda m, d, t, l: seen.append((m, d, t))), "copilot")
        self.assertEqual((res["read"], res["listed"], res["truncated"]), (3, 4, True))  # the 4th blob is over the limit of 3
        self.assertEqual(res["events"], 3)  # the Teams event is not Copilot's
        self.assertEqual(res["byWorkload"], [{"workload": "Copilot", "events": 3, "users": 2}])
        self.assertEqual(res["person"]["ana@x.com"]["Copilot"]["count"], 2)
        self.assertEqual(res["detail"]["ben@x.com"]["copilot"]["problems"][0]["result"], "Blocked")
        self.assertEqual(seen[-1], ("pull:copilot", 3, 3))

    def test_an_unreadable_blob_is_counted_and_skipped_not_fatal(self):
        with self.patched(fail={"u2"}):
            res = C.pull_audit(self.ctx(), "copilot")
        self.assertEqual((res["failed"], res["events"]), (1, 2))
        self.assertIn("429", res["firstError"])

    def test_unknown_source_is_refused(self):
        with self.assertRaises(C.ApiError):
            C.pull_audit(self.ctx(), "visio")

    def test_a_pull_replaces_only_its_workloads_in_the_data(self):
        import ppm_pulls
        data = {"_audit_users": {"ana@x.com": {"Copilot": {"count": 1, "last": "old"}, "MicrosoftTeams": {"count": 5, "last": "t"}}, "gone@x.com": {"Copilot": {"count": 2, "last": "old"}}},
                "_audit_detail": {"ana@x.com": {"copilot": {"total": 1}, "powerplatform": {"total": 9}}},
                "purview": {"audit": {"events": 100, "byWorkload": [{"workload": "Copilot", "events": 10, "users": 3}, {"workload": "Exchange", "events": 90, "users": 9}],
                                      "workloadsSeen": {"Copilot": 10, "Exchange": 90}, "byOperation": [{"workload": "Copilot", "operation": "x", "count": 10}], "recent": []}}}
        with self.patched():
            res = C.pull_audit(self.ctx({"modules": {"purview": {"pull": {"maxBlobs": 9}}}}), "copilot")
        ppm_pulls.apply(data, res, "2026-11-12T12:00:00Z")
        self.assertEqual(data["_audit_users"]["ana@x.com"]["MicrosoftTeams"]["count"], 5)  # untouched
        self.assertEqual(data["_audit_users"]["ana@x.com"]["Copilot"]["count"], 2)  # replaced by the fuller count
        self.assertNotIn("gone@x.com", data["_audit_users"])  # not seen in the deeper read
        self.assertEqual(data["_audit_detail"]["ana@x.com"]["powerplatform"], {"total": 9})
        audit = data["purview"]["audit"]
        self.assertEqual(audit["events"], 100 - 10 + 4)
        self.assertEqual({x["workload"]: x["events"] for x in audit["byWorkload"]}, {"Copilot": 4, "Exchange": 90})
        self.assertEqual((audit["pulls"]["copilot"]["events"], audit["pulls"]["copilot"]["at"]), (4, "2026-11-12T12:00:00Z"))

    def test_throttled_responses_are_counted_and_waited_out(self):
        import urllib.error
        calls = []

        class R:
            status = 200
            headers = {}

            def read(self):
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake(req, **kw):
            calls.append(1)
            if len(calls) < 3:
                raise urllib.error.HTTPError(req.full_url, 429, "slow", {"Retry-After": "7"}, None)
            return R()
        waits, before = [], ppm_http.STATS["throttled"]
        with mock.patch("urllib.request.urlopen", fake), mock.patch.object(ppm_http, "SLEEP", waits.append):
            ppm_http.http("GET", "https://manage.office.com/x", "t", retries=8)
        self.assertEqual((waits, ppm_http.STATS["throttled"] - before), ([7, 7], 2))


class HoldTests(unittest.TestCase):
    def test_one_throttled_request_makes_every_request_sharing_the_hold_wait(self):
        import time as _t
        waits = []

        class R:
            status, headers = 200, {}

            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        hold = ppm_http.Hold()
        hold.until = _t.time() + 20  # another worker was told to wait 20 s
        with mock.patch("urllib.request.urlopen", lambda req, **kw: R()), mock.patch.object(ppm_http, "SLEEP", waits.append):
            ppm_http.http("GET", "https://manage.office.com/x", "t", hold=hold)
            ppm_http.http("GET", "https://manage.office.com/x", "t")  # a request that does not share it is not held up
        self.assertEqual(len(waits), 1)
        self.assertTrue(19 <= waits[0] <= 20)


class CopilotUsageTests(unittest.TestCase):
    @staticmethod
    def event(day, thread, prompts=1, **data):
        d = {"AppHost": "Word", "ThreadId": thread, "Messages": [{"Id": "p", "isPrompt": True}] * prompts + [{"Id": "r", "isPrompt": False}]}
        d.update(data)
        return {"CreationTime": f"2026-11-{day:02d}T10:00:00Z", "Workload": "Copilot", "Operation": "CopilotInteraction", "CopilotEventData": d}

    def people(self, mine_events, peers, same_dept=True):
        """A detail store and directory: `mine` plus peers, each peer given as a list of events."""
        import ppm_activity as A
        detail, directory = {}, {"me": {"upn": "me@x.com", "dept": "Claims", "skus": ["Microsoft_365_Copilot"]}}
        for e in mine_events:
            A.add(detail, "me@x.com", "copilot", e)
        for i, events in enumerate(peers):
            upn = f"p{i}@x.com"
            directory[f"p{i}"] = {"upn": upn, "dept": "Claims" if same_dept else "Other", "skus": ["Microsoft_365_Copilot"]}
            for e in events:
                A.add(detail, upn, "copilot", e)
        return A.finish(detail), directory

    def test_events_become_prompts_chats_days_artifacts_and_searches(self):
        import ppm_activity as A
        import ppm_copilot
        store = {}
        made = {"Type": "html", "Name": "dash.html", "Action": "create", "Id": "f1"}
        for e in [self.event(10, "t1", 2), self.event(10, "t1", AccessedResources=[made]), self.event(11, "t2", AISystemPlugin=[{"Id": "Microsoft.Copilot.ImageGeneration"}],
                                                                  AccessedResources=[{"Type": "WebSearchQuery"}, {"Type": "docx", "Name": "a.docx", "Action": "read"}, {"Type": "EmailMessage"}, made],
                                                                  ModelTransparencyDetails=[{"ModelName": "gpt-56"}])]:
            A.add(store, "a@x.com", "copilot", e)
        A.add(store, "a@x.com", "copilot", {"CreationTime": "2026-11-12T10:00:00Z", "Workload": "Copilot", "Operation": "OutlookItemPrioritized", "CopilotEventData": {"ThreadId": "t9"}})
        A.finish(store)
        b = store["a@x.com"]["copilot"]
        self.assertNotIn("_threads", b["usage"])  # only needed while counting
        self.assertNotIn("_artifacts", b["usage"])
        m = ppm_copilot.usage(b)
        self.assertEqual((m["interactions"], m["prompts"], m["responses"], m["chats"], m["activeDays"]), (3, 4, 3, 2, 2))  # the prioritised-item event is not use
        self.assertEqual((m["promptsPerChat"], m["webSearches"], m["files"], m["emails"], m["models"]), (2.0, 1, 1, 1, {"gpt-56": 1}))
        self.assertEqual((m["artifacts"], m["artifactKinds"]), (2, {"HTML application": 1, "Image or diagram": 1}))  # the same file reported twice counts once; a file that was only read does not count
        self.assertIsNone(ppm_copilot.usage({"total": 5, "ops": {}}))  # collected before usage was recorded

    def test_artifact_kinds_follow_the_file_type_and_only_creations_count(self):
        import ppm_activity as A
        kind = lambda **r: A.artifact_kind({"Action": "create", **r})
        self.assertEqual([kind(Type="pdf"), kind(Name="Plan.DOCX"), kind(Type="xlsx"), kind(Name="a.zip"), kind(Name="fig.svg"), kind(Type="pptx"), kind(Name="x.bin")],
                         ["PDF", "Word document", "Excel workbook", "ZIP package", "Image or diagram", "PowerPoint deck", "Other"])
        self.assertIsNone(A.artifact_kind({"Type": "pdf", "Action": "read"}))
        self.assertIsNone(A.artifact_kind({"Type": "pdf"}))
        self.assertEqual(A.artifact_kind({"Type": "docx", "Action": "Created"}), "Word document")

    def test_consumption_fields_are_summed_only_when_the_event_has_them(self):
        import ppm_activity as A
        import ppm_copilot
        store = {}
        A.add(store, "a@x.com", "copilot", self.event(1, "t", Usage={"TotalTokens": 120, "note": "x"}, Billing={"CreditsConsumed": 2.5}, Flag={"hasTokens": True}))
        A.add(store, "a@x.com", "copilot", self.event(2, "t", Usage={"TotalTokens": 80}))
        A.add(store, "b@x.com", "copilot", self.event(2, "t"))
        A.finish(store)
        self.assertEqual(ppm_copilot.usage(store["a@x.com"]["copilot"])["meters"], {"TotalTokens": 200, "CreditsConsumed": 2.5})  # a boolean is not a count
        self.assertEqual(ppm_copilot.usage(store["b@x.com"]["copilot"])["meters"], {})
        org = ppm_copilot.organisation(store)
        self.assertEqual((org["people"], org["meters"]["TotalTokens"], org["artifacts"]), (2, 200, 0))

    def test_spend_is_the_licence_price_and_says_where_the_price_came_from(self):
        import ppm_copilot
        self.assertEqual(ppm_copilot.price(None)[0], 30)
        self.assertIn("assumption", ppm_copilot.price({})[1])
        self.assertEqual(ppm_copilot.price({"skus": {"Microsoft_365_Copilot": 21}}), (21, "pricing.skus.Microsoft_365_Copilot"))
        self.assertEqual(ppm_copilot.price({"copilotMonthly": 18, "skus": {"Microsoft_365_Copilot": 21}})[0], 18)
        s = ppm_copilot.spend({"copilotMonthly": 20, "currency": "USD"}, 100, 25)
        self.assertEqual((s["monthly"], s["annual"], s["idleMonthly"], s["idleAnnual"]), (2000, 24000, 500, 6000))
        self.assertEqual(ppm_copilot.cost_per_prompt(30.4, 10, 7), 0.7)  # a week of a 30.40 licence is 7.00, over 10 prompts
        self.assertIsNone(ppm_copilot.cost_per_prompt(30, 0, 7))

    def test_usage_is_bounded(self):
        import ppm_activity as A
        store = {}
        for i in range(120):
            A.add(store, "a@x.com", "copilot", {"CreationTime": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}T10:00:00Z", "Workload": "Copilot", "Operation": "CopilotInteraction",
                                                "CopilotEventData": {"ThreadId": f"t{i}", "ModelTransparencyDetails": [{"ModelName": f"m{i}"}]}})
        u = A.finish(store)["a@x.com"]["copilot"]["usage"]
        self.assertEqual((len(u["days"]), len(u["models"]), u["threads"]), (A.USAGE_CAPS["days"], A.USAGE_CAPS["models"], 120))

    def test_comparison_uses_the_department_when_it_is_big_enough(self):
        import ppm_copilot
        mine = [self.event(d, f"t{d}", 3) for d in range(1, 9)]
        peers = [[self.event(d, f"t{d}") for d in range(1, 1 + n)] for n in (1, 2, 2, 3, 4, 5)]
        detail, directory = self.people(mine, peers)
        directory["x"] = {"upn": "idle@x.com", "dept": "Claims", "skus": ["Microsoft_365_Copilot"]}  # holds a licence, never used it
        c = ppm_copilot.compare(detail, directory, "ME@x.com")
        self.assertEqual((c["scope"], c["activePeers"], c["licensedPeers"], c["inactivePeers"]), ("department", 6, 7, 1))
        rows = {r["key"]: r for r in c["rows"]}
        self.assertEqual((rows["prompts"]["value"], rows["prompts"]["median"], rows["prompts"]["percentile"]), (24, 2.5, 100))
        self.assertEqual(rows["artifacts"]["share"], 0)
        self.assertEqual(c["window"]["days"], 8)

    def test_a_small_department_is_compared_with_the_organisation(self):
        import ppm_copilot
        detail, directory = self.people([self.event(1, "t1")], [[self.event(1, "a")], [self.event(2, "b")]], same_dept=False)
        c = ppm_copilot.compare(detail, directory, "me@x.com")
        self.assertEqual((c["scope"], c["activePeers"]), ("organisation", 2))
        detail, directory = self.people([self.event(1, "t1")], [])
        self.assertIsNone(ppm_copilot.compare(detail, directory, "me@x.com"))  # no one to compare with
        self.assertIsNone(ppm_copilot.compare(detail, directory, "nobody@x.com"))

    def test_insights_restate_the_numbers_and_the_model_is_sent_no_names(self):
        import ppm_copilot
        mine = [self.event(d, f"t{d}", 1) for d in range(1, 3)]
        peers = [[self.event(d, f"t{d}", AISystemPlugin=[{"Id": "Microsoft.Copilot.ImageGeneration"}]) for d in range(1, 4)] for _ in range(6)]
        detail, directory = self.people(mine, peers)
        m = ppm_copilot.usage(detail["me@x.com"]["copilot"])
        c = ppm_copilot.compare(detail, directory, "me@x.com", m)
        kinds = {k for k, _, _ in ppm_copilot.insights(m, c)}
        self.assertIn("Artifacts", kinds)
        self.assertIn("Light use", kinds)
        sent = json.dumps(ppm_copilot.facts(m, c))
        for secret in ("me@x.com", "p0@x.com", "Claims"):
            self.assertNotIn(secret, sent)
        self.assertIn("Claims", json.dumps(ppm_copilot.facts(m, c, include_dept=True)))

    def test_view_shows_the_comparison_and_says_when_data_predates_it(self):
        import ppm_peopleviews as V
        base = ProductViewTests().src
        mine = [self.event(d, f"t{d}", 2, AccessedResources=[{"Type": "WebSearchQuery"}]) for d in range(1, 4)]
        detail, _ = self.people(mine, [[self.event(1, "a")] for _ in range(6)])
        directory = {"u1": {"name": "Ana", "upn": "me@x.com", "dept": "Claims", "enabled": True, "skus": ["Microsoft_365_Copilot"]},
                     **{f"p{i}": {"name": "P", "upn": f"p{i}@x.com", "dept": "Claims", "enabled": True, "skus": ["Microsoft_365_Copilot"]} for i in range(6)}}
        v = V.view("copilot", "me@x.com", base(directory=directory, audit_detail=detail))
        sec = {s["id"]: s for s in v["sections"]}
        self.assertIn("compare", sec)
        self.assertEqual({r["metric"]: r["value"] for r in sec["compare"]["rows"]}["Prompts entered"], "6")
        self.assertEqual({s["label"]: s["value"] for s in v["stats"]}["Chats"], 3)
        self.assertNotIn("Ana", json.dumps(sec["compare"]))  # peers are only ever shown as medians
        old = V.view("copilot", "me@x.com", base(directory=directory, audit_detail={"me@x.com": {"copilot": {"total": 4, "last": "t", "ops": {}, "objects": {}, "problems": [], "recent": []}}}))
        self.assertTrue(any("after the next Copilot read" in n for n in old["notes"]))
        self.assertNotIn("compare", {s["id"] for s in old["sections"]})

    def test_view_shows_artifacts_and_licence_cost(self):
        import ppm_peopleviews as V
        base = ProductViewTests().src
        art = lambda n, name: {"Type": "pdf", "Name": name, "Action": "create", "Id": f"id{n}"}
        mine = [self.event(d, f"t{d}", 2, AccessedResources=[art(d, f"r{d}.pdf")]) for d in range(1, 4)]
        detail, _ = self.people(mine, [[self.event(1, "a")] for _ in range(6)])
        directory = {"u1": {"name": "Ana", "upn": "me@x.com", "dept": "Claims", "enabled": True, "skus": ["Microsoft_365_Copilot"]},
                     **{f"p{i}": {"name": "P", "upn": f"p{i}@x.com", "dept": "Claims", "enabled": True, "skus": ["Microsoft_365_Copilot"]} for i in range(6)}}
        v = V.view("copilot", "me@x.com", base(directory=directory, audit_detail=detail, pricing={"copilotMonthly": 20, "currency": "USD"}))
        stats = {s["label"]: s for s in v["stats"]}
        self.assertEqual(stats["Artifacts generated"]["value"], 3)
        self.assertNotIn("Images generated", stats)
        self.assertEqual(stats["Licence cost"]["value"], "$20 a month")
        self.assertIn("Licence cost per prompt", stats)
        sec = {s["id"]: s for s in v["sections"]}
        self.assertEqual(sec["artifacts"]["rows"], [{"kind": "PDF", "count": 3}])
        self.assertNotIn("meters", sec)  # no token or credit fields in these events
        self.assertTrue(any("tokens or Copilot credits" in n for n in v["notes"]))

    def test_ai_answer_is_parsed_and_bounded(self):
        import ppm_ai

        class P:
            name = "fake"
            def complete(self, system, user, json_mode=True):
                self.sent = user
                return json.dumps({"summary": "s" * 5000, "strengths": ["a"] * 20, "opportunities": "nope", "tips": [{"title": "t", "how": "h"}, "junk"]})
        p = P()
        out = ppm_ai.copilot_compare(p, {"metrics": []})
        self.assertEqual((len(out["summary"]), len(out["strengths"]), out["opportunities"], out["tips"]), (1200, 5, [], [{"title": "t", "how": "h"}]))


class CopilotImportTests(CopilotUsageTests):
    """A Purview export for one person: only that address is kept, and it fills in days the live feed cannot reach."""

    def audit(self, upn, day, thread, op="CopilotInteraction", rid=None):
        ev = self.event(day, thread, 2)
        ev.update({"UserId": upn, "Operation": op, "Id": rid or f"{upn}-{day}-{thread}"})
        return ev

    def csv_text(self, rows):
        import csv
        import io
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["RecordId", "CreationDate", "RecordType", "Operation", "UserId", "AuditData"])
        for ev in rows:
            w.writerow([ev["Id"], ev["CreationTime"], "261", ev["Operation"], ev["UserId"], json.dumps(ev)])
        return out.getvalue()

    def test_only_the_requested_address_is_kept(self):
        import ppm_copilot_import as I
        rows = [self.audit("me@x.com", 1, "a"), self.audit("me@x.com", 2, "b"), self.audit("me@x.com", 2, "b"),  # a repeated record
                self.audit("ME-admin@x.com", 3, "c"), self.audit("other@x.com", 3, "d"), self.audit("me@x.com", 4, "e", op="FileAccessed")]
        rows[2]["Id"] = rows[1]["Id"]
        rows[5]["Workload"] = "SharePoint"
        s = I.parse_export(self.csv_text(rows), "ME@x.com", exclude=["me-admin@x.com"])["summary"]
        self.assertEqual((s["rows"], s["events"], s["otherPeople"], s["notCopilot"], s["duplicates"]), (6, 2, 2, 1, 1))
        self.assertEqual((s["from"], s["to"], s["hasDetail"]), ("2026-11-01", "2026-11-02", True))
        with self.assertRaises(ValueError):
            I.parse_export(self.csv_text(rows), "me-admin@x.com", exclude=["ME-ADMIN@x.com"])
        with self.assertRaises(ValueError):
            I.parse_export("a,b\n1,2\n", "me@x.com")

    def test_summary_columns_alone_still_count_days_and_interactions(self):
        import ppm_copilot_import as I
        text = "Date,User,Activity\n2026-11-03T10:00:00Z,me@x.com,CopilotInteraction\n2026-11-04T10:00:00Z,someone@x.com,CopilotInteraction\n"
        p = I.parse_export(text, "me@x.com")
        self.assertEqual((p["summary"]["events"], p["summary"]["hasDetail"]), (1, False))

    def test_imported_history_replaces_only_that_person_and_is_compared_like_for_like(self):
        import tempfile
        import ppm_copilot
        import ppm_copilot_import as I
        live_mine = [self.event(d, f"t{d}") for d in (8, 9)]
        peers = [[self.event(d, f"p{d}") for d in range(8, 10)] for _ in range(6)]
        detail, directory = self.people(live_mine, peers)
        before = {u: json.dumps(g, sort_keys=True) for u, g in detail.items() if u != "me@x.com"}
        rows = [self.audit("me@x.com", d, f"h{d}") for d in range(1, 10)]
        with tempfile.TemporaryDirectory() as d:
            I.save(d, "me@x.com", "export.csv", I.parse_export(self.csv_text(rows), "me@x.com"))
            store = I.load(d)
        merged = I.overlay(detail, store)
        self.assertEqual({u: json.dumps(g, sort_keys=True) for u, g in merged.items() if u != "me@x.com"}, before)  # nobody else changes
        bucket = merged["me@x.com"]["copilot"]
        self.assertEqual((ppm_copilot.usage(bucket)["activeDays"], bucket["imported"]["from"], bucket["imported"]["to"]), (9, "2026-11-01", "2026-11-09"))
        self.assertEqual(ppm_copilot.comparable(bucket)["activeDays"], 2)  # the days the peers were read for
        c = ppm_copilot.compare(merged, directory, "me@x.com", ppm_copilot.comparable(bucket))
        self.assertEqual((c["window"]["from"], c["window"]["to"]), ("2026-11-08", "2026-11-09"))
        self.assertIsNone(I.overlay(None, store))

    def test_export_that_ends_before_the_peer_days_is_compared_over_its_last_days(self):
        import tempfile
        import ppm_copilot
        import ppm_copilot_import as I
        detail, directory = self.people([self.event(8, "t8")], [[self.event(d, f"p{d}") for d in range(8, 10)] for _ in range(6)])
        rows = [self.audit("me@x.com", d, f"h{d}") for d in range(1, 6)]  # ends on the 5th, peers were read on the 8th and 9th
        with tempfile.TemporaryDirectory() as d:
            I.save(d, "me@x.com", "export.csv", I.parse_export(self.csv_text(rows), "me@x.com"))
            merged = I.overlay(detail, I.load(d))
        bucket = merged["me@x.com"]["copilot"]
        sh = bucket["peerWindow"]["shifted"]
        self.assertEqual((sh["from"], sh["to"], sh["days"], sh["peerFrom"], sh["peerTo"]), ("2026-11-04", "2026-11-05", 2, "2026-11-08", "2026-11-09"))
        self.assertEqual(ppm_copilot.comparable(bucket)["activeDays"], 2)
        self.assertIsNotNone(ppm_copilot.compare(merged, directory, "me@x.com", ppm_copilot.comparable(bucket)))

    def test_view_says_where_the_figures_came_from(self):
        import tempfile
        import ppm_copilot_import as I
        import ppm_peopleviews as V
        detail, _ = self.people([self.event(9, "t9")], [[self.event(9, f"p{i}")] for i in range(6)])
        with tempfile.TemporaryDirectory() as d:
            I.save(d, "me@x.com", "export.csv", I.parse_export(self.csv_text([self.audit("me@x.com", n, f"h{n}") for n in range(1, 10)]), "me@x.com"))
            merged = I.overlay(detail, I.load(d))
        directory = {"u1": {"name": "Ana", "upn": "me@x.com", "dept": "Claims", "enabled": True, "skus": ["Microsoft_365_Copilot"]},
                     **{f"p{i}": {"name": "P", "upn": f"p{i}@x.com", "dept": "Claims", "enabled": True, "skus": ["Microsoft_365_Copilot"]} for i in range(6)}}
        v = V.view("copilot", "me@x.com", ProductViewTests().src(directory=directory, audit_detail=merged))
        self.assertTrue(any("Purview audit export" in n for n in v["notes"]))
        self.assertEqual({s["label"]: s["value"] for s in v["stats"]}["Days with use"], 9)


class CopilotCompareApiTests(ServerTests):
    def post(self, body):
        server.Handler.hub._last_ai = 0
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("POST", "/api/people/copilot-compare", body=json.dumps(body), headers={"X-PPM": "1", "Content-Type": "application/json"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read()))
        c.close()
        return out

    def test_compare_route(self):
        import ppm_copilot
        data = server.Handler.hub.data
        upn = next(u for u, g in data["_audit_detail"].items() if ppm_copilot.compare(data["_audit_detail"], data["_directory"], u))
        st, out = self.post({"upn": upn})
        self.assertEqual((st, out["provider"]), (200, "demo"))
        self.assertTrue(out["summary"] and out["tips"])
        self.assertEqual(self.post({"upn": "nobody@nowhere"})[0], 404)
        st, body, _ = self.get(f"/api/people/product?product=copilot&upn={upn}")
        self.assertIn("compare", [s["id"] for s in json.loads(body)["sections"]])


class ManualSyncOffTests(ServerTests):
    def post(self, path, body="{}"):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("POST", path, body=body, headers={"X-PPM": "1", "Content-Type": "application/json"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read()))
        c.close()
        return out

    def test_sync_and_deep_reads_are_refused_when_manual_sync_is_off(self):
        hub = server.Handler.hub
        self.assertTrue(json.loads(self.get("/api/status")[1])["manualSync"])  # on unless the config says otherwise
        hub.cfg["manualSync"] = False
        try:
            self.assertFalse(json.loads(self.get("/api/status")[1])["manualSync"])
            for path, body in (("/api/sync", "{}"), ("/api/sync", '{"module": "purview"}'), ("/api/pull", '{"source": "copilot"}')):
                st, out = self.post(path, body)
                self.assertEqual(st, 403, path)
                self.assertIn("daily sync", out["error"])
        finally:
            hub.cfg.pop("manualSync", None)
        self.assertEqual(self.post("/api/sync")[0], 202)


class E7EvidenceTests(unittest.TestCase):
    event = staticmethod(CopilotUsageTests.event)

    def test_counts_e5_copilot_holders_and_who_uses_it(self):
        import ppm_e7
        import ppm_activity as A
        directory = {
            "a": {"upn": "a@x.com", "skus": ["SPE_E5", "Microsoft_365_Copilot"]},
            "b": {"upn": "b@x.com", "skus": ["ENTERPRISEPREMIUM", "EMSPREMIUM", "MICROSOFT_365_COPILOT"]},
            "c": {"upn": "c@x.com", "skus": ["SPE_E5"]},
            "d": {"upn": "d@x.com", "skus": ["ENTERPRISEPREMIUM"]},
            "g": {"upn": "g@x.com", "skus": ["SPE_E5"], "guest": True},
        }
        store = {}
        for e in [self.event(10, "t1", 2), self.event(11, "t2")]:
            A.add(store, "a@x.com", "copilot", e)
        A.add(store, "c@x.com", "copilot", self.event(10, "t3"))
        ev = ppm_e7.evidence(directory, A.finish(store))
        self.assertEqual(ev["people"]["members"], 4)  # the guest is not counted
        self.assertEqual((ev["people"]["e5Class"], ev["people"]["copilotLicensed"], ev["people"]["copilotLicensedOnE5"]), (3, 2, 2))  # D holds Office 365 E5 without EMS E5
        c = ev["copilot"]
        self.assertEqual((c["measured"], c["licensedActive"], c["licensedIdle"], c["unlicensedActive"], c["unlicensedActiveOnE5"]), (True, 1, 1, 1, 1))
        self.assertEqual(c["promptSteps"][0], {"atLeast": 1, "users": 1})

    def test_without_audit_usage_nothing_is_called_idle(self):
        import ppm_e7
        ev = ppm_e7.evidence({"a": {"upn": "a@x.com", "skus": ["MICROSOFT_365_COPILOT"]}}, {})
        self.assertFalse(ev["copilot"]["measured"])
        self.assertIsNone(ev["copilot"]["licensedIdle"])


class EstateAndDocsTests(unittest.TestCase):
    def test_powerbi_estate_counts_items_per_capacity_without_names(self):
        caps = [{"id": "c1", "displayName": "Premium", "sku": "P1", "state": "Active", "region": "East US 2"}]
        expanded = {"value": [
            {"id": "w1", "name": "Secret name", "type": "Workspace", "isOnDedicatedCapacity": True, "capacityId": "c1",
             "reports": [{"reportType": "PowerBIReport"}, {"reportType": "PaginatedReport"}], "dashboards": [{}],
             "datasets": [{"targetStorageMode": "PremiumFiles"}, {"targetStorageMode": "Abf"}], "dataflows": [{}]},
            {"id": "w2", "name": "Other", "type": "Workspace", "isOnDedicatedCapacity": False, "reports": [{}], "datasets": [{}]}]}

        def fake_get(url, tok, **kw):
            if "%24expand" in url or "$expand" in url:
                return expanded
            if "/groups?" in url:
                return {"value": [{"id": "w1", "type": "Workspace"}, {"id": "w2", "type": "Workspace"}]}
            return {"activityEventEntities": []}
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter(caps)), mock.patch.object(C, "get_json", fake_get):
            out = C.collect_powerbi(C.Ctx(FakeAuth(), {"modules": {"powerbi": {"activityDays": 1}}}))
        p1 = next(e for e in out["estate"] if e["capacityId"] == "c1")
        shared = next(e for e in out["estate"] if e["capacityId"] is None)
        self.assertEqual((p1["sku"], p1["workspaces"], p1["reports"], p1["paginated"], p1["models"], p1["largeModels"], p1["dataflows"]),
                         ("P1", 1, 2, 1, 2, 1, 1))
        self.assertEqual((shared["workspaces"], shared["reports"]), (1, 1))
        self.assertNotIn("Secret name", json.dumps(out["estate"]))
        import ppm_fabric as F
        self.assertEqual(F.overview(out, [])["estate"], out["estate"])

    def test_estate_failure_is_a_warning_not_an_error(self):
        def fake_get(url, tok, **kw):
            if "expand" in url:
                raise ppm_http.ApiError(403, "HTTP 403")
            if "/groups?" in url:
                return {"value": []}
            return {"activityEventEntities": []}
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter([])), mock.patch.object(C, "get_json", fake_get):
            out = C.collect_powerbi(C.Ctx(FakeAuth(), {"modules": {"powerbi": {"activityDays": 1}}}))
        self.assertIsNone(out["estate"])
        self.assertTrue(any("Workspace contents" in w for w in out["warnings"]))

    def _deck(self, root):
        d = os.path.join(root, "docs", "deck-one")
        os.makedirs(d)
        for n in ("slide-01.jpg", "deck.pptx"):
            with open(os.path.join(d, n), "wb") as f:
                f.write(b"x")
        with open(os.path.join(d, "doc.json"), "w", encoding="utf-8") as f:
            json.dump({"title": "Deck", "topic": "fabric", "file": "deck.pptx",
                       "slides": [{"n": 1, "title": "One", "image": "slide-01.jpg"}, {"n": 2, "title": "Gone", "image": "slide-02.jpg"},
                                  {"n": 3, "title": "Bad", "image": "../doc.json"}]}, f)
        with open(os.path.join(root, "outside.jpg"), "wb") as f:
            f.write(b"secret")

    def test_docs_serve_only_listed_kinds_inside_the_folder(self):
        import tempfile
        import ppm_docs
        with tempfile.TemporaryDirectory() as root:
            self._deck(root)
            self.assertEqual([d["id"] for d in ppm_docs.listing(root)], ["deck-one"])
            m = ppm_docs.manifest(root, "deck-one")
            self.assertEqual([s["n"] for s in m["slides"]], [1])
            body, ctype, extra = ppm_docs.read(root, "deck-one", "slide-01.jpg")
            self.assertEqual((body, ctype), (b"x", "image/jpeg"))
            self.assertNotIn("Content-Disposition", extra)
            self.assertIn("attachment", ppm_docs.read(root, "deck-one", "deck.pptx")[2]["Content-Disposition"])
            for doc, name in (("deck-one", "doc.json"), ("deck-one", "../outside.jpg"), ("..", "outside.jpg"), ("Deck-One", "slide-01.jpg"),
                              ("deck-one", "missing.jpg")):
                self.assertIsNone(ppm_docs.read(root, doc, name), (doc, name))
            self.assertIsNone(ppm_docs.manifest(root, "../docs"))
            self.assertEqual(ppm_docs.listing(os.path.join(root, "none")), [])


class DocsApiTests(ServerTests):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        EstateAndDocsTests._deck(None, self.tmp.name)
        self.old = server.Handler.hub.data_dir
        server.Handler.hub.data_dir = self.tmp.name

    def tearDown(self):
        server.Handler.hub.data_dir = self.old
        self.tmp.cleanup()

    def test_docs_routes(self):
        st, body, _ = self.get("/api/docs")
        self.assertEqual((st, json.loads(body)["docs"][0]["slides"]), (200, 1))
        self.assertEqual(json.loads(self.get("/api/docs/deck-one")[1])["file"], "deck.pptx")
        st, body, r = self.get("/api/docs/deck-one/slide-01.jpg")
        self.assertEqual((st, body, r.getheader("Content-Type")), (200, b"x", "image/jpeg"))
        self.assertIn("attachment", self.get("/api/docs/deck-one/deck.pptx")[2].getheader("Content-Disposition"))
        for p in ("/api/docs/nope", "/api/docs/deck-one/doc.json", "/api/docs/deck-one/..%2F..%2Foutside.jpg", "/api/docs/deck-one/a/b"):
            self.assertEqual(self.get(p)[0], 404, p)

class FabricPeopleTests(unittest.TestCase):
    def test_people_from_activity_and_licences(self):
        import ppm_fabric as F
        detail = {"a@x": {"powerbi": {"ops": {"ViewReport": {}, "EditReport": {}}}},
                  "b@x": {"powerbi": {"ops": {"ViewDashboard": {}}}},
                  "c@x": {"powerbi": {"ops": {"ViewReport": {}}}},
                  "d@x": {"powerbi": {"ops": {"ExportReport": {}}}},
                  "e@x": {"sharepoint": {"ops": {"FileAccessed": {}}}}}
        directory = {"1": {"upn": "A@x", "skus": ["SPE_E5"]}, "2": {"upn": "b@x", "skus": ["POWER_BI_PRO"]}, "3": {"upn": "c@x", "skus": ["SPE_E3"]}}
        p = F.people(detail, directory)
        self.assertEqual((p["creators"], p["viewers"], p["creatorsWithPro"], p["viewersWithPro"], p["proHeld"]), (1, 2, 1, 1, 2))
        self.assertTrue(p["licencesKnown"])
        self.assertIsNone(F.people({}, directory))
        self.assertFalse(F.people(detail, {})["licencesKnown"])
        ov = F.overview({"capacities": []}, [], None, p, 3)
        self.assertEqual((ov["people"], ov["activityDays"]), (p, 3))

class FabricDeadlineTests(unittest.TestCase):
    def test_deadline_dates_overlap_and_status(self):
        import ppm_fabric as F
        from datetime import date
        d = F.deadline("2027-03-31", 8409.6, 20, today=date(2026, 11, 18))
        self.assertEqual((d["daysLeft"], d["graceEnds"], d["rejectedFrom"]), (133, "2027-04-30", "2027-06-29"))
        self.assertEqual((d["migrationCalendarDays"], d["latestBuyDate"], d["status"]), (28, "2027-02-17", "ok"))
        self.assertEqual(d["buyLatestOverlapDays"], 42)
        self.assertGreater(d["buyNowExtraUsd"], d["buyLatestExtraUsd"])
        self.assertEqual(F.deadline("2027-03-31", 1000, 20, today=date(2027, 2, 1))["status"], "tight")
        self.assertEqual(F.deadline("2027-03-31", 1000, 40, today=date(2027, 3, 1))["status"], "late")
        self.assertEqual(F.deadline("2027-03-31", 1000, 20, today=date(2027, 4, 2))["status"], "passed")
        self.assertIsNone(F.deadline("not a date", 1, 1))

    def test_plan_uses_config_end_date(self):
        hub = Hub({"fabric": {"premiumEndDate": "2099-01-31", "premiumEndSource": "test"}}, os.path.join(ROOT, "data"), demo=True)
        self.assertEqual(hub.fabric_overview()["premiumEnd"], {"date": "2099-01-31", "source": "test", "overlapIncluded": False})
        r = hub.fabric_plan({"premiumSku": "P1", "migration": {"workspaces": 10}})
        self.assertEqual(r["deadline"]["endDate"], "2099-01-31")
        self.assertEqual(r["migration"]["risk"], "low")
        import tempfile
        with tempfile.TemporaryDirectory() as empty:
            self.assertIsNone(Hub({}, empty, demo=True).fabric_plan({"premiumSku": "P1"})["deadline"])

class MigrationEffortTests(unittest.TestCase):
    def test_large_models_only_add_effort_across_regions(self):
        import ppm_fabric as F
        same = F.estimate_migration(workspaces=93, large_models=109)
        self.assertEqual(same["estimatedDays"], F.estimate_migration(workspaces=93)["estimatedDays"])
        self.assertGreater(F.estimate_migration(workspaces=93, large_models=109, cross_region=1)["estimatedDays"], same["estimatedDays"] + 300)

class FabricOverlapAgreementTests(unittest.TestCase):
    def test_included_overlap_costs_nothing_early_and_bills_both_after(self):
        import ppm_fabric as F
        from datetime import date
        d = F.deadline("2027-03-31", 8409.6, 47, today=date(2026, 11, 18), overlap_included=True)
        self.assertEqual((d["buyNowExtraUsd"], d["doubleFrom"], d["status"], d["latestBuyDate"]), (0, "2027-04-01", "ok", "2027-01-10"))
        self.assertEqual((d["late1Usd"], d["late3Usd"]), (8410, 25230))
        self.assertNotIn("graceEnds", d)
        hub = Hub({"fabric": {"premiumEndDate": "2099-01-31", "overlapIncluded": True}}, os.path.join(ROOT, "data"), demo=True)
        self.assertTrue(hub.fabric_plan({"premiumSku": "P1"})["deadline"]["overlapIncluded"])


class FabricSettingsFileTests(unittest.TestCase):
    def test_settings_file_is_used_when_config_has_none(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "docs"))
            with open(os.path.join(d, "docs", "fabric-settings.json"), "w", encoding="utf-8") as f:
                json.dump({"premiumEndDate": "2099-03-31", "overlapIncluded": True, "premiumEndSource": "agreement"}, f)
            hub = Hub({}, d, demo=True)
            self.assertEqual(hub.fabric_overview()["premiumEnd"], {"date": "2099-03-31", "source": "agreement", "overlapIncluded": True})
            self.assertEqual(Hub({"fabric": {"premiumEndDate": "2098-01-01"}}, d, demo=True).fabric_overview()["premiumEnd"]["date"], "2098-01-01")

class TopologyDocTests(unittest.TestCase):
    def test_topology_reads_only_a_valid_model(self):
        import tempfile
        import ppm_docs
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(ppm_docs.topology(d))
            os.makedirs(os.path.join(d, "docs", "fabric-topology"))
            p = os.path.join(d, "docs", "fabric-topology", "topology.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"svg": "<p>not svg</p>", "runs": []}, f)
            self.assertIsNone(ppm_docs.topology(d))
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"svg": "<svg></svg>", "runs": [{"id": "r"}], "scannedAt": "2026-11-19", "secret": "x"}, f)
            t = ppm_docs.topology(d)
            self.assertEqual((t["runs"], t["scannedAt"]), ([{"id": "r"}], "2026-11-19"))
            self.assertNotIn("secret", t)


class TopologyApiTests(ServerTests):
    def test_topology_route(self):
        import tempfile
        old = server.Handler.hub.data_dir
        with tempfile.TemporaryDirectory() as d:
            server.Handler.hub.data_dir = d
            try:
                self.assertEqual(self.get("/api/fabric/topology")[0], 404)
                os.makedirs(os.path.join(d, "docs", "fabric-topology"))
                with open(os.path.join(d, "docs", "fabric-topology", "topology.json"), "w", encoding="utf-8") as f:
                    json.dump({"svg": "<svg></svg>", "runs": []}, f)
                st, body, _ = self.get("/api/fabric/topology")
                self.assertEqual((st, json.loads(body)["svg"]), (200, "<svg></svg>"))
            finally:
                server.Handler.hub.data_dir = old