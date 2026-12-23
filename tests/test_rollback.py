import subprocess
import sys
import unittest
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_registry
import contracts
import integration
import rollback
from test_integration import Base, PROJECT, git


class RollbackTests(Base):
    def setUp(self):
        super().setUp()
        self.cred = agent_registry.register(self.store, 'aprovador-r', ['approver'])
        self.task, self.deliv = self.deliver('c.txt', 'new\n')
        self.pre = git(self.repo, 'rev-parse', 'dev')
        self.out = integration.integrate(self.store, PROJECT, self.repo, self.task, 'dev')
        self.post = git(self.repo, 'rev-parse', 'dev')

    def rb(self, **kw):
        a = dict(project=PROJECT, iid=self.out['artifact_id'], who=self.cred['agent_id'], tok=self.cred['token'])
        a.update(kw)
        return rollback.rollback_integration(self.store, a['project'], self.repo, a['iid'], a['who'], a['tok'])

    def kinds(self):
        return [e['data']['kind'] for e in self.store.catalog().values() if e['kind'] == 'Artifact']

    def test_happy_path(self):
        self.assertNotEqual(self.pre, self.post)
        out = self.rb()
        self.assertEqual(out['status'], 'rolled_back')
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.pre)
        self.assertEqual(out['restored_commit'], self.pre)

    def test_backup_ref_keeps_integrated_sha(self):
        self.rb()
        self.assertEqual(git(self.repo, 'rev-parse', rollback.BACKUP + self.out['artifact_id']), self.post)

    def test_trail_recorded(self):
        self.rb()
        self.assertIn('integration_rollback', self.kinds())

    def test_idempotent(self):
        first = self.rb()
        again = self.rb()
        self.assertTrue(again['replay'])
        self.assertEqual(again['artifact_id'], first['artifact_id'])
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.pre)
        self.assertEqual(self.kinds().count('integration_rollback'), 1)

    def test_wrong_token_denied_and_nothing_moved(self):
        with self.assertRaises(contracts.ContractError):
            self.rb(tok='bad')
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.post)
        self.assertNotIn('integration_rollback', self.kinds())

    def test_non_approver_denied(self):
        ex = agent_registry.register(self.store, 'exec-r', ['executor'])
        with self.assertRaises(contracts.ContractError):
            self.rb(who=ex['agent_id'], tok=ex['token'])
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.post)

    def test_branch_advanced_refused(self):
        git(self.repo, 'checkout', 'dev')
        (self.repo / 'b.txt').write_text('later\n')
        git(self.repo, 'commit', '-am', 'later')
        git(self.repo, 'checkout', 'main')
        tip = git(self.repo, 'rev-parse', 'dev')
        out = self.rb()
        self.assertEqual(out['status'], 'refused')
        self.assertEqual(out['reason'], 'branch_advanced')
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), tip)
        self.assertIn('integration_rollback_refusal', self.kinds())

    def test_no_backup_when_refused(self):
        git(self.repo, 'checkout', 'dev')
        (self.repo / 'b.txt').write_text('later\n')
        git(self.repo, 'commit', '-am', 'later')
        git(self.repo, 'checkout', 'main')
        self.rb()
        self.assertEqual(git(self.repo, 'for-each-ref', 'refs/orquestragem/'), '')

    def test_protected_branch_refused(self):
        with self.store.transaction() as conn:
            data = self.store.get(self.out['artifact_id'], conn)
            data['extensions']['integration:record']['target_branch'] = 'main'
            from contract_store import encode
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (encode(data), data['id']))
        with self.assertRaises(contracts.ContractError):
            self.rb()
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.post)

    def test_other_project_refused(self):
        with self.assertRaises(contracts.ContractError):
            self.rb(project=str(uuid4()))
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.post)

    def test_unknown_integration_refused(self):
        with self.assertRaises(contracts.ContractError):
            self.rb(iid=str(uuid4()))

    def test_non_integration_artifact_refused(self):
        with self.assertRaises(contracts.ContractError):
            self.rb(iid=self.deliv['id'])

    def test_checked_out_branch_refused(self):
        git(self.repo, 'checkout', 'dev')
        out = self.rb()
        self.assertEqual(out['reason'], 'branch_checked_out')
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.post)

    def test_dirty_worktree_untouched(self):
        (self.repo / 'a.txt').write_text('dirty\n')
        (self.repo / 'new.txt').write_text('untracked\n')
        before = git(self.repo, 'status', '--porcelain')
        self.assertEqual(self.rb()['status'], 'rolled_back')
        self.assertEqual(git(self.repo, 'status', '--porcelain'), before)
        self.assertEqual((self.repo / 'a.txt').read_text(), 'dirty\n')

    def test_lost_record_reconciled(self):
        real = integration._record

        def failing(store, attempt, deliverable, kind, *a, **k):
            if kind == 'integration_rollback':
                raise RuntimeError('boom')
            return real(store, attempt, deliverable, kind, *a, **k)
        integration._record = failing
        try:
            with self.assertRaises(RuntimeError):
                self.rb()
        finally:
            integration._record = real
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.pre)
        out = self.rb()
        self.assertEqual(out['status'], 'rolled_back')
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.pre)

    def test_update_ref_cas_failure_refused(self):
        lock = self.repo / '.git' / 'refs' / 'heads' / 'dev.lock'
        lock.write_text('x')
        self.addCleanup(lambda: lock.exists() and lock.unlink())
        out = self.rb()
        self.assertEqual(out['reason'], 'update_ref_failed')
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), self.post)

    def test_no_reset_head_and_main_unchanged(self):
        main = git(self.repo, 'rev-parse', 'main')
        self.rb()
        self.assertEqual(git(self.repo, 'rev-parse', 'main'), main)
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), main)

    def test_deliverable_commit_still_reachable_via_backup(self):
        self.rb()
        git(self.repo, 'merge-base', '--is-ancestor', self.deliv['commit'],
            rollback.BACKUP + self.out['artifact_id'])


if __name__ == '__main__':
    unittest.main()
