"""Tests use a disposable loopback server, no real GitHub or login calls."""
import http.client
import json
import subprocess
import time
from time import monotonic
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
        with patch.object(panel.subprocess, "check_output", return_value=b"1 1 0\r\n"):
            self.assertTrue(panel.hermes()["online"])
        with patch.object(panel.subprocess, "check_output", return_value=b"1 0 0\r\n"):
            self.assertFalse(panel.hermes()["online"])
        with patch.object(panel.subprocess, "check_output", return_value=b"0 0 1\r\n"):
            self.assertTrue(panel.hermes()["online"])

    def test_one_cim_query_covers_monitor_gateway_and_hermes(self):
        with patch.object(panel.subprocess, "check_output", return_value=b"1 2 0\r\n") as call:
            self.assertEqual(panel.processes(), {"vram": 1, "gateway": 2, "hermesExe": 0})
        self.assertEqual(call.call_count, 1)
        script = call.call_args[0][0][-1]
        for needle in ("hermes-vram", "hermes_cli", "gateway", "hermes.exe"):
            self.assertIn(needle, script)
        monitor = panel.compose_monitor({"task": "ready", "coderBridge": True}, {"vram": 1, "gateway": 2, "hermesExe": 0},
                                        {"online": True, "models": [{"name": "qwen2.5-coder:14b"}]},
                                        {"usedMB": 1000, "totalMB": 24000})
        self.assertEqual((monitor["task"], monitor["running"], monitor["gateway"], monitor["model"],
                          monitor["coderReady"], monitor["coderFreeMB"], monitor["coderBridge"]),
                         ("running", True, "running", "qwen2.5-coder:14b", True, 23000, True))
        stopped = panel.compose_monitor({}, {"vram": 0, "gateway": 0, "hermesExe": 0},
                                        {"online": False, "models": []}, None)
        self.assertEqual((stopped["gateway"], stopped["running"], stopped["coderFreeMB"]), ("stopped", False, None))
        self.assertEqual(panel.compose_monitor({}, None, {}, None)["gateway"], "unknown")


class SnapshotTests(unittest.TestCase):
    """Real probes: no `hermes gateway status`, one nvidia-smi, one CIM query; cache with TTL."""

    def test_status_never_runs_hermes_gateway_status(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append([str(a) for a in args])
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        def fake_check_output(args, **kwargs):
            calls.append([str(a) for a in args])
            return b"1 1 0" if "powershell.exe" in str(args[0]) else b""

        with patch.object(panel.subprocess, "run", fake_run), \
                patch.object(panel.subprocess, "check_output", fake_check_output), \
                patch.object(panel, "ollama", return_value={"online": False, "models": []}), \
                patch.object(panel, "NVIDIA", "nvidia-smi"), patch.object(panel, "ORCA", "orca"), \
                patch.object(panel, "GH", "gh"), \
                patch.object(panel, "get_login_status", return_value={"state": "idle"}):
            snap = panel.Snapshot({**panel.Snapshot.PROBES, "ollama": (panel.ollama, 5)})
            data = snap.read()
            snap.read()
        self.assertFalse([c for c in calls if "gateway" in c and "status" in c], calls)
        self.assertFalse([c for c in calls if any("hermes.exe" == Path(a).name for a in c[:1])])
        self.assertEqual(sum("nvidia-smi" in c[0] for c in calls), 1)
        self.assertEqual(sum(c[0] == "powershell.exe" for c in calls), 1)
        self.assertFalse([c for c in calls if "tasklist" in c[0].lower()])
        self.assertEqual(data["monitor_status"]["gateway"], "running")
        self.assertTrue(data["hermes"]["online"])
        for key in ("github", "ollama", "gpu", "orca", "hermes", "monitor_status", "loginFlow"):
            self.assertIn(key, data)

    def counting(self, name, ttl, delay=0.0):
        calls = []

        def probe():
            calls.append(monotonic())
            time.sleep(delay)
            return {"n": len(calls)}
        probe.__name__ = name
        return calls, (probe, ttl)

    def wait_idle(self, snap):
        for _ in range(400):
            with snap.lock:
                if not snap.running:
                    return
            time.sleep(0.01)
        self.fail("refresh did not finish")

    def test_ttl_per_probe(self):
        fast_calls, fast = self.counting("gpu", 0.2)
        slow_calls, slow = self.counting("task", 60)
        snap = panel.Snapshot({"gpu": fast, "task": slow})
        with patch.object(panel, "get_login_status", return_value={"state": "idle"}):
            snap.read()
            snap.read()
            self.assertEqual((len(fast_calls), len(slow_calls)), (1, 1))
            time.sleep(0.3)
            snap.read()
            self.wait_idle(snap)
            snap.read()
        self.assertEqual((len(fast_calls), len(slow_calls)), (2, 1))
        self.assertTrue(all(isinstance(v, float) for v in snap.read()["ages"].values()))
        self.assertEqual(set(panel.Snapshot.PROBES), {"github", "ollama", "gpu", "orca", "processes", "task"})
        ttl = {name: t for name, (_, t) in panel.Snapshot.PROBES.items()}
        self.assertTrue(15 <= ttl["processes"] <= 30 and ttl["gpu"] <= 5 and ttl["task"] >= 60 and ttl["orca"] >= 30)

    def test_slow_probe_does_not_block_request(self):
        calls, slow = self.counting("orca", 0.05, delay=1.5)
        snap = panel.Snapshot({"orca": slow})
        with patch.object(panel, "get_login_status", return_value={"state": "idle"}):
            snap.read()                      # first reading waits once
            time.sleep(0.1)                  # now stale
            start = monotonic()
            data = snap.read()               # serves the last value, refresh in background
            elapsed = monotonic() - start
            self.assertLess(elapsed, 0.3)
            self.assertEqual(data["orca"], {"n": 1})
            self.assertGreaterEqual(data["ages"]["orca"], 0.1)
            snap.read()                      # no second refresh while one is running
            with snap.lock:
                self.assertEqual(list(snap.running), ["orca"])
            self.wait_idle(snap)
            self.assertEqual(len(calls), 2)
            self.wait_idle(snap)
            self.assertEqual(snap.read()["orca"], {"n": 2})

    def test_failed_probe_keeps_json_shape(self):
        def broken():
            raise RuntimeError("C:/secret")
        snap = panel.Snapshot({name: (broken, 60) for name in panel.Snapshot.PROBES})
        with patch.object(panel, "get_login_status", return_value={"state": "idle"}):
            data = snap.read()
        self.assertNotIn("secret", json.dumps(data))
        self.assertEqual(data["monitor_status"]["gateway"], "unknown")
        self.assertFalse(data["orca"]["online"] or data["ollama"]["online"] or data["hermes"]["online"])
        self.assertIsNone(data["github"]["login"])

if __name__ == "__main__":
    unittest.main()
