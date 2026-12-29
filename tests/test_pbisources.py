import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_auth  # noqa: E402
import ppm_collect as C  # noqa: E402
import ppm_demo  # noqa: E402
import ppm_http  # noqa: E402
import ppm_pbisources as PS  # noqa: E402
from ppm_hub import Hub  # noqa: E402


class FakeAuth:
    tenant_id = "11111111-1111-1111-1111-111111111111"

    def token(self, scope):
        return "t"


def src(t, cd, gw=None):
    return {"datasourceType": t, "connectionDetails": cd, "gatewayId": gw}


class NormalizeTests(unittest.TestCase):
    def test_sql_db2_and_files_are_located(self):
        a = PS.normalize(src("Sql", {"server": "a70tpisympss004.CORP.example.com", "database": "claims"}, "g1"))
        self.assertEqual((a["location"], a["gateway"], a["label"]), ("On-premises", True, "SQL Server / Azure SQL"))
        self.assertEqual(PS.normalize(src("Sql", {"server": "sql-x.database.windows.net", "database": "gl"}))["location"], "Azure / cloud")
        self.assertEqual(PS.normalize(src("Sql", {"server": "a70tpcommppt004.CORP.example.com\\pcommppt004db2, 1435", "database": ""}))["location"], "On-premises")
        d = PS.normalize(src("DB2", {"server": "db2host:50000", "database": "CLAIMS"}))
        self.assertEqual((d["label"], d["location"]), ("DB2", "On-premises"))
        self.assertEqual(PS.normalize(src("File", {"path": "\\\\CORP.example.com\\r1\\fs\\x"}))["location"], "On-premises")
        self.assertEqual(PS.normalize(src("SharePointList", {"url": "https://contoso.sharepoint.com/sites/eqe/?x=1"}))["location"], "Microsoft 365 / Dynamics")
        self.assertEqual(PS.normalize(src("Extension", {"kind": "x", "path": "PowerPlatformDataflows"}))["location"], "Power Platform")

    def test_an_odbc_connection_string_keeps_only_dsn_driver_server_and_database(self):
        a = PS.normalize(src("ODBC", {"connectionString": "DSN=MAINFRAME;Driver={IBM DB2 ODBC DRIVER};UID=svc;PWD=hunter2;Database=PROD"}))
        text = json.dumps(a)
        self.assertNotIn("hunter2", text)
        self.assertNotIn("svc", text)
        self.assertEqual((a["label"], a["server"], a["database"]), ("DB2 (ODBC)", "MAINFRAME", "PROD"))

    def test_a_web_address_loses_its_query_string(self):
        a = PS.normalize(src("Web", {"url": "https://api.example.com/v1/data?key=abc&token=zzz"}))
        self.assertEqual(a["server"], "https://api.example.com/v1/data")
        self.assertNotIn("abc", json.dumps(a))

    def test_a_record_that_names_nothing_is_dropped(self):
        self.assertIsNone(PS.normalize(src("Sql", {})))
        self.assertIsNone(PS.normalize({"connectionDetails": {"server": "x"}}))

    def test_the_throttle_wait_is_read_from_the_message(self):
        self.assertEqual(PS.retry_seconds("HTTP 429: ... Retry in 3341 seconds."), 3341)
        self.assertIsNone(PS.retry_seconds("HTTP 500"))


