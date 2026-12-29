import base64
import http.client
import ipaddress
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_policy  # noqa: E402
import server  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

TENANT, CLIENT = "11111111-2222-3333-4444-555555555555", "66666666-7777-8888-9999-000000000000"
ADMIN = {"upn": "boss@example.com", "role": "admin"}


def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return enc({"alg": "none"}) + "." + enc(claims) + "."


def sso_cfg(**sso):
    return {"tenant": {"tenantId": TENANT, "clientId": CLIENT}, "sso": {"enabled": True, "publicUrl": "http://localhost:8780", **sso}}


def make_sso(d, **sso):
    return ppm_auth.Sso(ppm_auth.Settings(sso_cfg(**sso), lambda k: "s" * 30), d)


PERSON = {"upn": "avery.chen@example.com", "mail": "avery.chen@example.com", "name": "Avery Chen"}


class RosterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sso = make_sso(self.tmp.name, defaultRole=None, roles={"admin": {"users": [ADMIN["upn"]]}, "contracts": {"users": ["desk@example.com"]}})

    def events(self):
        return [(e["event"], e["upn"], e["role"], e.get("target")) for e in self.sso.recent()]

    def test_an_added_person_gets_the_role_at_their_next_sign_in_and_it_survives_a_restart(self):
        self.assertEqual(self.sso.role_for({}, PERSON["upn"]), (None, ""))
        self.sso.add_member(ADMIN, "contracts", PERSON, "10.0.0.1")
        self.assertEqual(self.sso.role_for({}, PERSON["upn"]), ("contracts", "added in Platform Manager"))
        again = make_sso(self.tmp.name, defaultRole=None)
        self.assertEqual(again.role_for({}, PERSON["upn"])[0], "contracts")
        self.assertEqual(again.roster.entries("contracts")[0]["addedBy"], ADMIN["upn"])

    def test_a_person_can_be_found_by_either_address(self):
        self.sso.add_member(ADMIN, "user", {"upn": "avery.chen@example.com", "mail": "avery@example.com", "name": "Avery"})
        self.assertEqual(self.sso.role_for({}, "avery@example.com")[0], "user")

    def test_every_add_is_audited_with_who_whom_and_where(self):
        self.sso.add_member(ADMIN, "user", PERSON, "10.0.0.7")
        row = self.sso.recent()[0]
        self.assertEqual((row["event"], row["upn"], row["role"], row["target"], row["ip"]), ("role-added", ADMIN["upn"], "user", PERSON["upn"], "10.0.0.7"))
        self.assertIn("Avery Chen", row["detail"])

    def test_adding_a_role_someone_already_has_is_refused(self):
        self.sso.add_member(ADMIN, "user", PERSON)
        with self.assertRaises(ApiError) as e:
            self.sso.add_member(ADMIN, "user", PERSON)
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(ApiError):
            self.sso.add_member(ADMIN, "contracts", {"upn": "desk@example.com", "mail": "", "name": "Desk"})  # named in the config already

    def test_admins_can_be_added(self):
        self.sso.add_member(ADMIN, "admin", PERSON)
        self.assertEqual(self.sso.role_for({}, PERSON["upn"])[0], "admin")

    def test_an_admin_can_never_be_removed_and_the_attempt_is_audited(self):
        self.sso.add_member(ADMIN, "admin", PERSON)
        for who in (PERSON["upn"], ADMIN["upn"]):
            with self.assertRaises(ApiError) as e:
                self.sso.remove_member(ADMIN, "admin", who, "10.0.0.9")
            self.assertEqual(e.exception.status, 403)
        self.assertEqual(self.sso.role_for({}, PERSON["upn"])[0], "admin")
        self.assertEqual([x[0] for x in self.events()[:2]], ["role-change-refused", "role-change-refused"])

    def test_user_and_contracts_additions_can_be_removed_but_config_names_cannot(self):
        self.sso.add_member(ADMIN, "contracts", PERSON)
        self.sso.remove_member(ADMIN, "contracts", PERSON["upn"], "10.0.0.1")
        self.assertEqual(self.sso.role_for({}, PERSON["upn"]), (None, ""))
        self.assertEqual(self.events()[0][0], "role-removed")
        with self.assertRaises(ApiError) as e:
            self.sso.remove_member(ADMIN, "contracts", "desk@example.com")
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(ApiError) as e:
            self.sso.remove_member(ADMIN, "user", "nobody@example.com")
        self.assertEqual(e.exception.status, 404)

    def test_only_an_administrator_can_change_roles_and_a_refusal_is_audited(self):
        for actor in ({"upn": "desk@example.com", "role": "contracts"}, {"upn": "x@example.com", "role": "user"}, {"upn": "", "role": "admin"}, None):
            with self.assertRaises(ApiError) as e:
                self.sso.add_member(actor, "admin", PERSON)
            self.assertEqual(e.exception.status, 403)
            with self.assertRaises(ApiError):
                self.sso.remove_member(actor, "user", PERSON["upn"])
        self.assertEqual(self.sso.role_for({}, PERSON["upn"]), (None, ""))
        self.assertTrue(all(e[0] == "role-change-refused" for e in self.events()))

    def test_a_failed_save_means_nothing_changed(self):
        os.makedirs(os.path.join(self.tmp.name, "roles.json.tmp"))  # a folder where the temp file goes: the write fails
        with self.assertRaises(ApiError):
            self.sso.add_member(ADMIN, "user", PERSON)
        self.assertEqual(self.sso.roster.entries("user"), [])
        self.assertEqual(self.sso.role_for({}, PERSON["upn"]), (None, ""))

    def test_the_view_lists_config_people_and_added_people_and_marks_what_can_be_removed(self):
        self.sso.add_member(ADMIN, "admin", PERSON)
        self.sso.add_member(ADMIN, "user", {"upn": "u@example.com", "mail": "", "name": "U"})
        v = {r["role"]: r for r in self.sso.roster_view(lambda u: "Boss" if u == ADMIN["upn"] else "")["roles"]}
        self.assertEqual([(m["upn"], m["source"], m["removable"]) for m in v["admin"]["members"]], [(ADMIN["upn"], "config", False), (PERSON["upn"], "added", False)])
        self.assertEqual(v["admin"]["members"][0]["name"], "Boss")
        self.assertEqual([(m["upn"], m["removable"]) for m in v["user"]["members"]], [("u@example.com", True)])
        self.assertFalse(v["admin"]["canRemove"])

    def test_open_windows_sessions_follow_a_change_at_once(self):
        s = make_sso(self.tmp.name, defaultRole=None)
        s.s.windows = True  # the check only needs the flag: sessions are plain data
        sid = s._new_session({"upn": PERSON["upn"], "name": "A", "oid": "", "role": "contracts", "how": "x", "idents": [PERSON["upn"], "CORP\\avery"]})
        self.assertEqual(s.refresh_sessions({PERSON["upn"]}), 1)  # no role any more and no default: the session ends
        self.assertIsNone(s.session_user(f"{s.cookie}={sid}"))

    def test_someone_who_must_sign_in_is_listed_as_a_user_without_touching_roles_they_already_have(self):
        new = {"upn": "pat.lee@example.com", "mail": "pat.lee@example.com", "name": "Pat Lee", "also": ["CORP\\pl01"]}
        self.assertEqual(self.sso.role_for({}, new["upn"]), (None, ""))
        self.assertTrue(self.sso.ensure_listed(new, ADMIN["upn"], "made a lead of the group Board", "10.0.0.5"))
        self.assertEqual(self.sso.role_for({}, new["upn"]), ("user", "added in Platform Manager"))
        self.assertEqual(self.sso.role_for({}, "CORP\\pl01")[0], "user")  # the Windows name the sign-in arrives as
        self.assertFalse(self.sso.ensure_listed(new, ADMIN["upn"], "again"))  # once only
        self.assertFalse(self.sso.ensure_listed({"upn": "desk@example.com", "mail": "", "name": "Desk"}, ADMIN["upn"], "named in the config already"))
        self.assertEqual(self.sso.role_for({}, "desk@example.com")[0], "contracts")  # never lowered
        self.assertFalse(self.sso.ensure_listed({"upn": ADMIN["upn"], "mail": "", "name": "Boss"}, ADMIN["upn"], "an administrator"))
        self.sso.add_member(ADMIN, "contracts", PERSON)
        self.assertFalse(self.sso.ensure_listed(PERSON, ADMIN["upn"], "already added to a role"))
        self.assertEqual(self.sso.role_for({}, PERSON["upn"])[0], "contracts")
        self.assertFalse(self.sso.ensure_listed({"upn": "", "mail": ""}, ADMIN["upn"], "nobody"))
        ev = [e for e in self.sso.recent() if e["event"] == "role-added" and e.get("target") == "pat.lee@example.com"]
        self.assertEqual(len(ev), 1)
        self.assertIn("made a lead of the group Board", ev[0]["detail"])
        self.assertEqual(self.sso.roster.entries("user")[0]["addedBy"], "made a lead of the group board (boss@example.com)")

    def test_a_listed_person_is_a_user_who_may_open_the_planner_and_nothing_else_of_the_admin_area(self):
        self.assertTrue(ppm_auth.allowed("user", "capacity"))
        self.assertIsNone(ppm_auth.authorize({"role": "user", "upn": "pat.lee@example.com"}, "GET", ["api", "capacity", "status"]))
        self.assertIsNotNone(ppm_auth.authorize({"role": "user", "upn": "pat.lee@example.com"}, "GET", ["api", "roster"]))
        self.assertIsNotNone(ppm_auth.authorize({"role": "user", "upn": "pat.lee@example.com"}, "GET", ["api", "contractmgmt", "status"]))

    def test_repeated_refused_sign_ins_block_the_address_and_are_audited(self):
        for _ in range(ppm_auth.FAIL_LIMIT - 1):
            self.sso.note_failure("10.1.1.1")
        self.assertFalse(self.sso.throttled("10.1.1.1"))
        self.sso.note_failure("10.1.1.1")
        self.assertTrue(self.sso.throttled("10.1.1.1"))
        self.assertFalse(self.sso.throttled("10.2.2.2"))
        self.assertEqual(self.sso.recent()[0]["event"], "blocked")
        self.sso._fails["10.1.1.1"] = [time.time() - ppm_auth.FAIL_WINDOW - 5] * 10
        self.assertFalse(self.sso.throttled("10.1.1.1"))

    def test_a_refused_name_is_matched_to_the_person_and_the_block_says_who(self):
        directory = {"CORP\\nf81": {3: "Gopu Rajasekharan", 8: "Gopu.Rajasekharan@example.com", 2: "CORP\\NF81"}}
        look = lambda name, fmt, offered=2: directory.get(name.lower(), {}).get(fmt, "")  # noqa: E731
        with mock.patch.object(ppm_auth.ppm_sspi, "translate_name", side_effect=look), mock.patch.dict(os.environ, {"USERDOMAIN": "CORP"}):
            who = self.sso.describe_typed("nf81")
            self.assertEqual((who["name"], who["upn"], who["role"]), ("Gopu Rajasekharan", "gopu.rajasekharan@example.com", ""))
            self.assertEqual(self.sso.describe_typed("zz99"), {})
            self.sso.add_member(ADMIN, "user", {"upn": "gopu.rajasekharan@example.com", "mail": "", "name": "Gopu"})
            self.sso._typed.clear()
            self.assertEqual(self.sso.describe_typed("CORP\\NF81")["role"], "user")
            for _ in range(ppm_auth.FAIL_LIMIT):
                self.sso.note_failure("10.9.9.9", "CORP\\NF81 (Gopu Rajasekharan)", "PC-1")
            blocked = self.sso.recent()[0]
            self.assertIn("Gopu Rajasekharan", blocked["detail"])
            self.assertEqual(blocked["pc"], "PC-1")
            old = {"event": "denied", "upn": "", "detail": "Windows refused the sign-in (x); typed 'nf81'; domain ''", "ip": "10.9.9.9"}
            named = self.sso._named([old, {"event": "signin", "upn": "a@example.com"}])
            self.assertEqual((named[0]["name"], named[0]["account"]), ("Gopu Rajasekharan", "nf81"))
            self.assertNotIn("name", named[1])


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = Hub({"sso": {"rosterDomains": ["example.com"]}}, self.tmp.name, demo=True)
        self.hub.data["_directory"] = {
            "1": {"name": "Pat Lee", "upn": "pat.lee@example.com", "mail": "pat.lee@example.com", "enabled": True, "guest": False, "dept": "IT", "title": "Analyst"},
            "2": {"name": "Pat Cloud", "upn": "pat.cloud@contoso.onmicrosoft.com", "mail": "pat.cloud@example.com", "enabled": True, "guest": False},
            "3": {"name": "Pat Gone", "upn": "pat.gone@example.com", "mail": "", "enabled": False, "guest": False},
            "4": {"name": "Pat Guest", "upn": "pat_x.com#ext#@example.com", "mail": "", "enabled": True, "guest": True},
            "5": {"name": "Pat Other", "upn": "pat@other.com", "mail": "pat@other.com", "enabled": True, "guest": False}}

    def test_search_offers_only_enabled_non_guest_people_with_a_company_address(self):
        found = {p["name"]: p for p in self.hub.roster_search("pat")}
        self.assertEqual(sorted(found), ["Pat Cloud", "Pat Lee"])
        self.assertEqual(found["Pat Cloud"]["upn"], "pat.cloud@example.com")  # the company address, not the cloud-only one
        self.assertEqual(self.hub.roster_search("p"), [])

    def test_only_a_real_listed_person_can_be_given_a_role(self):
        self.assertEqual(self.hub.roster_person("PAT.LEE@example.com")["name"], "Pat Lee")
        for bad in ("pat.gone@example.com", "pat@other.com", "nobody@example.com", "", "pat_x.com#ext#@example.com"):
            with self.assertRaises(ApiError, msg=bad):
                self.hub.roster_person(bad)


class RosterApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.holder = {}

        def exchange(code, verifier):
            return {"id_token": jwt({"aud": CLIENT, "tid": TENANT, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "exp": time.time() + 3600,
                                     "nonce": cls.holder["nonce"], "preferred_username": cls.holder["upn"], "name": cls.holder["upn"]})}
        cls.sso = ppm_auth.Sso(ppm_auth.Settings(sso_cfg(defaultRole="user", roles={"admin": {"users": [ADMIN["upn"]]}}), lambda k: "s" * 30), cls.tmp.name, exchange=exchange)
        cls.hub = server.Handler.hub = Hub({"sso": {"rosterDomains": ["example.com"]}}, cls.tmp.name, demo=True)
        cls.hub.data["_directory"] = {"1": {"name": "Pat Lee", "upn": "pat.lee@example.com", "mail": "", "enabled": True, "guest": False}}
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
        cls.tmp.cleanup()

    def req(self, path, method="GET", cookie=None, body=None):
        headers = {"Cookie": cookie} if cookie else {}
        if method == "POST":
            headers.update({"X-PPM": "1", "Content-Type": "application/json"})
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data[:1] in (b"{", b"[") else data)

    def login(self, upn):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", "/auth/login")
        r = c.getresponse()
        r.read()
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.getheader("Location")).query)["state"][0]
        login_cookie = next(x for x in r.msg.get_all("Set-Cookie") if x.startswith("ppm_login=")).split(";")[0]
        self.holder.update(nonce=self.sso._pending[state]["nonce"], upn=upn)
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", "/auth/callback?code=abc&state=" + state, headers={"Cookie": login_cookie})
        cb = c.getresponse()
        cb.read()
        return next(x for x in cb.msg.get_all("Set-Cookie") if x.startswith("ppm_session=")).split(";")[0]

    def test_an_administrator_searches_adds_and_sees_the_change_audited(self):
        admin = self.login(ADMIN["upn"])
        st, found = self.req("/api/roster/search?q=pat", cookie=admin)
        self.assertEqual((st, [p["upn"] for p in found]), (200, ["pat.lee@example.com"]))
        with mock.patch.object(server.ppm_rdpsync, "request_sync", return_value="started") as asked:
            st, out = self.req("/api/roster/add", "POST", admin, {"role": "contracts", "upn": "pat.lee@example.com"})
        self.assertEqual((st, out["added"], out["access"]), (200, True, "started"))
        asked.assert_called_once()
        st, view = self.req("/api/roster", cookie=admin)
        self.assertIn("pat.lee@example.com", [m["upn"] for r in view["roles"] if r["role"] == "contracts" for m in r["members"]])
        st, trail = self.req("/api/auth/audit", cookie=admin)
        self.assertIn("role-added", [e["event"] for e in trail["recent"]])
        st, again = self.req("/api/roster/remove", "POST", admin, {"role": "admin", "upn": ADMIN["upn"]})
        self.assertEqual(st, 403)
        self.assertEqual(self.req("/api/roster/add", "POST", admin, {"role": "user", "upn": "stranger@example.com"})[0], 404)

    def test_nobody_else_can_read_or_change_the_roster_and_the_attempt_is_audited(self):
        user = self.login("plain.user@example.com")
        self.assertEqual(self.req("/api/roster", cookie=user)[0], 403)
        self.assertEqual(self.req("/api/roster/search?q=pat", cookie=user)[0], 403)
        st, out = self.req("/api/roster/add", "POST", user, {"role": "admin", "upn": "pat.lee@example.com"})
        self.assertEqual(st, 403)
        self.assertIn("plain.user@example.com", [e["upn"] for e in self.sso.recent() if e["event"] == "role-change-refused"])
        self.assertEqual(self.req("/api/roster", cookie=None)[0], 401)
        self.assertEqual(self.req("/api/roster/add", "POST", user, {"role": "admin", "upn": "pat.lee@example.com"})[0], 403)

    def test_group_lookup_is_for_administrators_and_opening_a_group_is_audited(self):
        admin, user = self.login(ADMIN["upn"]), self.login("plain.user@example.com")
        st, found = self.req("/api/groups/search?q=DL-", cookie=admin)
        self.assertEqual(st, 200)
        self.assertTrue(found)
        st, d = self.req("/api/groups/detail?id=" + found[0]["id"], cookie=admin)
        self.assertEqual((st, d["name"]), (200, found[0]["name"]))
        row = next(e for e in self.sso.recent() if e["event"] == "group-viewed")
        self.assertEqual((row["upn"], row["target"]), (ADMIN["upn"], found[0]["id"]))
        self.assertEqual(self.req("/api/groups/search?q=DL-", cookie=user)[0], 403)
        self.assertEqual(self.req("/api/groups/detail?id=" + found[0]["id"], cookie=user)[0], 403)
        self.assertEqual(self.req("/api/groups/detail?id=not-a-guid", cookie=admin)[0], 404)

    def test_group_review_is_for_administrators_and_is_audited(self):
        admin, user = self.login(ADMIN["upn"]), self.login("plain.user@example.com")
        st, found = self.req("/api/groups/search?q=DL-", cookie=admin)
        body = {"ids": [g["id"] for g in found[:2]]}
        st, out = self.req("/api/groups/insights", "POST", admin, body)
        self.assertEqual(st, 200)
        self.assertEqual([g["id"] for g in out["groups"]], body["ids"])
        self.assertIn("ai", out)
        self.assertIn("group-reviewed", [e["event"] for e in self.sso.recent()])
        self.assertEqual(self.req("/api/groups/insights", "POST", user, body)[0], 403)
        self.assertEqual(self.req("/api/groups/insights", "POST", admin, {"ids": ["nope"]})[0], 400)
        self.assertEqual(self.req("/api/groups/insights", "POST", admin, {})[0], 400)

    def test_every_signed_in_person_can_read_the_privacy_statement_and_it_names_them(self):
        user = self.login("plain.user@example.com")
        st, p = self.req("/api/privacy", cookie=user)
        self.assertEqual(st, 200)
        self.assertEqual(p["you"]["upn"], "plain.user@example.com")
        self.assertTrue(p["version"] and p["sections"] and p["controls"] and p["gaps"])
        self.assertEqual(self.req("/api/privacy", cookie=None)[0], 401)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def build(self, cfg=None, sso=True, windows=False, networks=("10.0.0.0/8",), tls=False, **sso_cfg):
        hub = Hub(cfg or {}, self.tmp.name, demo=True)
        s = make_sso(self.tmp.name, **({"mode": "windows"} if windows else {}), **sso_cfg) if sso else None
        if s and windows:
            s.s.windows = True
        return ppm_policy.build(hub, s, [ipaddress.ip_network(n) for n in networks], tls, self.tmp.name)

    @staticmethod
    def text(p):
        return json.dumps([p["sections"], p["gaps"], p["controls"]])

    def test_the_statement_says_how_sign_in_works_in_windows_mode(self):
        p = self.build(windows=True, sessionHours=4, idleMinutes=30)
        t = self.text(p)
        self.assertIn("Windows", t)
        self.assertIn("not enforced by this application", t.lower())
        self.assertIn("4 hours at most", t)
        self.assertIn("30 minutes without activity", t)
        self.assertIn("No multi-factor authentication in Windows mode", [g[0] for g in p["gaps"]])

    def test_the_gaps_follow_the_settings(self):
        open_http = self.build(windows=True, networks=("0.0.0.0/0",))
        names = [g[0] for g in open_http["gaps"]]
        self.assertIn("The site is served over HTTP", names)
        self.assertIn("Any network address can connect", names)
        tight = self.build(windows=True, networks=("10.0.0.0/8",), tls=True)
        self.assertNotIn("The site is served over HTTP", [g[0] for g in tight["gaps"]])
        self.assertNotIn("Any network address can connect", [g[0] for g in tight["gaps"]])
        status = {c[0]: c[4] for c in tight["controls"]}
        self.assertEqual((status["SC-8 / SC-23"], status["AC-17 / SC-7"]), ("ok", "ok"))
        status = {c[0]: c[4] for c in open_http["controls"]}
        self.assertEqual((status["SC-8 / SC-23"], status["AC-17 / SC-7"]), ("warn", "warn"))

    def test_signing_in_being_off_is_called_out(self):
        p = self.build(sso=False)
        self.assertIn("OFF", self.text(p))
        self.assertEqual(p["gaps"][0][0], "Sign-in is off")

    def test_data_sources_ai_and_write_paths_come_from_the_config(self):
        off = self.build({"modules": {"licensing": {"enabled": True}}})
        on = self.build({"modules": {"licensing": {"enabled": True}, "purview": {"enabled": True}}, "ai": {"enabled": True, "provider": "local", "model": "m"},
                         "flowRepair": {"enabled": True}, "browserAssist": {"enabled": True}})
        rows = lambda p, sid: next(s for s in p["sections"] if s["id"] == sid)  # noqa: E731
        self.assertNotIn("Purview audit log", json.dumps(rows(off, "data")))
        self.assertIn("Purview audit log", json.dumps(rows(on, "data")))
        self.assertIn("On this server", json.dumps(rows(on, "ai")))
        self.assertIn("Off", json.dumps(rows(off, "ai")))
        self.assertIn("Fix a flow", json.dumps(rows(on, "changes")))
        self.assertIn("browser-assist-audit.jsonl", json.dumps(rows(on, "audit")))
        self.assertNotIn("browser-assist-audit.jsonl", json.dumps(rows(off, "audit")))

    def test_the_version_changes_with_the_settings_and_the_change_is_recorded(self):
        a = self.build(windows=True)
        same = self.build(windows=True)
        self.assertEqual(a["version"], same["version"])
        b = self.build(windows=True, sessionHours=2)
        self.assertNotEqual(a["version"], b["version"])
        hist = b["history"]
        self.assertEqual(hist[0]["version"], b["version"])
        self.assertIn("section:authentication", hist[0]["changed"])
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "policy_history.jsonl")))

    def test_org_standards_come_from_the_config_and_nothing_is_claimed_without_them(self):
        none = self.build()
        self.assertEqual(none["standards"], [])
        some = self.build({"privacy": {"standardsNote": "x", "orgStandards": [{"id": "SEC-12", "title": "Access control", "note": "See AC-2"}], "owner": "Platform team", "contact": "pp@x.com"}})
        self.assertEqual(some["standards"], [["SEC-12", "Access control", "See AC-2"]])
        self.assertIn("pp@x.com", self.text(some))

    def test_the_statement_never_claims_compliance(self):
        t = self.text(self.build(windows=True)).lower()
        self.assertIn("not a certification", t)
        self.assertNotIn("is compliant", t)
        self.assertNotIn("fully compliant", t)


if __name__ == "__main__":
    unittest.main()
