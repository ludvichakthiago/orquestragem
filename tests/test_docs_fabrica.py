"""A doc de uso deve citar todos os subcomandos do CLI fabrica."""
import argparse
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import fabrica  # noqa: E402


class DocsTests(unittest.TestCase):
    def test_doc_mentions_every_cli_subcommand(self):
        doc = (ROOT / 'docs' / 'uso-fabrica-motor.md').read_text(encoding='utf-8')
        sub = next(a for a in fabrica.parser()._actions if isinstance(a, argparse._SubParsersAction))
        missing = [name for name in sub.choices if '`%s`' % name not in doc]
        self.assertEqual(missing, [])


if __name__ == '__main__':
    unittest.main()
