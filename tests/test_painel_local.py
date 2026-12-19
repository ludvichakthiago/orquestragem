"""Tests use a disposable loopback server, no real GitHub or login calls."""
import http.client
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import painel_local as panel


class PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = panel.ThreadingHTTPServer((panel.HOST, 0), panel.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, path, method="GET", body=None, **headers):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=4)
        try:
            conn.request(method, path, body=body, headers={"Host": panel.ADDRESS, **headers})
            res = conn.getresponse()
            self.assertEqual(res.getheader("Cache-Control"), "no-store")
            self.assertIsNone(res.getheader("Access-Control-Allow-Origin"))
            return res.status, res.read()
        finally:
            conn.close()

    def test_only_dashboard_served(self):
        code, body = self.request("/")
        self.assertEqual(code, 200)
        self.assertEqual(body, (panel.ROOT / "dashboard.html").read_bytes())
        for path in ("/.env", "/../dashboard.html", "/painel_local.py", "/.git/config"):
            self.assertEqual(self.request(path)[0], 404)

    def test_reject_nonlocal(self):
        for headers in ({"Host": "evil.invalid"}, {"Origin": "null"},
                        {"Origin": "https://evil.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.request("/api/status", **headers)[0], 403)

    @patch.object(panel, "handle_login", lambda handler: handler.send_json({"state": "test"}, 202))
    def test_login_gate(self):
        path = "/api/github/login"
        valid = {"X-Painel": "1", "Origin": panel.ORIGIN}
        for bad in ({}, {"Origin": panel.ORIGIN}, {"X-Painel": "1"},
                    {**valid, "Origin": "https://evil.invalid"}, {**valid, "Host": "evil.invalid"}):
            self.assertEqual(self.request(path, "POST", **bad)[0], 403)
        self.assertEqual(self.request(path, "POST", "nonempty", **valid)[0], 403)
        self.assertEqual(self.request(path, "POST", **valid)[0], 202)

    def test_no_titles_or_transcript(self):
        rows = [{"agent": "hermes", "title": "private", "state": "done", "updatedAt": 3},
                {"agent": "hermes", "lastAssistantMessage": "private", "state": "working"},
                {"agent": "private", "state": "private"}]
        with patch.object(panel, "command", return_value=json.dumps({"result": {"agents": rows}})):
            self.assertEqual(panel.orca(), {"online": True, "agents": [
                {"name": "hermes", "state": "working"}]})

    def test_no_fake_status_when_tools_unavailable(self):
        with patch.object(panel, "command", return_value=""):
            self.assertIsNone(panel.gpu())
            self.assertIsNone(panel.github()["login"])
            self.assertFalse(panel.orca()["online"])
            self.assertFalse(panel.hermes()["online"])


if __name__ == "__main__":
    unittest.main()
