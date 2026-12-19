import io
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import github_login as login


class LoginTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"GH_TOKEN": "", "GITHUB_TOKEN": ""}))
        self.enterContext(patch.object(login.shutil, "which", return_value="mock-gh"))
        self.popen = self.enterContext(patch.object(login.subprocess, "Popen"))
        self.process = self.popen.return_value
        self.process.poll.return_value = 0
        self.process.wait.return_value = 0
        self.process.stdout = io.StringIO("")
        self.enterContext(patch.object(login, "_status", dict(state="idle", code=None, message=None)))

    def test_code_only_in_pending_and_no_duplicate_subprocess(self):
        ready, finish = threading.Event(), threading.Event()

        class Stream(io.StringIO):
            def __iter__(self):
                yield "unrelated PRIVATE-DATA\n"
                yield "! First copy your one-time code: TEST-ABCD\n"
                ready.set()
                finish.wait(timeout=4)

        self.process.stdout = Stream()
        handler = MagicMock()
        worker = threading.Thread(target=login._login)
        with patch.object(login.threading, "Thread", return_value=worker):
            login.handle_login(handler)
        try:
            self.assertEqual(handler.send_json.call_args.kwargs["status"], 202)
            self.assertTrue(ready.wait(2))
            self.assertEqual(login.get_login_status()["code"], "TEST-ABCD")
            self.assertNotIn("PRIVATE-DATA", str(login.get_login_status()))
            login.handle_login(handler)
            self.assertEqual(handler.send_json.call_args.kwargs["status"], 409)
            self.popen.assert_called_once()
            self.assertIn("--web", self.popen.call_args.args[0])
        finally:
            finish.set()
            worker.join(3)
        self.assertEqual(login.get_login_status()["state"], "success")
        self.assertIsNone(login.get_login_status()["code"])

    def test_refusal_no_raw_output(self):
        self.process.wait.return_value = 1
        self.process.stdout = io.StringIO("! First copy your one-time code: ABCD-EFGH\nPRIVATE-DATA")
        login._login()
        state = login.get_login_status()
        self.assertEqual(state["state"], "error")
        self.assertIsNone(state["code"])
        self.assertNotIn("PRIVATE-DATA", str(state))

    def test_no_override_of_environment_credentials(self):
        with patch.dict(os.environ, {"GH_TOKEN": "placeholder"}):
            login._login()
        self.popen.assert_not_called()
        self.assertEqual(login.get_login_status()["state"], "error")

    def test_missing_executable(self):
        self.popen.side_effect = FileNotFoundError()
        login._login()
        self.assertEqual(login.get_login_status()["state"], "error")


if __name__ == "__main__":
    unittest.main()
