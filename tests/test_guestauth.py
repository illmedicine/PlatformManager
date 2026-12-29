"""Guests made to sign in again by conditional access: the aggregation, the collector, the policy reader, and Triage answering it."""
import json
import os
import sys
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_collect as C  # noqa: E402
import ppm_guestauth as G  # noqa: E402
import ppm_http  # noqa: E402
import ppm_triage as T  # noqa: E402
from ppm_http import ApiError  # noqa: E402

NOW = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
WHY = "The refresh token has expired or is invalid due to sign-in frequency checks by conditional access."


def raw(uid, name, when, code=70043, app="Microsoft Teams", home="h1", home_name="Partner One"):
    return {"userId": uid, "userPrincipalName": name.lower().replace(" ", ".") + "@x#EXT#", "userDisplayName": name, "createdDateTime": when, "appDisplayName": app, "homeTenantId": home, "homeTenantName": home_name,
            "clientAppUsed": "Mobile Apps and Desktop clients", "isInteractive": code == 70044, "authenticationRequirement": "multiFactorAuthentication", "status": {"errorCode": code, "failureReason": WHY}}


def acc_of(events):
    a = G.Acc()
    for e in events:
        a.add(G.slim(e))
    return a


def day(d, h=9, m=0):
    return (NOW - timedelta(days=d)).replace(hour=h, minute=m).strftime("%Y-%m-%dT%H:%M:%SZ")


class AggregationTests(unittest.TestCase):
    def test_refusals_close_together_are_one_forced_sign_in_and_the_gap_is_measured(self):
        ev = [raw("1", "Ann Lee", day(d)) for d in (1, 2, 3)] + [raw("1", "Ann Lee", day(2, 9, 10)), raw("2", "Bo Chan", day(1), 70044, "SharePoint Online", "h2", "Partner Two")]
        out = G.finish(acc_of(ev), 7, "a", "b")
        ann = next(p for p in out["list"] if p["name"] == "Ann Lee")
        self.assertEqual((out["people"], out["events"], out["episodes"]), (2, 5, 4))  # the 9:10 refusal joins the 9:00 one
        self.assertEqual((ann["events"], ann["episodes"], ann["days"], ann["medianGapH"]), (4, 3, 3, 24.0))
        self.assertEqual(out["gap"]["medianH"], 24.0)
        self.assertEqual(out["gap"]["likelyIntervalH"], 24)
        self.assertEqual([c["code"] for c in out["byCode"]], [70043, 70044])
        self.assertEqual(out["list"][0]["name"], "Ann Lee")  # the most hit comes first
        self.assertEqual({h["name"] for h in out["byHome"]}, {"Partner One", "Partner Two"})

    def test_other_errors_and_events_without_a_time_are_ignored(self):
        a = acc_of([raw("1", "Ann Lee", day(1), 50158), raw("1", "Ann Lee", "")])
        self.assertEqual(a.n, 0)
        self.assertEqual(G.finish(a, 7, "a", "b")["people"], 0)

    def test_a_wide_spread_of_gaps_is_not_called_one_interval(self):
        self.assertEqual(G.nearest_interval(4.6, 4.2, 5.0), 4)
        self.assertIsNone(G.nearest_interval(4.6, 1.4, 22.1))
        wide = [raw("1", "Ann Lee", day(d, h)) for d, h in ((6, 1), (6, 3), (5, 20), (5, 22), (2, 1))]  # gaps of 2, 41, 2 and 51 hours
        out = G.finish(acc_of(wide), 7, "a", "b")
        self.assertIsNone(out["gap"]["likelyIntervalH"])

    def test_the_likely_interval_is_only_named_when_the_gap_is_close_to_one(self):
        self.assertEqual(G.nearest_interval(23.5), 24)
        self.assertEqual(G.nearest_interval(8.4), 8)
        self.assertIsNone(G.nearest_interval(17))
        self.assertIsNone(G.nearest_interval(None))

    def test_only_a_few_fields_are_kept(self):
        s = G.slim({**raw("1", "Ann Lee", day(1)), "ipAddress": "10.0.0.1", "location": {"city": "X"}, "deviceDetail": {"browser": "Edge"}})
        self.assertNotIn("ipAddress", json.dumps(s))
        self.assertNotIn("location", s)

    def test_the_demo_is_well_formed(self):
        d = G.demo(NOW)
        self.assertTrue(d["people"] and d["perDay"] and d["gap"]["medianH"])


