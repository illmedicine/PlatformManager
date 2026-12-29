import os
import sys
import tempfile
import unittest
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_latest as L  # noqa: E402
import ppm_pulls  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

NOW = datetime(2026, 11, 20, 20, 0, 0)


def ev(t, op, obj="", result="Succeeded", **kw):
    return {"time": t, "op": op, "result": result, "object": obj, "ip": "", "kind": "", **kw}


def data():
    copilot_a = [ev("2026-11-20T19:40:00", "CopilotInteraction", "Word"), ev("2026-11-20T18:00:00", "CopilotInteraction", "Teams"), ev("2026-11-19T10:00:00", "CopilotInteraction", "Word", "Blocked", detail="Copilot flagged the prompt")]
    copilot_b = [ev("2026-11-20T19:55:00", "CopilotInteraction", "Teams")]
    return {
        "purview": {"audit": {"contentTypes": ["Audit.General"], "byOperation": [{"workload": "Copilot", "operation": "CopilotInteraction", "count": 40}, {"workload": "MicrosoftTeams", "operation": "MessageSent", "count": 90}],
                              "recent": [{"time": "2026-11-20T19:59:00Z", "workload": "MicrosoftTeams", "operation": "MessageSent", "user": "a@x.com", "object": "", "result": ""},
                                         {"time": "2026-11-20T19:55:00Z", "workload": "Copilot", "operation": "CopilotInteraction", "user": "b@x.com", "object": "", "result": ""}],
                              "perDayByWorkload": {"Copilot": [{"date": "2026-11-19", "count": 5}, {"date": "2026-11-20", "count": 12}], "MicrosoftTeams": [{"date": "2026-11-20", "count": 30}]}}},
        "_audit_users": {"a@x.com": {"Copilot": {"count": 3, "last": "2026-11-20T19:40:00Z"}, "MicrosoftTeams": {"count": 9, "last": "2026-11-20T19:59:00Z"}}, "b@x.com": {"Copilot": {"count": 1, "last": "2026-11-20T19:55:00Z"}}},
        "_audit_detail": {"a@x.com": {"copilot": {"recent": copilot_a}, "powerplatform": {"recent": [ev("2026-11-20T17:00:00", "Created flow", "Notify")]}}, "b@x.com": {"copilot": {"recent": copilot_b}}},
        "platform": {"flows": [{"id": "F1", "name": "Approvals", "envName": "Prod", "owner": "Pat", "state": "Suspended", "lastFailed": "2026-11-20T15:00:00Z", "lastError": "ConnectionNotConfigured", "failed28": 4},
                               {"id": "F2", "name": "Notify", "envName": "Prod", "owner": "Lee", "state": "Started", "failed28": 0}]},
        "dataverse": {"days": 7, "environments": [{"env": "e1", "envName": "Default", "runs": 100, "byStatus": {"Succeeded": 90, "Failed": 8, "Cancelled": 2}, "topFlows": [{"name": "Notify", "runs": 80, "failed": 1}]}],
                      "perDay": [{"date": "2026-11-19", "runs": 40, "failed": 3}, {"date": "2026-11-20", "runs": 60, "failed": 5}],
                      "recent": [{"time": "2026-11-20T19:58:00Z", "name": "Notify", "status": "Succeeded", "took": "2 s", "error": ""}]},
        "_flowruns": {"f2": {"lastRun": "2026-11-20T19:58:00Z", "lastFailed": None}}, "_flowhistory": {"f1": {"lastRun": "2026-11-20T15:00:00Z", "failed": 4}},
        "usage": {"days": 14, "uniqueUsers": 20, "perDay": [{"date": "2026-11-19", "Power Apps": 5, "Power Automate": 3}, {"date": "2026-11-20", "Power Apps": 7, "Power Automate": 2}]},
        "powerbi": {"activities": 50, "perDay": [{"date": "2026-11-19", "count": 20}, {"date": "2026-11-20", "count": 30}], "byActivity": [{"activity": "ViewReport", "count": 40}], "capacities": [{"name": "P1", "state": "Active"}, {"name": "P2", "state": "Suspended"}]},
        "_pbi_users": {"a@x.com": {"count": 5, "last": "2026-11-20T19:30:00Z"}},
        "_pbi_detail": {"a@x.com": {"powerbi": {"recent": [ev("2026-11-20T19:30:00", "ViewReport", "Claims dashboard"), ev("2026-11-20T10:00:00", "RefreshDataset", "Claims", "Failed", detail="Gateway offline")]}}},
    }


