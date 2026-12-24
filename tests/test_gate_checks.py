"""Quality-gate evidence producers on temporary databases and Git repositories."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
import uuid

from test_contracts import task
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import gate_checks as gc

DIGEST = {'algorithm': 'sha256', 'value': 'a' * 64}
PY = sys.executable


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=str(cwd),
                          check=True, capture_output=True, text=True).stdout



def _isolate_key(case):
    import gate_signing
    import os
    from unittest import mock
    tmp = Path(case.enterContext(tempfile.TemporaryDirectory()))
    case.enterContext(mock.patch.dict(os.environ, {'ORQUESTRAGEM_GATE_KEY': str(tmp / 'gate.key')}))
    gate_signing.reset_cache()
    case.addCleanup(gate_signing.reset_cache)

class GateChecksTests(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / 'state.sqlite')
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'a.txt').write_text('um\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD').strip()
        t = task()
        t.update(state='draft')
        self.store.insert('Task', t)
        self.project = t['project_id']
        attempt = dict(schema_version=1, id=str(uuid.uuid4()), project_id=self.project,
                       created_at=t['created_at'], revision=1, task_id=t['id'], number=1,
                       executor={'agent': 'codex', 'model': 'm'}, state='prepared', fencing_token=0,
                       idempotency_key='k1', input_digest=DIGEST, provider_refs={})
        self.store.insert('Attempt', attempt)
        self.store.transition('Attempt', attempt['id'], 'dispatched', 1)
        self.attempt = attempt['id']

    def commit(self, text):
        (self.repo / 'a.txt').write_text(text)
        git(self.repo, 'commit', '-qam', 'edit')

    def snap(self, author='codex'):
        return gc.snapshot_worktree(self.store, self.attempt, self.repo, self.base, author_id=author)

    def check(self, code, **kw):
        kw.setdefault('allow_inline', True)  # tests need inline snippets; production calls do not
        return gc.run_check(self.store, self.attempt, [PY, '-c', code], kw.pop('cwd', self.repo),
                            kind=kw.pop('kind', 'test'), criterion_ids=['c1'], **kw)

    def test_inline_code_is_refused_by_default(self):
        self.commit('dois\n')
        self.snap()
        before = self.store.catalog()
        for argv in ([PY, '-c', 'pass'], [PY, '-Ic', 'pass'], ['node', '-e', '1'], ['git', 'config', 'a.b', 'c']):
            with self.assertRaises(ContractError):
                gc.run_check(self.store, self.attempt, argv, self.repo, kind='test', criterion_ids=['c1'])
        self.assertEqual(self.store.catalog(), before)

    def test_reviewer_identity_ignores_case_and_spacing(self):
        self.commit('dois\n')
        self.snap(author='Author-1')
        for who in ('author-1', ' AUTHOR-1 ', 'CODEX', 'codex '):
            with self.assertRaises(ContractError):
                gc.record_review(self.store, self.attempt, who, 'pass', ['c1'], 'ok')

    def test_check_must_run_on_the_deliverable_commit(self):
        self.commit('dois\n')
        self.snap()
        before = self.store.catalog()
        with self.assertRaises(ContractError):  # a directory that is not the deliverable's worktree
            self.check('pass', cwd=self.root)
        (self.repo / 'a.txt').write_text('sujo\n')
        with self.assertRaises(ContractError):  # dirty tree is not the committed deliverable
            self.check('pass')
        git(self.repo, 'checkout', '--', 'a.txt')
        self.commit('tres\n')  # HEAD moved past the snapshot
        with self.assertRaises(ContractError):
            self.check('pass')
        self.assertEqual(self.store.catalog(), before)

    def test_check_that_moves_head_is_discarded(self):
        self.commit('dois\n')
        self.snap()
        code = ("import subprocess;subprocess.run(['git','-c','user.name=t','-c','user.email=t@t',"
                "'commit','-q','--allow-empty','-m','x'],check=True)")
        before = self.store.catalog()
        with self.assertRaises(ContractError):
            self.check(code)
        self.assertEqual(self.store.catalog(), before)

    def test_snapshot_idempotent_and_refuses_dirty(self):
        self.commit('dois\n')
        first = self.snap()
        self.assertEqual(first['kind'], 'deliverable')
        self.assertEqual(first['base_commit'], self.base)
        self.assertTrue(first['location'].startswith('deliverable/%s/' % self.attempt))
        self.assertEqual(self.snap()['id'], first['id'])
        (self.repo / 'a.txt').write_text('sujo\n')
        with self.assertRaises(ContractError):
            self.snap()

    def test_snapshot_requires_active_attempt(self):
        self.commit('x\n')
        other = str(uuid.uuid4())
        with self.assertRaises(ContractError):
            gc.snapshot_worktree(self.store, other, self.repo, self.base, author_id='codex')

    def test_check_without_deliverable_is_refused(self):
        with self.assertRaises(ContractError):
            self.check('pass')

    def test_pass_and_fail_reference_current_deliverable(self):
        self.commit('dois\n')
        first = self.snap()
        ok = self.check('print("ola")')
        self.assertEqual((ok['result'], ok['exit_code'], ok['kind']), ('pass', 0, 'test'))
        self.assertEqual(ok['validator'], {'id': 'gate_checks.run_check', 'version': '1'})
        self.assertEqual(ok['artifact_refs'][0], {'id': first['id'], 'digest': first['digest']})
        self.assertEqual(len(ok['artifact_refs']), 2)
        self.assertIn('ola', gc.get_output_text(self.store, ok['output_ref']))
        self.assertEqual(self.check('print("ola")')['id'], ok['id'])
        bad = self.check('import sys; sys.exit(3)', kind='build')
        self.assertEqual((bad['result'], bad['exit_code']), ('fail', 3))
        self.commit('tres\n')
        second = self.snap()
        newer = self.check('print("ola")')
        self.assertEqual(newer['artifact_refs'][0]['id'], second['id'])
        self.assertNotEqual(newer['id'], ok['id'])
        self.assertEqual(gc.current_deliverable(self.store, self.attempt)['id'], second['id'])

    def test_refused_commands(self):
        self.commit('d\n')
        self.snap()
        for argv in (['python; rm', '-c', 'pass'], ['rm', '-rf', 'x'], ['/bin/python', '-c', 'pass'],
                     [], ['python', ''], ['python', 'a\0b'], ['bash', '-c', 'true']):
            with self.assertRaises(ContractError, msg=str(argv)):
                gc.run_check(self.store, self.attempt, argv, self.root, kind='test', criterion_ids=['c1'])
        with self.assertRaises(ContractError):
            self.check('pass', kind='review')
        with self.assertRaises(ContractError):
            gc.run_check(self.store, self.attempt, [PY, '-c', 'pass'], self.root / 'nao', kind='test', criterion_ids=['c1'])

    def test_timeout_becomes_fail(self):
        self.commit('d\n')
        self.snap()
        ev = self.check('import time; time.sleep(30)', timeout=1)
        self.assertEqual((ev['result'], ev['exit_code']), ('fail', -1))
        self.assertIn('timeout', gc.get_output_text(self.store, ev['output_ref']))

    def test_secret_redacted_and_env_clean(self):
        self.commit('d\n')
        self.snap()
        os.environ['GH_TOKEN'] = 'ghp_SYNTHETIC1234567890abcdef'
        self.addCleanup(os.environ.pop, 'GH_TOKEN', None)
        code = ('import os; print("GH_TOKEN" in os.environ); print("password=hunter2xyz"); '
                'print("ghp_ABCDEFGHIJKLMNOP1234"); print("x" * 20000)')
        ev = self.check(code)
        out = gc.get_output_text(self.store, ev['output_ref'])
        self.assertNotIn('hunter2xyz', out)
        self.assertNotIn('ghp_', out)
        self.assertLessEqual(len(out.encode()), gc.OUTPUT_LIMIT)
        small = self.check('import os; print("GH_TOKEN=" + str("GH_TOKEN" in os.environ)); print("password=hunter2xyz")')
        text = gc.get_output_text(self.store, small['output_ref'])
        self.assertNotIn('hunter2xyz', text)
        self.assertIn('[REDACTED]', text)
        visible = self.check('import os; print("saw", "GH_TOKEN" in os.environ)')
        self.assertIn('saw False', gc.get_output_text(self.store, visible['output_ref']))

    def test_review_rules(self):
        self.commit('d\n')
        deliverable = self.snap(author='autor-x')
        for who in ('autor-x', 'codex'):
            with self.assertRaises(ContractError):
                gc.record_review(self.store, self.attempt, who, 'pass', ['c1'], 'ok')
        with self.assertRaises(ContractError):
            gc.record_review(self.store, self.attempt, 'rev', 'inconclusive', ['c1'], 'ok')
        ev = gc.record_review(self.store, self.attempt, 'revisor', 'pass', ['c1'], 'token=abc12345 bom')
        self.assertEqual((ev['kind'], ev['reviewer_id'], ev['result']), ('review', 'revisor', 'pass'))
        self.assertEqual(ev['validator']['id'], 'gate_checks.record_review')
        self.assertEqual(ev['artifact_refs'][0], {'id': deliverable['id'], 'digest': deliverable['digest']})
        self.assertNotIn('abc12345', gc.get_output_text(self.store, ev['output_ref']))
        again = gc.record_review(self.store, self.attempt, 'revisor', 'pass', ['c1'], 'token=abc12345 bom')
        self.assertEqual(again['id'], ev['id'])


class MaskEquivalenceTests(unittest.TestCase):
    """_mask (linear) deve dar exatamente o mesmo resultado que _SECRET.sub (regra original)."""

    PIECES = ['token', 'TOKEN', 'passwd', 'password', 'secret', 'api_key', 'api-key', 'apikey', 'private_key',
              'authorization', 'credential', 'bearer ', 'Bearer\t', 'ghp_', 'gho_', 'github_pat_', 'sk-',
              'xoxb-', 'AKIA', '-----BEGIN RSA PRIVATE KEY-----', '-----END RSA PRIVATE KEY-----', '=', ':',
              ' ', '\n', '.', '-', '_', 'x', 'X', '9', 'abcdefgh', '12345678', 'é', '/', '+', '~', '"', ';']

    def test_random_texts_match_the_original_rule(self):
        import random
        rnd = random.Random(20261224)
        for _ in range(4000):
            text = ''.join(rnd.choice(self.PIECES) for _ in range(rnd.randint(0, 24)))
            self.assertEqual(gc._mask(text), gc._SECRET.sub('[REDACTED]', text), repr(text))

    def test_known_cases(self):
        for text in ('sk-abcdefgh.token=foo', 'xtoken=abc', 'a.b-c_password: hunter2 tail', 'ghp_abcdefghétoken=1',
                     '-----BEGIN RSA PRIVATE KEY-----\nzzz', 'Bearer abcdefgh.secret=2', 'x' * 500 + 'token=v'):
            self.assertEqual(gc._mask(text), gc._SECRET.sub('[REDACTED]', text), repr(text))

    def test_long_output_is_linear(self):
        import time
        text = ('x' * 20000 + '\n') * 1 + 'y.' * 6000
        start = time.perf_counter()
        masked = gc._mask(text)
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertEqual(masked, text)


if __name__ == '__main__':
    unittest.main()
