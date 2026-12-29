import base64
import http.client
import ipaddress
import json
import os
import sys
import threading
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_mine  # noqa: E402
import server  # noqa: E402
from ppm_hub import Hub  # noqa: E402

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-000000000000"
NOW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return enc({"alg": "none"}) + "." + enc(claims) + "."


def config(**sso):
    return {"tenant": {"tenantId": TENANT, "clientId": CLIENT},
            "sso": {"enabled": True, "publicUrl": "http://localhost:8780", **sso}}


class PolicyTests(unittest.TestCase):
    def ok(self, role, method, path, query=None, body=None, upn="me@example.com"):
        parts = [p for p in path.split("/") if p]
        return ppm_auth.authorize({"role": role, "upn": upn}, method, parts, query, body) is None

    def test_admin_may_do_everything(self):
        for path in ("/api/data/platform", "/api/status", "/api/access", "/api/sync", "/api/remediation/script", "/api/anything/new"):
            self.assertTrue(self.ok("admin", "POST" if path in ("/api/sync", "/api/remediation/script") else "GET", path), path)

    def test_user_gets_profile_and_builder_only(self):
        for path in ("/api/me", "/api/me/insights", "/api/ai/status", "/api/builder/environments"):
            self.assertTrue(self.ok("user", "GET", path), path)
        for path in ("/api/builder/generate", "/api/builder/assist"):
            self.assertTrue(self.ok("user", "POST", path), path)
        for path in ("/api/status", "/api/data/platform", "/api/data/licensing", "/api/insights", "/api/access", "/api/uploads", "/api/uploads/abc", "/api/search",
                     "/api/decisions", "/api/decision-insights", "/api/people", "/api/directory", "/api/fabric", "/api/e7/evidence", "/api/tenant/profile",
                     "/api/workspace/suggest", "/api/auth/audit", "/api/auth/state", "/api/dlp", "/api/analytics", "/api/person", "/api/history", "/api/remediation/summary", "/api/tableau/inventory"):
            self.assertFalse(self.ok("user", "GET", path), path)
        for path in ("/api/sync", "/api/pull", "/api/uploads", "/api/uploads/abc/delete", "/api/remediation/script", "/api/fabric/plan", "/api/ai/insights", "/api/auth/start", "/api/tableau/inventory", "/api/tableau/inventory/delete"):
            self.assertFalse(self.ok("user", "POST", path), path)

    def test_user_may_open_only_their_own_people_views(self):
        mine, other = {"upn": ["Me@Example.com"]}, {"upn": ["someone@example.com"], "product": ["copilot"]}
        for path in ("/api/people/profile", "/api/people/products"):
            self.assertTrue(self.ok("user", "GET", path, mine), path)
            self.assertFalse(self.ok("user", "GET", path, other), path)
        self.assertTrue(self.ok("user", "GET", "/api/people/product", {"upn": ["me@example.com"], "product": ["powerbi"]}))
        self.assertFalse(self.ok("user", "GET", "/api/people/product", other))
        self.assertTrue(self.ok("user", "POST", "/api/people/copilot-compare", body={"upn": "me@example.com"}))
        self.assertFalse(self.ok("user", "POST", "/api/people/copilot-compare", body={"upn": "someone@example.com"}))
        self.assertFalse(self.ok("user", "POST", "/api/people/copilot-compare", body={}))

    def test_an_empty_address_is_never_the_signed_in_person(self):
        self.assertFalse(self.ok("user", "GET", "/api/people/profile", {"upn": [""]}, upn=""))

    def test_contracts_adds_the_renewal_area(self):
        for path in ("/api/uploads", "/api/uploads/abc", "/api/search", "/api/decisions", "/api/decision-insights", "/api/e7/evidence", "/api/tenant/profile", "/api/workspace/suggest"):
            self.assertTrue(self.ok("contracts", "GET", path), path)
        for path in ("/api/uploads", "/api/uploads/abc/delete"):
            self.assertTrue(self.ok("contracts", "POST", path), path)
        self.assertTrue(self.ok("contracts", "GET", "/api/people/profile", {"upn": ["someone@example.com"]}))
        self.assertTrue(self.ok("contracts", "GET", "/api/people/product", {"upn": ["someone@example.com"], "product": ["copilot"]}))
        self.assertFalse(self.ok("contracts", "GET", "/api/people/product", {"upn": ["someone@example.com"], "product": ["powerplatform"]}))
        self.assertFalse(self.ok("contracts", "GET", "/api/people/products", {"upn": ["someone@example.com"]}))
        for path in ("/api/status", "/api/data/platform", "/api/access", "/api/people", "/api/fabric", "/api/auth/audit", "/api/tableau/inventory"):
            self.assertFalse(self.ok("contracts", "GET", path), path)
        for path in ("/api/sync", "/api/pull", "/api/remediation/script", "/api/fabric/plan", "/api/tableau/inventory", "/api/tableau/inventory/delete"):
            self.assertFalse(self.ok("contracts", "POST", path), path)

    def test_the_capacity_planner_is_open_to_every_role_and_the_module_checks_each_group(self):
        for role in ("user", "contracts", "admin"):
            self.assertTrue(self.ok(role, "GET", "/api/capacity/status"), role)
            self.assertTrue(self.ok(role, "GET", "/api/capacity/groups/abc"), role)
            self.assertTrue(self.ok(role, "POST", "/api/capacity/projects"), role)
        self.assertFalse(self.ok("root", "GET", "/api/capacity/status"))
        self.assertFalse(self.ok("", "POST", "/api/capacity/groups"))
        self.assertIn("capacity", ppm_auth.CAPS["user"])

    def test_unknown_roles_and_methods_are_refused(self):
        self.assertFalse(self.ok("", "GET", "/api/me"))
        self.assertFalse(self.ok("root", "GET", "/api/data/platform"))
        self.assertFalse(self.ok("user", "DELETE", "/api/me"))

    def test_foundry_administration_is_admin_only_and_people_may_only_use_and_rate(self):
        for role in ("user", "contracts"):
            for path in ("/api/foundry/overview", "/api/foundry/models", "/api/foundry/landscape", "/api/foundry/agents/sharepoint", "/api/foundry/agents/sharepoint/preview"):
                self.assertFalse(self.ok(role, "GET", path), path)
            for path in ("/api/foundry/agents/sharepoint", "/api/foundry/agents/sharepoint/knowledge", "/api/foundry/agents/sharepoint/test", "/api/foundry/inputs", "/api/foundry/estimate"):
                self.assertFalse(self.ok(role, "POST", path, body={}), path)
        self.assertTrue(self.ok("admin", "POST", "/api/foundry/agents/sharepoint/knowledge"))
        self.assertTrue(self.ok("user", "POST", "/api/foundry/feedback", body={"id": "x", "useful": True}))
        self.assertFalse(self.ok("user", "POST", "/api/foundry/use", body={"agent": "contracts"}))
        self.assertTrue(self.ok("contracts", "POST", "/api/foundry/use", body={"agent": "contracts"}))

    def test_the_removed_platform_chat_routes_are_not_open_to_anyone_but_admins(self):
        for role in ("user", "contracts"):
            for method, path in (("GET", "/api/chat/status"), ("POST", "/api/chat/send")):
                self.assertFalse(self.ok(role, method, path), (role, path))
        self.assertFalse(self.ok("nobody", "POST", "/api/chat/send"))

    def test_the_home_page_is_public_but_the_topology_pages_in_the_navigation_are_not(self):
        self.assertEqual(ppm_auth.PUBLIC_API, frozenset({"/api/home/topology", "/api/home/landscape"}))
        for role in ("user", "contracts"):
            for path in ("/api/fabric/topology", "/api/foundry/landscape", "/api/home/topology"):
                self.assertFalse(self.ok(role, "GET", path), (role, path))  # the home feeds are served before any role check; these routes stay for administrators

    def test_the_public_file_list_is_exactly_what_the_home_page_imports(self):
        import re
        root = os.path.join(ROOT, "assets", "js")
        seen, todo = set(), ["publichome.js"]
        while todo:
            f = todo.pop()
            if f in seen:
                continue
            seen.add(f)
            src = open(os.path.join(root, f), encoding="utf-8").read()
            for m in re.finditer(r'(?:import|export)\s[^;]*?from\s+"(\.[^"]+)"|import\(\s*"(\.[^"]+)"\s*\)', src):
                todo.append(os.path.normpath(os.path.join(os.path.dirname(f), m.group(1) or m.group(2))).replace("\\", "/"))
        listed = {p[len("/assets/js/"):] for p in ppm_auth.PUBLIC_STATIC if p.startswith("/assets/js/")} - {"theme-init.js", "devicelogin.js", "boot-check.js", "boot.js"}
        self.assertEqual(seen, listed)
        self.assertFalse([p for p in ppm_auth.PUBLIC_STATIC if "analyze" in p or p.endswith("main.js")])

    def test_building_flows_as_yourself_is_for_builders_and_above_only(self):
        for role in ("user", "contracts", "admin"):
            for method, path in (("GET", "/api/maker/flows"), ("GET", "/api/maker/status"), ("POST", "/api/maker/create"), ("POST", "/api/maker/apply")):
                self.assertTrue(self.ok(role, method, path), (role, path))
        self.assertFalse(self.ok("nobody", "POST", "/api/maker/create"))

    def test_html_exports_are_recorded_and_for_administrators_only(self):
        for role in ("user", "contracts", "nobody"):
            self.assertFalse(self.ok(role, "POST", "/api/export/audit", body={"section": "Fabric", "pages": ["fabric"]}), role)
        self.assertTrue(self.ok("admin", "POST", "/api/export/audit", body={"section": "Fabric", "pages": ["fabric"]}))

    def test_gateways_and_connections_are_admin_only(self):
        for role in ("user", "contracts", "nobody"):
            self.assertFalse(self.ok(role, "GET", "/api/fabric/gateways"), role)
        self.assertTrue(self.ok("admin", "GET", "/api/fabric/gateways"))

    def test_setup_is_admin_only(self):
        for role in ("user", "contracts"):
            for path in ("/api/setup/guide", "/api/setup/requests"):
                self.assertFalse(self.ok(role, "GET", path), path)
            self.assertFalse(self.ok(role, "POST", "/api/setup/config", body={}))
        self.assertTrue(self.ok("admin", "GET", "/api/setup/guide"))
        self.assertTrue(self.ok("admin", "POST", "/api/setup/config", body={}))

    def test_the_contract_renewal_agent_needs_the_contracts_role(self):
        self.assertFalse(self.ok("user", "POST", "/api/builder/assist", body={"product": "contracts"}))
        self.assertTrue(self.ok("contracts", "POST", "/api/builder/assist", body={"product": "contracts"}))
        self.assertTrue(self.ok("user", "POST", "/api/builder/assist", body={"product": "sharepoint"}))

    def test_profile_redaction(self):
        p = {"upn": "a@x.com", "workbook": [{"x": 1}], "groups": {"peers": {"exact": [{"name": "B"}], "close": [{"name": "C"}], "exactTotal": 1}}}
        self.assertIs(ppm_auth.redact_profile(p, "admin"), p)
        u = ppm_auth.redact_profile(p, "user")
        self.assertEqual((u["workbook"], u["groups"]["peers"]["exact"], u["groups"]["peers"]["close"], u["groups"]["peers"]["exactTotal"]), ([], [], [], 1))
        c = ppm_auth.redact_profile(p, "contracts")
        self.assertEqual((c["workbook"], c["groups"]["peers"]["exact"]), ([{"x": 1}], []))
        self.assertEqual(p["groups"]["peers"]["exact"], [{"name": "B"}])  # the original is untouched


