"""The standalone HTML snapshots: the scripts they bundle must all exist, must not drag in the live application's shell, and the page list must be shared."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS = os.path.join(ROOT, "assets", "js")
SPEC = re.compile(r"""(\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)(["'])(\.{1,2}/[^"'\n]+)\2""")  # the same pattern export.js uses


def closure(entry):
    seen, todo = {}, [entry]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        with open(os.path.join(JS, name), encoding="utf-8") as f:
            seen[name] = f.read()
        base = os.path.dirname(name)
        for m in SPEC.finditer(seen[name]):
            todo.append(os.path.normpath(os.path.join(base, m.group(3))).replace("\\", "/"))
    return seen


class StaticExportTests(unittest.TestCase):
    def test_every_script_a_snapshot_bundles_exists_and_none_is_the_live_shell(self):
        src = closure("staticmain.js")
        self.assertIn("pages/fabrictopology.js", src)
        for shell in ("main.js", "boot.js", "export.js", "publichome.js", "boot-check.js", "theme-init.js"):
            self.assertNotIn(shell, src, shell)

    def test_the_application_and_the_snapshots_share_one_page_list(self):
        main = open(os.path.join(JS, "main.js"), encoding="utf-8").read()
        self.assertIn('import { PAGES } from "./pages.js"', main)
        self.assertNotIn("const PAGES = [", main)
        pages = open(os.path.join(JS, "pages.js"), encoding="utf-8").read()
        ids = re.findall(r'\bid: "([a-z0-9]+)"', pages)
        self.assertEqual(len(ids), len(set(ids)), "page ids are addresses: they must be unique")
        for need in ("fabric", "fabrictopology", "pbiactivity", "flows"):
            self.assertIn(need, ids)

    def test_only_reads_are_recorded_and_the_replay_refuses_what_needs_the_server(self):
        exp = open(os.path.join(JS, "export.js"), encoding="utf-8").read()
        self.assertIn('new Set(["/api/fabric/plan"])', exp)  # the one calculation a page asks for as it opens; no action is ever recorded
        api = open(os.path.join(JS, "staticapi.js"), encoding="utf-8").read()
        self.assertIn("503", api)


if __name__ == "__main__":
    unittest.main()
