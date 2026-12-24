import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))  # nao depende de outro modulo de teste
import gate_signing as gs


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {gs.ENV_KEY: str(self.tmp / 'k')}))
        gs.reset_cache()
        self.addCleanup(gs.reset_cache)
        self.ev = {'id': 'x', 'result': 'pass', 'kind': 'test', 'criterion_ids': ['c1'], 'exit_code': 0}

    def test_valid_and_tamper(self):
        signed = gs.attach(self.ev)
        self.assertTrue(gs.verify(signed))
        self.assertNotIn('extensions', self.ev)
        for field, value in (('result', 'fail'), ('kind', 'review'), ('criterion_ids', []), ('exit_code', 1)):
            bad = copy.deepcopy(signed)
            bad[field] = value
            self.assertFalse(gs.verify(bad), field)

    def test_unsigned_and_other_key(self):
        self.assertFalse(gs.verify(self.ev))
        other = self.tmp / 'other'
        signed = gs.attach(self.ev, gs.load_key(other))
        self.assertFalse(gs.verify(signed))
        self.assertTrue(gs.verify(signed, gs.load_key(other)))

    def test_key_created_once(self):
        path = self.tmp / 'sub' / 'k2'
        first = gs.load_key(path)
        self.assertEqual(len(first), 32)
        self.assertEqual(first, gs.load_key(path))
        with self.assertRaises(FileNotFoundError):
            gs.load_key(self.tmp / 'none', create=False)


if __name__ == '__main__':
    unittest.main()
