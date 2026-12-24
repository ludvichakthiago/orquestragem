"""Offline checks for dashboard controls. Never contact a model or the user's DB."""
from contextlib import closing
import gc
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import controle as panel


class ControlTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(gc.collect)  # Close unreachable SQLite connections before Windows cleanup.
        self.root, self.other, self.state = temp / "app", temp / "other", temp / "state"
        for folder in (self.root, self.other):
            (folder / ".git").mkdir(parents=True)
        self.book = self.state / "local.sqlite"
        self.enterContext(patch.multiple(panel, ROOT=self.root, STATE=self.state,
                                        BOOK=self.book, LOCAL={}, PENDING=set()))
        self.enterContext(patch.object(panel.subprocess, "run", side_effect=AssertionError("process")))
        self.enterContext(patch.object(panel.http.client, "HTTPConnection", side_effect=AssertionError("HTTP")))
        self.enterContext(patch.object(panel.metricas, "set_mode", return_value=False))
        self.metrics = self.enterContext(patch.object(panel.metricas, "collect", return_value={"mode": "manager"}))
        self.ollama = self.enterContext(patch.object(panel, "ollama"))
        self.git = self.enterContext(patch.object(panel, "git", return_value=""))
        self.orca = self.enterContext(patch.object(panel, "orca"))
        self.thread = self.enterContext(patch.object(panel.threading, "Thread"))
        self.enterContext(patch.object(panel.time, "sleep"))

    def test_projects_and_invalid_actions(self):
        (self.root.parent / "plain").mkdir()
        (self.root.parent / ".hidden" / ".git").mkdir(parents=True)
        self.assertEqual(panel.projects(), {"app": self.root, "other": self.other})
        for request in [{"action": "project", "project": "../other"},
                        {"action": "push"}, {"action": "mode", "mode": "invalid"}]:
            with self.assertRaises(ValueError):
                panel.control(request)
        self.git.assert_not_called()
        panel.metricas.set_mode.assert_not_called()

    def test_changes_limit_extensions_hidden_large_and_hardlinks(self):
        file = self.root / "ok.py"
        file.write_text("value=1")
        (self.root / "huge.py").write_bytes(b"x" * 524289)
        (self.root / "copy.py").write_text("private")
        (self.root / "link.py").hardlink_to(self.root / "copy.py")
        self.git.side_effect = ["gone.md\0.env\0../escape.js\0.hidden/s.js\0assets/token.js\0",
                                "ok.py\0huge.py\0x.png\0copy.py\0link.py\0node_modules/pkg.js\0"]
        files = panel.changes(self.root)
        self.assertEqual(set(files), {"gone.md", "ok.py"})
        self.assertEqual(files["gone.md"], "removed")
        self.assertRegex(files["ok.py"], "^[0-9a-f]{64}$")

    def test_diff_approval_bound_to_current_project_and_content(self):
        for folder in (self.root, self.other):
            (folder / "demo.py").write_text("print(3)")
        with patch.object(panel, "changes", return_value={"demo.py": "hash"}):
            first = panel.review(self.root, "demo.py")
            self.assertEqual(first["diff"], "+print(3)")
            self.assertFalse(first["approved"])
            approved = panel.review(self.root, "demo.py", first["digest"])
            self.assertTrue(approved["approved"])
            self.assertFalse(panel.review(self.other, "demo.py")["approved"])
            self.git.return_value = "-print(3)\n+print(9)"
            self.assertFalse(panel.review(self.root, "demo.py")["approved"])
            for name in ("demo.py", "../other/demo.py"):
                with self.assertRaises(ValueError):
                    panel.review(self.root, name, first["digest"])

    def test_review_refuses_private_or_partial_diffs(self):
        with patch.object(panel, "changes", return_value={"test.py": "hash"}):
            for content in ("+password='synthetic-value'\n+public", "+x\n" * 34000,
                            "Binary files a/test.py and b/test.py differ", "bad\0data"):
                self.git.return_value = content
                result = panel.review(self.root, "test.py")
                self.assertIsNone(result["digest"])
                self.assertNotIn("synthetic-value", result["diff"])
                with self.assertRaises(ValueError):
                    panel.review(self.root, "test.py", "old")

    def test_mask_private_lines_and_key_block(self):
        self.assertNotIn("hidden-value", panel.clean("safe\nAuthorization: Bearer hidden-value"))
        self.assertIn("safe", panel.clean("safe\nsecret = synthetic-value"))
        payload = "-----BEGIN PRIVATE KEY-----\nNOT-A-REAL-KEY\n-----END PRIVATE KEY-----"
        self.assertNotIn("NOT-A-REAL-KEY", panel.clean(payload))
        self.assertNotIn("NOT-A-REAL-KEY", panel.clean(payload.split("-----END")[0]))

    def test_vision_redacts_before_truncation_and_releases_lock(self):
        msg = "x\n"*1999 + "secret=synthetic-value"
        # If truncation occurred before filtering, the first two secret-line
        # characters would remain. The redacted result must end in the mask.
        obj = {"ok": True, "response": msg, "receipt": {"id": "receipt-test"}}
        with patch.object(panel.subprocess, "run") as process:
            process.return_value.stdout = json.dumps(obj)
            result = panel.vision(b"mock-image")
            self.assertTrue(result["response"].endswith("[l"))
            self.assertEqual(result["receipt"], "receipt-test")
            self.assertEqual(process.call_args.kwargs["input"], b"mock-image")
            process.return_value.stdout = '{"ok":false}'
            with self.assertRaises(ValueError):
                panel.vision(b"mock-image")
            self.assertFalse(panel.IMAGE_LOCK.locked())
            with panel.IMAGE_LOCK, self.assertRaises(ValueError):
                panel.vision(b"mock-image")

    def test_database_releases_file_and_rolls_back(self):
        with self.assertRaises(RuntimeError):
            with panel.db() as conn:
                conn.execute("INSERT INTO reviews VALUES ('demo','mock',0)")
                raise RuntimeError("synthetic failure")
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        with panel.db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM reviews").fetchone()[0], 0)
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_models_allowlist_pending_and_preload(self):
        manager, worker = "qwen3.5:9b-hermes-fast", "gemma4:12b-worker-local"
        with self.assertRaises(ValueError):
            panel.model_action("not-local", True)
        self.ollama.assert_not_called()
        self.ollama.return_value = {"models": [{"name": manager}, {"name": worker}, {"name": "foreign"}]}
        self.assertEqual(panel.inventory(), sorted([manager, worker]))
        with self.assertRaises(ValueError):
            panel.model_action(manager, False)
        with panel.IMAGE_LOCK, self.assertRaises(ValueError):
            panel.model_action(worker, False)
        panel.PENDING.add(str(self.root))
        with self.assertRaises(ValueError):
            panel.model_action(worker, False)
        self.assertTrue(all(call.args[0] == "tags" for call in self.ollama.call_args_list))
        panel.PENDING.clear()
        self.ollama.side_effect = [{"models": [{"name": worker}]}, {"done": True}]
        self.assertEqual(panel.model_action(worker, False), {"ok": True})
        self.assertEqual(self.ollama.call_args.args[1]["keep_alive"], 0)

    def test_no_unsafe_or_duplicate_messages(self):
        for msg in ["   ", "/command", "--flag", "a\0b", "token=synthetic-value", None, "x"*3001]:
            with self.assertRaises(ValueError):
                panel.chat(self.root, msg, False)
        self.thread.assert_not_called()
        self.assertFalse(self.book.exists())
        panel.chat(self.root, "Analyze", False)
        with self.assertRaises(ValueError):
            panel.chat(self.root, "Another", False)
        self.thread.assert_called_once()
        self.assertEqual(panel.history(self.other), [])
        panel.PENDING.clear()
        self.assertEqual(panel.history(self.root)[0]["status"], "unknown")

    def test_chat_local_only_scoped_reply_and_history_without_text(self):
        prompt = "Synthetic private request"
        task = panel.chat(self.root, prompt, True)["task"]
        sid = "89bf76b4-97d2-4acd-82b8-1868c43da82d"
        self.orca.side_effect = [{"outcome": {"sessionId": sid}},
            {"entries": [{"role":"user","text":prompt}]},
            {"state":"working","entries":[]},
            {"state": "done", "entries": [{"role": "user", "text": prompt},
             {"role": "assistant", "text": "Public response\nsecret=synthetic-value"}]}]
        with patch.object(panel, "changes", side_effect=[{"a.py":"old"}, {"a.py":"new", "b.md":"new"}]):
            panel.monitor(task, self.root, prompt, True)
        self.assertFalse(panel.PENDING)
        result = panel.control({"action": "poll", "task": task, "project": "app"})
        self.assertIn("Public response", result["reply"])
        self.assertNotIn("synthetic-value", result["reply"])
        self.assertEqual(result["history"][0]["files"], ["a.py", "b.md"])
        self.assertEqual(result["history"][0]["status"], "done")
        self.assertNotIn(prompt, str(result["history"]))
        self.assertNotIn("Public response", str(result["history"]))
        for ref in (task, str(self.root)):
            try:
                response = panel.control({"action": "poll", "task": ref, "project": "other"})
            except ValueError:
                continue
            self.assertFalse(response["reply"])

    def test_long_task_keeps_seen_prompt(self):
        task=panel.chat(self.root,"edit",True)["task"]
        self.orca.side_effect=[
            {"outcome":{"sessionId":"89bf76b4-97d2-4acd-82b8-1868c43da82d"}},
            {"state":"working","entries":[{"role":"user","text":"edit"}]},
            {"state":"done","limited":True,"entries":[{"role":"assistant","text":"result"}]}]
        with patch.object(panel,"changes",return_value={}):
            panel.monitor(task,self.root,"edit",True)
        self.assertEqual(panel.LOCAL[str(self.root),task],"result")

    def test_unverified_claim_is_not_a_success(self):
        (self.root/'dashboard').mkdir()
        (self.root/'dashboard/controle.py').touch()
        (self.root/'dashboard.html').touch()
        task=panel.chat(self.root, "edit", False)["task"]
        panel.LOCAL[str(self.root),task]="APROVADO"
        with patch.object(panel,"changes",return_value={"dashboard.html":"new"}):
            panel.finish(task,self.root,{},'done','')
        self.assertEqual(panel.history(self.root)[0]['status'],'failed')
        self.assertIn("sem validação",panel.LOCAL[str(self.root),task])

    def test_monitor_failure_does_not_expose_exception(self):
        task = panel.chat(self.root, "inspect", False)["task"]
        self.orca.side_effect = RuntimeError("synthetic private exception")
        panel.monitor(task, self.root, "inspect", False)
        self.assertFalse(panel.PENDING)
        history = panel.history(self.root)
        self.assertEqual(history[0]["status"], "unknown")
        self.assertNotIn("synthetic private exception", str(history))

    def test_thread_failure_releases_pending(self):
        self.thread.return_value.start.side_effect = RuntimeError("cannot start")
        with self.assertRaises((RuntimeError, ValueError)):
            panel.chat(self.root, "inspect", False)
        self.assertFalse(panel.PENDING)
        self.assertEqual(panel.history(self.root)[0]["status"], "failed")

    def test_missing_or_broken_usage_ledger(self):
        self.state.mkdir()
        (self.state / "gestor.sqlite").write_bytes(b"invalid")
        self.assertTrue(panel.usage()["unavailable"])

    def test_usage_ledger_counts_successful_routes(self):
        self.assertEqual(panel.usage()["recent"], [])
        self.state.mkdir()
        with closing(sqlite3.connect(self.state / "gestor.sqlite")) as db:
            db.execute("CREATE TABLE runs(created,category,status,route,model,workers,elapsed_ms,"
                       "input_tokens,output_tokens,private)")
            db.executemany("INSERT INTO runs VALUES(1,'demo',?,?,'model',1,42,10,11,'PRIVATE')",
                           [("ok", "local"), ("ok", "free"), ("failed", "paid")])
            db.commit()
        result = panel.usage()
        self.assertEqual(result["counts"], {"local": 1, "free": 1, "paid": 0})
        self.assertEqual((result["input"], result["output"]), (10, 11))
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_workers_exclude_other_projects_and_prompt(self):
        self.orca.return_value = {"workers": [
            {"taskId": "t1", "projection": {"workspace": {"id": "prefix::"+str(self.root)},
              "provider": {"id": "hermes"}, "prompt": "PRIVATE", "usage": {"totalTokens": 71}}},
            {"taskId": "t2", "projection": {"workspace": {"id": str(self.other)}}}]}
        rows = panel.workers(self.root)
        self.assertEqual([r["task"] for r in rows], ["t1"])
        self.assertEqual(rows[0]["tokens"], 71)
        self.assertNotIn("PRIVATE", str(rows))


