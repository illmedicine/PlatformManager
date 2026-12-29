import os
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_collect as C  # noqa: E402
import ppm_demo  # noqa: E402
import ppm_gateways as PG  # noqa: E402
from ppm_http import ApiError  # noqa: E402

NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)


def asg(pid, typ, role):
    return {"id": pid, "principal": {"id": pid, "type": typ}, "role": role}


def conn(cid, name="c", gw="g1", t="SQL", path="srv;db", used="2026-12-01T00:00:00Z", bound="2026-12-01T00:00:00Z", kind="OnPremisesGateway"):
    return PG.normalize_connection({"id": cid, "displayName": name, "gatewayId": gw, "connectivityType": kind, "connectionDetails": {"type": t, "path": path},
                                    "credentialDetails": {"credentialType": "Windows"}, "connectionRecency": {"createdDateTime": "2025-01-01T00:00:00Z", "lastBoundDateTime": bound, "lastCredentialUsedDateTime": used}})


GW = PG.normalize_gateway({"id": "G1", "displayName": "Prod", "type": "OnPremises", "version": "3000.1", "numberOfMemberGateways": 1})
NAMES = {"u1": {"name": "Ann", "upn": "ann@x.com", "enabled": True}, "u2": {"name": "Bob", "upn": "bob@x.com", "enabled": False}, "grp": {"name": "Team", "upn": "", "enabled": True}}


def build(gw_rows, conns, conn_rows, **kw):
    return PG.build([GW], {"g1": PG.normalize_assignments(gw_rows)}, conns, {k: PG.normalize_assignments(v) if v is not None else None for k, v in conn_rows.items()}, NAMES, "2026-12-17T00:00:00Z", now=NOW, **kw)


class NormalizeTests(unittest.TestCase):
    def test_paths_lose_secrets_and_web_addresses_lose_their_query(self):
        self.assertEqual(PG.clean_path("https://user:pw@x.sharepoint.com/sites/a?sig=abc#f"), "https://x.sharepoint.com/sites/a")
        self.assertEqual(PG.clean_path("srv;db;Password=hunter2;uid=a"), "srv;db;Password=***;uid=a")
        self.assertEqual(PG.clean_path(None), "")

    def test_ids_are_lowercased_and_empty_ones_dropped(self):
        self.assertEqual(GW["id"], "g1")
        self.assertIsNone(PG.normalize_gateway({}))
        self.assertIsNone(PG.normalize_connection({"displayName": "x"}))
        self.assertEqual(PG.normalize_assignments([{"principal": {"id": "ABC", "type": "Group"}, "role": "Admin"}, {"role": "User"}]), [{"id": "abc", "type": "Group", "role": "Admin", "display": "", "upn": ""}])


