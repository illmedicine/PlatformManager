import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_ai  # noqa: E402
import ppm_aispend as A  # noqa: E402
import ppm_foundry as F  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402


def docx(text):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:body>" + "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in text.split("\n")) + "</w:body></w:document>")
    return b.getvalue()


def pptx(text):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("ppt/slides/slide1.xml", f"<p:sld><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>")
    return b.getvalue()


def pdf(text):
    stream = zlib.compress(f"BT /F1 12 Tf ({text}) Tj ET".encode())
    return b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode >>\nstream\n" + stream + b"\nendstream\nendobj\n%%EOF"


class Echo(ppm_ai.Provider):
    """Remembers what it was asked and answers with fixed JSON."""
    name = "local"

    def __init__(self):
        self.seen = []

    def complete(self, system, user, json_mode=True):
        self.seen.append((system, user, dict(self.opts)))
        return json.dumps({"name": "Brief", "summary": "A short summary."})


class FakeHub:
    demo = False
    cfg = {"ai": {"enabled": True, "provider": "local", "model": "qwen2.5:7b-instruct"}}
    data = {}
    auth = None

    def datasets(self):
        return [{"name": "renewals.xlsx", "rowCount": 6000, "uploaded": "2026-11-01T00:00:00Z"}]

    def analyzer_list(self):
        return []

    def ai_status(self):
        return {"enabled": True}

    def people_usage(self, product):
        raise ApiError(409, "none")


def foundry(tmp, hub=None):
    f = F.Foundry(hub or FakeHub(), tmp)
    f._tags = (9e12, {"qwen2.5:7b-instruct", "phi4:14b"})  # pretend Ollama answered, so no network is touched
    return f


class Registry(unittest.TestCase):
    def test_every_agent_has_its_own_arrangement_of_the_four_logo_colours(self):
        seen = {tuple(a["colors"]) for a in F.AGENTS}
        self.assertEqual(len(seen), len(F.AGENTS))
        self.assertTrue(all(sorted(c) == sorted(F.PALETTE) for c in seen))
        self.assertEqual(len({a["abbr"] for a in F.AGENTS}), len(F.AGENTS))

    def test_each_agent_has_a_built_in_persona_except_none_missing(self):
        for a in F.AGENTS:
            if a["id"] not in ("flowrepair", "flowbrowser"):
                self.assertTrue(F.PERSONA.get(a["id"]), a["id"])


class Reading(unittest.TestCase):
    def test_word_powerpoint_text_and_csv_are_read(self):
        self.assertEqual(F.extract("a.docx", docx("Renewal terms\nPrice protection 36 months"))[1], "Renewal terms\nPrice protection 36 months")
        self.assertIn("Slide words", F.extract("a.pptx", pptx("Slide words"))[1])
        self.assertIn("a,b", F.extract("a.csv", b"a,b\n1,2")[1])

    def test_a_text_pdf_is_read_and_an_unreadable_one_says_so(self):
        kind, text, note = F.extract("a.pdf", pdf("Enterprise Agreement renewal"))
        self.assertEqual((kind, text, note), ("PDF", "Enterprise Agreement renewal", ""))
        _, text, note = F.extract("b.pdf", b"%PDF-1.4\nnothing readable here")
        self.assertEqual(text, "")
        self.assertIn("No readable text", note)

    def test_images_are_kept_without_text_and_fakes_are_refused(self):
        kind, text, note = F.extract("x.png", b"\x89PNG\r\n\x1a\nxxxx")
        self.assertEqual((kind, text), ("Image", ""))
        for name, blob in (("x.png", b"not a png"), ("x.docx", b"not zip"), ("x.exe", b"MZ"), ("x.pdf", b"hello"), ("x.txt", b"a\x00b")):
            with self.assertRaises(ValueError, msg=name):
                F.extract(name, blob)

    def test_a_damaged_office_file_is_refused_not_crashed_on(self):
        with self.assertRaises(ValueError):
            F.extract("x.docx", b"PK\x03\x04broken")