class SettingsTests(unittest.TestCase):
    def check(self, cfg, secret="s" * 30):
        return ppm_auth.Settings(cfg, lambda k: secret).validate()

    def test_a_good_config_passes(self):
        self.assertIsNone(self.check(config()))
        self.assertIsNone(self.check(config(publicUrl="https://platform.example.com:8780")))

    def test_off_by_default(self):
        self.assertEqual(ppm_auth.make({"tenant": {}}, None), (None, None))
        with mock.patch.dict(os.environ, {"PPM_CLIENT_SECRET": "s" * 30}):
            sso, err = ppm_auth.make(config(), None)
        self.assertIsNone(err)
        self.assertIsInstance(sso, ppm_auth.Sso)

    def test_problems_are_named(self):
        self.assertIn("publicUrl", self.check(config(publicUrl="")))
        self.assertIn("https", self.check(config(publicUrl="http://platform.example.com")))
        self.assertIn("publicUrl", self.check(config(publicUrl="https://platform.example.com/app")))
        self.assertIn("secret", self.check(config(), secret=""))
        self.assertIn("defaultRole", self.check(config(defaultRole="owner")))
        self.assertIn("GUIDs", self.check(config(roles={"admin": {"groups": ["Domain Admins"]}})))
        self.assertIn("GUIDs", self.check({"sso": {"enabled": True, "publicUrl": "https://a.example.com"}}))

    def test_misconfigured_sso_never_starts_open(self):
        with mock.patch.dict(os.environ, {"PPM_CLIENT_SECRET": ""}):
            sso, err = ppm_auth.make(config(), None)
        self.assertIsNone(sso)
        self.assertTrue(err)