class BuildTests(unittest.TestCase):
    def view(self):
        a = PS.normalize(src("Sql", {"server": "srv.CORP.example.com", "database": "d1"}))
        b = PS.normalize(src("DB2", {"server": "db2host", "database": "c"}))
        sources = {a["key"]: a, b["key"]: b}
        done = {"1": {"ts": 1, "w": "w1", "k": [a["key"], b["key"]], "e": ""}, "2": {"ts": 1, "w": "w2", "k": [a["key"]], "e": ""}, "3": {"ts": 1, "w": "w2", "k": [], "e": "HTTP 404"}}
        datasets = [{"id": "1", "w": "w1"}, {"id": "2", "w": "w2"}, {"id": "3", "w": "w2"}, {"id": "4", "w": "w2"}]
        return PS.build(sources, done, datasets, {"w1": {"name": "A", "capacity": "P1"}, "w2": {"name": "B", "capacity": ""}}, "now"), a, b

    def test_sources_count_the_models_and_workspaces_that_use_them(self):
        v, a, _ = self.view()
        row = next(r for r in v["sources"] if r["key"] == a["key"])
        self.assertEqual((row["datasets"], row["workspaces"], row["capacities"]), (2, 2, ["P1", "Shared (Pro)"]))
        self.assertEqual(v["progress"], {"datasets": 4, "read": 3, "errors": 1, "throttledUntil": None})

    def test_sizes_are_never_inferred_and_on_prem_unsized_are_counted(self):
        v, a, _ = self.view()
        j = PS.join_sizes(v, {})
        self.assertEqual((j["totals"]["sized"], j["totals"]["unsized"], j["totals"]["onPremUnsized"]), (0, 2, 2))
        self.assertTrue(all(r["sizeGb"] is None for r in j["sources"]))
        j = PS.join_sizes(v, {a["key"]: {"gb": 12.5, "note": "DBA", "by": "x", "at": "t"}})
        self.assertEqual((j["totals"]["sized"], j["totals"]["knownGb"], j["totals"]["onPremUnsized"]), (1, 12.5, 1))

    def test_pick_next_reads_never_read_first_and_dedicated_before_shared(self):
        ds = [{"id": "s", "shared": True}, {"id": "d", "shared": False}, {"id": "old"}, {"id": "new"}]
        done = {"old": {"ts": 0}, "new": {"ts": time.time()}}
        self.assertEqual([d["id"] for d in PS.pick_next(ds, done, 10, time.time())], ["d", "s", "old"])
        self.assertEqual(len(PS.pick_next(ds, done, 1, time.time())), 1)

    def test_a_read_carries_on_only_when_datasets_are_left_and_the_wait_is_over(self):
        now = time.time()
        past, future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3600))
        mk = lambda read, until: {"progress": {"datasets": 10, "read": read, "throttledUntil": until}}  # noqa: E731
        self.assertTrue(PS.unfinished(mk(5, None), now))
        self.assertTrue(PS.unfinished(mk(5, past), now))
        self.assertFalse(PS.unfinished(mk(5, future), now))
        self.assertFalse(PS.unfinished(mk(10, None), now))
        self.assertFalse(PS.unfinished(None, now))

    def test_imported_sizes_match_by_server_and_database(self):
        a = PS.normalize(src("Sql", {"server": "Srv1", "database": "D1"}))
        b = PS.normalize(src("Sql", {"server": "Srv1", "database": "D2"}))
        found, missed = PS.parse_sizes([{"server": "srv1", "database": "d1", "gb": "1,200"}, {"server": "srv1", "database": "", "gb": "5"}, {"server": "nobody", "gb": "1"}, {"server": "srv1", "database": "d2", "gb": "x"}], [a, b])
        self.assertEqual(found[a["key"]], 5.0)  # the later server-only row sets both databases
        self.assertEqual(found[b["key"]], 5.0)
        self.assertEqual(len(missed), 2)


