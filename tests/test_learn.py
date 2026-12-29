import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_builderkb as KB  # noqa: E402
import ppm_foundry as F  # noqa: E402
import ppm_learn as L  # noqa: E402
from ppm_http import ApiError  # noqa: E402
from test_foundry import FakeHub, foundry  # noqa: E402

SHAREPOINT = "https://learn.microsoft.com/sharepoint/list-column-types"
FLOW = "https://learn.microsoft.com/power-automate/get-started-logic-flow"
BI = "https://learn.microsoft.com/power-bi/create-reports/service-create-the-new-report-experience"
PAGES = {
    SHAREPOINT: ("Create a column in a SharePoint list", "# Create a column in a SharePoint list\n\nUse columns to hold your list data.\n\n## Add a Choice column\n\n1. Select Add column at the end of the list header.\n2. Select Choice and then Next.\n3. Type the name Status and type each choice on its own line. Select Save.\n\n## Add a Date column\n\n1. Select Add column and Date and time. Select Save to finish the column.\n" + "Extra words about columns. " * 30),
    FLOW: ("Create a cloud flow", "# Create a cloud flow\n\nCloud flows run in the cloud.\n\n## Add an action\n\n1. Select New step under the trigger.\n2. Search for the connector, then select the action.\n3. Fill the required fields with dynamic content. Select Save.\n" + "More words about flows. " * 30),
    BI: ("Create a Power BI report", "# Create a Power BI report\n\nReports show visuals.\n\n## Add a measure\n\n1. Open the model and choose New measure.\n2. Type the DAX formula in the formula bar. Select the check mark.\n" + "Words about reports. " * 30),
}


class FakeMcp:
    def __init__(self, found=None, bodies=None):
        self.found, self.bodies, self.fetched, self.searched = found or {}, dict(bodies or {}), [], []

    def search(self, q):
        self.searched.append(q)
        return [{"title": t, "url": u + "#frag", "content": ""} for u, t in self.found.get(q, [])]

    def fetch(self, url):
        self.fetched.append(url)
        if url not in self.bodies:
            raise ApiError(404, "not found")
        return self.bodies[url][1]


def tiny_topics():
    patch = mock.patch.object(L, "TOPICS", {"sharepoint": ["add a column to a list"], "power-automate": ["add an action"], "power-bi": ["create a measure"]})
    patch.start()
    return patch.stop


class Reading(unittest.TestCase):
    def test_the_mcp_client_speaks_json_rpc_over_server_sent_events(self):
        seen = []

        def post(body, headers):
            seen.append((body["method"], headers.get("Mcp-Session-Id")))
            if body["method"] == "initialize":
                return 'event: message\ndata: {"result":{"protocolVersion":"2025-03-26"}}\n\n', {"mcp-session-id": "S1"}
            if body["method"] == "notifications/initialized":
                return "", {}
            if body["params"]["name"] == "microsoft_docs_search":
                r = {"result": {"structuredContent": {"results": [{"title": "T", "contentUrl": SHAREPOINT, "content": "x"}]}}}
            else:
                r = {"result": {"content": [{"type": "text", "text": "# Hello"}]}}
            return "event: message\ndata: " + json.dumps(r) + "\n\n", {}
        m = L.Mcp(0, post)
        self.assertEqual(m.search("q")[0]["url"], SHAREPOINT)
        self.assertEqual(m.fetch(SHAREPOINT), "# Hello")
        self.assertEqual([s[0] for s in seen], ["initialize", "notifications/initialized", "tools/call", "tools/call"])
        self.assertTrue(all(s[1] == "S1" for s in seen[1:]))

    def test_an_error_from_learn_is_reported_not_swallowed(self):
        m = L.Mcp(0, lambda b, h: ('data: {"error":{"message":"nope"}}', {}))
        with self.assertRaises(ApiError):
            m.open()

    def test_addresses_are_normalised_and_only_wanted_products_kept(self):
        self.assertEqual(L.norm("https://learn.microsoft.com/en-us/sharepoint/x/?view=y#z"), "https://learn.microsoft.com/sharepoint/x")
        self.assertIsNone(L.norm("https://evil.example.com/sharepoint/x"))
        self.assertIsNone(L.norm("http://learn.microsoft.com/sharepoint/x"))
        self.assertEqual(L.product_of(SHAREPOINT), "sharepoint")
        self.assertEqual(L.product_of(BI), "power-bi")
        self.assertIsNone(L.product_of("https://learn.microsoft.com/sharepoint/dev/sp-add-ins/x"))
        self.assertIsNone(L.product_of("https://learn.microsoft.com/dotnet/csharp/x"))

    def test_markdown_becomes_reading_text(self):
        md = "# T\n\n:::image type=\"content\" source=\"a.png\":::\n[!INCLUDE [x](../a.md)]\n> [!NOTE]\n> Keep going. See [the guide](https://x.y/z) and ![alt text](a.png).\n<b>bold</b>"
        out = L.clean(md)
        self.assertNotIn(":::", out)
        self.assertNotIn("INCLUDE", out)
        self.assertIn("See the guide and alt text.", out)
        self.assertNotIn("<b>", out)

    def test_an_article_is_cut_into_sections_by_heading(self):
        chunks = L.chunk_page({"title": "T", "text": L.clean(PAGES[SHAREPOINT][1])})
        self.assertIn("Add a Choice column", [h for h, _ in chunks])
        self.assertTrue(all(len(t) <= L.CHUNK_MAX for _, t in chunks))


