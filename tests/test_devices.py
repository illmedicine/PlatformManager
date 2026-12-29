import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_devices as D  # noqa: E402
import ppm_roster  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from test_roster import ADMIN, make_sso  # noqa: E402

PERSON = {"upn": "macahi.wade@example.com", "mail": "", "name": "Macahi Wade", "also": ["macahi.wade@example.com", "CORP\\4365"]}


def translate(upn=""):
    return lambda sam, fmt: upn if fmt == ppm_auth.ppm_sspi.NAME_USER_PRINCIPAL else "Macahi Wade"


class FirstSignInIsListed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = os.path.join(self.tmp.name, "powerplatform.json")
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write('{"keep": 1, "sso": {"enabled": true, "roles": {"admin": {"users": ["boss@example.com"]}, "user": {}}}}')
        self.sso = make_sso(self.tmp.name, mode="windows", defaultRole="user", roles={"admin": {"users": ["boss@example.com"]}, "contracts": {"users": ["cm@example.com"]}})
        self.sso.config_path = self.cfg

    def sign_in(self, upn, sam="CORP\\1234"):
        with mock.patch.object(ppm_auth.ppm_sspi, "translate_name", translate(upn)):
            return self.sso.finish_windows(sam, "10.0.0.5", "AA-PC1")[1]

    def test_an_unlisted_person_is_listed_on_the_page_and_in_the_config_once(self):
        self.assertEqual(self.sign_in("New.Person@example.com")["role"], "user")
        self.assertTrue(self.sso.roster.has("user", "CORP\\1234"))
        self.assertTrue(self.sso.roster.has("user", "new.person@example.com"))
        import json
        raw = json.load(open(self.cfg, encoding="utf-8"))
        self.assertEqual(raw["sso"]["roles"]["user"]["users"], ["new.person@example.com"])
        self.assertEqual(raw["keep"], 1)
        self.assertEqual(self.sign_in("New.Person@example.com")["role"], "user")
        self.assertEqual(json.load(open(self.cfg, encoding="utf-8"))["sso"]["roles"]["user"]["users"], ["new.person@example.com"])
        self.assertEqual(len(self.sso.roster.entries("user")), 1)
        self.assertEqual([e["event"] for e in self.sso.recent() if e["event"] == "role-added"], ["role-added"])

    def test_a_person_who_already_has_a_role_is_left_alone(self):
        self.assertEqual(self.sign_in("cm@example.com")["role"], "contracts")
        self.assertEqual(self.sso.roster.entries("user"), [])
        import json
        self.assertEqual(json.load(open(self.cfg, encoding="utf-8"))["sso"]["roles"]["user"], {})

    def test_a_config_file_that_cannot_be_written_never_stops_the_sign_in(self):
        self.sso.config_path = os.path.join(self.tmp.name, "missing-folder", "x.json")
        self.assertEqual(self.sign_in("Other.Person@example.com")["role"], "user")
        self.assertTrue(self.sso.roster.has("user", "other.person@example.com"))