class SsoFlowTests(unittest.TestCase):
    def make(self, claims=None, **sso):
        holder = {}
        base = {"aud": CLIENT, "tid": TENANT, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "exp": time.time() + 3600,
                "preferred_username": "Pat.Lee@Example.com", "name": "Pat Lee", "oid": "aaaaaaaa-0000-0000-0000-000000000001"}

        def exchange(code, verifier):
            self.assertTrue(verifier)
            return {"id_token": jwt({**base, "nonce": holder["nonce"], **(claims or {})})}
        s = ppm_auth.Sso(ppm_auth.Settings(config(**sso), lambda k: "s" * 30), None, token_fn=lambda: "graph-token", exchange=exchange)
        return s, holder

    def start(self, s, holder, **kw):
        url, state = s.start_login(**kw)
        holder["nonce"] = s._pending[state]["nonce"]
        return url, state

    def test_login_url_uses_pkce_state_nonce_and_the_public_address(self):
        s, holder = self.make()
        url, state = self.start(s, holder)
        parts = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parts.query)
        self.assertEqual(parts.netloc + parts.path, f"login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize")
        self.assertEqual((q["client_id"], q["response_type"], q["code_challenge_method"], q["state"]), ([CLIENT], ["code"], ["S256"], [state]))
        self.assertEqual(q["redirect_uri"], ["http://localhost:8780/auth/callback"])
        self.assertNotIn("prompt", q)
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(self.start(s, holder, switch=True)[0]).query)["prompt"], ["select_account"])

    def test_callback_signs_in_and_names_the_role(self):
        s, holder = self.make(defaultRole="user")
        _, state = self.start(s, holder)
        sid, user = s.finish_login({"code": ["c"], "state": [state]}, state)
        self.assertEqual((user["upn"], user["name"], user["role"], user["how"]), ("pat.lee@example.com", "Pat Lee", "user", "default role"))
        self.assertEqual(s.session_user(f"{s.cookie}={sid}")["role"], "user")
        self.assertEqual(s.recent()[0]["event"], "signin")

    def test_a_state_can_be_used_once_and_only_from_the_browser_that_started_it(self):
        s, holder = self.make()
        _, state = self.start(s, holder)
        with self.assertRaises(ppm_auth.AuthError):
            s.finish_login({"code": ["c"], "state": [state]}, "another-browsers-cookie")
        with self.assertRaises(ppm_auth.AuthError):
            s.finish_login({"code": ["c"], "state": [state]}, "")
        s.finish_login({"code": ["c"], "state": [state]}, state)
        with self.assertRaises(ppm_auth.AuthError):
            s.finish_login({"code": ["c"], "state": [state]}, state)

    def test_a_forged_or_wrong_id_token_is_refused(self):
        for bad in ({"aud": "someone-else"}, {"tid": "99999999-0000-0000-0000-000000000000"}, {"iss": "https://evil.example.com/v2.0"}, {"nonce": "replayed"}, {"exp": time.time() - 4000},
                    {"preferred_username": "", "upn": "", "email": ""}):
            s, holder = self.make(bad)
            _, state = self.start(s, holder)
            with self.assertRaises(ppm_auth.AuthError, msg=str(bad)) as e:
                s.finish_login({"code": ["c"], "state": [state]}, state)
            self.assertEqual(e.exception.status, 403)
        self.assertEqual(s.recent()[0]["event"], "denied")

    def test_microsoft_errors_and_refused_codes_are_reported_safely(self):
        s, holder = self.make()
        _, state = self.start(s, holder)
        with self.assertRaises(ppm_auth.AuthError) as e:
            s.finish_login({"error": ["access_denied"], "error_description": ["AADSTS50105 not assigned"]}, state)
        self.assertIn("AADSTS50105", str(e.exception))
        s._exchange = mock.Mock(side_effect=ppm_auth.ApiError(400, "HTTP 400: invalid_grant secret-details"))
        _, state = s.start_login()
        with self.assertRaises(ppm_auth.AuthError) as e:
            s.finish_login({"code": ["c"], "state": [state]}, state)
        self.assertNotIn("secret-details", str(e.exception))

    def test_roles_from_the_config_app_roles_and_groups(self):
        s, _ = self.make(roles={"admin": {"users": ["Boss@Example.com"]}, "contracts": {"appRole": "PPM.Contracts", "groups": ["bbbbbbbb-0000-0000-0000-000000000002"]}}, defaultRole=None)
        self.assertEqual(s.role_for({}, "boss@example.com"), ("admin", "named in the config"))
        self.assertEqual(s.role_for({"roles": ["PPM.Contracts"]}, "x@example.com"), ("contracts", "app role PPM.Contracts"))
        self.assertEqual(s.role_for({"roles": ["Admin"]}, "x@example.com"), ("admin", "app role Admin"))  # the default app role name
        self.assertEqual(s.role_for({"groups": ["BBBBBBBB-0000-0000-0000-000000000002"]}, "x@example.com"), ("contracts", "group membership"))
        with mock.patch.object(ppm_auth, "graph_member_of", return_value={"bbbbbbbb-0000-0000-0000-000000000002"}) as gm:
            self.assertEqual(s.role_for({"oid": "aaaaaaaa-0000-0000-0000-000000000001"}, "x@example.com")[0], "contracts")
            self.assertEqual(gm.call_args[0][2], ["bbbbbbbb-0000-0000-0000-000000000002"])
        self.assertEqual(s.role_for({}, "nobody@example.com"), (None, ""))

    def test_an_account_domain_grants_a_role_but_never_to_guests(self):
        s, _ = self.make(roles={"admin": {"domains": ["contoso.onmicrosoft.com", "@other.onmicrosoft.com"], "users": ["boss@example.com"]},
                                "contracts": {"users": ["boss@example.com", "desk@example.com"]}}, defaultRole="user")
        self.assertEqual(s.role_for({}, "x.admin@contoso.onmicrosoft.com"), ("admin", "account domain"))
        self.assertEqual(s.role_for({}, "y@other.onmicrosoft.com")[0], "admin")
        self.assertEqual(s.role_for({}, "someone_partner.example.com#ext#@contoso.onmicrosoft.com")[0], "user")  # a B2B guest's address ends in the tenant domain
        self.assertEqual(s.role_for({}, "notcontoso.onmicrosoft.com@evil.example.com")[0], "user")
        self.assertEqual(s.role_for({}, "x@evil-contoso.onmicrosoft.com")[0], "user")
        self.assertEqual(s.role_for({}, "boss@example.com")[0], "admin")  # named in two roles: the higher wins
        self.assertEqual(s.role_for({}, "desk@example.com")[0], "contracts")
        self.assertEqual(s.role_for({}, "stranger@example.com")[0], "user")
        self.assertIn("domains", self.check_validate(roles={"admin": {"domains": ["a@b.com"]}}))
        self.assertIn("domains", self.check_validate(roles={"admin": {"domains": ["localname"]}}))

    def test_excluded_accounts_are_not_promoted_by_the_domain(self):
        s, _ = self.make(roles={"admin": {"domains": ["contoso.onmicrosoft.com"], "excludeUsers": ["Svc.Account@contoso.onmicrosoft.com"]}}, defaultRole="user")
        self.assertEqual(s.role_for({}, "svc.account@contoso.onmicrosoft.com"), ("user", "default role"))
        self.assertEqual(s.role_for({}, "real.admin@contoso.onmicrosoft.com")[0], "admin")

    def check_validate(self, **sso):
        return ppm_auth.Settings(config(**sso), lambda k: "s" * 30).validate()

    def test_the_highest_role_wins(self):
        s, _ = self.make(roles={"user": {"users": ["a@example.com"]}, "contracts": {"users": ["a@example.com"]}, "admin": {"appRole": "Boss"}})
        self.assertEqual(s.role_for({"roles": ["Boss"]}, "a@example.com")[0], "admin")
        self.assertEqual(s.role_for({}, "a@example.com")[0], "contracts")

    def test_a_group_lookup_that_fails_never_raises_a_role(self):
        s, _ = self.make(roles={"admin": {"groups": ["bbbbbbbb-0000-0000-0000-000000000002"]}}, defaultRole="user")
        with mock.patch.object(ppm_auth, "graph_member_of", side_effect=ppm_auth.ApiError(403, "no permission")):
            self.assertEqual(s.role_for({"oid": "aaaaaaaa-0000-0000-0000-000000000001"}, "x@example.com")[0], "user")

    def test_nobody_without_a_role_gets_in_when_there_is_no_default(self):
        s, holder = self.make(defaultRole=None)
        _, state = self.start(s, holder)
        with self.assertRaises(ppm_auth.AuthError) as e:
            s.finish_login({"code": ["c"], "state": [state]}, state)
        self.assertEqual(e.exception.status, 403)
        self.assertIn("pat.lee@example.com", str(e.exception))
        self.assertEqual(s.active_sessions(), [])

    def test_sessions_expire_after_the_idle_and_absolute_limits(self):
        s, holder = self.make(idleMinutes=10, sessionHours=1)
        _, state = self.start(s, holder)
        sid, _ = s.finish_login({"code": ["c"], "state": [state]}, state)
        cookie = f"x=1; {s.cookie}={sid}"
        self.assertTrue(s.session_user(cookie))
        s._sessions[sid]["seen"] -= 11 * 60
        self.assertIsNone(s.session_user(cookie))
        _, state = self.start(s, holder)
        sid, _ = s.finish_login({"code": ["c"], "state": [state]}, state)
        s._sessions[sid]["created"] -= 3601
        self.assertIsNone(s.session_user(f"{s.cookie}={sid}"))
        self.assertIsNone(s.session_user("garbage;;;"))
        self.assertIsNone(s.session_user(None))

    def test_cookies_are_httponly_samesite_and_secure_over_https(self):
        s, _ = self.make()
        self.assertEqual(s.cookie, "ppm_session")
        self.assertIn("HttpOnly", s.set_cookie(s.cookie, "v", 60))
        self.assertIn("SameSite=Lax", s.set_cookie(s.cookie, "v", 60))
        self.assertNotIn("Secure", s.set_cookie(s.cookie, "v", 60))
        h, _ = self.make(publicUrl="https://platform.example.com")
        self.assertEqual(h.cookie, "__Host-ppm_session")
        self.assertIn("Secure", h.set_cookie(h.cookie, "v", 60))
        self.assertIn("Max-Age=0", h.clear_cookie(h.cookie))

    def test_group_lookup_asks_graph_in_batches_of_twenty(self):
        ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(45)]
        calls = []

        def post(url, token, payload, **kw):
            calls.append((url, token, payload["groupIds"]))
            return {"value": [payload["groupIds"][0].upper()]}
        with mock.patch.object(ppm_auth, "post_json", post):
            found = ppm_auth.graph_member_of(lambda: "tok", "aaaaaaaa-0000-0000-0000-000000000001", ids)
        self.assertEqual([len(c[2]) for c in calls], [20, 20, 5])
        self.assertTrue(calls[0][0].endswith("/users/aaaaaaaa-0000-0000-0000-000000000001/checkMemberGroups"))
        self.assertEqual(found, {ids[0], ids[20], ids[40]})
        self.assertEqual(ppm_auth.graph_member_of(lambda: "t", "not-a-guid", ids), set())

    def test_the_audit_trail_is_written_and_reloaded(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            s = ppm_auth.Sso(ppm_auth.Settings(config(), lambda k: "s" * 30), d)
            s.audit("signin", "a@example.com", "user", "10.0.0.1", "default role")
            again = ppm_auth.Sso(ppm_auth.Settings(config(), lambda k: "s" * 30), d)
            self.assertEqual(again.recent()[0]["upn"], "a@example.com")
            self.assertNotIn("secret", open(os.path.join(d, "auth_audit.jsonl"), encoding="utf-8").read())


class SsoServerTests(unittest.TestCase):
    ME = "avery.chen@example.com"

    @classmethod
    def setUpClass(cls):
        cls.holder = {}
        cls.base = {"aud": CLIENT, "tid": TENANT, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "oid": "aaaaaaaa-0000-0000-0000-000000000001"}

        def exchange(code, verifier):
            return {"id_token": jwt({**cls.base, "exp": time.time() + 3600, "nonce": cls.holder["nonce"], **cls.holder["claims"]})}
        cls.sso = ppm_auth.Sso(ppm_auth.Settings(config(roles={"admin": {"users": ["boss@example.com"]}, "contracts": {"users": ["desk@example.com"]}}),
                                                 lambda k: "s" * 30), None, exchange=exchange)
        cls.hub = server.Handler.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        server.Handler.sso = cls.sso
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        server.Handler.sso = None
        cls.srv.shutdown()
        cls.srv.server_close()

    def req(self, path, method="GET", cookie=None, body=None, ppm=False):
        headers = {"Cookie": cookie} if cookie else {}
        if ppm:
            headers.update({"X-PPM": "1", "Content-Type": "application/json"})
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data, r

    def login(self, upn, **claims):
        """Run the whole round trip and return the session cookie header."""
        _, _, r = self.req("/auth/login")
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.getheader("Location")).query)["state"][0]
        login_cookie = next(c for c in r.msg.get_all("Set-Cookie") if c.startswith("ppm_login=")).split(";")[0]
        self.holder.update(nonce=self.sso._pending[state]["nonce"], claims={"preferred_username": upn, "name": upn.split("@")[0], **claims})
        st, _, cb = self.req("/auth/callback?code=abc&state=" + state, cookie=login_cookie)
        self.assertEqual((st, cb.getheader("Location")), (302, "/"), upn)
        return next(c for c in cb.msg.get_all("Set-Cookie") if c.startswith("ppm_session=")).split(";")[0]

    def test_nothing_opens_without_signing_in_except_the_home_page(self):
        for path in ("/", "/index.html", "/assets/js/boot.js", "/assets/js/pages/home.js", "/assets/js/publichome.js", "/assets/img/favicon.svg"):
            self.assertEqual(self.req(path)[0], 200, path)
        self.assertIn(self.req("/api/home/topology")[0], (200, 404))  # 404 only where no topology has been generated
        self.assertEqual(self.req("/api/home/landscape")[0], 200)
        for path in ("/api/me", "/api/status", "/api/data/platform", "/api/fabric/topology", "/api/foundry/landscape", "/assets/js/main.js", "/assets/js/pages/overview.js", "/assets/js/analyze/engines/pricing.js",
                     "/assets/img/../js/main.js", "/assets/img/%2e%2e/js/main.js"):
            st, body, _ = self.req(path)
            self.assertEqual(st, 401, path)
            self.assertIn("Sign in", json.loads(body)["error"])
        self.assertEqual(self.req("/api/home/topology", "POST", ppm=True)[0], 401)
        self.assertEqual(self.req("/api/sync", "POST", ppm=True)[0], 401)
        self.assertEqual(self.req("/api/me", cookie="ppm_session=forged")[0], 401)

    def test_what_the_sign_in_pages_need_and_the_health_check_stay_public(self):
        self.assertEqual(self.req("/healthz")[0], 200)
        self.assertEqual(self.req("/assets/css/app.css")[0], 200)
        self.assertEqual(self.req("/assets/img/favicon.svg")[0], 200)

    def test_login_sends_the_browser_to_microsoft_with_a_binding_cookie(self):
        st, _, r = self.req("/auth/login")
        self.assertEqual(st, 302)
        self.assertTrue(r.getheader("Location").startswith(f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize?"))
        cookie = next(c for c in r.msg.get_all("Set-Cookie") if c.startswith("ppm_login="))
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)

    def test_a_callback_from_another_browser_or_with_an_error_shows_a_page_not_a_session(self):
        _, _, r = self.req("/auth/login")
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.getheader("Location")).query)["state"][0]
        st, body, cb = self.req("/auth/callback?code=abc&state=" + state)
        self.assertEqual(st, 400)
        self.assertIn(b"Sign-in problem", body)
        self.assertFalse([c for c in (cb.msg.get_all("Set-Cookie") or []) if c.startswith("ppm_session=") and "Max-Age=0" not in c])
        st, body, _ = self.req("/auth/callback?error=access_denied&error_description=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertEqual(st, 403)
        self.assertNotIn(b"<script>alert", body)  # whatever Microsoft sends is escaped

    def test_a_person_with_no_role_and_no_default_is_turned_away(self):
        self.sso.s.default_role = None
        try:
            _, _, r = self.req("/auth/login")
            state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.getheader("Location")).query)["state"][0]
            cookie = next(c for c in r.msg.get_all("Set-Cookie") if c.startswith("ppm_login=")).split(";")[0]
            self.holder.update(nonce=self.sso._pending[state]["nonce"], claims={"preferred_username": "stranger@example.com"})
            st, body, _ = self.req("/auth/callback?code=abc&state=" + state, cookie=cookie)
            self.assertEqual(st, 403)
            self.assertIn(b"stranger@example.com", body)
        finally:
            self.sso.s.default_role = "user"

    def test_user_role(self):
        c = self.login(self.ME)
        me = json.loads(self.req("/api/me", cookie=c)[1])
        self.assertEqual((me["role"], me["upn"], me["sso"], me["caps"]), ("user", self.ME, True, ["builder", "capacity", "renewal", "self"]))
        for path in ("/api/status", "/api/data/platform", "/api/data/licensing", "/api/insights", "/api/access", "/api/uploads", "/api/search?q=a", "/api/people?q=a",
                     "/api/people/usage?product=m365", "/api/fabric", "/api/dlp", "/api/analytics", "/api/auth/audit", "/api/auth/state", "/api/e7/evidence",
                     "/api/people/profile?upn=jordan.patel@example.com", "/api/person?q=a"):
            self.assertEqual(self.req(path, cookie=c)[0], 403, path)
        for path in ("/api/ai/status", "/api/builder/environments", "/api/me/insights", f"/api/people/products?upn={self.ME}", f"/api/people/product?product=copilot&upn={self.ME}"):
            self.assertEqual(self.req(path, cookie=c)[0], 200, path)
        for path in ("/api/sync", "/api/pull", "/api/uploads", "/api/remediation/script", "/api/fabric/plan", "/api/auth/start", "/api/uploads/x/delete"):
            self.assertEqual(self.req(path, "POST", cookie=c, ppm=True, body="{}")[0], 403, path)

    def test_user_sees_their_own_profile_without_other_people_named(self):
        c = self.login(self.ME)
        st, body, _ = self.req(f"/api/people/profile?upn={self.ME}", cookie=c)
        p = json.loads(body)
        self.assertEqual((st, p["upn"]), (200, self.ME))
        peers = p["groups"].get("peers") or {}
        self.assertEqual((peers.get("exact", []), peers.get("close", [])), ([], []))
        self.assertEqual(p["workbook"], [])
        self.assertEqual(self.req("/api/people/profile?upn=" + self.ME.upper(), cookie=c)[0], 200)  # the address is compared without case

    def test_user_can_use_the_ai_builder(self):
        c = self.login(self.ME)
        self.hub._ai_last.clear()
        st, body, _ = self.req("/api/builder/assist", "POST", cookie=c, ppm=True, body=json.dumps({"product": "m365", "description": "list unused licences"}))
        self.assertEqual(st, 200, body)
        envs = json.loads(self.req("/api/builder/environments", cookie=c)[1])
        self.assertTrue(envs and set(envs[0]) == {"id", "name", "type"})
        self.hub._ai_last.clear()
        st, _, _ = self.req("/api/builder/generate", "POST", cookie=c, ppm=True, body=json.dumps({"description": "notify me", "environmentId": envs[0]["id"]}))
        self.assertEqual(st, 200)

    def test_one_persons_ai_request_does_not_make_another_wait(self):
        a, b = self.login(self.ME), self.login("jordan.patel@example.com")
        self.hub._ai_last.clear()
        body = json.dumps({"product": "m365", "description": "x"})
        self.assertEqual(self.req("/api/builder/assist", "POST", cookie=a, ppm=True, body=body)[0], 200)
        self.assertEqual(self.req("/api/builder/assist", "POST", cookie=b, ppm=True, body=body)[0], 200)
        self.assertEqual(self.req("/api/builder/assist", "POST", cookie=a, ppm=True, body=body)[0], 429)

    def test_contracts_role(self):
        c = self.login("desk@example.com")
        self.assertEqual(json.loads(self.req("/api/me", cookie=c)[1])["role"], "contracts")
        for path in ("/api/uploads", "/api/tenant/profile", "/api/workspace/suggest", "/api/e7/evidence", "/api/ai/status", "/api/me/insights",
                     "/api/people/profile?upn=jordan.patel@example.com", "/api/people/product?product=copilot&upn=jordan.patel@example.com"):
            self.assertNotEqual(self.req(path, cookie=c)[0], 403, path)  # 404 only where demo has no such data, never 403
        for path in ("/api/status", "/api/data/platform", "/api/access", "/api/people?q=a", "/api/fabric", "/api/auth/audit", "/api/people/product?product=powerbi&upn=jordan.patel@example.com"):
            self.assertEqual(self.req(path, cookie=c)[0], 403, path)
        for path in ("/api/sync", "/api/pull", "/api/remediation/script"):
            self.assertEqual(self.req(path, "POST", cookie=c, ppm=True, body="{}")[0], 403, path)
        other = json.loads(self.req("/api/people/profile?upn=jordan.patel@example.com", cookie=c)[1])
        self.assertEqual((other["groups"].get("peers") or {}).get("exact", []), [])

    def test_admin_role(self):
        c = self.login("boss@example.com")
        self.assertEqual(json.loads(self.req("/api/me", cookie=c)[1])["role"], "admin")
        for path in ("/api/status", "/api/data/platform", "/api/insights", "/api/access", "/api/uploads", "/api/people?q=avery", "/api/fabric", "/api/e7/evidence",
                     "/api/people/profile?upn=jordan.patel@example.com"):
            self.assertEqual(self.req(path, cookie=c)[0], 200, path)
        audit = json.loads(self.req("/api/auth/audit", cookie=c)[1])
        self.assertTrue(audit["enabled"])
        self.assertIn("boss@example.com", [s["upn"] for s in audit["sessions"]])
        self.assertIn("signin", [e["event"] for e in audit["recent"]])
        self.assertNotIn("secret", json.dumps(audit).lower())
        # An admin still meets the existing rules: actions need the X-PPM header.
        self.assertEqual(self.req("/api/sync", "POST", cookie=c)[0], 403)

    def test_app_role_claim_grants_admin(self):
        c = self.login("someone.else@example.com", roles=["Admin"])
        self.assertEqual(json.loads(self.req("/api/me", cookie=c)[1])["role"], "admin")

    def test_logout_ends_the_session_on_the_server(self):
        c = self.login(self.ME)
        self.assertEqual(self.req("/auth/logout", "POST", cookie=c)[0], 403)  # needs the X-PPM header like every other POST
        st, _, r = self.req("/auth/logout", "POST", cookie=c, ppm=True)
        self.assertEqual(st, 200)
        self.assertIn("Max-Age=0", r.getheader("Set-Cookie"))
        self.assertEqual(self.req("/api/me", cookie=c)[0], 401)  # the old cookie is dead even if someone kept a copy
        self.assertEqual(self.req("/auth/signed-out")[0], 200)

    def test_an_expired_session_needs_a_new_sign_in(self):
        c = self.login(self.ME)
        sid = c.split("=", 1)[1]
        self.sso._sessions[sid]["seen"] -= 10 ** 6
        self.assertEqual(self.req("/api/me", cookie=c)[0], 401)

    def test_the_host_header_cannot_redirect_the_sign_in(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", "/auth/login", headers={"Host": "evil.example.com"})
        loc = c.getresponse().getheader("Location")
        c.close()
        self.assertIn(urllib.parse.quote("http://localhost:8780/auth/callback", safe=""), loc)
        self.assertNotIn("evil", loc)


class HostRedirectTests(unittest.TestCase):
    """With an https sso.publicUrl, other host names (short name, IP) are moved to the registered address before any cookie is set."""

    @classmethod
    def setUpClass(cls):
        cls.sso = ppm_auth.Sso(ppm_auth.Settings(config(publicUrl="https://platform.example.com:8443"), lambda k: "s" * 30), None)
        server.Handler.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        server.Handler.sso = cls.sso
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        server.Handler.sso = None
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path, host):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request("GET", path, headers={"Host": host})
        r = c.getresponse()
        r.read()
        c.close()
        return r

    def test_other_host_names_are_moved_to_the_registered_one(self):
        for host in ("platform", "10.1.2.3:8443", "evil.example.com"):
            r = self.get("/auth/login?switch=1", host)
            self.assertEqual((r.status, r.getheader("Location")), (302, "https://platform.example.com:8443/auth/login?switch=1"), host)
            self.assertIsNone(r.getheader("Set-Cookie"))
        self.assertEqual(self.get("/assets/js/main.js", "platform").getheader("Location"), "https://platform.example.com:8443/assets/js/main.js")

    def test_the_registered_host_and_the_health_check_are_served(self):
        self.assertEqual(self.get("/auth/login", "platform.example.com:8443").status, 302)
        self.assertTrue(self.get("/auth/login", "PLATFORM.example.com:8443").getheader("Location").startswith("https://login.microsoftonline.com/"))
        self.assertEqual(self.get("/healthz", "anything").status, 200)


