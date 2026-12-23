"""End to end: worktree -> deliverable -> real check -> independent review -> gate -> completed."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

from test_contracts import task
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
import attempt_dispatch as dispatch
import attempt_leases as leases
import gate_checks as gc
import quality_gate as gate
import task_admission
import worktrees

DIGEST = {'algorithm': 'sha256', 'value': 'd' * 64}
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

class GateFlowTests(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root / 's.sqlite')
        self.repo = root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'mod.py').write_text('def soma(a, b):\n    return a + b\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.project = str(uuid.uuid4())
        value = task()
        value.update(project_id=self.project, state='draft', dependencies=[], kind='implementation',
                     delivery_decision='pending',
                     acceptance_criteria=[{'id': 'c1', 'description': 'soma funciona',
                                           'required_evidence_kinds': ['test']}])
        self.store.insert('Task', value)
        self.store.transition('Task', value['id'], 'ready', expected_revision=1)
        task_admission.admit(self.store, self.project, value['id'], expected_revision=2,
                             request_id=str(uuid.uuid4()))
        self.task = value['id']
        self.wt = worktrees.create(self.repo, root / 'wt', self.task, 1)
        self.attempt = self.open_attempt(root)

    def open_attempt(self, root):
        opened = dispatch.open_attempt(self.store, self.project, self.task, executor={'agent': 'codex', 'model': 'm'},
                                       request_id=str(uuid.uuid4()), input_digest=DIGEST,
                                       expected_task_revision=self.store.get(self.task)['revision'])
        aid = opened['attempt']['id']
        dispatch.confirm_dispatch(self.store, aid, expected_revision=1, provider_refs={'s': '1'})
        self.token = leases.claim(self.store, aid)['fencing_token']
        return aid

    def deliver(self, body):
        path = Path(self.wt['path'])
        (path / 'mod.py').write_text(body)
        git(path, 'commit', '-qam', 'entrega')
        return gc.snapshot_worktree(self.store, self.attempt, path, self.wt['base_commit'], author_id='codex')

    def test_good_delivery_is_completed_by_the_gate_only(self):
        self.deliver('def soma(a, b):\n    return a + b\n\nassert soma(2, 3) == 5\n')
        gc.run_check(self.store, self.attempt, [PY, 'mod.py'], self.wt['path'], kind='test', criterion_ids=['c1'])
        dispatch.report(self.store, self.attempt, self.token)
        self.assertEqual(gate.evaluate(self.store, self.project, self.task)['decision'], 'wait')  # sem revisao
        gc.record_review(self.store, self.attempt, 'revisor-local', 'pass', ['c1'], 'ok')
        done = gate.apply(self.store, self.project, self.task)
        self.assertEqual((done['decision'], done['task_state']), ('accept', 'completed'))
        self.assertEqual(self.store.get(self.attempt)['state'], 'validated')
        self.assertTrue(self.store.acceptances(self.task))
        self.assertTrue(gate.apply(self.store, self.project, self.task)['replay'])

    def test_failing_test_triggers_repair_not_completion(self):
        self.deliver('def soma(a, b):\n    return a - b\n\nassert soma(2, 3) == 5\n')
        gc.run_check(self.store, self.attempt, [PY, 'mod.py'], self.wt['path'], kind='test', criterion_ids=['c1'])
        gc.record_review(self.store, self.attempt, 'revisor-local', 'pass', ['c1'], 'parece ok')
        dispatch.report(self.store, self.attempt, self.token)
        result = gate.apply(self.store, self.project, self.task)
        self.assertEqual((result['decision'], result['task_state']), ('repair', 'ready'))
        self.assertEqual(self.store.get(self.attempt)['state'], 'failed')
        self.assertNotEqual(self.store.get(self.task)['state'], 'completed')

    def test_new_commit_after_review_makes_old_evidence_stale(self):
        self.deliver('def soma(a, b):\n    return a + b\n\nassert soma(2, 3) == 5\n')
        gc.run_check(self.store, self.attempt, [PY, 'mod.py'], self.wt['path'], kind='test', criterion_ids=['c1'])
        gc.record_review(self.store, self.attempt, 'revisor-local', 'pass', ['c1'], 'ok')
        self.deliver('def soma(a, b):\n    return 0\n')  # entrega alterada depois da revisao
        dispatch.report(self.store, self.attempt, self.token)
        verdict = gate.evaluate(self.store, self.project, self.task)
        self.assertEqual(verdict['decision'], 'wait')
        self.assertTrue(verdict['stale'])
        self.assertNotEqual(self.store.get(self.task)['state'], 'completed')


if __name__ == '__main__':
    unittest.main()