class AddedPeopleCanSignIn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sso = make_sso(self.tmp.name, mode="windows", defaultRole=None, roles={"admin": {"users": [ADMIN["upn"]]}})

    def test_adding_a_person_saves_them_and_tells_the_admin_how_they_sign_in(self):
        r = self.sso.add_member(ADMIN, "contracts", PERSON, "10.0.0.1")
        self.assertEqual((r["added"], r["saved"]), (True, True))
        self.assertEqual(r["signInNames"], ["macahi.wade@example.com", "CORP\\4365"])
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "roles.json")))

    def test_a_windows_sign_in_by_account_name_works_even_when_windows_gives_no_address(self):
        self.sso.add_member(ADMIN, "contracts", PERSON)
        again = make_sso(self.tmp.name, mode="windows", defaultRole=None)  # after a restart, with no change to any config file
        with mock.patch.object(ppm_auth.ppm_sspi, "translate_name", translate("")):
            sid, user = again.finish_windows("CORP\\4365", "10.0.0.5", "AA-PC1")
        self.assertEqual((user["role"], user["name"]), ("contracts", "Macahi Wade"))
        self.assertTrue(sid)

    def test_a_windows_sign_in_by_address_works(self):
        self.sso.add_member(ADMIN, "user", {"upn": "macahi.wade@example.com", "mail": "", "name": "Macahi Wade"})
        with mock.patch.object(ppm_auth.ppm_sspi, "translate_name", translate("Macahi.Wade@example.com")):
            _, user = self.sso.finish_windows("CORP\\4365", "10.0.0.5")
        self.assertEqual(user["role"], "user")

    def test_someone_not_added_is_refused_and_the_pc_is_recorded(self):
        with mock.patch.object(ppm_auth.ppm_sspi, "translate_name", translate("nobody@example.com")):
            with self.assertRaises(ppm_auth.AuthError):
                self.sso.finish_windows("CORP\\9999", "10.0.0.6", "AA-PC9")
        row = self.sso.recent()[0]
        self.assertEqual((row["event"], row["pc"]), ("denied", "AA-PC9"))

    def test_the_removed_person_is_removed_by_any_of_their_names(self):
        self.sso.add_member(ADMIN, "user", PERSON)
        self.sso.remove_member(ADMIN, "user", "CORP\\4365")
        self.assertEqual(self.sso.role_for({}, "CORP\\4365"), (None, ""))

    def test_windows_names_come_from_the_on_premises_properties(self):
        self.assertEqual(ppm_roster.windows_names({"onPremisesUserPrincipalName": "Macahi.Wade@example.com", "onPremisesSamAccountName": "4365", "onPremisesDomainName": "CORP.example.com"}),
                         ["macahi.wade@example.com", "CORP\\4365"])
        self.assertEqual(ppm_roster.windows_names({}), [])


class SignInLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sso = make_sso(self.tmp.name, mode="windows", defaultRole=None, roles={"admin": {"users": [ADMIN["upn"]]}})
        self.sso.add_member(ADMIN, "contracts", PERSON)

    def sign_in(self, pc):
        with mock.patch.object(ppm_auth.ppm_sspi, "translate_name", translate("macahi.wade@example.com")):
            self.sso.finish_windows("CORP\\4365", "10.0.0.5", pc)

    def test_the_log_carries_the_persons_name_and_pc(self):
        self.sign_in("AA-PC1")
        row = next(r for r in self.sso.recent() if r["event"] == "signin")
        self.assertEqual((row["name"], row["pc"], row["upn"]), ("Macahi Wade", "AA-PC1", "macahi.wade@example.com"))

    def test_the_pcs_a_person_signed_in_from_are_listed_newest_first_and_survive_a_restart(self):
        self.sign_in("AA-PC1")
        self.sign_in("AA-PC2")
        self.sign_in("AA-PC2")
        again = make_sso(self.tmp.name, mode="windows", defaultRole=None)
        seen = again.workstations_for("macahi.wade@example.com")
        self.assertEqual({w["name"]: w["count"] for w in seen}, {"AA-PC1": 1, "AA-PC2": 2})

    def test_the_roster_shows_whether_an_added_person_has_signed_in(self):
        member = lambda: next(m for r in self.sso.roster_view()["roles"] for m in r["members"] if m["upn"] == "macahi.wade@example.com")  # noqa: E731
        self.assertEqual(member()["lastSignIn"], "")
        self.sign_in("AA-PC1")
        self.assertTrue(member()["lastSignIn"])

    def test_every_role_shows_the_last_sign_in_whichever_form_the_person_is_listed_by(self):
        sso = make_sso(self.tmp.name, mode="windows", defaultRole=None,
                       roles={"admin": {"users": [ADMIN["upn"]]}, "contracts": {"users": ["Macahi.Wade@example.com"]}, "user": {"users": ["CORP\\4365"]}})
        members = lambda: {m["upn"]: m["lastSignIn"] for r in sso.roster_view()["roles"] for m in r["members"]}  # noqa: E731
        self.assertEqual(members()["macahi.wade@example.com"], "")
        self.assertEqual(members()["CORP\\4365"], "")
        with mock.patch.object(ppm_auth.ppm_sspi, "translate_name", translate("macahi.wade@example.com")):
            sso.finish_windows("CORP\\4365", "10.0.0.5", "AA-PC1")
        self.assertTrue(members()["macahi.wade@example.com"])
        self.assertTrue(members()["CORP\\4365"])

    def test_workstation_names_are_not_shown_to_other_non_admins(self):
        p = {"upn": "macahi.wade@example.com", "devices": {"available": True}, "groups": None, "workbook": []}
        self.assertIn("devices", ppm_auth.redact_profile(p, "admin", "boss@example.com"))
        self.assertIn("devices", ppm_auth.redact_profile(p, "user", "Macahi.Wade@example.com"))
        self.assertNotIn("devices", ppm_auth.redact_profile(p, "contracts", "someone.else@example.com"))
        self.assertNotIn("devices", ppm_auth.redact_profile(p, "user"))


