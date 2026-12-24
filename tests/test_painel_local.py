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

    def test_fabrica_endpoint_read_only_and_guarded(self):
        snap = {"counts": {}, "tasks": {}}
        with patch.object(panel.fabrica_status, "snapshot", return_value=snap) as call, \
                patch.object(panel.contract_runtime, "store", return_value=object()):
            code, body = self.request("/api/fabrica")
            self.assertEqual((code, json.loads(body)), (200, snap))
            self.assertEqual(self.request("/api/fabrica?project=nao-existe")[0], 400)
            self.assertEqual(call.call_count, 1)
            for headers in ({"Host": "evil.invalid"}, {"Origin": "https://evil.invalid"},
                            {"Sec-Fetch-Site": "cross-site"}):
                self.assertEqual(self.request("/api/fabrica", **headers)[0], 403)
            self.assertEqual(self.request("/api/fabrica", "POST", **{"X-Painel": "1", "Origin": panel.ORIGIN})[0], 404)

    def test_fabrica_endpoint_failure_is_generic(self):
        with patch.object(panel.fabrica_status, "snapshot", side_effect=RuntimeError("C:/secret")):
            code, body = self.request("/api/fabrica")
        self.assertEqual(code, 503)
        self.assertNotIn(b"secret", body)

    def test_status_endpoint_reads_snapshot(self):
        self.assertIsInstance(panel.SNAPSHOT, panel.Snapshot)
        snap = {"ollama": {}, "orca": {}, "github": {}, "loginFlow": {}}
        with patch.object(panel.SNAPSHOT, "read", return_value=snap):
            code, body = self.request("/api/status")
        self.assertEqual((code, json.loads(body)), (200, snap))

    def test_status_endpoint_failure_is_generic(self):
        with patch.object(panel.SNAPSHOT, "read", side_effect=RuntimeError("C:/secret")):
            code, body = self.request("/api/status")
        self.assertEqual(code, 503)
        self.assertNotIn(b"secret", body)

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
        with patch.object(panel, "command", return_value=""), \
                patch.object(panel.subprocess, "check_output", side_effect=OSError):
            self.assertIsNone(panel.gpu())
            self.assertIsNone(panel.github()["login"])
            self.assertFalse(panel.orca()["online"])
            self.assertFalse(panel.hermes()["online"])

    def test_hermes_online_by_gateway_process(self):
        with patch.object(panel, "command", return_value=""):
            with patch.object(panel.subprocess, "check_output", return_value=b"1\r\n"):
                self.assertTrue(panel.hermes()["online"])
            with patch.object(panel.subprocess, "check_output", return_value=b"0\r\n"):
                self.assertFalse(panel.hermes()["online"])
        with patch.object(panel, "command", return_value='"hermes.exe","1"'):
            self.assertTrue(panel.hermes()["online"])


if __name__ == "__main__":
    unittest.main()