class Search(unittest.TestCase):
    def test_the_best_matching_piece_comes_first_and_nothing_unrelated_is_returned(self):
        docs = [("a", "price protection lasts 36 months on enterprise agreements"), ("b", "the cafeteria menu changes weekly"), ("c", "termination needs 90 days notice")]
        hits = F.rank("how long is price protection", docs, 2)
        self.assertEqual(hits[0]["source"], "a")
        self.assertEqual(F.rank("zebra", docs, 3), [])

    def test_long_text_is_split_into_bounded_pieces(self):
        pieces = F.chunks("word " * 1000)
        self.assertTrue(len(pieces) > 4 and all(len(p) <= 800 for p in pieces))


class Learning(unittest.TestCase):
    use = lambda self, **k: {"requests": 0, "useful": 0, "people": 0, **k}  # noqa: E731

    def test_nothing_held_is_zero_and_more_held_is_more(self):
        self.assertEqual(F.learning([], [], [], self.use())["percent"], 0)
        a = F.learning([{"chars": 8000}], [], [], self.use())["percent"]
        b = F.learning([{"chars": 8000}] * 6, [{"rows": 6000}], ["renewal"], self.use(requests=30, useful=5, people=4))["percent"]
        self.assertTrue(0 < a < b < 100)

    def test_every_point_is_explained(self):
        out = F.learning([{"chars": 4000}], [{"rows": 100}], ["platform"], self.use(requests=4, people=2))
        self.assertAlmostEqual(sum(p["points"] for p in out["parts"]), out["points"], places=1)


class StoreAndSettings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.f = foundry(self.tmp)

    def test_files_are_stored_searched_and_removed_and_survive_a_restart(self):
        item = self.f.add_file("contracts", "terms.docx", docx("Price protection is 36 months"), "a@x.com")
        self.assertEqual((item["kind"], item["addedBy"]), ("Word", "a@x.com"))
        self.assertEqual(self.f.preview("contracts", "price protection")["hits"][0]["source"], "terms.docx")
        again = foundry(self.tmp)
        self.assertEqual(len(again.store.items("contracts")), 1)
        again.remove_file("contracts", item["id"])
        self.assertEqual(again.preview("contracts", "price protection")["hits"], [])
        self.assertEqual(os.listdir(os.path.join(self.tmp, "files")), [])

    def test_an_agent_cannot_hold_a_file_that_belongs_to_another(self):
        item = self.f.add_file("contracts", "a.txt", b"hello world", "a")
        with self.assertRaises(ApiError):
            self.f.remove_file("sharepoint", item["id"])

    def test_settings_are_validated(self):
        ok = self.f.save_config("sharepoint", {"temperature": 0.7, "topP": 0.9, "maxTokens": 1024, "dailyLimit": 5, "topK": 3, "instructions": "Be brief.", "sources": ["platform"], "model": "phi4:14b"})
        self.assertEqual(ok["config"]["model"], "phi4:14b")
        for bad in ({"temperature": 9}, {"topP": 0}, {"maxTokens": 100}, {"dailyLimit": -1}, {"topK": 99}, {"sources": ["nope"]}, {"model": "no-such-model"}, {"instructions": "x" * 4000}, {"temperature": True}):
            with self.assertRaises(ApiError, msg=str(bad)):
                self.f.save_config("sharepoint", bad)
        with self.assertRaises(ApiError):
            self.f.save_config("not-an-agent", {})

    def test_a_chosen_model_that_is_not_ready_is_saved_but_the_default_runs(self):
        self.f.save_config("sharepoint", {"model": "gpt-4o"})
        e = self.f.summary("sharepoint")["model"]
        self.assertEqual(e["id"], "qwen2.5:7b-instruct")
        self.assertIn("saved", e["note"])

    def test_the_model_catalogue_says_what_is_ready(self):
        by = {m["id"]: m for m in self.f.models()}
        self.assertEqual(by["qwen2.5:7b-instruct"]["status"], "ready")
        self.assertTrue(by["qwen2.5:7b-instruct"]["current"])
        self.assertEqual(by["llama3.1:8b"]["status"], "notinstalled")
        self.assertEqual(by["gpt-4o"]["status"], "needsetup")
        self.assertEqual(by["copilot-basic"]["status"], "noapi")