class MisconfiguredSsoTests(unittest.TestCase):
    def test_the_server_answers_only_an_error_never_the_app(self):
        server.Handler.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        server.Handler.sso, server.Handler.sso_error = None, "the client secret is missing."
        srv = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for path in ("/", "/api/data/platform", "/api/me", "/assets/js/main.js"):
                c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])
                c.request("GET", path)
                r = c.getresponse()
                body = r.read()
                c.close()
                self.assertEqual(r.status, 503, path)
                self.assertNotIn(b"secret", body)
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])
            c.request("GET", "/healthz")
            self.assertEqual(c.getresponse().status, 200)
            c.close()
        finally:
            server.Handler.sso_error = None
            srv.shutdown()
            srv.server_close()


class PreviewRoleTests(unittest.TestCase):
    """--as-role (demo only): a fixed person with a role and no sign-in, for looking at each experience."""

    def test_roles_apply_without_sso(self):
        server.Handler.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        server.Handler.fixed_user = {"upn": "avery.chen@example.com", "name": "Avery Chen", "oid": "", "role": "user"}
        srv = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def get(path):
                c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1])
                c.request("GET", path)
                r = c.getresponse()
                body = r.read()
                c.close()
                return r.status, body
            self.assertEqual(get("/")[0], 200)
            self.assertEqual(get("/api/data/platform")[0], 403)
            st, body = get("/api/me")
            self.assertEqual((st, json.loads(body)["role"], json.loads(body)["sso"]), (200, "user", False))
        finally:
            server.Handler.fixed_user = None
            srv.shutdown()
            srv.server_close()