class AuditProducts(unittest.TestCase):
    def test_copilot_shows_the_newest_event_per_day_counts_and_what_went_wrong(self):
        p = L.build("copilot", data(), None, NOW)
        tiles = {t["label"]: t for t in p["tiles"]}
        self.assertEqual(tiles["Latest event"]["time"], "2026-11-20T19:55:00Z")
        self.assertEqual((tiles["Events today (UTC)"]["value"], "yesterday 5"), ("12", tiles["Events today (UTC)"]["note"]))
        self.assertEqual(tiles["People active"]["value"], "2")
        self.assertEqual((tiles["Failed or blocked"]["value"], tiles["Failed or blocked"]["tone"]), ("1", "warn"))
        tables = {t["title"]: t for t in p["tables"]}
        self.assertEqual(tables["Latest events"]["rows"][0][1:3], ["b@x.com", "CopilotInteraction"])  # newest across everyone first
        self.assertEqual({r[0]: r[1] for r in tables["Where Copilot was used (newest events)"]["rows"]}, {"Word": 2, "Teams": 2})
        self.assertEqual([r["date"] for r in p["perDay"]["rows"]], ["2026-11-19", "2026-11-20"])
        self.assertTrue(p["tables"] and not p["notes"][1:])

    def test_m365_lists_the_latest_event_of_every_app(self):
        p = L.build("m365", data(), None, NOW)
        apps = next(t for t in p["tables"] if t["title"] == "Latest event by app")
        self.assertEqual([r[0] for r in apps["rows"]], ["MicrosoftTeams", "Copilot"])
        self.assertEqual(p["perDay"]["rows"][-1]["events"], 42)  # Teams 30 + Copilot 12

    def test_without_per_day_counts_it_counts_the_newest_events_and_says_so(self):
        d = data()
        del d["purview"]["audit"]["perDayByWorkload"]
        p = L.build("copilot", d, None, NOW)
        self.assertIn("counted from the newest events only", next(t for t in p["tiles"] if t["label"] == "Events today (UTC)")["note"])
        self.assertTrue(any("after the next daily sync" in n for n in p["notes"]))

    def test_no_audit_data_says_why_instead_of_showing_zeros(self):
        p = L.build("sharepoint", {}, None, NOW)
        self.assertFalse(p["available"])
        self.assertIn("audit log", p["reason"])


class PowerPlatform(unittest.TestCase):
    def test_flow_runs_failures_and_the_latest_failure(self):
        p = L.build("powerplatform", data(), None, NOW)
        tiles = {t["label"]: t for t in p["tiles"]}
        self.assertEqual(tiles["Latest flow run"]["time"], "2026-11-20T19:58:00Z")
        self.assertEqual(tiles["Latest flow run"]["note"], "Notify")
        self.assertEqual((tiles["Flow runs, last 7 days"]["value"], tiles["Flow runs, last 7 days"]["note"][:13]), ("100", "90% succeeded"))
        self.assertEqual(tiles["Failed runs"]["value"], "8")
        self.assertEqual(tiles["Latest failure"]["time"], "2026-11-20T15:00:00Z")
        self.assertIn("ConnectionNotConfigured", tiles["Latest failure"]["note"])
        self.assertEqual(tiles["Suspended flows"]["value"], "1")
        self.assertEqual(tiles["Portal sign-ins, latest day"]["value"], "9")
        tables = {t["title"]: t for t in p["tables"]}
        self.assertEqual(tables["Latest failed flow runs"]["rows"][0][0], "Approvals")
        self.assertEqual(tables["Latest runs (Dataverse)"]["rows"][0][1], "Notify")
        self.assertEqual(p["perDay"]["series"], ["runs", "failed"])
        self.assertEqual(p["perDay"]["rows"][-1], {"date": "2026-11-20", "runs": 55, "failed": 5})

    def test_before_the_run_table_is_read_it_still_shows_what_the_history_knows(self):
        d = data()
        d["dataverse"] = {}
        p = L.build("powerplatform", d, None, NOW)
        tiles = {t["label"]: t for t in p["tiles"]}
        self.assertEqual(tiles["Flow runs"]["value"], "not read")
        self.assertEqual(tiles["Flows with failed runs"]["value"], "1")
        self.assertEqual(p["perDay"]["series"], ["signIns"])

    def test_nothing_collected_is_reported_not_faked(self):
        self.assertFalse(L.build("powerplatform", {}, None, NOW)["available"])


