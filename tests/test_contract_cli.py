"""Boundary tests for the offline contract adapter."""
import json
from pathlib import Path
import subprocess
import sys
import unittest


class ContractCliTests(unittest.TestCase):
    def run_cli(self, payload):
        return subprocess.run([sys.executable, "-I", "-B", str(
            Path(__file__).resolve().parents[1] / "scripts/validar_contrato.py"), "Task"],
            input=payload, capture_output=True, timeout=10)

    def test_invalid_input_is_machine_readable_and_does_not_echo_private_data(self):
        result = self.run_cli(b'{"secret":"synthetic-private-data"}')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"], "invalid_contract")
        self.assertNotIn(b"synthetic-private-data", result.stdout + result.stderr)

    def test_duplicate_keys_and_nonfinite_json_are_rejected(self):
        for payload in (b'{"id":1,"id":2}', b'{"id":NaN}'):
            with self.subTest(payload=payload):
                result = self.run_cli(payload)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout)["error"], "invalid_contract")

    def test_payload_limit_is_explicit(self):
        result = self.run_cli(b" " * (1024 * 1024 + 1))
        body = json.loads(result.stdout)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(body["error"], "payload_too_large")
        self.assertEqual(body["limit_bytes"], 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
