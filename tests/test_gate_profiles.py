"""Owner-configured gate profiles: validation and execution without caller argv."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

import test_gate_checks as tgc
from test_gate_checks import git, PY
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contracts import ContractError
import gate_profiles as gp


def doc(profile):
    return {'version': 1, 'projects': {'p': {'t': profile}}}


class ProfileFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.dir / 'gp.json'

    def put(self, value, raw=False):
        self.path.write_text(value if raw else json.dumps(value), encoding='utf-8')

    def test_valid_load_and_get(self):
        self.put(doc({'argv': [PY, '-m', 'unittest'], 'kind': 'build', 'timeout': 5}))
        self.assertEqual(gp.get('p', 't', self.path), {'argv': [PY, '-m', 'unittest'], 'kind': 'build', 'timeout': 5,
                                                       'jobs': 1})
        self.put(doc({'argv': ['node', 'x.js'], 'kind': 'test'}))
        self.assertEqual(gp.get('p', 't', self.path)['timeout'], 300)

    def test_rejections(self):
        bad = [{'argv': ['rm', '-rf', 'x'], 'kind': 'test'}, {'argv': ['powershell', 'x'], 'kind': 'test'},
               {'argv': ['python', '-c', 'pass'], 'kind': 'test'}, {'argv': ['python', 'a\0'], 'kind': 'test'},
               {'argv': ['python', 'a'], 'kind': 'review'}, {'argv': ['python', 'a'], 'kind': 'test', 'x': 1},
               {'argv': ['python', 'a'], 'kind': 'test', 'timeout': 0},
               {'argv': ['python', 'a'], 'kind': 'test', 'timeout': 3601},
               {'argv': ['python', 'a'], 'kind': 'test', 'timeout': True}, {'kind': 'test'}]
        for profile in bad:
            self.put(doc(profile))
            with self.assertRaises(ContractError, msg=profile):
                gp.load(self.path)
        for name in ('Tests', '1a', 'a b', '', 'a' * 33):
            self.put({'version': 1, 'projects': {'p': {name: {'argv': ['python', 'a'], 'kind': 'test'}}}})
            with self.assertRaises(ContractError, msg=name):
                gp.load(self.path)
        for value in ({'version': 2, 'projects': {}}, {'version': 1, 'projects': {}, 'extra': 1}, [], {'version': 1}):
            self.put(value)
            with self.assertRaises(ContractError):
                gp.load(self.path)

    def test_bad_json_duplicates_size_missing(self):
        for text in ('{', '{"version":1,"version":1,"projects":{}}',
                     '{"version":1,"projects":{"p":{"t":{"argv":["python","a"],"kind":"test","kind":"build"}}}}'):
            self.put(text, raw=True)
            with self.assertRaises(ContractError):
                gp.load(self.path)
        self.put('{"version":1,"projects":{},"pad":"' + 'x' * 70000 + '"}', raw=True)
        with self.assertRaises(ContractError):
            gp.load(self.path)
        with self.assertRaises(ContractError):
            gp.load(self.dir / 'missing.json')

    def test_write_default_never_overwrites(self):
        target = self.dir / 'sub' / 'gp.json'
        self.assertTrue(gp.write_default(target))
        self.assertEqual(gp.get('orquestragem', 'vram', target)['argv'], ['node', 'tests/vram.cjs'])
        self.assertEqual(gp.get('orquestragem', 'tests', target)['timeout'], 600)
        target.write_text('custom')
        self.assertFalse(gp.write_default(target))
        self.assertEqual(target.read_text(), 'custom')

    def test_unknown_profile_or_project(self):
        self.put(doc({'argv': ['python', 'a'], 'kind': 'test'}))
        for args in (('p', 'nope'), ('nope', 't'), ('p', None)):
            with self.assertRaisesRegex(ContractError, 'unknown profile'):
                gp.get(*args, self.path)


class RunProfileTests(unittest.TestCase):
    snap = tgc.GateChecksTests.snap

    def setUp(self):
        tgc.GateChecksTests.setUp(self)  # reuse the repo + Attempt fixture without its tests
        (self.repo / 'ok.py').write_text('print("ola")\n')
        (self.repo / 'bad.py').write_text('import sys; sys.exit(3)\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'scripts')
        self.snap()
        self.cfg = self.root / 'gp.json'
        self.cfg.write_text(json.dumps({'version': 1, 'projects': {'p': {
            'good': {'argv': [PY, 'ok.py'], 'kind': 'test', 'timeout': 30},
            'broken': {'argv': [PY, 'bad.py'], 'kind': 'build', 'timeout': 30}}}}))

    def test_pass_and_fail_use_profile_values(self):
        ok = gp.run_profile(self.store, self.attempt, 'p', 'good', self.repo, ['c1'], path=self.cfg)
        self.assertEqual((ok['result'], ok['exit_code'], ok['kind']), ('pass', 0, 'test'))
        bad = gp.run_profile(self.store, self.attempt, 'p', 'broken', self.repo, ['c1'], path=self.cfg)
        self.assertEqual((bad['result'], bad['exit_code'], bad['kind']), ('fail', 3, 'build'))

    def test_caller_cannot_inject_argv_kind_or_timeout(self):
        before = self.store.catalog()
        with self.assertRaises(TypeError):
            gp.run_profile(self.store, self.attempt, 'p', 'good', self.repo, ['c1'], path=self.cfg, argv=['rm'])
        with self.assertRaises(TypeError):
            gp.run_profile(self.store, self.attempt, 'p', 'good', self.repo, ['c1'], path=self.cfg, kind='security')
        with self.assertRaises(ContractError):  # a profile name is not a command
            gp.run_profile(self.store, self.attempt, 'p', 'python -c pass', self.repo, ['c1'], path=self.cfg)
        self.assertEqual(self.store.catalog(), before)


if __name__ == '__main__':
    unittest.main()