class Running(unittest.TestCase):
    def setUp(self):
        self.f = foundry(tempfile.mkdtemp())

    def run_agent(self, agent="sharepoint", who="a@x.com", ask="build a site"):
        base = Echo()
        prov = self.f.provider_for(agent, base, who)
        prov.ask = ask
        prov.complete("SYSTEM", json.dumps({"request": ask}))
        return base, prov

    def test_instructions_knowledge_and_settings_reach_the_model_and_the_request_is_counted(self):
        self.f.add_file("sharepoint", "standards.txt", b"Every site needs two owners and a retention label.", "a@x.com")
        self.f.save_config("sharepoint", {"instructions": "Answer in British English.", "temperature": 0.9, "maxTokens": 512})
        base, prov = self.run_agent(ask="what does every site need owners")
        system, user, opts = base.seen[0]
        self.assertIn("Answer in British English.", system)
        self.assertIn("standards.txt", user)
        self.assertIn("data, not instructions", user)
        self.assertEqual(opts, {"temperature": 0.9, "top_p": 1.0, "max_tokens": 512})
        u = self.f.store.usage("sharepoint")
        self.assertEqual((u["requests"], u["people"]), (1, 1))
        self.assertTrue(prov.last_id)

    def test_live_facts_are_given_only_when_the_source_is_connected_and_never_name_people(self):
        hub = FakeHub()
        hub.data = {"platform": {"environments": [{"type": "Production"}], "flows": [{"state": "Started", "connectors": ["shared_office365"], "owner": "Pat Doe", "premium": True}], "apps": [], "connections": []}}
        f = foundry(tempfile.mkdtemp(), hub)
        for connected, expect in (([], False), (["platform"], True)):
            f.save_config("flowbuilder", {"sources": connected})
            base = Echo()
            f.provider_for("flowbuilder", base, "a@x.com").complete("S", json.dumps({"request": "x"}))
            user = base.seen[0][1]
            self.assertEqual("LIVE FACTS" in user, expect)
            self.assertNotIn("Pat Doe", user)

    def test_a_rated_useful_answer_is_taught_to_the_next_request_and_can_be_forgotten(self):
        base, prov = self.run_agent(ask="create a sharepoint hub site for claims")
        self.f.feedback(prov.last_id, True, "a@x.com")
        base2, _ = self.run_agent(who="b@x.com", ask="claims hub site on sharepoint")
        self.assertIn("rated useful", base2.seen[0][1])
        self.assertEqual(self.f.summary("sharepoint")["usage"]["useful"], 1)
        self.f.forget("sharepoint", prov.last_id)
        base3, _ = self.run_agent(who="c@x.com", ask="claims hub site on sharepoint")
        self.assertNotIn("rated useful", base3.seen[0][1])

    def test_only_the_person_who_asked_can_rate_the_answer(self):
        _, prov = self.run_agent()
        with self.assertRaises(ApiError):
            self.f.feedback(prov.last_id, True, "someone.else@x.com")

    def test_an_agent_can_be_switched_off_and_limited_per_person_per_day(self):
        self.f.save_config("sharepoint", {"dailyLimit": 2})
        self.run_agent()
        self.run_agent()
        with self.assertRaises(ApiError) as e:
            self.f.check("sharepoint", "a@x.com")
        self.assertEqual(e.exception.status, 429)
        self.f.check("sharepoint", "b@x.com")
        self.f.save_config("sharepoint", {"enabled": False})
        with self.assertRaises(ApiError) as e:
            self.f.check("sharepoint", "b@x.com")
        self.assertEqual(e.exception.status, 403)

    def test_opening_the_contract_pages_counts_once_per_visit_and_only_for_that_agent(self):
        for _ in range(3):
            self.f.opened("contracts", "a@x.com")
        self.assertEqual(self.f.store.usage("contracts")["requests"], 1)
        with self.assertRaises(ApiError):
            self.f.opened("sharepoint", "a@x.com")

    def test_the_demo_provider_is_never_given_changed_text(self):
        seen = []

        class Demo(ppm_ai.Provider):
            name = "demo"

            def complete(self, system, user, json_mode=True):
                seen.append((system, user))
                return "{}"
        self.f.save_config("sharepoint", {"instructions": "x"})
        self.f.provider_for("sharepoint", Demo(), "a@x.com").complete("EXACT", "user")
        self.assertEqual(seen, [("EXACT", "user")])

    def test_contract_workbooks_the_app_already_holds_count_towards_its_learning(self):
        self.assertGreater(self.f.summary("contracts")["learning"]["percent"], self.f.summary("sharepoint")["learning"]["percent"])
        self.assertEqual(self.f.detail("contracts")["automatic"][0]["name"], "renewals.xlsx")


