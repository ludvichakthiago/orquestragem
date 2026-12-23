import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import validar_entrega as validator


class TestEvidence(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.html = self.root/'dashboard.html'
        self.html.write_text('before')
        self.enterContext(patch.multiple(validator, ROOT=self.root, BOOK=self.root/'receipt.json'))

    def test_receipt_bound_to_task_and_content(self):
        self.assertFalse(validator.valid())
        data = dict(ok=True, at=time.time(), digest=validator.digest(), filtro=False, isolated=[])
        validator.BOOK.write_text(json.dumps(data))
        self.assertTrue(validator.valid())
        self.assertFalse(validator.valid(filtro=True))
        self.html.write_text('after')
        self.assertFalse(validator.valid())

    def test_failure_and_expiration(self):
        for ok, age in [(False, 0), (True, 901)]:
            validator.BOOK.write_text(json.dumps(dict(ok=ok, at=time.time()-age,
                                      digest=validator.digest(), filtro=True, isolated=[])))
            self.assertFalse(validator.valid())

    def test_placeholder(self):
        source=self.root/'test_example.py'
        for code in ['self.assertTrue(True)', 'assert True', 'self.assertEqual(1,1)']:
            source.write_text(code)
            with self.assertRaises(ValueError):
                validator.check_assertions(source)
        source.write_text('self.assertEqual(poll(), 1)')
        validator.check_assertions(source)
