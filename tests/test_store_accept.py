"""The privileged completion path: Store.accept re-derives the gate verdict, it never trusts a caller."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

from test_contracts import task
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import attempt_dispatch as dispatch
import attempt_leases
import gate_checks as gc
import quality_gate as gate
import task_admission
import worktrees

DIGEST = {'algorithm': 'sha256', 'value': 'c' * 64}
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

class AcceptTests(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root / 's.sqlite')
        repo = root / 'repo'
        repo.mkdir()
        git(repo, 'init', '-q', '-b', 'main')
        (repo / 'm.py').write_text('x = 1\n')
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'base')
        self.project = str(uuid.uuid4())
        value = task()
        value.update(project_id=self.project, state='draft', dependencies=[], kind='implementation',
                     delivery_decision='pending',
                     acceptance_criteria=[{'id': 'c1', 'description': 'ok', 'required_evidence_kinds': ['test']}])
        self.store.insert('Task', value)
        self.store.transition('Task', value['id'], 'ready', expected_revision=1)
        task_admission.admit(self.store, self.project, value['id'], expected_revision=2,
                             request_id=str(uuid.uuid4()))
        self.task = value['id']
        wt = worktrees.create(repo, root / 'wt', self.task, 1)
        opened = dispatch.open_attempt(self.store, self.project, self.task, executor={'agent': 'codex', 'model': 'm'},
                                       request_id=str(uuid.uuid4()), input_digest=DIGEST,
                                       expected_task_revision=self.store.get(self.task)['revision'])
        self.attempt = opened['attempt']['id']
        dispatch.confirm_dispatch(self.store, self.attempt, expected_revision=1, provider_refs={'s': '1'})
        token = attempt_leases.claim(self.store, self.attempt)['fencing_token']
        (Path(wt['path']) / 'm.py').write_text('x = 2\n')
        git(wt['path'], 'commit', '-qam', 'entrega')
        gc.snapshot_worktree(self.store, self.attempt, wt['path'], wt['base_commit'], author_id='codex')
        gc.run_check(self.store, self.attempt, [PY, 'm.py'], wt['path'], kind='test', criterion_ids=['c1'])
        dispatch.report(self.store, self.attempt, token)
        self.store.transition('Task', self.task, 'validating', self.store.get(self.task)['revision'])

    def revision(self, kind, ident):
        return self.store.get(ident)['revision']

    def test_plain_transition_still_refuses_completion(self):
        with self.assertRaises(ContractError):
            self.store.transition('Task', self.task, 'completed', self.revision('Task', self.task))
        with self.assertRaises(ContractError):
            self.store.transition('Attempt', self.attempt, 'validated', self.revision('Attempt', self.attempt))

    def test_forged_basis_cannot_complete_anything(self):
        fake = {'gate': 'quality_gate', 'version': 1, 'evidence_ids': ['fake'], 'subject_id': 'fake'}
        for kind, ident, target in (('Task', self.task, 'completed'), ('Attempt', self.attempt, 'validated')):
            with self.assertRaises(ContractError):
                self.store.accept(kind, ident, target, self.revision(kind, ident), basis=fake)
        self.assertEqual(self.store.get(self.task)['state'], 'validating')

    def test_gate_verdict_wait_blocks_even_with_a_well_formed_basis(self):
        verdict = gate.evaluate(self.store, self.project, self.task)  # no independent review yet
        self.assertEqual(verdict['decision'], 'wait')
        basis = {'gate': 'quality_gate', 'version': 1, 'evidence_ids': verdict['evidence_ids'] or ['x'],
                 'subject_id': verdict['subject_id']}
        with self.assertRaises(ContractError):
            self.store.accept('Task', self.task, 'completed', self.revision('Task', self.task), basis=basis)

    def test_attempt_cannot_be_validated_before_its_task_is_accepted(self):
        verdict = gate.evaluate(self.store, self.project, self.task)
        basis = {'gate': 'quality_gate', 'version': 1, 'evidence_ids': ['x'], 'subject_id': verdict['subject_id']}
        with self.assertRaises(ContractError):
            self.store.accept('Attempt', self.attempt, 'validated', self.revision('Attempt', self.attempt), basis=basis)

    def test_only_the_gate_completes_and_records_the_basis(self):
        gc.record_review(self.store, self.attempt, 'revisor-local', 'pass', ['c1'], 'ok')
        result = gate.apply(self.store, self.project, self.task)
        self.assertEqual((result['decision'], result['task_state']), ('accept', 'completed'))
        self.assertEqual(self.store.get(self.attempt)['state'], 'validated')
        basis = self.store.acceptances(self.task)[0]['basis']
        self.assertEqual(basis['gate'], 'quality_gate')
        self.assertEqual(self.store.acceptances(self.attempt)[0]['basis'], basis)

    def test_task_definition_is_frozen_after_draft(self):
        task_now = self.store.get(self.task)
        for field, value in (('acceptance_criteria', []), ('kind', 'analysis'), ('requirements', []),
                             ('dependencies', [{'task_id': str(uuid.uuid4()), 'condition': 'completed'}])):
            changed = dict(task_now, revision=task_now['revision'] + 1, **{field: value})
            with self.assertRaises(ContractError):
                self.store.update('Task', changed, expected_revision=task_now['revision'])


if __name__ == '__main__':
    unittest.main()