class BuildTests(unittest.TestCase):
    def test_a_gateway_is_counted_against_its_limit_and_banded(self):
        rows = [asg("grp", "Group", "Admin")] + [asg(f"x{i}", "User", "ConnectionCreator") for i in range(84)]
        v = build(rows, [], {})
        g = v["gateways"][0]
        self.assertEqual((g["principals"], g["limit"], g["free"], g["pct"], g["band"]), (85, 100, 15, 85, "warn"))
        self.assertEqual((g["people"], g["groups"], g["roles"]["Admin"], g["roles"]["ConnectionCreator"]), (84, 1, 1, 84))
        self.assertTrue(any("85 of 100" in f["text"] for f in v["findings"]))
        self.assertEqual(build(rows + [asg(f"y{i}", "User", "ConnectionCreator") for i in range(6)], [], {})["gateways"][0]["band"], "risk")
        self.assertEqual(build(rows[:10], [], {})["gateways"][0]["band"], "ok")

    def test_the_limit_can_be_changed(self):
        self.assertEqual(build([asg("grp", "Group", "Admin")], [], {}, limit=4)["gateways"][0]["pct"], 25)

    def test_a_gateway_whose_roles_were_not_read_says_so(self):
        v = PG.build([GW], {"g1": None}, [], {}, NAMES, "t", now=NOW)
        g = v["gateways"][0]
        self.assertEqual((g["assignmentsRead"], g["principals"], g["pct"], g["band"]), (False, None, None, "info"))

    def test_flags_for_use_and_age(self):
        cs = [conn("c1", used=None), conn("c2", used="2026-01-01T00:00:00Z"), conn("c3", used="2026-08-01T00:00:00Z"), conn("c4", used="2026-12-10T00:00:00Z", bound=None)]
        v = build([], cs, {c["id"]: [asg("u1", "User", "Owner"), asg("grp", "Group", "User")] for c in cs})
        by = {c["id"]: c["flags"] for c in v["connections"]}
        self.assertIn("never-used", by["c1"])
        self.assertIn("idle-180", by["c2"])
        self.assertIn("idle-90", by["c3"])
        self.assertNotIn("idle-90", by["c4"])
        self.assertIn("not-bound", by["c4"])

    def test_ownership_flags(self):
        cs = [conn("a", path="p1"), conn("b", path="p2"), conn("c", path="p3"), conn("d", path="p4")]
        v = build([], cs, {"a": [asg("u1", "User", "Owner")], "b": [asg("u1", "User", "Owner"), asg("grp", "Group", "User")],
                           "c": [asg("u2", "User", "Owner")], "d": [asg("u1", "User", "Owner"), asg("t", "EntireTenant", "User")]})
        by = {c["id"]: set(c["flags"]) for c in v["connections"]}
        self.assertTrue({"sole-owner", "no-group"} <= by["a"])
        self.assertFalse({"sole-owner", "no-group"} & by["b"])
        self.assertIn("owner-gone", by["c"])
        self.assertIn("everyone", by["d"])
        self.assertEqual(v["totals"]["ownerGone"], 1)

    def test_a_user_who_no_longer_exists_counts_as_gone_and_is_named_as_such(self):
        v = build([], [conn("a")], {"a": [asg("ghost", "User", "Owner")]})
        c = v["connections"][0]
        self.assertIn("owner-gone", c["flags"])
        self.assertEqual(c["owners"][0]["name"], "Removed or unreadable")

    def test_duplicates_are_found_per_gateway_ignoring_case_and_spaces(self):
        cs = [conn("a", path="Srv, 1433;DB"), conn("b", path="srv,1433;db"), conn("c", path="srv,1433;db", gw="g2"), conn("d", path="other;db")]
        v = build([], cs, {})
        by = {c["id"]: c["flags"] for c in v["connections"]}
        self.assertIn("duplicate", by["a"])
        self.assertIn("duplicate", by["b"])
        self.assertNotIn("duplicate", by["c"])
        self.assertNotIn("duplicate", by["d"])
        self.assertEqual((v["totals"]["duplicateConnections"], v["totals"]["duplicateSets"]), (2, 1))

    def test_a_connection_whose_access_was_not_read_is_never_called_clean_or_flagged_on_ownership(self):
        v = build([], [conn("a")], {"a": None})
        c = v["connections"][0]
        self.assertIn("unread", c["flags"])
        self.assertFalse({"sole-owner", "no-group", "owner-gone"} & set(c["flags"]))
        self.assertFalse(c["assignmentsRead"])

    def test_most_worrying_connections_come_first(self):
        cs = [conn("ok", path="a"), conn("bad", path="b")]
        v = build([], cs, {"ok": [asg("u1", "User", "Owner"), asg("grp", "Group", "User")], "bad": [asg("u2", "User", "Owner")]})
        self.assertEqual(v["connections"][0]["id"], "bad")

    def test_personal_gateway_connections_are_marked(self):
        v = build([], [conn("a", kind="OnPremisesGatewayPersonal")], {"a": []})
        self.assertIn("personal", v["connections"][0]["flags"])

    def test_principal_ids_cover_users_groups_and_apps_only(self):
        a = PG.normalize_assignments([asg("u1", "User", "Admin"), asg("t", "EntireTenant", "User"), asg("s", "ServicePrincipal", "User")])
        self.assertEqual(PG.principal_ids({"g": a}, {"c": None}), ["s", "u1"])


