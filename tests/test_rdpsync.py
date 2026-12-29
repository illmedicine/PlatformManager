import os
import subprocess
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import ppm_rdpsync  # noqa: E402


class RdpSyncTests(unittest.TestCase):
    def test_a_started_task_is_reported_and_the_right_task_is_named(self):
        seen = []
        out = ppm_rdpsync.request_sync(lambda cmd, **kw: seen.append(cmd) or SimpleNamespace(returncode=0, stdout="", stderr=""), windows=True)
        self.assertEqual(out, "started")
        self.assertEqual(seen[0][-1], "Platform Manager Access Sync")

    def test_a_missing_or_forbidden_task_is_reported_not_raised(self):
        self.assertEqual(ppm_rdpsync.request_sync(lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="ERROR: access is denied"), windows=True), "not-set-up")

        def boom(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 10)
        self.assertEqual(ppm_rdpsync.request_sync(boom, windows=True), "not-set-up")

    def test_nothing_runs_off_windows(self):
        def never(cmd, **kw):
            raise AssertionError("must not run")
        self.assertEqual(ppm_rdpsync.request_sync(never, windows=False), "unavailable")


if __name__ == "__main__":
    unittest.main()