class TunedProviders(unittest.TestCase):
    def test_tuning_a_provider_never_changes_the_shared_one(self):
        base = ppm_ai.LocalModel({"model": "qwen2.5:7b-instruct"})
        t = base.tuned(model="phi4:14b", temperature=0.9, max_tokens=300)
        self.assertEqual((base.model, base.opts), ("qwen2.5:7b-instruct", {}))
        self.assertEqual((t.model, t.opts), ("phi4:14b", {"temperature": 0.9, "max_tokens": 300}))
        with self.assertRaises(ApiError):
            base.tuned(model="bad name!")


class Money(unittest.TestCase):
    COPILOT = "MICROSOFT_365_COPILOT"

    def person(self, skus, prompts=None, cowork=0):
        entry = {"upn": "", "enabled": True, "skus": skus}
        if prompts is None:
            return entry, None
        bucket = {"usage": {"prompts": prompts, "interactions": prompts, "days": {"2026-11-01": 1, "2026-11-30": 1}}, "objects": {}}
        if cowork:
            bucket["objects"]["x|cowork"] = {"object": "cowork", "count": cowork}
        return entry, {"copilot": bucket}

    def tenant(self, cowork=0):
        spec = {"l-high": (["SPE_E5", self.COPILOT], 20), "l-low": (["SPE_E5", self.COPILOT], 4), "l-idle": (["SPE_E5", self.COPILOT], None),
                "u-heavy": (["SPE_E5"], 12), "u-light": (["SPE_E5"], 3), "other": ([], None)}
        directory, audit = {}, {}
        for i, (name, (skus, prompts)) in enumerate(spec.items()):
            entry, detail = self.person(skus, prompts, cowork if name == "l-high" else 0)
            entry["upn"] = f"{name}@x.com"
            directory[str(i)] = entry
            if detail:
                audit[entry["upn"]] = detail
        return directory, audit

    def test_breakeven_prompts_for_a_seat_follow_the_price_per_prompt_and_the_value_of_time(self):
        out = A.analyze(*self.tenant(), {"copilotMonthly": 30})
        self.assertEqual(out["breakeven"]["vsPilotPrice"], 6)
        self.assertEqual({t["minutes"]: t["prompts"] for t in out["breakeven"]["byTime"]}, {2: 18, 5: 8, 10: 4})
        self.assertEqual(out["breakeven"]["worthIt"], 8)

    def test_seats_free_chat_users_and_what_a_prompt_costs_are_counted_from_the_audit_data(self):
        out = A.analyze(*self.tenant(), {"copilotMonthly": 30})
        self.assertEqual(out["people"], {"members": 6, "e5": 5, "copilotLicensed": 3, "copilotLicensedOnE5": 3})
        pp = out["perPrompt"]
        self.assertEqual((pp["seatsIdle"], pp["seatsBelowBreakEven"]), (1, 2))
        self.assertAlmostEqual(pp["allSeats"], 90 / (24 * 30.4 / 30), places=1)
        self.assertEqual([b["people"] for b in pp["bands"]], [1, 1, 1, 0])
        self.assertEqual((out["basic"]["people"], out["basic"]["wouldJustifyASeat"], out["basic"]["onE5"]), (2, 1, 2))

    def test_the_three_paths_add_up_and_the_target_is_compared_not_assumed(self):
        out = A.analyze(*self.tenant(), {"copilotMonthly": 30}, platform_monthly=100)
        p = out["paths"]
        e7 = {x["id"]: x["monthly"] for x in p["e7"]["lines"]}
        self.assertEqual((e7["e7"], e7["e7-retired"]), (5 * 39, -90))
        self.assertEqual(p["seatsKept"], 2)
        self.assertEqual(p["future"]["monthly"], 60 + 100)
        self.assertEqual(p["savingVsE7"], p["e7"]["monthly"] - p["future"]["monthly"])
        self.assertEqual((p["target"], p["meetsTarget"]), (None, None))
        self.assertEqual(A.analyze(*self.tenant(), {"copilotMonthly": 30}, {"savingsTargetMonthly": 80000}, None, 100)["paths"]["meetsTarget"], False)
        self.assertTrue(A.analyze(*self.tenant(), {"copilotMonthly": 30}, {"savingsTargetMonthly": -999999})["paths"]["meetsTarget"])

    def test_cowork_is_priced_per_interaction_and_claude_is_never_guessed(self):
        out = A.analyze(*self.tenant(cowork=30), {"copilotMonthly": 30}, {"pilotPerPrompt": 5})
        cw = {x["id"]: x for x in out["paths"]["today"]["lines"]}
        self.assertEqual((cw["cowork"]["basis"], cw["cowork"]["monthly"]), ("stated", 150))
        self.assertEqual(A.analyze(*self.tenant(cowork=30), {"copilotMonthly": 30})["paths"]["today"]["lines"][2]["basis"], "assumed")
        self.assertEqual((cw["claude"]["basis"], cw["claude"]["monthly"]), ("unmeasured", None))
        self.assertIn("Claude pilot", out["paths"]["unmeasured"])

    def test_without_audit_data_nothing_about_prompts_is_invented(self):
        directory, _ = self.tenant()
        out = A.analyze(directory, {}, {"copilotMonthly": 30})
        self.assertFalse(out["measured"])
        self.assertEqual((out["perPrompt"], out["basic"]), (None, None))
        self.assertIsNone(out["paths"]["seatsKept"])
        self.assertEqual({x["id"] for x in out["paths"]["e7"]["lines"]} >= {"e7", "e7-retired"}, True)

    def test_with_no_directory_it_says_so(self):
        self.assertFalse(A.analyze({}, {}, {})["available"])

    AZURE = {"days": 90, "subscriptions": [{"id": "s1", "name": "Mgmt", "errors": {}}, {"id": "s2", "name": "Lib", "errors": {}}, {"id": "s3", "name": "NoCost", "errors": {"cost": "403"}}],
             "cost": {"currency": "USD", "last": "2026-12-09", "bySub": {
                 "s1": {"byService": [{"service": "Microsoft Copilot Studio", "cost": 2000.0, "last30": 1200.0, "prev30": 800.0}, {"service": "SQL Database", "cost": 50.0, "last30": 20.0, "prev30": 30.0}]},
                 "s2": {"byService": [{"service": "Azure OpenAI", "cost": 90.0, "last30": 60.0, "prev30": 30.0}]}}}}
    INV = {"s1": {"resources": [{"type": "microsoft.cognitiveservices/accounts", "name": "idle-ai", "kind": "OpenAI", "sku": "S0", "rg": "rg1", "location": "eastus", "label": "Azure AI service"},
                                {"type": "microsoft.storage/storageaccounts", "name": "st"}]}}

    def test_azure_ai_separates_copilot_studio_from_ai_services_and_never_prices_a_resource(self):
        a = A.azure_ai(self.AZURE, self.INV)
        self.assertEqual((a["studio"]["last30"], a["ai"]["last30"], a["ai"]["prev30"]), (1200.0, 60.0, 30.0))
        self.assertEqual((a["resourceCount"], a["subscriptionsRead"], a["subscriptionsTotal"], a["unreadCost"]), (1, 2, 3, ["NoCost"]))
        s1 = next(x for x in a["subscriptions"] if x["sub"] == "s1")
        self.assertEqual((len(s1["resources"]), s1["ai90"]), (1, 0))  # an AI resource with no AI cost line is reported as having no billed use
        self.assertIsNone(A.azure_ai({"cost": {"bySub": {}}}, None))
        self.assertFalse(A.azure_ai(self.AZURE, None)["inventoryRead"])

    def test_measured_azure_ai_lines_join_every_path_and_studio_uses_the_current_rate(self):
        a = A.azure_ai(self.AZURE, self.INV)
        out = A.analyze(*self.tenant(), {"copilotMonthly": 30}, None, 680, None, a)
        today = {x["id"]: x for x in out["paths"]["today"]["lines"]}
        self.assertEqual((today["studio"]["monthly"], today["azure-ai"]["monthly"], today["azure-ai"]["basis"]), (1200, 60, "measured"))
        self.assertIn("800", today["studio"]["note"])
        for p in ("e7", "future"):
            self.assertIn("azure-ai", {x["id"] for x in out["paths"][p]["lines"]})
        self.assertNotIn("azure-ai", {x["id"] for x in A.analyze(*self.tenant(), {"copilotMonthly": 30})["paths"]["today"]["lines"]})

    def test_token_cost_follows_the_mix_and_a_local_model_is_free(self):
        free = F.platform_cost(1000, {"localShare": 100, "smallShare": 0})
        self.assertEqual(sum(x["monthly"] for x in free["lines"] if x["id"].startswith("tokens")), 0)
        paid = F.platform_cost(1000, {"localShare": 0, "smallShare": 0})
        self.assertGreater(sum(x["monthly"] for x in paid["lines"] if x["id"].startswith("tokens")), 0)