class FakeAuth:
    tenant_id = "11111111-1111-1111-1111-111111111111"

    def token(self, scope):
        return "t"


UID = "22222222-2222-2222-2222-222222222222"


class CollectorTests(unittest.TestCase):
    def run_collect(self, get, mod=None):
        ctx = C.Ctx(FakeAuth(), {"modules": {"pbigateways": mod or {}}}, {"_directory": {UID: {"name": "Ann", "upn": "ann@x.com", "enabled": True}}})
        with mock.patch.object(C, "get_json", side_effect=get), mock.patch.object(C.ppm_http, "SLEEP", lambda s: None), mock.patch.object(C, "post_json", return_value={"value": []}):
            return C.collect_pbigateways(ctx)

    def test_reads_gateways_then_connections_then_each_role_list(self):
        seen = []

        def get(url, tok=None, **kw):
            seen.append(url.split("/v1/")[1])
            if url.endswith("/v1/gateways"):
                return {"value": [{"id": "g1", "displayName": "Prod", "type": "OnPremises"}]}
            if url.endswith("/v1/connections"):
                return {"value": [{"id": "c1", "displayName": "x", "gatewayId": "g1", "connectionDetails": {"type": "SQL", "path": "s;d"}}]}
            return {"value": [{"id": UID, "principal": {"id": UID, "type": "User"}, "role": "Admin" if "gateways" in url else "Owner"}]}
        out = self.run_collect(get)
        self.assertEqual(seen, ["gateways", "connections", "gateways/g1/roleAssignments", "connections/c1/roleAssignments"])
        self.assertEqual(out["counts"], {"gateways": 1, "principals": 1, "connections": 1})
        self.assertEqual(out["connections"][0]["owners"][0]["name"], "Ann")

    def test_continuation_links_are_followed(self):
        def get(url, tok=None, **kw):
            if url.endswith("/v1/gateways"):
                return {"value": [{"id": "g1", "displayName": "Prod"}], "continuationToken": "t", "continuationUri": "https://api.fabric.microsoft.com/v1/gateways?continuationToken=t"}
            if "continuationToken=t" in url and "/v1/gateways" in url:
                return {"value": [{"id": "g2", "displayName": "Qual"}]}
            return {"value": []}
        self.assertEqual([g["id"] for g in self.run_collect(get)["gateways"]], ["g1", "g2"])

    def test_no_role_on_any_gateway_is_said_plainly(self):
        out = self.run_collect(lambda url, tok=None, **kw: {"value": []})
        self.assertEqual(out["counts"]["gateways"], 0)
        self.assertTrue(any("holds no role on any gateway" in w for w in out["warnings"]))

    def test_a_refused_role_list_is_not_read_never_empty(self):
        def get(url, tok=None, **kw):
            if url.endswith("/v1/gateways"):
                return {"value": [{"id": "g1", "displayName": "Prod"}]}
            if url.endswith("/v1/connections"):
                return {"value": [{"id": "c1", "displayName": "x", "gatewayId": "g1"}]}
            raise ApiError(403, "forbidden")
        out = self.run_collect(get)
        self.assertFalse(out["gateways"][0]["assignmentsRead"])
        self.assertFalse(out["connections"][0]["assignmentsRead"])
        self.assertTrue(any("not read" in w for w in out["warnings"]))


class DemoTests(unittest.TestCase):
    def test_demo_data_has_a_gateway_near_its_limit_and_connections_with_findings(self):
        d = ppm_demo._demo_gateways()
        self.assertEqual(len(d["gateways"]), 2)
        self.assertEqual(d["gateways"][0]["band"], "warn")
        self.assertGreater(d["totals"]["neverUsed"], 0)
        self.assertGreater(d["totals"]["duplicateConnections"], 0)
        self.assertEqual(d["counts"]["connections"], 40)


if __name__ == "__main__":
    unittest.main()