class ConfigureSsoTests(unittest.TestCase):
    def test_redirect_address_rules(self):
        import configure_sso as cs
        self.assertEqual(cs.redirect_for("https://platform.example.com:8780/"), "https://platform.example.com:8780/auth/callback")
        self.assertEqual(cs.redirect_for("http://localhost:8780"), "http://localhost:8780/auth/callback")
        for bad in ("http://platform.example.com", "https://platform.example.com/app", "platform.example.com", ""):
            with self.assertRaises(SystemExit, msg=bad):
                cs.redirect_for(bad)

    def test_redirects_are_added_once_and_existing_ones_kept(self):
        import configure_sso as cs
        wanted = "https://p.example.com/auth/callback"
        self.assertEqual(cs.plan_redirects(["https://old.example.com/x"], wanted), (["https://old.example.com/x", wanted], True))
        self.assertEqual(cs.plan_redirects(["HTTPS://P.EXAMPLE.COM/auth/callback"], wanted)[1], False)
        self.assertEqual(cs.plan_redirects(None, wanted), ([wanted], True))

    def test_roles_are_added_without_touching_existing_ones(self):
        import configure_sso as cs
        existing = [{"id": "keep-me", "value": "Contracts", "displayName": "Contracts", "isEnabled": True, "allowedMemberTypes": ["User"]}, {"id": "other", "value": "Reader"}]
        roles, added = cs.plan_roles(existing)
        self.assertEqual(added, ["Admin", "User"])
        self.assertEqual([r["value"] for r in roles], ["Contracts", "Reader", "Admin", "User"])
        self.assertEqual(roles[0]["id"], "keep-me")
        self.assertEqual(cs.plan_roles(roles)[1], [])
        self.assertTrue(all(r["allowedMemberTypes"] == ["User"] and r["isEnabled"] for r in roles[2:]))

    def test_the_printed_config_is_valid_for_the_server(self):
        import configure_sso as cs
        gid = "bbbbbbbb-0000-0000-0000-000000000002"
        cfg = json.loads(cs.snippet("https://p.example.com:8780/", {"contracts": [{"id": gid}]}))
        cfg["tenant"] = {"tenantId": TENANT, "clientId": CLIENT}
        self.assertIsNone(ppm_auth.Settings(cfg, lambda k: "s" * 30).validate())
        self.assertEqual(ppm_auth.Settings(cfg, lambda k: "s" * 30).roles["contracts"]["groups"], [gid])