class AgentControlTests(unittest.TestCase):
    """Remote agent API: registry auth, role x operation matrix, owner-only refusals."""
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(gc.collect)
        self.store = panel.contract_runtime.Store(temp / "s.sqlite")
        self.enterContext(patch.object(panel.contract_runtime, "store", return_value=self.store))
        self.control = self.enterContext(patch.object(panel, "control", return_value={"ok": True}))
        reg = panel.agent_registry.register
        self.tok = {name: reg(self.store, name, roles)["token"] for name, roles in (
            ("gestor", ["gestor"]), ("exec", ["executor"]), ("rev", ["reviewer"]),
            ("chk", ["checker"]), ("boss", ["approver"]))}
        self.catalog = {"a1": {"kind": "Attempt", "data": {"executor": {"agent": "Exec", "model": "m"}}},
                        "a2": {"kind": "Attempt", "data": {"executor": {"agent": "other", "model": "m"}}}}
        self.enterContext(patch.object(self.store, "catalog", return_value=self.catalog))

    def call(self, agent, req, token=None):
        return panel.agent_control(dict(req), agent, self.tok.get(agent) if token is None else token)

    def refused(self, agent, req, token=None):
        with self.assertRaises(panel.AgentRefused) as cm:
            self.call(agent, req, token)
        return str(cm.exception)

    def test_matrix_role_by_operation(self):
        ops = sorted(set().union(*panel.AGENT_OPS.values()) | panel.OWNER_ONLY | {"push"})
        for agent, role in (("gestor", "gestor"), ("exec", "executor"), ("rev", "reviewer"), ("chk", "checker")):
            for op in ops:
                req = {"action": op, "attempt_id": "a1"}
                if op in panel.CHECKER_OPS and role == "checker":
                    continue  # served by check_queue, never by control(): tests/test_check_queue.py
                if op in panel.AGENT_OPS[role] and op not in panel.OWNER_ONLY:
                    self.assertEqual(self.call(agent, req), {"ok": True}, (agent, op))
                else:
                    self.refused(agent, req)
        self.assertFalse(set().union(*panel.AGENT_OPS.values()) & panel.OWNER_ONLY)
        for op in ("task_create", "task_plan", "task_admit", "route", "dispatch", "dispatch_status",
                   "gate_evaluate", "gate_apply", "context_save", "handoff_check", "incident_report", "rule_propose"):
            self.assertIn(op, panel.AGENT_OPS["gestor"])
        names = set(panel.ENGINE_OPS) | set(panel.dispatcher.OPS) | {
            "task_plan", "task_admit", "send", "poll", "reconcile", "mode", "load", "unload", "diff",
            "project", "workers", "overview"} | panel.CHECKER_OPS
        self.assertLessEqual(set().union(*panel.AGENT_OPS.values()) | panel.OWNER_ONLY, names)

    def test_owner_only_refused_for_every_role(self):
        for op in sorted(panel.OWNER_ONLY):
            for agent in self.tok:
                self.assertIn("dono", self.refused(agent, {"action": op}))
        self.control.assert_not_called()

    def test_remote_approver_refused(self):
        self.assertIn("inválida", self.refused("boss", {"action": "task_plan"}))
        self.assertIn("dono", self.refused("gestor", {"action": "gate_apply", "approver_id": "boss"}))
        for op in ("budget_grant", "rule_approve", "package_approve", "rollback"):
            self.refused("boss", {"action": op, "approver_id": "boss", "token": self.tok["boss"]})
        self.control.assert_not_called()

    def test_bad_credentials(self):
        self.assertIn("inválida", self.refused("gestor", {"action": "task_plan"}, token="x" * 43))
        self.assertIn("inválida", self.refused("ghost", {"action": "task_plan"}, token="x" * 43))
        self.control.assert_not_called()

    def test_executor_only_on_own_attempt(self):
        self.assertEqual(self.call("exec", {"action": "attempt_report", "attempt_id": "a1"}), {"ok": True})
        for ident in ("a2", "missing", None, 7):
            self.assertIn("executor", self.refused("exec", {"action": "attempt_report", "attempt_id": ident}))
        self.refused("exec", {"action": "metrics_record", "attempt_id": "a2"})
        self.refused("exec", {"action": "resource_reserve", "attempt_id": "a2"})
        self.assertEqual(self.call("exec", {"action": "resource_usage"}), {"ok": True})

    def test_identity_comes_from_headers(self):
        self.call("rev", {"action": "gate_review", "attempt_id": "a1", "agent_id": "gestor", "token": "forged"})
        sent = self.control.call_args[0][0]
        self.assertEqual((sent["agent_id"], sent["token"]), ("rev", self.tok["rev"]))
        self.call("gestor", {"action": "context_save", "author": "owner", "token": "x"})
        sent = self.control.call_args[0][0]
        self.assertEqual(sent["author"], "gestor")
        self.assertNotIn("token", sent)


if __name__ == "__main__":
    unittest.main()