class CollectorTests(unittest.TestCase):
    def ctx(self, **m):
        class A:
            tenant_id = "11111111-1111-1111-1111-111111111111"

            def token(self, s):
                return "t"
        return C.Ctx(A(), {"modules": {"guestauth": m}})

    def run_it(self, rows_for, **m):
        urls = []

        def fake_paged(url, tok, **kw):
            urls.append(url)
            return iter(rows_for(url))
        with mock.patch.object(C, "paged", fake_paged):
            return C.collect_guestauth(self.ctx(**m)), urls

    def test_it_reads_guests_only_with_both_codes_in_short_slices(self):
        out, urls = self.run_it(lambda url: [raw("1", "Ann Lee", day(1))] if "70043" in url else [], days=1, sliceHours=12)
        self.assertEqual(len(urls), 4)  # two slices, two codes
        urls = [urllib.parse.unquote_plus(u) for u in urls]
        self.assertTrue(all("beta/auditLogs/signIns" in u and "userType eq 'guest'" in u for u in urls))
        self.assertTrue(any("nonInteractiveUser" in u for u in urls) and any("interactiveUser" in u and "nonInteractive" not in u for u in urls))
        self.assertEqual(out["people"], 1)
        self.assertEqual(out["warnings"], [])

    def test_slices_that_fail_are_reported_and_all_failing_is_an_error(self):
        def some(url):
            if "70044" in url:
                raise ApiError(403, "HTTP 403")
            return [raw("1", "Ann Lee", day(1))]
        out, _ = self.run_it(some, days=1, sliceHours=24)
        self.assertEqual((out["people"], len(out["warnings"])), (1, 1))

        def none(url):
            raise ApiError(403, "HTTP 403")
        with self.assertRaises(ApiError):
            self.run_it(none, days=1, sliceHours=24)


POLICY = {"id": "p1", "displayName": "Guests: MFA and fresh sign-in", "state": "enabled", "modifiedDateTime": "2026-06-01T00:00:00Z",
          "conditions": {"users": {"includeUsers": ["GuestsOrExternalUsers"], "includeGuestsOrExternalUsers": {"guestOrExternalUserTypes": "b2bCollaborationGuest"}}, "applications": {"includeApplications": ["All"]}},
          "grantControls": {"builtInControls": ["mfa"]}, "sessionControls": {"signInFrequency": {"isEnabled": True, "type": "hours", "value": 8, "frequencyInterval": "timeBased", "authenticationType": "primaryAndSecondaryAuthentication"}}}


class PolicyTests(unittest.TestCase):
    def test_a_policy_is_cut_to_what_matters_for_guests(self):
        p = T.normalise_policy(POLICY)
        self.assertEqual((p["name"], p["guests"], p["signInFrequency"], p["apps"], p["grant"]), ("Guests: MFA and fresh sign-in", True, "every 8 hours", "All applications", ["mfa"]))
        every = T.normalise_policy({**POLICY, "sessionControls": {"signInFrequency": {"isEnabled": True, "frequencyInterval": "everyTime"}}})
        self.assertEqual(every["signInFrequency"], "every time")
        none = T.normalise_policy({"displayName": "Members only", "state": "enabled", "conditions": {"users": {"includeUsers": ["abc"]}}})
        self.assertEqual((none["guests"], none["signInFrequency"]), (False, ""))

    def test_a_refusal_is_reported_as_not_checked_never_as_no_policy(self):
        def deny(url, tok):
            raise ApiError(403, "AccessDenied")
        got = T.read_policies("t", deny)
        self.assertIsNone(got["policies"])
        self.assertEqual(got["read"]["state"], "forbidden")
        ok = T.read_policies("t", lambda url, tok: {"value": [POLICY]})
        self.assertEqual(len(ok["policies"]), 1)


def ga():
    ev = []
    for d in range(1, 8):
        for u, name in (("1", "Ann Lee"), ("2", "Bo Chan"), ("3", "Cy Dunn")):
            ev.append(raw(u, name, day(d)))
    return G.finish(acc_of(ev), 7, "a", "b")


HEALTH = {"issues": [], "read": {"name": "Microsoft service health", "state": "ok"}}
ASK = "Show me all error logs related to guest accounts conditional access policy reauthentication. How many guests, how often and who?"


