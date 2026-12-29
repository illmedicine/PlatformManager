"""The manual labeling workflows on the migration topology: they may only name boxes and lines the topology generator draws."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = open(os.path.join(ROOT, "assets", "js", "pages", "fabriclabels.js"), encoding="utf-8").read()

# Box and line ids in the generated diagram (the generator's output on 2026-12-03). A regenerated diagram that renames one needs this list and fabriclabels.js updated together.
NODES = {"onelake", "pv-labels", "pv-dlp", "pv-map", "pv-audit", "pv-hub", "p-report", "p-model", "p-dash", "p-eh", "p-act", "p-agent", "g-df1", "g-df2", "g-pipe", "g-lake", "g-wh", "g-nb", "cap-prod", "cap-eng", "cap-dev",
         "c-pbi", "c-apps", "c-teams", "c-subs", "c-desk", "c-copilot", "c-emb", "pm", "en-users", "en-groups", "en-ca", "en-pim", "en-spn", "en-mi", "en-connect", "gw", "vnet"}
EDGES = {"gw-eng", "vnet-prod", "df2-lake", "pipe-lake", "lake-model", "df1-model", "model-report", "eh-act", "prod-pbi", "prod-apps", "prod-teams", "prod-subs", "desk-dev", "promote", "cap-prod", "cap-eng", "cap-dev",
         "fab-law", "pm-fab", "pv-fab", "pv-cons"}


def ids(key):
    out = set()
    for m in re.finditer(r"\b%s: \[([^\]]*)\]" % key, SRC):
        out |= set(re.findall(r'"([^"]+)"', m.group(1)))
    return out


class LabelWorkflowTests(unittest.TestCase):
    def test_every_box_and_line_a_step_names_exists_in_the_diagram(self):
        self.assertFalse(ids("n") - NODES, ids("n") - NODES)
        self.assertFalse(ids("e") - EDGES, ids("e") - EDGES)

    def test_the_workflows_cover_allowed_and_each_restriction_and_the_box_opens_the_first(self):
        runs = re.findall(r'id: "(lbl-[a-z]+)"', SRC)
        self.assertEqual(runs, ["lbl-apply", "lbl-off", "lbl-locked", "lbl-mandatory", "lbl-export"])
        self.assertIn('{ "pv-labels": "lbl-apply" }', SRC)
        for r in runs[1:]:
            block = SRC.split(f'id: "{r}"')[1].split("\n  {\n")[0]
            self.assertIn("bad: true", block, r)  # every restriction shows at least one red step

    def test_the_page_drops_steps_for_boxes_that_a_regenerated_diagram_lacks(self):
        page = open(os.path.join(ROOT, "assets", "js", "pages", "fabrictopology.js"), encoding="utf-8").read()
        self.assertIn('has("n", "pv-labels") ?', page)
        self.assertIn("s.n.filter((n) => has(\"n\", n))", page)


if __name__ == "__main__":
    unittest.main()
