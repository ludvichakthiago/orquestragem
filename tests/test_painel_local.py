"""Tests use a disposable loopback server, no real GitHub or login calls."""
import http.client
import json
import subprocess
import tempfile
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


class PeerCheckTests(unittest.TestCase):
    """ORQUESTRAGEM_PEER_CHECK=1: a non-owner peer only reaches /api/health and the agent API."""
    TOKEN = "t" * 43

    @classmethod
    def setUpClass(cls):
        cls.server = panel.ThreadingHTTPServer((panel.HOST, 0), panel.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.enterContext(patch.dict(panel.os.environ, {"ORQUESTRAGEM_PEER_CHECK": "1"}))
        self.owner = self.enterContext(patch.object(panel.peer_identity, "is_owner", return_value=False))
        self.agent = self.enterContext(patch.object(panel.controle, "agent_control", return_value={"ok": 1}))
        self.control = self.enterContext(patch.object(panel.controle, "control", return_value={"owner": 1}))
        self.enterContext(patch.object(panel.saude, "snapshot", return_value={"health": 1}))
        self.enterContext(patch.object(panel.SNAPSHOT, "read", return_value={"status": 1}))
        self.post = self.enterContext(patch.object(panel.painel_acoes, "post", return_value={"done": 1}))
        self.enterContext(patch.object(panel, "handle_login",
                                       lambda handler: handler.send_json({"state": "test"}, 202)))

    def request(self, path, method="GET", body=None, **headers):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=4)
        try:
            conn.request(method, path, body=body, headers={"Host": panel.ADDRESS, **headers})
            res = conn.getresponse()
            return res.status, res.read(), res.getheader("Set-Cookie")
        finally:
            conn.close()

    def agent_post(self, body=b'{"action":"task_plan"}', **headers):
        base = {"X-Painel": "1", "Origin": panel.ORIGIN, "Content-Type": "application/json",
                "X-Orq-Agente": "hermes", "Authorization": "Bearer " + self.TOKEN}
        base.update(headers)
        return self.request("/api/control", "POST", body, **{k: v for k, v in base.items() if v is not None})

    def test_non_owner_reaches_health_only(self):
        self.assertEqual(self.request("/api/health")[:2], (200, b'{"health": 1}'))
        nav = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        code, _, cookie = self.request("/", **nav)
        self.assertEqual((code, cookie), (403, None))
        for path in ("/dashboard.html", "/api/status", "/api/fabrica", "/api/fabrica/tarefa?task=x"):
            self.assertEqual(self.request(path)[0], 403, path)
        owner_post = {"X-Painel": "1", "Origin": panel.ORIGIN, "Content-Type": "application/json"}
        for path in sorted(panel.painel_acoes.POST_PATHS) + ["/api/vision", "/api/github/login", "/api/control"]:
            self.assertEqual(self.request(path, "POST", b"{}", **owner_post)[0], 403, path)
        self.post.assert_not_called()
        self.control.assert_not_called()

    def test_agent_api_requires_credentials(self):
        self.assertEqual(self.agent_post(Authorization=None)[0], 403)
        self.assertEqual(self.agent_post(**{"X-Orq-Agente": None})[0], 403)
        self.assertEqual(self.agent_post(Authorization="Basic abc")[0], 403)
        self.assertEqual(self.agent_post(**{"X-Orq-Agente": "bad/name"})[0], 403)
        self.assertEqual(self.agent_post(Origin="https://evil.invalid")[0], 403)
        self.agent.assert_not_called()
        code, body, _ = self.agent_post()
        self.assertEqual((code, json.loads(body)), (200, {"ok": 1}))
        self.agent.assert_called_once_with({"action": "task_plan"}, "hermes", self.TOKEN)
        # vision and other paths stay closed even with valid agent headers
        self.assertEqual(self.request("/api/vision", "POST", b"x", **{
            "X-Painel": "1", "Origin": panel.ORIGIN, "Content-Type": "image/png",
            "X-Orq-Agente": "hermes", "Authorization": "Bearer " + self.TOKEN})[0], 403)

    def test_agent_refusal_is_403(self):
        self.agent.side_effect = panel.controle.AgentRefused("Operação exclusiva do dono.")
        code, body, _ = self.agent_post(b'{"action":"send"}')
        self.assertEqual(code, 403)
        self.assertIn("dono", json.loads(body)["error"])
        self.control.assert_not_called()

    def test_owner_keeps_everything(self):
        self.owner.return_value = True
        self.assertEqual(self.request("/api/status")[0], 200)
        code, _, cookie = self.request("/", **{"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
        self.assertEqual(code, 200)
        self.assertIsNotNone(cookie)
        code, body, _ = self.request("/api/control", "POST", b'{"action":"send"}', **{
            "X-Painel": "1", "Origin": panel.ORIGIN, "Content-Type": "application/json"})
        self.assertEqual((code, json.loads(body)), (200, {"owner": 1}))
        self.agent.assert_not_called()

    def test_without_flag_nothing_changes(self):
        with patch.dict(panel.os.environ, {"ORQUESTRAGEM_PEER_CHECK": ""}):
            self.assertEqual(self.request("/api/status")[0], 200)
            code, body, _ = self.agent_post(b'{"action":"send"}')
            self.assertEqual((code, json.loads(body)), (200, {"owner": 1}))
        self.owner.assert_not_called()
        self.agent.assert_not_called()


class RemoteReadOnlyTests(unittest.TestCase):
    """tailscale serve: an allowed remote Host reads only; it never becomes the owner."""
    REMOTE = "thiago.tail964b2e.ts.net"
    NAV = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}

    @classmethod
    def setUpClass(cls):
        cls.server = panel.ThreadingHTTPServer((panel.HOST, 0), panel.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.enterContext(patch.object(panel, "REMOTE_FILE", Path(__file__).with_name("nao-existe.json")))
        env = {k: v for k, v in panel.os.environ.items()
               if k not in ("ORQUESTRAGEM_REMOTE_HOSTS", "ORQUESTRAGEM_REMOTE_LOGIN", "ORQUESTRAGEM_PEER_CHECK")}
        self.enterContext(patch.dict(panel.os.environ, env, clear=True))
        self.enterContext(patch.object(panel.saude, "snapshot", return_value={"health": 1}))
        self.enterContext(patch.object(panel.SNAPSHOT, "read", return_value={
            "github": {}, "ollama": {}, "orca": {}, "loginFlow": {"state": "pending", "code": "ABCD-1234"}}))
        self.enterContext(patch.object(panel.controle, "overview", return_value={
            "metrics": {}, "usage": {}, "projects": ["p"], "installed": [], "handoff": {"secret": 1}}))
        self.enterContext(patch.object(panel.fabrica_status, "snapshot", return_value={"counts": {}}))
        self.enterContext(patch.object(panel.contract_runtime, "store", return_value=object()))
        self.enterContext(patch.object(panel.painel_acoes, "detail", return_value={"task": {}}))
        self.control = self.enterContext(patch.object(panel.controle, "control", return_value={"owner": 1}))
        self.vision = self.enterContext(patch.object(panel.controle, "vision", return_value={"owner": 1}))
        self.post = self.enterContext(patch.object(panel.painel_acoes, "post", return_value={"done": 1}))
        self.login = []
        self.enterContext(patch.object(panel, "handle_login",
                                       lambda handler: (self.login.append(1), handler.send_json({}, 202))))

    def configure(self, hosts=REMOTE, login=None):
        panel.os.environ["ORQUESTRAGEM_REMOTE_HOSTS"] = hosts
        if login is not None:
            panel.os.environ["ORQUESTRAGEM_REMOTE_LOGIN"] = login

    def request(self, path, method="GET", body=None, host=REMOTE, **headers):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=4)
        try:
            conn.request(method, path, body=body, headers={"Host": host, **headers})
            res = conn.getresponse()
            return res.status, res.read(), res.getheader("Set-Cookie")
        finally:
            conn.close()

    def ts(self, **extra):
        """Headers as tailscale serve sends them for a tailnet user."""
        return {"Tailscale-User-Login": "dono@example.com", "Tailscale-User-Name": "Dono",
                "X-Forwarded-For": "100.64.0.2", "X-Forwarded-Proto": "https", **extra}

    def owner_posts(self, **headers):
        base = {"X-Painel": "1", "Content-Type": "application/json", **headers}
        paths = sorted(panel.painel_acoes.POST_PATHS) + ["/api/control", "/api/vision", "/api/github/login"]
        return [(path, self.request(path, "POST", b'{"action":"send"}', **base)[0]) for path in paths]

    def assert_no_writes(self):
        self.post.assert_not_called()
        self.control.assert_not_called()
        self.vision.assert_not_called()
        self.assertEqual(self.login, [])

    def test_remote_host_without_config_refused(self):
        for path in ("/", "/api/status", "/api/fabrica", "/api/health"):
            self.assertEqual(self.request(path, **self.ts(), **self.NAV)[0], 403, path)
            self.assertEqual(self.request(path, **self.NAV)[0], 403, path)
        self.assertTrue(all(code == 403 for _, code in self.owner_posts(**self.ts())))
        self.assert_no_writes()

    def test_remote_get_reads_without_owner_session(self):
        self.configure()
        code, body, cookie = self.request("/", **self.ts(), **self.NAV)
        self.assertEqual((code, cookie), (200, None))
        self.assertIn(b'<html data-remoto="1" ', body)
        self.assertEqual(self.request("/api/health", **self.ts())[:2], (200, b'{"health": 1}'))
        code, body, _ = self.request("/api/status", **self.ts())
        status = json.loads(body)
        self.assertEqual((code, status["loginFlow"], status["remote"]), (200, {}, True))
        self.assertNotIn(b"ABCD", body)
        code, body, _ = self.request("/api/overview", **self.ts())
        self.assertEqual(code, 200)
        self.assertNotIn("handoff", json.loads(body))
        self.assertEqual(self.request("/api/fabrica", **self.ts())[0], 200)
        self.assertEqual(self.request("/api/fabrica/tarefa?task=x", **self.ts())[0], 200)
        self.assertEqual(self.request("/api/status", host=self.REMOTE.upper() + ":443", **self.ts())[0], 200)
        for path in ("/api/control", "/api/fabrica/acao/pedir", "/api/github/login", "/.env"):
            self.assertIn(self.request(path, **self.ts())[0], (403, 404), path)

    def test_remote_post_and_actions_403(self):
        self.configure()
        origin = {"Origin": "https://" + self.REMOTE}
        for path, code in self.owner_posts(**self.ts(**origin)):
            self.assertEqual(code, 403, path)
        # Even a valid local session cookie and the local Origin do not turn a remote Host into the owner.
        for path, code in self.owner_posts(Origin=panel.ORIGIN, Cookie="painel=x"):
            self.assertEqual(code, 403, path)
        self.assert_no_writes()

    def test_remote_guards(self):
        self.configure(self.REMOTE + ",127.0.0.1,localhost,bad host")
        self.assertEqual(panel.remote_config()[0], frozenset({self.REMOTE}))
        for headers in ({"Origin": "https://evil.invalid"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.request("/api/status", **self.ts(**headers))[0], 403, headers)
        # Unknown host, with or without Tailscale headers (DNS rebinding included): refused.
        for host in ("evil.invalid", "thiago.tail964b2e.ts.net.evil.invalid", "100.88.99.26"):
            self.assertEqual(self.request("/api/status", host=host)[0], 403, host)
            self.assertEqual(self.request("/", host=host, **self.ts(), **self.NAV)[0], 403, host)
        # Tailscale identity or proxy headers with the local Host never yield the owner.
        for headers in (self.ts(), {"Tailscale-User-Login": "x"}, {"X-Forwarded-Host": self.REMOTE}):
            code, _, cookie = self.request("/", host=panel.ADDRESS, **headers, **self.NAV)
            self.assertEqual((code, cookie), (403, None), headers)
            self.assertEqual(self.request("/api/control", "POST", b'{"action":"send"}', host=panel.ADDRESS, **{
                "X-Painel": "1", "Origin": panel.ORIGIN, "Content-Type": "application/json", **headers})[0], 403)
        self.assert_no_writes()

    def test_required_tailnet_login(self):
        self.configure(login="dono@example.com")
        self.assertEqual(self.request("/api/status", **self.ts())[0], 200)
        self.assertEqual(self.request("/api/status", **self.ts(**{"Tailscale-User-Login": "outro@example.com"}))[0], 403)
        no_login = {k: v for k, v in self.ts().items() if k != "Tailscale-User-Login"}
        self.assertEqual(self.request("/api/status", **no_login)[0], 403)

    def test_config_file(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        file = folder / "painel-remoto.json"
        file.write_text(json.dumps({"hosts": [self.REMOTE], "owner_login": "dono@example.com"}), encoding="utf-8")
        with patch.object(panel, "REMOTE_FILE", file):
            self.assertEqual(panel.remote_config(), (frozenset({self.REMOTE}), "dono@example.com"))
            self.assertEqual(self.request("/api/status", **self.ts())[0], 200)
            file.write_text("{not json", encoding="utf-8")
            self.assertEqual(panel.remote_config(), (frozenset(), None))
            self.assertEqual(self.request("/api/status", **self.ts())[0], 403)

    def test_peer_check_requires_tailscaled(self):
        self.configure()
        panel.os.environ["ORQUESTRAGEM_PEER_CHECK"] = "1"
        with patch.object(panel.peer_identity, "is_tailscaled", return_value=False), \
                patch.object(panel.peer_identity, "is_owner", return_value=True):
            self.assertEqual(self.request("/api/status", **self.ts())[0], 403)
        with patch.object(panel.peer_identity, "is_tailscaled", return_value=True):
            self.assertEqual(self.request("/api/status", **self.ts())[0], 200)
            self.assertTrue(all(code == 403 for _, code in self.owner_posts(**self.ts())))
        self.assert_no_writes()

    def test_local_host_unchanged_with_remote_config(self):
        self.configure()
        code, body, cookie = self.request("/", host=panel.ADDRESS, **self.NAV)
        self.assertEqual(code, 200)
        self.assertIsNotNone(cookie)
        self.assertNotIn(b"data-remoto", body)
        code, body, _ = self.request("/api/status", host=panel.ADDRESS)
        self.assertEqual(json.loads(body)["loginFlow"]["state"], "pending")
        code, body, _ = self.request("/api/control", "POST", b'{"action":"send"}', host=panel.ADDRESS, **{
            "X-Painel": "1", "Origin": panel.ORIGIN, "Content-Type": "application/json"})
        self.assertEqual((code, json.loads(body)), (200, {"owner": 1}))


if __name__ == "__main__":
    unittest.main()