class MineTests(unittest.TestCase):
    def people(self, n=8, dept="Claims", holders=6, copilot_users=(1, 2, 3, 4)):
        directory, audit = {}, {}
        for i in range(n):
            upn = f"p{i}@example.com"
            directory[f"id{i}"] = {"name": f"Person {i}", "upn": upn, "enabled": True, "dept": dept, "title": "Analyst", "guest": False,
                                   "skus": ["SPE_E5"] + (["Microsoft_365_Copilot"] if i < holders else []), "last": NOW}
            audit[upn] = {"MicrosoftTeams": {"count": 10 + i, "last": NOW}}
            if i in copilot_users:
                audit[upn]["Copilot"] = {"count": 5 * i, "last": NOW}
        return directory, audit

    def src(self, directory, audit, **extra):
        base = {"directory": directory, "lic": [], "usage": None, "usage_fail": None, "audit": audit, "audit_detail": None, "pbi": None,
                "pbi_detail": None, "pbi_days": None, "signins": {}, "platform": None, "flowruns": None}
        return {**base, **extra}

    def test_a_licence_that_is_not_used_is_called_out_against_the_department(self):
        directory, audit = self.people()
        out = ppm_mine.build("p0@example.com", self.src(directory, audit))
        self.assertEqual((out["peers"]["scope"], out["peers"]["size"]), ("department", 7))
        cop = next(p for p in out["products"] if p["key"] == "copilot")
        self.assertEqual((cop["status"], cop["licensed"], cop["active"]), ("licensed-idle", True, False))
        self.assertEqual((cop["peers"]["size"], cop["peers"]["activePct"]), (5, 80))  # of the five other Copilot holders, four used it
        warn = next(i for i in out["insights"] if i["product"] == "copilot")
        self.assertEqual(warn["tone"], "warn")
        self.assertIn("80%", warn["text"])
        self.assertEqual(out["insights"][0]["tone"], "warn")

    def test_standing_among_active_peers(self):
        directory, audit = self.people(n=12, holders=10, copilot_users=range(1, 9))
        top = ppm_mine.build("p8@example.com", self.src(directory, audit))
        cop = next(p for p in top["products"] if p["key"] == "copilot")
        self.assertEqual((cop["peers"]["percentile"], cop["peers"]["active"]), (100, 7))  # ahead of all seven other active holders
        self.assertTrue(any(i["tone"] == "ok" and i["product"] == "copilot" for i in top["insights"]))
        light = ppm_mine.build("p1@example.com", self.src(directory, audit))
        self.assertEqual(next(p for p in light["products"] if p["key"] == "copilot")["peers"]["percentile"], 0)  # 5 events: every other active holder has more
        self.assertTrue(any(i["tone"] == "info" and "Lighter" in i["title"] for i in light["insights"]))

    def test_products_without_a_usage_source_are_not_measured_never_unused(self):
        directory, audit = self.people()
        out = ppm_mine.build("p0@example.com", self.src(directory, audit))
        by = {p["key"]: p for p in out["products"]}
        for k in ("powerbi", "dynamics"):
            self.assertEqual((by[k]["status"], by[k]["active"], by[k]["peers"]), ("unmeasured", None, None))
        self.assertTrue(any("not measured" in n for n in out["notes"]))
        none = ppm_mine.build("p0@example.com", self.src(directory, None))
        self.assertTrue(all(p["status"] == "unmeasured" for p in none["products"] if p["key"] in ("m365", "copilot", "sharepoint")))

    def test_a_small_department_is_compared_with_everyone_and_no_group_under_five_is_compared(self):
        directory, audit = self.people(n=3)
        out = ppm_mine.build("p0@example.com", self.src(directory, audit))
        self.assertEqual(out["peers"]["scope"], "organisation")
        self.assertTrue(all(p["peers"] is None or p["peers"].get("tooSmall") for p in out["products"]))
        self.assertTrue(any("fewer than 5" in n for n in out["notes"]))
        directory, audit = self.people(n=6)
        again = ppm_mine.build("p0@example.com", self.src(directory, audit))
        self.assertEqual(again["peers"]["scope"], "department")  # five colleagues is enough

    def test_no_other_person_is_ever_named(self):
        directory, audit = self.people()
        text = json.dumps(ppm_mine.build("p0@example.com", self.src(directory, audit)))
        for i in range(1, 8):
            self.assertNotIn(f"p{i}@example.com", text)
            self.assertNotIn(f"Person {i}", text)

    def test_job_title_peers_need_five_people(self):
        directory, audit = self.people(n=8)
        self.assertEqual(ppm_mine.build("p0@example.com", self.src(directory, audit))["peers"]["titleSize"], 7)
        directory["id1"]["title"] = directory["id2"]["title"] = directory["id3"]["title"] = "Director"
        self.assertEqual(ppm_mine.build("p0@example.com", self.src(directory, audit))["peers"]["titleSize"], 0)

    def test_people_not_in_the_directory_have_no_overview(self):
        directory, audit = self.people()
        self.assertIsNone(ppm_mine.build("ghost@example.com", self.src(directory, audit)))

    def test_apps_show_what_most_peers_use_that_you_do_not(self):
        directory, audit = self.people()
        del audit["p0@example.com"]["MicrosoftTeams"]
        out = ppm_mine.build("p0@example.com", self.src(directory, audit))
        teams = next(a for a in out["apps"] if a["app"] == "MicrosoftTeams")
        self.assertEqual((teams["used"], teams["peerPct"]), (False, 100))
        self.assertTrue(any("MicrosoftTeams" in i["text"] for i in out["insights"]))

    def test_only_licensed_enabled_members_count_as_peers(self):
        directory, audit = self.people()
        directory["id1"]["enabled"] = False
        directory["id2"]["guest"] = True
        directory["id3"]["skus"] = []
        self.assertEqual(ppm_mine.build("p0@example.com", self.src(directory, audit))["peers"]["size"], 4)


class MyInsightsApiTests(unittest.TestCase):
    def test_demo_overview_for_a_person(self):
        hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        upn = next(iter(hub.data["_audit_users"]))
        out = hub.my_insights(upn)
        self.assertTrue(out["available"])
        self.assertEqual([p["key"] for p in out["products"]], ["m365", "sharepoint", "powerplatform", "powerbi", "dynamics", "copilot"])
        self.assertEqual(out["me"]["upn"].lower(), upn)
        index = hub._mine_cache[1]
        again = hub.my_insights(upn)
        self.assertIs(hub._mine_cache[1], index)  # everyone's activity is worked out once, not per request
        self.assertEqual(again["peers"], out["peers"])
        with self.assertRaises(server.ApiError) as e:
            hub.my_insights("ghost@example.com")
        self.assertEqual(e.exception.status, 404)


if __name__ == "__main__":
    unittest.main()

