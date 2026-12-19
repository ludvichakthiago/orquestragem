"""Isolated dashboard probes, with no changes to installed policies or WSL."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import metricas as m


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(m, "_POLICY", self.root / "preload.json"))
        self.enterContext(patch.object(m, "_USAGE", self.root / "usage.json"))
        self.enterContext(patch.object(m, "_WSL_CONFIG", self.root / ".wslconfig"))
        self.run_probe = self.enterContext(patch.object(m, "_run", return_value=""))

    def test_modes_are_atomic_and_restricted(self):
        self.assertIsNone(m._mode())
        self.assertFalse(m.set_mode("both"))
        (self.root / "hermes-vram.ps1").touch()
        self.assertEqual(m._mode(), "manager")
        for mode in ("both", "demand", "manager"):
            self.assertTrue(m.set_mode(mode))
            self.assertEqual(m._mode(), mode)
        for bad in ("CUSTOM", "manager; exit", None, {}, True):
            self.assertFalse(m.set_mode(bad))
        with patch.object(m.os, "replace", side_effect=PermissionError()):
            self.assertFalse(m.set_mode("both"))
        self.assertEqual(m._mode(), "manager")
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_usage_only_has_whitelisted_values(self):
        usage = {"series": {
            "local|copilot|PRIVATE|Chat": {"windowMinutes": 43200, "points": [[10, 0, 100]]},
            "local|codex|PRIVATE|weekly": {"windowMinutes": 10080,
                                          "points": [[10, 5, 100], [20, 12.5, 100], [30, 105, 100]]},
            "local|PRIVATE|default|session": {"windowMinutes": 300, "points": [[25, 1, 200]]},
            "local|codex|PRIVATE|PRIVATE": {"windowMinutes": 300, "points": [[15, 33, None]]},
            "local|copilot|PRIVATE|Completions": {"windowMinutes": 43200, "points": [[10, 0, 100]]},
        }}
        m._USAGE.write_text(json.dumps(usage), encoding="utf-8")
        windows = m._quotas()
        self.assertEqual(len(windows), 4)
        self.assertNotIn("PRIVATE", json.dumps(windows))
        self.assertEqual(windows[0], {"provider": "codex", "kind": "weekly", "at": 20,
                                      "percent": 12.5, "reset": 100, "window": 10080})
        self.assertIsNone(windows[1]["kind"])
        self.assertEqual({w["kind"] for w in windows[2:]}, {"chat", "completions"})

    def test_missing_and_malformed(self):
        for bad in (b"{", b"null", b'{"series":{"x":null}}', b"\xff"):
            m._USAGE.write_bytes(bad)
            m._POLICY.write_bytes(bad)
            m._WSL_CONFIG.write_bytes(bad)
            self.assertEqual(m._quotas(), [])
            self.assertIsNone(m._wsl())
            self.assertIsNone(m._mode())
        self.assertIsNone(m._gpu())

    def test_no_wsl_start(self):
        m._WSL_CONFIG.write_text("[wsl2]\nmemory=12GB\n", encoding="utf-8")
        self.assertIsNone(m._wsl())
        for amount in ("8.388.608 K", "8,388,608 K", "8 388 608 K"):
            self.run_probe.return_value = f'"vmmemWSL","123","Services","0","{amount}"'
            self.assertEqual(m._wsl(), {"usedMB": 8192, "totalMB": 12288})
        for call in self.run_probe.call_args_list:
            self.assertEqual(call.args[0], "tasklist")

    def test_gpu_first_device(self):
        self.run_probe.return_value = "18\n78"
        self.assertEqual(m._gpu(), 18)
        for value in ("N/A", "101", "NaN", "-5"):
            self.run_probe.return_value = value
            self.assertIsNone(m._gpu())

    def test_cpu_delta(self):
        def read_times(idle, kernel, user):
            for target, value in zip((idle, kernel, user), next(samples)):
                target._obj.value = value
            return 1
        samples = iter([(100, 130, 40), (120, 165, 85)])
        with patch.object(m, "_last_times", None), patch.object(m.os, "name", "nt"), \
                patch.object(m.ctypes, "windll", create=True) as lib:
            lib.kernel32.GetSystemTimes.side_effect = read_times
            self.assertIsNone(m._cpu())
            self.assertEqual(m._cpu(), 75.0)


if __name__ == "__main__":
    unittest.main()