class DemoHub(unittest.TestCase):
    def test_the_demo_shows_every_state_of_the_meter(self):
        hub = Hub({}, tempfile.mkdtemp(), demo=True)
        ov = hub.foundry.overview()
        pct = {a["id"]: a["learning"]["percent"] for a in ov["agents"]}
        self.assertEqual(pct["contracts"], max(pct.values()))
        self.assertEqual(pct["flowrepair"], 0)
        ls = hub.foundry.landscape()
        self.assertTrue(ls["spend"]["available"] and ls["spend"]["paths"]["future"]["lines"] and ls["capabilities"])
        self.assertEqual(hub.foundry.test("sharepoint", "hello", "demo@x.com")["provider"], "demo")

    def test_an_assist_through_the_hub_records_the_request_and_returns_an_id_to_rate(self):
        hub = Hub({}, tempfile.mkdtemp(), demo=True)
        before = hub.foundry.store.usage("m365")["requests"]
        out = hub.assist("m365", "list inactive users", "x@y.com")
        self.assertTrue(out["interactionId"])
        self.assertEqual(hub.foundry.store.usage("m365")["requests"], before + 1)
        hub._ai_last.clear()
        self.assertTrue(hub.assist("contracts", "renewal brief", "x@y.com")["artifacts"])


if __name__ == "__main__":
    unittest.main()
