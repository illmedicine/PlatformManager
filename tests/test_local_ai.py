import http.server
import json
import os
import sys
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import ppm_ai  # noqa: E402
from ppm_http import ApiError  # noqa: E402


class FakeModel(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeModel.seen.append((self.path, body))
        if body["model"] == "missing":
            out, status = b'{"error":{"message":"model not found"}}', 404
        else:
            out, status = json.dumps({"choices": [{"message": {"content": json.dumps({"summary": "ok", "actions": []})}}]}).encode(), 200
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class LocalModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_the_local_provider_sends_a_chat_request_and_returns_the_text(self):
        p = ppm_ai.make_provider({"enabled": True, "provider": "local", "endpoint": self.url, "model": "qwen2.5:7b-instruct"}, None, os.environ.get)
        self.assertEqual(p.name, "local")
        self.assertEqual(json.loads(p.complete("sys", "user"))["summary"], "ok")
        path, body = FakeModel.seen[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual((body["model"], body["stream"], body["response_format"]), ("qwen2.5:7b-instruct", False, {"type": "json_object"}))
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])

    def test_only_this_pc_is_accepted(self):
        for endpoint in ("http://10.1.2.3:11434", "https://127.0.0.1:11434", "http://evil.example.com:80", "http://127.0.0.1.evil.com:11434", "http://127.0.0.1:11434/x"):
            with self.assertRaises(ApiError, msg=endpoint):
                ppm_ai.make_provider({"enabled": True, "provider": "local", "endpoint": endpoint, "model": "m"}, None, os.environ.get)

    def test_a_model_name_is_required_and_checked(self):
        for model in ("", "has space", "x" * 90, "a;b"):
            with self.assertRaises(ApiError, msg=model):
                ppm_ai.make_provider({"enabled": True, "provider": "local", "endpoint": self.url, "model": model}, None, os.environ.get)

    def test_a_model_that_is_not_installed_gives_a_readable_error(self):
        p = ppm_ai.make_provider({"enabled": True, "provider": "local", "endpoint": self.url, "model": "missing"}, None, os.environ.get)
        with self.assertRaises(ApiError) as ctx:
            p.complete("s", "u")
        self.assertIn("model not found", str(ctx.exception))

    def test_a_model_that_is_not_running_gives_a_readable_error(self):
        p = ppm_ai.make_provider({"enabled": True, "provider": "local", "endpoint": "http://127.0.0.1:19", "model": "m", "timeoutSeconds": 30}, None, os.environ.get)
        with self.assertRaises(ApiError) as ctx:
            p.complete("s", "u")
        self.assertIn("did not answer", str(ctx.exception))

    def test_an_unknown_provider_is_refused_and_disabled_means_none(self):
        with self.assertRaises(ApiError):
            ppm_ai.make_provider({"enabled": True, "provider": "somewhere-else"}, None, os.environ.get)
        self.assertIsNone(ppm_ai.make_provider({"enabled": False, "provider": "local", "endpoint": self.url, "model": "m"}, None, os.environ.get))


if __name__ == "__main__":
    unittest.main()