class TriageTests(unittest.TestCase):
    def diag(self, text=ASK, policies=None, data=None):
        return T.system_diagnose(T.parse(text), data if data is not None else {"guestauth": ga()}, {}, HEALTH, NOW, False, policies)

    def test_the_request_is_understood_without_naming_anyone(self):
        p = T.parse(ASK)
        self.assertEqual((p["names"], p["emails"]), ([], []))
        self.assertTrue({"guest", "ca", "reauth"} <= set(p["symptoms"]))
        self.assertTrue(T.wants_guest_auth(p))
        self.assertFalse(T.wants_guest_auth(T.parse("The Invoice Approval flow keeps failing")))

    def test_it_answers_with_counts_the_gap_and_who(self):
        d = self.diag()
        top = d["hypotheses"][0]
        self.assertEqual((top["id"], top["verdict"]), ("guest-reauth", "confirmed"))
        why = " ".join(top["why"])
        self.assertIn("3 guest(s)", why)
        self.assertIn("24-hour sign-in frequency", why)
        self.assertTrue(any("Ann Lee" in e for e in top["evidence"]))
        self.assertEqual((d["population"]["people"], len(d["population"]["list"])), (3, 3))
        self.assertIn("The conditional access policies themselves", [n["what"] for n in d["notChecked"]])  # unreadable policies are said, not guessed

    def test_a_readable_policy_is_shown_as_the_current_setting(self):
        d = self.diag(policies={"policies": [T.normalise_policy(POLICY)], "read": {"name": "Conditional access policies (full)", "state": "ok"}})
        pol = next(h for h in d["hypotheses"] if h["id"] == "ca-policy")
        self.assertEqual(pol["verdict"], "confirmed")
        self.assertIn("every 8 hours", pol["why"][0])
        self.assertNotIn("The conditional access policies themselves", [n["what"] for n in d["notChecked"]])
        self.assertEqual(d["policies"][0]["name"], "Guests: MFA and fresh sign-in")

    def test_without_collected_evidence_it_says_so(self):
        d = self.diag(data={})
        self.assertIn("Guest sign-in frequency evidence", [n["what"] for n in d["notChecked"]])
        self.assertIsNone(d["population"])

    def test_the_model_never_sees_who_is_affected(self):
        res = T.run("t", ASK, None, lambda tok, p: [], system_fn=lambda parsed, person: T.system_diagnose(parsed, {"guestauth": ga()}, {}, HEALTH, NOW, person))
        blob = json.dumps(T.redacted(res))
        for name in ("Ann Lee", "Bo Chan", "ann.lee"):
            self.assertNotIn(name, blob)
        self.assertIn("guestSignInFrequency", blob)


def user(i, name, typ="Guest"):
    return {"id": i, "displayName": name, "userPrincipalName": name.lower().replace(" ", ".") + "@x.com", "mail": "", "userType": typ, "companyName": ""}


class PeopleTests(unittest.TestCase):
    def test_initials_and_several_names_are_read(self):
        p = T.parse("Brandon Shultz and David A. were complaining about guest sign-in prompts")
        self.assertEqual(p["names"], ["Brandon Shultz", "David A"])

    def test_each_name_is_resolved_on_its_own_and_an_unclear_one_never_blocks(self):
        users = [user("1", "Brandon Schultz"), user("2", "David Anderson"), user("3", "David Alvarez"), user("4", "David Baker")]

        def fetch(url, tok, headers=None):
            return {"value": users}
        parsed = T.parse("Brandon Shultz and David A. were complaining about guest sign-in prompts")
        cands = T.find_people("t", parsed, fetch)
        chosen, unclear = T.resolve(cands)
        self.assertEqual([c["displayName"] for c in chosen], ["Brandon Schultz"])
        self.assertEqual({c["displayName"] for g in unclear for c in g}, {"David Anderson", "David Alvarez"})  # two Davids with an A: left to the administrator
        out = T.run("t", "Brandon Shultz and David A. were complaining about guest sign-in prompts", None, lambda tok, p: cands,
                    gather_fn=lambda tok, uid: {"profile": {"id": uid, "name": "n", "upn": "u", "mail": "", "type": "Guest", "enabled": True, "inviteState": "Accepted", "inviteChanged": "", "created": "", "company": "", "licences": 0, "homeIssuer": "", "lastSignIn": "", "lastSuccess": ""},
                                                "groups": {"count": 0, "teams": [], "names": []}, "events": [], "days": 30, "reads": []},
                    system_fn=lambda parsed, person: {"hypotheses": [], "notChecked": [], "ask": [], "reads": [], "summary": {}, "targets": []})
        self.assertEqual(out["state"], "done")
        self.assertEqual(len(out["candidates"]), 2)
        self.assertEqual(out["person"]["id"], "1")


if __name__ == "__main__":
    unittest.main()
