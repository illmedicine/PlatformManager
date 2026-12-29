"""Reading pictures of documents: ppm_ocr (Windows OCR through PowerShell), its use by the contract document reader, and the Contract review route."""
import http.client
import ipaddress
import json
import os
import sys
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_contractdoc as D  # noqa: E402
import ppm_contractmgmt as M  # noqa: E402
import ppm_ocr  # noqa: E402
import server  # noqa: E402
from ppm_hub import Hub  # noqa: E402
from ppm_http import ApiError  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


class Done:
    def __init__(self, out, err=b""):
        self.stdout, self.stderr = out, err


class OcrTests(unittest.TestCase):
    def test_pictures_are_told_apart_by_their_first_bytes(self):
        self.assertEqual(ppm_ocr.kind_of(PNG), ".png")
        self.assertEqual(ppm_ocr.kind_of(JPG), ".jpg")
        self.assertIsNone(ppm_ocr.kind_of(b"%PDF-1.7 not a picture"))
        self.assertIsNone(ppm_ocr.kind_of(b"RIFF....WEBP"))

    def test_wrapped_lines_are_joined_and_split_words_mended(self):
        text = "The initial term is thirty-six (36) months and will automatically renew for successive one-\nyear terms unless either\nparty gives notice.\nSecond paragraph starts here.\n\nNew block"
        self.assertEqual(ppm_ocr.reflow(text), "The initial term is thirty-six (36) months and will automatically renew for successive one-year terms unless either party gives notice.\nSecond paragraph starts here.\n\nNew block")

    def test_it_reads_through_powershell_and_deletes_the_picture(self):
        seen = {}

        def run(cmd, **kw):
            seen["path"] = cmd[-1]
            seen["existed"] = os.path.isfile(cmd[-1])
            seen["args"] = cmd
            return Done(b'{"ok":true,"text":"Agreement\\nNet 45 days","lines":2,"language":"en-US"}\r\n')
        with mock.patch.object(ppm_ocr, "available", return_value=True), mock.patch.object(ppm_ocr, "powershell", return_value="powershell.exe"), mock.patch.object(ppm_ocr.subprocess, "run", run):
            got = ppm_ocr.read(PNG)
        self.assertEqual(got, {"text": "Agreement\nNet 45 days", "lines": 2, "language": "en-US"})
        self.assertTrue(seen["existed"])
        self.assertFalse(os.path.exists(seen["path"]), "the picture must not be left on disk")
        self.assertIn("-NoProfile", seen["args"])

    def test_a_failed_read_says_so_and_still_cleans_up(self):
        paths = []

        def run(cmd, **kw):
            paths.append(cmd[-1])
            return Done(b'{"ok":false,"error":"no OCR language"}')
        with mock.patch.object(ppm_ocr, "available", return_value=True), mock.patch.object(ppm_ocr, "powershell", return_value="powershell.exe"), mock.patch.object(ppm_ocr.subprocess, "run", run):
            with self.assertRaises(ApiError) as e:
                ppm_ocr.read(JPG)
        self.assertEqual(e.exception.status, 502)
        self.assertIn("no OCR language", str(e.exception))
        self.assertFalse(os.path.exists(paths[0]))

    def test_bad_input_is_refused_before_anything_runs(self):
        with mock.patch.object(ppm_ocr.subprocess, "run", side_effect=AssertionError("must not run")):
            for blob, status in ((b"", 400), (b"not a picture at all", 415), (PNG + b"\x00" * ppm_ocr.MAX_BYTES, 413)):
                with self.assertRaises(ApiError) as e:
                    ppm_ocr.read(blob)
                self.assertEqual(e.exception.status, status)

    def test_without_windows_the_answer_is_not_available(self):
        with mock.patch.object(ppm_ocr, "available", return_value=False):
            with self.assertRaises(ApiError) as e:
                ppm_ocr.read(PNG)
        self.assertEqual(e.exception.status, 501)

    @unittest.skipUnless(ppm_ocr.available(), "Windows OCR is not available here")
    def test_the_real_engine_reads_a_picture(self):
        # A 1x1 white PNG has no text: the engine must answer cleanly with nothing rather than fail.
        import base64
        tiny = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
        got = ppm_ocr.read(tiny)
        self.assertEqual(got["text"], "")


class ReaderTests(unittest.TestCase):
    def test_a_picture_gives_the_text_read_from_it(self):
        with mock.patch.object(ppm_ocr, "read", return_value={"text": "Effective Date: January 15, 2026. The initial term is three years. Fees are $420,000 per year.", "lines": 1, "language": "en-US"}):
            kind, text, note = D.extract_text("scan.PNG", PNG)
        self.assertEqual(kind, "Image")
        self.assertIn("January 15, 2026", text)
        self.assertIn("OCR", note)
        self.assertEqual(D.rules(text)["contract"]["effectiveDate"], "2026-01-15")

    def test_a_picture_that_cannot_be_read_is_still_kept(self):
        with mock.patch.object(ppm_ocr, "read", side_effect=ApiError(502, "Windows could not read that picture.")):
            kind, text, note = D.extract_text("scan.jpg", JPG)
        self.assertEqual((kind, text), ("Image", ""))
        self.assertIn("kept", note)

    def test_a_file_named_png_that_is_not_a_picture_is_not_sent_to_ocr(self):
        with mock.patch.object(ppm_ocr, "read", side_effect=AssertionError("must not run")):
            with self.assertRaises(ValueError):
                D.extract_text("notes.png", b"plain words only")


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.Handler.hub = Hub({}, os.path.join(ROOT, "data"), demo=True)
        server.Handler.hub._contractmgmt = M.Service(server.Handler.hub)
        server.Handler.networks = [ipaddress.ip_network("127.0.0.0/8")]
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        server.Handler.fixed_user = None
        cls.srv.shutdown()
        cls.srv.server_close()

    def call(self, role, body, headers):
        server.Handler.fixed_user = {"upn": "avery.chen@example.com", "name": "Avery", "oid": "", "role": role}
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request("POST", "/api/contractmgmt/ocr", body=body, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data) if data[:1] == b"{" else data

    def test_only_the_contracts_role_and_above_may_read_a_picture(self):
        hdr = {"X-PPM": "1", "X-PPM-Filename": "page.png"}
        with mock.patch.object(ppm_ocr, "read", return_value={"text": "Hello world", "lines": 1, "language": "en-US"}) as rd:
            self.assertEqual(self.call("user", PNG, hdr)[0], 403)
            self.assertEqual(rd.call_count, 0)
            st, got = self.call("contracts", PNG, hdr)
            self.assertEqual((st, got["text"]), (200, "Hello world"))
            self.assertEqual(self.call("admin", PNG, hdr)[0], 200)

    def test_the_header_is_required(self):
        with mock.patch.object(ppm_ocr, "read", side_effect=AssertionError("must not run")):
            self.assertEqual(self.call("contracts", PNG, {})[0], 403)

    def test_an_ocr_failure_is_a_clean_error(self):
        with mock.patch.object(ppm_ocr, "read", side_effect=ApiError(415, "That is not a PNG, JPEG, GIF, BMP or TIFF picture.")):
            st, got = self.call("contracts", b"nope", {"X-PPM": "1", "X-PPM-Filename": "x.png"})
        self.assertEqual(st, 415)
        self.assertIn("picture", got["error"])


if __name__ == "__main__":
    unittest.main()