class Ctx:
    def tok(self, key):
        return "token"


def entra(owned=(), registered=(), managed=None):
    """A stand-in for paged(): the owned and registered devices, and Intune's list (None = the app may not read it)."""
    def fake(url, tok):
        if "/ownedDevices" in url:
            return iter(owned)
        if "/registeredDevices" in url:
            return iter(registered)
        if managed is None:
            raise ApiError(403, "Application is not authorized")
        return iter(managed)
    return fake


PC = {"id": "d1", "deviceId": "AAAA", "displayName": "AA-8H7WKM4", "operatingSystem": "Windows", "operatingSystemVersion": "10.0.22631", "trustType": "ServerAd", "approximateLastSignInDateTime": "2026-11-22T10:00:00Z"}
OLD = {"id": "d2", "deviceId": "BBBB", "displayName": "AA-OLD", "operatingSystem": "Windows", "trustType": "AzureAd", "approximateLastSignInDateTime": "2025-01-01T10:00:00Z"}
PHONE = {"id": "d3", "displayName": "moto g", "operatingSystem": "Android", "trustType": "Workplace", "approximateLastSignInDateTime": "2026-11-23T10:00:00Z"}


class Workstations(unittest.TestCase):
    def test_the_newest_desktop_is_the_primary_and_phones_come_last(self):
        with mock.patch.object(D, "paged", entra(owned=[PHONE, OLD, PC], registered=[PC])):
            out = D.collect(Ctx(), "uid")
        self.assertEqual([d["name"] for d in out["items"]], ["AA-8H7WKM4", "AA-OLD", "moto g"])
        self.assertEqual(out["primary"], "AA-8H7WKM4")
        self.assertEqual(out["items"][0]["via"], ["owner", "registered user"])
        self.assertEqual(out["items"][0]["trust"], "Hybrid joined (Active Directory and Entra)")
        self.assertFalse(out["items"][2]["workstation"])
        self.assertIn(D.INTUNE_NEEDS, out["notes"])

    def test_an_intune_assignment_wins_and_is_merged_with_the_entra_device(self):
        intune = [{"id": "i1", "deviceName": "AA-OLD", "azureADDeviceId": "bbbb", "model": "Latitude 7440", "manufacturer": "Dell"}]
        with mock.patch.object(D, "paged", entra(owned=[PC, OLD], managed=intune)):
            out = D.collect(Ctx(), "uid")
        self.assertEqual(out["primary"], "AA-OLD")
        self.assertEqual(len(out["items"]), 2)
        self.assertEqual(out["items"][0]["model"], "Dell Latitude 7440")
        self.assertEqual(out["notes"], [])

    def test_a_person_with_no_devices_and_an_unreadable_directory_are_told_apart(self):
        with mock.patch.object(D, "paged", entra()):
            out = D.collect(Ctx(), "uid")
        self.assertEqual((out["primary"], out["items"]), (None, []))

        def refuse(url, tok):
            raise ApiError(403, "Forbidden")
        with mock.patch.object(D, "paged", refuse):
            with self.assertRaises(ApiError):
                D.collect(Ctx(), "uid")


class InTheHub(unittest.TestCase):
    def test_a_profile_carries_workstations_and_a_failure_does_not_break_it(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        hub = Hub({}, tmp.name, demo=True)
        upn = next(iter(hub._directory().values()))["upn"]
        p = hub.person_profile(upn)
        self.assertTrue(p["devices"]["available"])
        self.assertTrue(p["devices"]["primary"].startswith("DEMO-PC-"))
        self.assertEqual(hub._devices(None)["available"], False)
        self.assertEqual(hub._windows_names("00000000-0000-0000-0000-000000000000"), [])


if __name__ == "__main__":
    unittest.main()
