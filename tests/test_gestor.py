"""Offline checks for routing, data minimization, fallback and admission."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import gestor as g


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(g, "DB", Path(root) / "state.sqlite"))
        self.enterContext(patch.object(g, "resources", return_value=({g.GEMMA, g.QWEN}, 4000)))
        self.db = g.connect()
        self.addCleanup(self.db.close)

    def test_simple_chat_no_context_or_model_call(self):
        self.assertEqual(g.hook({"extra": {"user_message": "oi"}}), {})
        self.assertEqual(g.hook({"extra": {"model": "other", "user_message": "erro"}}), {})

    def test_image_context_never_echoes_data(self):
        r = g.hook({"extra": {"user_message": [{"type": "image_url", "image_url": "PRIVATE"}]}})
        self.assertIn("--image", r["context"])
        self.assertNotIn("PRIVATE", str(r))
        self.assertEqual(g.run(self.db, task="Analise o layout")["error"], "visual_evidence_required")

    def test_one_verification_nudge(self):
        data = {"hook_event_name": "pre_verify", "cwd":str(g.DB.parent), "extra": {"changed_paths": ["dashboard.html"]}}
        self.assertEqual(g.hook(data)["action"], "continue")
        data["extra"]["attempt"] = 1
        self.assertEqual(g.hook(data), {})

    def test_panel_requires_real_evidence(self):
        root = g.DB.parent
        (root/'dashboard').mkdir()
        (root/'dashboard/controle.py').touch()
        (root/'dashboard.html').touch()
        (root/'tests').mkdir()
        (root/'tests/test_filtro.py').touch()
        data = dict(hook_event_name='pre_verify', cwd=str(root),
                    extra=dict(changed_paths=['dashboard.html'], final_response='teste OK '+'a'*32))
        with patch.object(g.subprocess,'run') as proc:
            proc.return_value.returncode=1
            for i in (0,1):
                data['extra']['attempt']=i
                self.assertIn('--filtro',g.hook(data)['message'])
                self.assertIn('--check',proc.call_args.args[0])
            proc.return_value.returncode=0
            self.assertEqual(g.hook(data),{})
            proc.return_value.returncode=1
            data['extra']['attempt']=2
            self.assertEqual(g.hook(data),{})

    def test_known_test_result_and_recovery_only(self):
        data = {"hook_event_name":"post_tool_call", "tool_input":{"command":"node tests/vram.cjs"},
                "extra":{"result":json.dumps({"output":"PRIVATE", "exit_code":1})}}
        g.hook(data)
        self.assertIn("vram", g.hook({"extra":{"user_message":"corrija o erro"}})["context"])
        data["extra"]["result"] = {"exit_code":0}
        g.hook(data)
        self.assertIsNotNone(g.summary(self.db)["checks"][0]["recovered"])
        self.assertNotIn(b"PRIVATE", g.DB.read_bytes())

    def test_independent_roles_parallel_and_minimal_history(self):
        gate = threading.Barrier(2, timeout=3)
        def fake(model, role, text, bridge):
            gate.wait()
            return dict(model=model, role=role, response="SENSITIVE", input_tokens=7, output_tokens=2)
        with patch.object(g, "analyze", side_effect=fake):
            result=g.run(self.db, task="PRIVATE", category="diagnosis")
        self.assertTrue(result["ok"])
        self.assertEqual(len({r["model"] for r in result["responses"]}), 2)
        status = g.summary(self.db)
        self.assertEqual(status["counts"]["local"], 1)
        self.assertEqual(status["recent"][0]["input_tokens"], 14)
        self.assertNotIn(b"PRIVATE", g.DB.read_bytes())
        self.assertNotIn(b"SENSITIVE", g.DB.read_bytes())

    def test_cold_policy(self):
        self.assertEqual(g.choose("research", {g.QWEN}, 6000, g.QWEN)[0][0], g.SMALL)
        self.assertEqual(g.choose("research", {g.QWEN,g.GEMMA}, 8000, g.QWEN)[0][0], g.QWEN)
        self.assertEqual(g.choose("review", set(), 4000, g.GEMMA)[0][0], g.QWEN)

    def test_escalation_never_dispatches(self):
        with patch.object(g, "analyze", side_effect=TimeoutError) as fn:
            r = g.run(self.db, task="revisar")
            self.assertEqual(r["status"], "failed")
            r = g.run(self.db, task="revisar")
            self.assertEqual(r["status"], "escalate")
            self.assertFalse(r["handoff"]["dispatched"])
            self.assertTrue(r["plan"]["memory"]["risks"])
            self.assertEqual(g.run(self.db, task="revisar")["status"], "escalate")
            self.assertEqual(fn.call_count, 2)

    def test_only_verified_dispatches_count_once(self):
        key = "ctx_12345678"
        info = dict(dispatch=dict(id=key, createdAt="2026-01-01T01:00:00Z",completedAt="2026-01-01T01:00:12Z"),
            worker=dict(dispatchId=key, state="succeeded", startOptions=dict(
                launch=dict(effective=dict(agent="codex")))))
        with patch.object(g.subprocess, "check_output", return_value=json.dumps({"result":info})), \
             patch.object(g.shutil, "which", return_value="orca"):
            self.assertTrue(g.external(self.db, key)["ok"])
            self.assertTrue(g.external(self.db, key)["ok"])
        self.assertEqual(g.summary(self.db)["counts"]["paid"], 1)

    def test_reject_token_without_network(self):
        with self.assertRaises(ValueError), patch.object(g, "ollama") as request:
            g.run(self.db, task="token=EXAMPLE123")
        request.assert_not_called()

    def test_visual_review_must_check_layout(self):
        with patch.object(g, "visual", return_value={"layout_pass":False}):
            self.assertFalse(g.run(self.db, task="compare", html="file")["ok"])


if __name__ == "__main__":
    unittest.main()