class Building(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(tiny_topics())
        self.mcp = FakeMcp({"add a column to a list": [(SHAREPOINT, "Create a column")], "add an action": [(FLOW, "Create a cloud flow")], "create a measure": [(BI, "Create a report"),
                                                                                                                                           ("https://learn.microsoft.com/dotnet/x", "Off topic")]},
                           PAGES)

    def lib(self, **learn):
        return L.Library(self.tmp.name, {"learn": {"pauseSeconds": 0, **learn}})

    def test_a_refresh_keeps_the_wanted_articles_with_their_product(self):
        lib = self.lib()
        run = lib.refresh(self.mcp)
        self.assertEqual((run["new"], run["pages"]), (3, 3))
        self.assertEqual({p["product"] for p in lib.pages.values()}, {"sharepoint", "power-automate", "power-bi"})
        self.assertNotIn("https://learn.microsoft.com/dotnet/x", lib.pages)
        again = L.Library(self.tmp.name, {})  # kept on disk
        self.assertEqual(len(again.pages), 3)

    def test_the_next_refresh_reads_only_what_has_aged_or_is_new(self):
        lib = self.lib()
        lib.refresh(self.mcp)
        self.mcp.fetched.clear()
        lib.refresh(self.mcp)
        self.assertEqual(self.mcp.fetched, [])
        lib.pages[FLOW]["ts"] -= 8 * 86400
        self.mcp.bodies[FLOW] = ("x", PAGES[FLOW][1] + "\n## New section\n\nMicrosoft changed this page and added a long new paragraph of words. " * 3)
        run = lib.refresh(self.mcp)
        self.assertEqual((self.mcp.fetched, run["changed"], run["new"]), ([FLOW], 1, 0))

    def test_the_library_never_grows_past_its_limit(self):
        lib = self.lib(maxPages=2)
        lib.refresh(self.mcp)
        self.assertEqual(len(lib.pages), 2)

    def test_a_failed_article_is_counted_and_the_rest_still_read(self):
        del self.mcp.bodies[FLOW]
        lib = self.lib()
        run = lib.refresh(self.mcp)
        self.assertEqual((run["pages"], run["errorCount"]), (2, 1))

    def test_a_second_refresh_while_one_runs_is_refused(self):
        lib = self.lib()
        lib.run_lock.acquire()
        with self.assertRaises(ApiError) as e:
            lib.refresh(self.mcp)
        self.assertEqual(e.exception.status, 409)
        lib.run_lock.release()

    def test_search_finds_the_passage_that_fits_and_respects_the_product(self):
        lib = self.lib()
        lib.refresh(self.mcp)
        top = lib.search("how do I add a Choice column to a SharePoint list", None, 2)
        self.assertEqual((top[0]["title"], top[0]["heading"]), ("Create a column in a SharePoint list", "Add a Choice column"))
        self.assertIn("Select Choice", top[0]["text"])
        self.assertTrue(all(h["product"] == "power-bi" for h in lib.search("add a Choice column", ("power-bi",), 3)))
        self.assertTrue(all(h["product"] == "power-automate" for h in lib.search("select New step trigger action", ("power-automate",), 5)))
        self.assertEqual(lib.search("zzzz qqqq", None, 3), [])

    def test_topics_can_be_added_checked_and_removed(self):
        lib = self.lib()
        lib.add_topic("sharepoint", "create a calculated column in a list")
        self.assertIn("create a calculated column in a list", lib.topics()["sharepoint"])
        for bad in (("nonsense", "valid topic text"), ("sharepoint", "ab"), ("sharepoint", "create a calculated column in a list")):
            with self.assertRaises(ApiError):
                lib.add_topic(*bad)
        lib.remove_topic("sharepoint", "create a calculated column in a list")
        with self.assertRaises(ApiError):
            lib.remove_topic("sharepoint", "add a column to a list")  # a built-in topic cannot be removed here

    def test_status_counts_per_product(self):
        lib = self.lib()
        lib.refresh(self.mcp)
        s = lib.status()
        self.assertEqual((s["pages"], {p["id"]: p["pages"] for p in s["products"]}["sharepoint"]), (3, 1))
        self.assertIn("Microsoft Learn Terms of Use", s["licence"])


class GivenToAgents(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        class H(FakeHub):
            cfg = {"ai": {"enabled": True, "provider": "local", "model": "qwen2.5:7b-instruct"}}
        self.hub = H()
        lib = L.Library(None, {})
        for u, (t, md) in PAGES.items():
            lib.pages[u] = {"title": t, "product": L.product_of(u), "text": L.clean(md), "hash": u, "ts": time.time(), "read": L.now_iso()}
        self.hub._learn = lib
        self.f = foundry(self.tmp.name, self.hub)

    def ctx(self, agent, goal, focus=""):
        return self.f.context(agent, self.f.store.cfg(agent), json.dumps({"goal": goal, "focus": focus}))

    def test_an_agent_is_given_the_learn_passages_for_its_products_only(self):
        text, meta = self.ctx("sharepoint", "add a Choice column to the list")
        self.assertIn("MICROSOFT LEARN", text)
        self.assertIn("Add a Choice column", text)
        self.assertIn(SHAREPOINT, text)
        self.assertTrue(any(s["source"].startswith("Microsoft Learn:") for s in meta["sources"]))
        text, _ = self.ctx("powerbi", "add a Choice column to the list")
        self.assertNotIn(SHAREPOINT, text)

    def test_the_browser_agent_searches_by_the_goal_and_the_current_screen(self):
        text, _ = self.ctx("flowbrowser", "build the thing", "Add an action - Create a cloud flow")
        self.assertIn("New step", text)

    def test_an_agent_with_no_documentation_gets_none_and_it_can_be_switched_off(self):
        text, _ = self.ctx("contracts", "add a Choice column to the list")
        self.assertNotIn("MICROSOFT LEARN", text)
        cfg = {**self.f.store.cfg("sharepoint"), "knowledge": False}
        text, _ = self.f.context("sharepoint", cfg, json.dumps({"goal": "add a Choice column"}))
        self.assertNotIn("MICROSOFT LEARN", text)
        self.hub._learn.cfg = {"learn": {"enabled": False}}
        text, _ = self.ctx("sharepoint", "add a Choice column to the list")
        self.assertNotIn("MICROSOFT LEARN", text)


class BuiltInCards(unittest.TestCase):
    def test_every_product_has_cards_and_each_agent_gets_its_own(self):
        files = {c["file"] for c in KB.cards()}
        self.assertTrue({"onscreen", "power-automate", "power-apps", "sharepoint", "power-bi", "m365-admin", "m365-apps", "copilot-studio", "dataverse"} <= files)
        self.assertTrue(all(len(c["text"]) <= KB.CARD_MAX + 120 for c in KB.cards()))
        self.assertEqual({d[0].split(" / ")[0] for d in KB.docs_for("sharepoint")}, {"Builder knowledge: SharePoint Online"})
        self.assertEqual(KB.docs_for("contracts"), [])
        self.assertGreater(len(KB.docs_for("flowbrowser")), len(KB.docs_for("flowbuilder")))
        self.assertTrue(any("onscreen" in c["file"] for c in KB.cards() if c["product"].startswith("On-screen")))

    def test_the_right_card_is_found_for_a_task(self):
        hits = F.rank("add a Choice column to a SharePoint list", KB.docs_for("flowbrowser"), 3)
        self.assertTrue(any("SharePoint" in h["source"] and "column" in h["source"].lower() for h in hits), [h["source"] for h in hits])
        hits = F.rank("typing into a picker combo box and choosing the option", KB.docs_for("flowbrowser"), 2)
        self.assertTrue(any("picker" in h["source"].lower() or "combo" in h["source"].lower() for h in hits), [h["source"] for h in hits])

    def test_the_agent_page_lists_the_built_in_knowledge(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = foundry(tmp.name, FakeHub())
        auto = f.detail("sharepoint")["automatic"]
        self.assertTrue(any(a["kind"] == "Built-in builder knowledge" for a in auto))


if __name__ == "__main__":
    unittest.main()
