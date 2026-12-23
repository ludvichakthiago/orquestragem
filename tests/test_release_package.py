"""Reproducible package + approval bound to the exact artifact (P1.2 C)."""
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
import uuid

from test_contracts import task
from test_gate_flow import git, _isolate_key, DIGEST, PY
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import agent_registry as registry
import attempt_dispatch as dispatch
import attempt_leases as leases
import gate_checks as gc
import release_package
import quality_gate as gate
import task_admission
import worktrees

GOOD = 'def soma(a, b):\n    return a + b\n\nassert soma(2, 3) == 5\n'


class PackagingTests(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        self.enterContext(mock.patch.object(registry, 'ROLES', frozenset({'executor', 'reviewer', 'approver'})))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / 's.sqlite')
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'mod.py').write_text('def soma(a, b):\n    return a + b\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.project = str(uuid.uuid4())
        value = task()
        value.update(project_id=self.project, state='draft', dependencies=[], kind='implementation',
                     delivery_decision='pending',
                     acceptance_criteria=[{'id': 'c1', 'description': 'soma', 'required_evidence_kinds': ['test']}])
        self.store.insert('Task', value)
        self.store.transition('Task', value['id'], 'ready', expected_revision=1)
        task_admission.admit(self.store, self.project, value['id'], expected_revision=2,
                             request_id=str(uuid.uuid4()))
        self.task = value['id']
        self.wt = worktrees.create(self.repo, self.root / 'wt', self.task, 1)
        opened = dispatch.open_attempt(self.store, self.project, self.task, executor={'agent': 'codex', 'model': 'm'},
                                       request_id=str(uuid.uuid4()), input_digest=DIGEST,
                                       expected_task_revision=self.store.get(self.task)['revision'])
        self.attempt = opened['attempt']['id']
        dispatch.confirm_dispatch(self.store, self.attempt, expected_revision=1, provider_refs={'s': '1'})
        self.fence = leases.claim(self.store, self.attempt)['fencing_token']
        path = Path(self.wt['path'])
        (path / 'mod.py').write_text(GOOD)
        git(path, 'commit', '-qam', 'entrega')
        gc.snapshot_worktree(self.store, self.attempt, path, self.wt['base_commit'], author_id='codex')
        gc.run_check(self.store, self.attempt, [PY, 'mod.py'], self.wt['path'], kind='test', criterion_ids=['c1'])
        gc.record_review(self.store, self.attempt, 'revisor-local', 'pass', ['c1'], 'ok')
        dispatch.report(self.store, self.attempt, self.fence)

    def complete(self):
        self.assertEqual(gate.apply(self.store, self.project, self.task)['task_state'], 'completed')

    def package(self, out='pk'):
        return release_package.build_package(self.store, self.project, self.repo, self.task, out_dir=self.root / out)

    def approver(self, name='aprovador-1'):
        return registry.register(self.store, name, ['approver'])

    def test_build_is_reproducible(self):
        self.complete()
        first = self.package('a')
        second = self.package('b')
        self.assertEqual(first['digest'], second['digest'])
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(first['kind'], 'package')
        self.assertEqual(first['commit'], self.store.get(first['id'])['commit'])
        with tarfile.open(self.root / 'a' / self.task / (first['commit'][:12] + '.tar')) as tar:
            members = tar.getmembers()
        self.assertEqual([m.name for m in members], sorted(m.name for m in members))
        self.assertTrue(all((m.mtime, m.uid, m.gid) == (0, 0, 0) for m in members))

    def test_incomplete_task_refused(self):
        with self.assertRaisesRegex(ContractError, 'not completed'):
            self.package()

    def test_verify_detects_tampering(self):
        self.complete()
        art = self.package()
        self.assertTrue(release_package.verify_package(self.store, art['id']))
        path = self.root / 'pk' / self.task / (art['commit'][:12] + '.tar')
        path.write_bytes(path.read_bytes() + b'x')
        with self.assertRaisesRegex(ContractError, 'mismatch'):
            release_package.verify_package(self.store, art['id'])

    def test_approval_bound_and_invalidated(self):
        self.complete()
        art = self.package()
        cred = self.approver()
        self.assertFalse(release_package.is_approved(self.store, art['id']))
        ap = release_package.approve(self.store, self.project, art['id'], 'aprovador-1', cred['token'], 'approved')
        self.assertEqual((ap['subject_ref'], ap['subject_digest']), (art['id'], art['digest']))
        self.assertTrue(release_package.is_approved(self.store, art['id']))
        path = self.root / 'pk' / self.task / (art['commit'][:12] + '.tar')
        original = path.read_bytes()
        path.write_bytes(original + b'x')
        self.assertFalse(release_package.is_approved(self.store, art['id']))
        path.write_bytes(original)
        self.assertTrue(release_package.is_approved(self.store, art['id']))
        # artefato alterado no banco (digest diferente) tambem invalida
        with self.store.transaction() as conn:
            import json
            data = self.store.get(art['id'], conn)
            data['digest'] = {'algorithm': 'sha256', 'value': '0' * 64}
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (json.dumps(data), art['id']))
        self.assertFalse(release_package.is_approved(self.store, art['id']))

    def test_rejection_overrides(self):
        self.complete()
        art = self.package()
        a, b = self.approver(), self.approver('aprovador-2')
        release_package.approve(self.store, self.project, art['id'], 'aprovador-1', a['token'], 'approved')
        release_package.approve(self.store, self.project, art['id'], 'aprovador-2', b['token'], 'rejected')
        self.assertFalse(release_package.is_approved(self.store, art['id']))

    def test_author_and_executor_forbidden(self):
        self.complete()
        art = self.package()
        for name in ('codex', 'Codex'):
            try:
                cred = registry.register(self.store, name, ['approver'])
            except ContractError:
                continue
            with self.assertRaisesRegex(ContractError, 'independent'):
                release_package.approve(self.store, self.project, art['id'], name, cred['token'], 'approved')
        self.assertFalse(release_package.is_approved(self.store, art['id']))

    def test_same_approver_can_reapprove_after_rejecting(self):
        self.complete()
        art = self.package()
        a = self.approver()
        for decision in ('approved', 'rejected', 'approved'):
            release_package.approve(self.store, self.project, art['id'], 'aprovador-1', a['token'], decision)
        self.assertTrue(release_package.is_approved(self.store, art['id']))

    def test_reviewer_and_unicode_variants_are_forbidden_and_ttl_is_validated(self):
        self.complete()
        art = self.package()
        for name in ('revisor-local', 'Revisor-Local'):
            try:
                cred = registry.register(self.store, name, ['approver'])
            except ContractError:
                continue
            with self.assertRaisesRegex(ContractError, 'independent'):
                release_package.approve(self.store, self.project, art['id'], name, cred['token'], 'approved')
        ok = self.approver()
        for ttl in (0, -1, 31, True, '7'):
            with self.assertRaises(ContractError):
                release_package.approve(self.store, self.project, art['id'], 'aprovador-1', ok['token'],
                                       'approved', ttl_days=ttl)
        self.assertFalse(release_package.is_approved(self.store, art['id']))

    def test_unsafe_tree_paths_are_refused(self):
        for bad in ('../x', '/abs', 'a/../b', 'a//b', './x', 'c:evil', 'a\\b'):
            with self.assertRaises(ContractError):
                release_package._safe_name(bad)
        self.assertEqual(release_package._safe_name('dir/ok.py'), 'dir/ok.py')

    def test_actor_identity_ignores_unicode_tricks(self):
        from contracts import same_actor
        self.assertTrue(same_actor('Codex', 'codex\u200b'))
        self.assertTrue(same_actor('\uff43\uff4f\uff44\uff45\uff58', 'codex'))
        self.assertFalse(same_actor('codex', 'codex2'))
    def test_bad_credentials_generic_error(self):
        self.complete()
        art = self.package()
        cred = self.approver()
        reviewer = registry.register(self.store, 'so-revisor', ['reviewer'])
        for who, tok in (('aprovador-1', 'errado'), ('ninguem', 'x'), ('so-revisor', reviewer['token']),
                         ('aprovador-1', None)):
            with self.assertRaises(ContractError) as ctx:
                release_package.approve(self.store, self.project, art['id'], who, tok, 'approved')
            self.assertEqual(str(ctx.exception), registry.GENERIC)
        self.assertFalse(release_package.is_approved(self.store, art['id']))
        self.assertTrue(cred['token'])


if __name__ == '__main__':
    unittest.main()
