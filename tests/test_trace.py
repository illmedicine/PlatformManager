import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import ppm_ai  # noqa: E402
import ppm_trace  # noqa: E402
from ppm_http import ApiError  # noqa: E402


class Trace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(ppm_trace.configure, {}, None)

    def lines(self):
        folder = os.path.join(self.tmp.name, "trace")
        out = []
        for n in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            if n.endswith(".jsonl"):
                with open(os.path.join(folder, n), encoding="utf-8") as fh:
                    out += [json.loads(x) for x in fh]
        return out

    def test_it_writes_nothing_unless_switched_on(self):
        ppm_trace.configure({}, self.tmp.name)
        ppm_trace.log("x", a=1)
        self.assertIsNone(ppm_trace.shot("a", b"pic"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "trace")))

    def test_events_carry_the_session_and_long_text_is_cut(self):
        ppm_trace.configure({"trace": {"enabled": True}}, self.tmp.name)
        ppm_trace.bind(session="s1", who="a@x.com")
        ppm_trace.log("model", text="y" * (ppm_trace.LIMIT + 10), pic=b"abc")
        ppm_trace.unbind()
        ppm_trace.log("after")
        a, b = self.lines()
        self.assertEqual((a["event"], a["session"], a["who"], a["pic"]), ("model", "s1", "a@x.com", "<3 bytes>"))
        self.assertIn("more characters", a["text"])
        self.assertNotIn("session", b)

    def test_pictures_are_kept_unless_turned_off_and_old_files_are_removed(self):
        ppm_trace.configure({"trace": {"enabled": True, "keepDays": 1}}, self.tmp.name)
        ppm_trace.bind(session="abcdef123456")
        name = ppm_trace.shot("marked", b"jpg")
        ppm_trace.unbind()
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "trace", "shots", name)))
        self.assertIn("abcdef12", name)
        old = os.path.join(self.tmp.name, "trace", "builder-20200101.jsonl")
        with open(old, "w") as fh:
            fh.write("{}\n")
        os.utime(old, (time.time() - 5 * 86400,) * 2)
        ppm_trace.configure({"trace": {"enabled": True, "keepDays": 1}}, self.tmp.name)
        ppm_trace.log("now")
        self.assertFalse(os.path.exists(old))
        ppm_trace.configure({"trace": {"enabled": True, "screenshots": False}}, self.tmp.name)
        self.assertIsNone(ppm_trace.shot("marked", b"jpg"))

    def test_every_model_call_is_recorded_with_its_answer_or_its_error(self):
        ppm_trace.configure({"trace": {"enabled": True}}, self.tmp.name)
        out = ppm_ai._traced("qwen", "sys", "user", True, [b"i"], {"temperature": 0.1}, lambda: ('{"a": 1}', {"prompt_tokens": 9}))
        self.assertEqual(out, '{"a": 1}')

        def boom():
            raise ApiError(502, "no answer")
        with self.assertRaises(ApiError):
            ppm_ai._traced("qwen", "sys", "user", True, None, {}, boom)
        ok, bad = self.lines()
        self.assertEqual((ok["model"], ok["images"], ok["usage"], ok["output"], ok["system"], ok["user"]), ("qwen", 1, {"prompt_tokens": 9}, '{"a": 1}', "sys", "user"))
        self.assertIn("no answer", bad["error"])
        self.assertIn("ms", bad)


if __name__ == "__main__":
    unittest.main()