class CollectorTests(unittest.TestCase):
    def run_collect(self, datasources, prev=None, limit=240):
        calls = []

        def fake_get(url, tok, **kw):
            if "/groups?" in url:
                return {"value": [{"id": "W1", "name": "A", "isOnDedicatedCapacity": True, "capacityId": "C1"}, {"id": "W2", "name": "B", "isOnDedicatedCapacity": False}]}
            if "/datasets?" in url:
                return {"value": [{"id": "d1", "workspaceId": "w1"}, {"id": "d2", "workspaceId": "w2"}, {"id": "d3", "workspaceId": "personal"}]}
            calls.append(url)
            return datasources(url)
        c = C.Ctx(FakeAuth(), {"modules": {"pbisources": {"maxCalls": limit}}}, {"pbisources": prev} if prev else {})
        with mock.patch.object(C, "paged", lambda url, tok, **kw: iter([{"id": "c1", "displayName": "Premium"}])), mock.patch.object(C, "get_json", fake_get):
            return C.collect_pbisources(c), calls

    def test_only_shared_workspace_datasets_are_read_and_sources_are_normalised(self):
        out, calls = self.run_collect(lambda url: {"value": [src("Sql", {"server": "s.CORP.example.com", "database": "d"})]})
        self.assertEqual(len(calls), 2)
        self.assertEqual((out["counts"], out["sources"][0]["datasets"], out["sources"][0]["capacities"]), ({"sources": 1, "datasetsRead": 2, "datasets": 2}, 2, ["Premium", "Shared (Pro)"]))

    def test_a_429_stops_the_run_and_the_next_run_carries_on(self):
        def first(url):
            if "d2" in url:
                raise ppm_http.ApiError(429, "HTTP 429: ... Retry in 3341 seconds.")
            return {"value": [src("DB2", {"server": "h", "database": "d"})]}
        out, _ = self.run_collect(first)
        self.assertEqual((out["progress"]["read"], bool(out["progress"]["throttledUntil"]), len(out["warnings"])), (1, True, 1))
        out2, calls = self.run_collect(lambda url: {"value": [src("Sql", {"server": "x", "database": "y"})]}, prev=out)
        self.assertEqual(len(calls), 1)
        self.assertEqual((out2["progress"]["read"], len(out2["sources"])), (2, 2))

    def test_a_dataset_that_cannot_be_read_is_counted_not_fatal(self):
        def fail(url):
            raise ppm_http.ApiError(404, "HTTP 404")
        out, _ = self.run_collect(fail)
        self.assertEqual((out["progress"]["errors"], out["sources"]), (2, []))


class HubAndRouteTests(unittest.TestCase):
    def hub(self):
        h = Hub({}, tempfile.mkdtemp(), demo=True)
        h._sizes_path = lambda: None
        return h

    def test_only_administrators_may_use_the_sources_routes(self):
        for role in ("user", "contracts"):
            self.assertIsNotNone(ppm_auth.authorize({"role": role, "upn": "a@example.com"}, "GET", ["api", "fabric", "sources"]), role)
            self.assertIsNotNone(ppm_auth.authorize({"role": role, "upn": "a@example.com"}, "POST", ["api", "fabric", "sources", "size"], body={}), role)
        self.assertIsNone(ppm_auth.authorize({"role": "admin"}, "GET", ["api", "fabric", "sources"]))

    def test_the_demo_view_has_sources_and_a_capacity_check(self):
        v = self.hub().pbi_sources()
        self.assertGreater(v["totals"]["sources"], 0)
        self.assertTrue(v["capacityCheck"])
        self.assertNotIn("hunter", json.dumps(v))
        self.assertNotIn("PWD", json.dumps(v))

    def test_a_size_can_be_set_changed_cleared_and_only_for_a_known_source(self):
        h = self.hub()
        key = h.pbi_sources()["sources"][0]["key"]
        h.set_source_sizes({"key": key, "gb": "250", "note": "DBA"}, "me@x.com")
        row = next(r for r in h.pbi_sources()["sources"] if r["key"] == key)
        self.assertEqual((row["sizeGb"], row["sizeBy"]), (250.0, "me@x.com"))
        h.set_source_sizes({"key": key, "gb": None}, "me@x.com")
        self.assertIsNone(next(r for r in h.pbi_sources()["sources"] if r["key"] == key)["sizeGb"])
        for bad in ({"key": "nope", "gb": 1}, {"key": key, "gb": "abc"}, {"key": key, "gb": -5}):
            with self.assertRaises(ppm_http.ApiError):
                h.set_source_sizes(bad, "me")

    def test_imported_rows_are_matched_and_the_rest_reported(self):
        h = self.hub()
        s = h.pbi_sources()["sources"][0]
        out = h.set_source_sizes({"rows": [{"server": s["server"], "database": s["database"], "gb": "10"}, {"server": "unknown-host", "gb": "5"}]}, "me")
        self.assertEqual((out["saved"] >= 1, out["unmatchedCount"]), (True, 1))

    def test_the_demo_generator_includes_the_module(self):
        self.assertIn("pbisources", ppm_demo.generate())


if __name__ == "__main__":
    unittest.main()
