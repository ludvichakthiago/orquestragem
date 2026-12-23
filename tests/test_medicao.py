import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'dashboard'))
import medicao  # noqa: E402


def fake(out):
    return lambda cmd, timeout: out


class MeasureTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(medicao, '_ram', return_value=(8000, 16000))
        p.start()
        self.addCleanup(p.stop)

    def test_ok(self):
        r = medicao.measure(fake('2048, 8192\n'))
        self.assertEqual((r['vram_used_mb'], r['vram_total_mb']), (2048, 8192))
        self.assertEqual((r['ram_used_mb'], r['ram_total_mb']), (8000, 16000))
        self.assertIn('measured_at', r)
        self.assertIn('source', r)

    def test_command_args(self):
        seen = {}

        def run(cmd, timeout):
            seen.update(cmd=cmd, timeout=timeout)
            return '1, 2'
        medicao.measure(run)
        self.assertIn('--format=csv,noheader,nounits', seen['cmd'])
        self.assertLessEqual(seen['timeout'], 10)

    def test_multi_gpu_sum(self):
        r = medicao.measure(fake('100, 1000\n200, 2000\n'))
        self.assertEqual((r['vram_used_mb'], r['vram_total_mb']), (300, 3000))

    def test_invalid_outputs(self):
        for out in ('', 'abc', '1', '1,2,3', 'x, 5', '-1, 5', '9, 5', '1, 0', None, 5, '1.5, 8'):
            self.assertIsNone(medicao.measure(fake(out)), out)

    def test_exception_and_timeout(self):
        def boom(cmd, timeout):
            raise TimeoutError()
        self.assertIsNone(medicao.measure(boom))

    def test_ram_failure_gives_none(self):
        with mock.patch.object(medicao, '_ram', return_value=None):
            self.assertIsNone(medicao.measure(fake('1, 2')))

    def test_no_caller_inputs(self):
        with self.assertRaises(TypeError):
            medicao.measure(fake('1, 2'), vram_used_mb=1)

    def test_values_are_ints(self):
        r = medicao.measure(fake('1, 2'))
        for k in ('vram_used_mb', 'vram_total_mb', 'ram_used_mb', 'ram_total_mb'):
            self.assertIs(type(r[k]), int)


class ExternalTests(unittest.TestCase):
    def test_subtracts(self):
        r = medicao.external_usage({'vram_used_mb': 5000, 'ram_used_mb': 9000},
                                   {'vram_used_mb': 2000, 'ram_used_mb': 3000})
        self.assertEqual(r, {'vram_used_mb': 3000, 'ram_used_mb': 6000, 'clamped': False})

    def test_clamp(self):
        r = medicao.external_usage({'vram_used_mb': 100, 'ram_used_mb': 9000},
                                   {'vram_used_mb': 2000, 'ram_used_mb': 3000})
        self.assertEqual((r['vram_used_mb'], r['ram_used_mb'], r['clamped']), (0, 6000, True))

    def test_rejects_bad_values(self):
        good = {'vram_used_mb': 1, 'ram_used_mb': 1}
        for bad in (True, -1, 1.0, '1', None):
            with self.assertRaises(ValueError):
                medicao.external_usage({'vram_used_mb': bad, 'ram_used_mb': 1}, good)
            with self.assertRaises(ValueError):
                medicao.external_usage(good, {'vram_used_mb': 1, 'ram_used_mb': bad})

    def test_rejects_non_dict(self):
        with self.assertRaises(ValueError):
            medicao.external_usage(None, {})

    def test_feeds_admit_load_shape(self):
        r = medicao.external_usage({'vram_used_mb': 1, 'ram_used_mb': 1},
                                   {'vram_used_mb': 0, 'ram_used_mb': 0})
        self.assertTrue({'vram_used_mb', 'ram_used_mb'} <= set(r))


class RealTests(unittest.TestCase):
    def test_real_optional(self):
        if not medicao._exe():
            self.skipTest('no nvidia-smi')
        r = medicao.measure()
        if r is None:
            self.skipTest('measurement unavailable')
        self.assertLessEqual(r['vram_used_mb'], r['vram_total_mb'])
        self.assertLessEqual(r['ram_used_mb'], r['ram_total_mb'])


if __name__ == '__main__':
    unittest.main()