class PowerBiAndDynamics(unittest.TestCase):
    def test_power_bi_latest_events_and_failures(self):
        p = L.build("powerbi", data(), None, NOW)
        tiles = {t["label"]: t for t in p["tiles"]}
        self.assertEqual((tiles["Latest activity"]["time"], tiles["Events today (UTC)"]["value"]), ("2026-11-20T19:30:00Z", "30"))
        self.assertEqual((tiles["Failed or blocked"]["value"], tiles["Capacities"]["note"]), ("1", "1 not active"))
        self.assertEqual(next(t for t in p["tables"] if t["title"] == "Latest failed or blocked")["rows"][0][2], "RefreshDataset")

    def test_dynamics_uses_signins_and_names_the_window(self):
        idx = {"dynamics": {"users": {"a@x.com": {"last": "2026-11-20T19:00:00Z", "count": 4, "app": "Dynamics 365 Sales"}, "b@x.com": {"last": "2026-11-15T09:00:00Z", "count": 2, "app": ""}},
                            "from": "2026-10-21T00:00:00Z", "to": "2026-11-20T19:00:00Z", "events": 6, "source": "Microsoft Graph sign-in logs"}}
        p = L.build("dynamics", {}, idx, NOW)
        tiles = {t["label"]: t for t in p["tiles"]}
        self.assertEqual(tiles["Latest Dynamics activity"]["time"], "2026-11-20T19:00:00Z")
        self.assertEqual((tiles["People signed in, last 24 hours"]["value"], tiles["People signed in, last 24 hours"]["note"]), ("1", "2 in the last 7 days"))
        self.assertEqual(p["tables"][0]["rows"][0][0], "a@x.com")
        self.assertFalse(L.build("dynamics", {}, None, NOW)["available"])

    def test_an_unknown_product_is_refused(self):
        with self.assertRaises(ValueError):
            L.build("nope", {})


class Plumbing(unittest.TestCase):
    def test_a_product_pull_replaces_only_its_own_per_day_counts(self):
        d = data()
        res = {"workloads": ["Copilot"], "person": {}, "detail": {}, "days": 7, "listed": 1, "read": 1, "events": 3, "truncated": False, "failed": 0, "throttled": 0, "firstError": "", "source": "copilot",
               "byWorkload": [{"workload": "Copilot", "events": 3, "users": 1}], "byOperation": [], "recent": [], "perDayByWorkload": {"Copilot": [{"date": "2026-11-20", "count": 99}]}}
        ppm_pulls.apply(d, res, "2026-11-20T20:00:00Z")
        pdw = d["purview"]["audit"]["perDayByWorkload"]
        self.assertEqual((pdw["Copilot"], pdw["MicrosoftTeams"][0]["count"]), ([{"date": "2026-11-20", "count": 99}], 30))

    def test_hub_serves_the_panel_and_only_administrators_may_ask(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub({}, tmp, demo=True)
            hub.data.clear()
            hub.data.update(data())
            out = hub.latest("copilot")
            self.assertTrue(out["available"] and "asOf" in out)
            with self.assertRaises(ApiError) as e:
                hub.latest("nope")
            self.assertEqual(e.exception.status, 400)
        for role in ("user", "contracts"):
            self.assertIsNotNone(ppm_auth.authorize({"upn": "x@example.com", "role": role}, "GET", ["api", "latest"], {"product": ["copilot"]}))
        self.assertIsNone(ppm_auth.authorize({"upn": "boss@example.com", "role": "admin"}, "GET", ["api", "latest"]))


if __name__ == "__main__":
    unittest.main()
