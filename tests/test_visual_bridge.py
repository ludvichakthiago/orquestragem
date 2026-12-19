"""Offline regression tests. Do not contact Ollama or use real image attachments."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ollama_direto as bridge
import revisao_visual as review


class VisualBridge(unittest.TestCase):
    def test_reject_paths_before_processing(self):
        forbidden = [
            "../secret.png", "https://example.invalid/user.jpg",
            "C:/Users/user/Pictures/x.png", str(bridge.ATTACHMENTS / "x.png"),
            str(bridge.INBOX / "auth.png"), str(bridge.INBOX / ("a" * 32 + ".svg")),
            "C:/Projects/key/password.png", "C:/Projects/site/../data.webp",
        ]
        with patch.object(bridge, "normalize_image") as normalize:
            for candidate in forbidden:
                with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                    bridge.read_image(candidate)
            normalize.assert_not_called()

    def test_registered_inbox_only(self):
        file = bridge.INBOX / ("2fa" + "a" * 29 + ".png")
        with patch.object(bridge, "read_local", return_value=b"source") as read, \
                patch.object(bridge, "normalize_image", return_value=b"scrubbed") as clean:
            self.assertEqual(bridge.read_image(str(file)), b"scrubbed")
            self.assertIn(bridge.INBOX, read.call_args.args[1])
            clean.assert_called_once_with(b"source")

    def test_reject_incompatible_inputs(self):
        for flags in [
            ["--receipt", "f" * 32, "--image", "-"],
            ["--image", "-", "--image", "-"],
            ["--image", "a"] * 4,
            ["--question", "password=test-value-123", "--image", "-"],
            ["--file", "sample.py", "--image", "-"],
        ]:
            with patch.object(sys, "argv", ["ollama_direto.py", *flags]), \
                    self.subTest(flags=flags), self.assertRaises(ValueError):
                bridge.main()

    def test_stdin_image_without_question(self):
        with patch.object(sys, "argv", ["bridge", "--image", "-"]), \
                patch.object(sys, "stdin", MagicMock(buffer=io.BytesIO(b"raw"))), \
                patch.object(bridge, "normalize_image", return_value=b"jpeg"), \
                patch.object(bridge, "generate", return_value={"receipt":{"id":"x"}}) as call, \
                patch.object(bridge, "receipt_store"):
            bridge.main()
            self.assertIn("intenção", call.call_args.args[0])
            self.assertEqual(call.call_args.args[1], [b"jpeg"])

    def test_requests_and_receipt_privacy(self):
        for images in ([], [b"image1"], [b"image1", b"image2", b"image3"]):
            with self.subTest(count=len(images)), \
                    patch.object(bridge.http.client, "HTTPConnection") as http:
                conn = http.return_value
                response = conn.getresponse.return_value.__enter__.return_value
                response.status = 200
                data = dict(model=bridge.MODEL, done=True, done_reason="stop",
                            prompt_eval_count=100, eval_count=7, total_duration=100,
                            load_duration=2, prompt_eval_duration=10, eval_duration=20)
                if images:
                    data["message"] = {"content":"visual_ok"}
                else:
                    data["response"] = "text_ok"
                response.read.return_value = json.dumps(data).encode()
                result = bridge.generate("private question", images)
                self.assertEqual(http.call_args.args[:2], ("127.0.0.1", 11434))
                method, url, body, _ = conn.request.call_args.args
                self.assertEqual(method, "POST")
                self.assertEqual(url, "/api/chat" if images else "/api/generate")
                req = json.loads(body)
                self.assertEqual(req["keep_alive"], "10m")
                self.assertFalse(req["think"])
                if images:
                    self.assertEqual(len(req["messages"][1]["images"]), len(images))
                self.assertEqual(result["receipt"]["image_count"], len(images))
                serialized = json.dumps(result["receipt"])
                for item in ("private question", "image1", "visual_ok", "text_ok"):
                    self.assertNotIn(item, serialized)

    def test_failed_layout_is_distinct_from_successful_inference(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, "HERMES", Path(tmp)), \
                patch.object(sys, "argv", ["review", "--html", "x", "--reference", "y"]), \
                patch.object(bridge, "read_local", return_value=b"<main>Demo</main>"), \
                patch.object(bridge, "read_image", return_value=b"reference"), \
                patch.object(review, "capture", return_value=([b"desktop", b"mobile"],
                    [{"layout_pass":True}, {"layout_pass":False}])), \
                patch.object(bridge, "generate", return_value={
                    "ok":True, "receipt":{"id":"a"*32}, "response":"sample"}) as mock:
            result = review.main()
            self.assertTrue(result["ok"])
            self.assertFalse(result["layout_pass"])
            self.assertEqual(mock.call_args.args[1], [b"reference",b"desktop",b"mobile"])
            prompt = mock.call_args.args[0]
            self.assertIn("Imagem 1 = REFERÊNCIA", prompt)
            self.assertIn("Imagem 2 = CAPTURA REAL. Desktop", prompt)
            self.assertIn("Imagem 3 = CAPTURA REAL. Celular", prompt)
            self.assertIn("Sugestões do modelo, sujeitas a revisão", result["response"])
            stored = bridge.receipt_store("a"*32)
            self.assertEqual(stored["receipt"], result["receipt"])
            self.assertNotIn("sample", json.dumps(stored))


if __name__ == "__main__":
    unittest.main()
