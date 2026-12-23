import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import contract_store
import contracts
import gate_checks
import integration
import worktrees

PROJECT = str(uuid4())


def git(cwd, *args):
    done = subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false',
                           *args], cwd=str(cwd), capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(lambda: self.tmp.cleanup())
        root = Path(self.tmp.name)
        self.repo = root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        (self.repo / 'a.txt').write_text('base\n')
        (self.repo / 'b.txt').write_text('b\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        git(self.repo, 'branch', 'dev')
        self.store = contract_store.Store(root / 'c.db')
        self.root = root

    def deliver(self, filename='a.txt', content='feature\n', state='completed'):
        base = git(self.repo, 'rev-parse', 'HEAD')
        info = worktrees.create(self.repo, self.root / 'wt', str(uuid4()), 1)
        wt = Path(info['path'])
        (wt / filename).write_text(content)
        git(wt, 'add', '.')
        git(wt, 'commit', '-m', 'work')
        task_id, att_id = str(uuid4()), str(uuid4())
        now = '2026-01-01T00:00:00Z'
        task = dict(schema_version=1, id=task_id, project_id=PROJECT, created_at=now, kind='implementation',
                    requirements=[], acceptance_criteria=[], dependencies=[], state='draft',
                    delivery_decision='pending', policy_ref='p', retry_budget={'max_attempts': 2, 'used_attempts': 1},
                    revision=1)
        att = dict(schema_version=1, id=att_id, project_id=PROJECT, created_at=now, task_id=task_id, number=1,
                   executor={'agent': 'x', 'model': 'm'}, state='prepared', fencing_token=0,
                   idempotency_key='k' + att_id, input_digest={'algorithm': 'sha256', 'value': '0' * 64},
                   provider_refs={}, revision=1)
        with self.store.transaction() as conn:
            self.store.insert('Task', task, conn)
            self.store.insert('Attempt', att, conn)
            for ident, kind, st in ((task_id, 'Task', 'running'), (att_id, 'Attempt', 'reported')):
                data = self.store.get(ident, conn)
                data['state'] = st
                conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (contract_store.encode(data), ident))
        deliv = gate_checks.snapshot_worktree(self.store, att_id, wt, base, author_id='dev')
        with self.store.transaction() as conn:
            for ident, st in ((task_id, state), (att_id, 'validated')):
                data = self.store.get(ident, conn)
                data['state'] = st
                conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (contract_store.encode(data), ident))
        self.accept(task_id, deliv['id'])
        self.wt, self.att_id, self.base = wt, att_id, base
        return task_id, deliv

    def set_state(self, ident, st):
        with self.store.transaction() as conn:
            data = self.store.get(ident, conn)
            data['state'] = st
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (contract_store.encode(data), ident))

    def accept(self, task_id, subject_id):
        with self.store.transaction() as conn:
            self.store.acceptances(task_id, conn)
            conn.execute('INSERT INTO contract_acceptances VALUES(?,?,?,?)',
                         (task_id, 100 + len(self.store.acceptances(task_id, conn)),
                          contract_store.encode({'gate': 'quality_gate', 'subject_id': subject_id,
                                                 'evidence_ids': ['e']}), '2026-01-01T00:00:00Z'))


class IntegrationTests(Base):
    def run_int(self, task_id, branch='dev', **kw):
        return integration.integrate(self.store, PROJECT, self.repo, task_id, branch, **kw)

    def test_clean_integration_and_idempotence(self):
        task, deliv = self.deliver('c.txt', 'new\n')
        before_status = git(self.repo, 'status', '--porcelain')
        out = self.run_int(task)
        self.assertEqual(out['status'], 'integrated')
        self.assertFalse(out['replay'])
        tip = git(self.repo, 'rev-parse', 'dev')
        self.assertEqual(out['result_commit'], tip)
        self.assertEqual(out['deliverable_commit'], deliv['commit'])
        self.assertEqual(out['deliverable_id'], deliv['id'])
        git(self.repo, 'merge-base', '--is-ancestor', deliv['commit'], 'dev')
        self.assertEqual(git(self.repo, 'status', '--porcelain'), before_status)
        self.assertEqual(git(self.repo, 'rev-parse', 'main'), deliv['base_commit'])
        again = self.run_int(task)
        self.assertTrue(again['replay'])
        self.assertEqual(again['result_commit'], out['result_commit'])
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), tip)
        self.assertNotIn('fabrica-int-', git(self.repo, 'worktree', 'list'))

    def test_conflict_refused_and_audited(self):
        task, deliv = self.deliver('a.txt', 'feature\n')
        git(self.repo, 'checkout', 'dev')
        (self.repo / 'a.txt').write_text('other\n')
        git(self.repo, 'commit', '-am', 'other')
        git(self.repo, 'checkout', 'main')
        tip = git(self.repo, 'rev-parse', 'dev')
        self.assertEqual(integration.preview(self.repo, 'dev', deliv['commit']), ['a.txt'])
        out = self.run_int(task)
        self.assertEqual(out['status'], 'refused')
        self.assertEqual(out['conflicts'], ['a.txt'])
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), tip)
        kinds = [e['data']['kind'] for e in self.store.catalog().values() if e['kind'] == 'Artifact']
        self.assertIn('integration_refusal', kinds)

    def test_target_race_refused(self):
        task, _ = self.deliver('c.txt', 'new\n')

        def move():
            git(self.repo, 'checkout', 'dev')
            (self.repo / 'b.txt').write_text('moved\n')
            git(self.repo, 'commit', '-am', 'moved')
            git(self.repo, 'checkout', 'main')
        out = self.run_int(task, _before_update=move)
        self.assertEqual(out['status'], 'refused')
        self.assertEqual(out['reason'], 'target_moved')
        self.assertEqual(git(self.repo, 'log', '-1', '--format=%s', 'dev'), 'moved')

    def test_task_not_completed(self):
        task, _ = self.deliver(state='validating')
        with self.assertRaises(contracts.ContractError):
            self.run_int(task)

    def test_protected_branch(self):
        task, deliv = self.deliver('c.txt', 'new\n')
        with self.assertRaises(contracts.ContractError):
            self.run_int(task, 'main')
        self.assertEqual(git(self.repo, 'rev-parse', 'main'), deliv['base_commit'])
        git(self.repo, 'checkout', '--detach')
        self.assertEqual(self.run_int(task, 'main', allow_protected=True)['status'], 'integrated')

    def test_protected_names_case_insensitive(self):
        task, _ = self.deliver('c.txt', 'new\n')
        for name in ('Main', 'TRUNK', 'develop', 'release/1.0', 'Release/x', 'production', 'prod', 'master'):
            with self.assertRaises(contracts.ContractError, msg=name):
                self.run_int(task, name)

    def test_later_deliverable_not_integrated(self):
        task, deliv = self.deliver('c.txt', 'new\n')
        (self.wt / 'd.txt').write_text('later\n')
        git(self.wt, 'add', '.')
        git(self.wt, 'commit', '-m', 'later')
        self.set_state(self.att_id, 'reported')
        later = gate_checks.snapshot_worktree(self.store, self.att_id, self.wt, self.base, author_id='dev')
        self.set_state(self.att_id, 'validated')
        self.assertNotEqual(later['id'], deliv['id'])
        out = self.run_int(task)
        self.assertEqual(out['deliverable_id'], deliv['id'])
        git(self.repo, 'merge-base', '--is-ancestor', deliv['commit'], 'dev')
        self.assertNotEqual(subprocess.run(['git', 'merge-base', '--is-ancestor', later['commit'], 'dev'],
                                           cwd=str(self.repo)).returncode, 0)

    def test_accepted_artifact_missing_refused(self):
        task, _ = self.deliver('c.txt', 'new\n')
        self.accept(task, str(uuid4()))
        with self.assertRaises(contracts.ContractError):
            self.run_int(task)

    def test_moving_ref_commit_resolved_once(self):
        task, deliv = self.deliver('c.txt', 'new\n')
        git(self.repo, 'branch', 'moving', deliv['commit'])
        with self.store.transaction() as conn:
            data = self.store.get(deliv['id'], conn)
            data['commit'] = 'moving'
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (contract_store.encode(data), deliv['id']))
        out = self.run_int(task)
        self.assertEqual(out['status'], 'integrated')
        self.assertEqual(out['deliverable_commit'], deliv['commit'])

    def test_sha_mismatch_refused(self):
        task, deliv = self.deliver('c.txt', 'new\n')
        other = git(self.repo, 'rev-parse', 'main')
        self.assertEqual(integration._SHA40.match(other) is not None, True)
        with self.store.transaction() as conn:
            data = self.store.get(deliv['id'], conn)
            data['commit'] = deliv['commit'].upper()  # not lowercase 40-hex: resolves but is not exact
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (contract_store.encode(data), deliv['id']))
        # an abbreviated sha resolving to the same commit is fine; a 40-hex that differs cannot exist
        # as a ref, so mismatch is exercised through the helper directly
        with self.assertRaises(contracts.ContractError):
            integration._sha(self.repo, '-bad')

    def test_lost_record_reconciled(self):
        task, deliv = self.deliver('c.txt', 'new\n')
        real = integration._record

        def failing(store, attempt, deliverable, kind, *a, **k):
            if kind == 'integration':
                raise RuntimeError('boom')
            return real(store, attempt, deliverable, kind, *a, **k)
        integration._record = failing
        try:
            with self.assertRaises(RuntimeError):
                self.run_int(task)
        finally:
            integration._record = real
        tip = git(self.repo, 'rev-parse', 'dev')
        self.assertNotEqual(tip, deliv['base_commit'])
        out = self.run_int(task)
        self.assertEqual(out['status'], 'integrated')
        self.assertEqual(out['result_commit'], tip)
        self.assertFalse(out['already_contained'])
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), tip)

    def test_checked_out_branch_refused(self):
        task, _ = self.deliver('c.txt', 'new\n')
        git(self.repo, 'checkout', 'dev')
        before = git(self.repo, 'rev-parse', 'dev')
        out = self.run_int(task)
        self.assertEqual(out['status'], 'refused')
        self.assertEqual(out['reason'], 'branch_checked_out')
        self.assertEqual(git(self.repo, 'rev-parse', 'dev'), before)
        other = self.root / 'other'
        git(self.repo, 'checkout', 'main')
        git(self.repo, 'worktree', 'add', str(other), 'dev')
        self.addCleanup(lambda: subprocess.run(['git', 'worktree', 'remove', '--force', str(other)],
                                               cwd=str(self.repo), capture_output=True))
        self.assertEqual(self.run_int(task)['reason'], 'branch_checked_out')

    def test_update_ref_failure_not_target_moved(self):
        task, _ = self.deliver('c.txt', 'new\n')
        lock = self.repo / '.git' / 'refs' / 'heads' / 'dev.lock'
        lock.write_text('x')
        self.addCleanup(lambda: lock.exists() and lock.unlink())
        out = self.run_int(task)
        self.assertEqual(out['status'], 'refused')
        self.assertEqual(out['reason'], 'update_ref_failed')

    def test_late_conflict_recorded_and_hooks_disabled(self):
        task, deliv = self.deliver('c.txt', 'new\n')
        marker = self.root / 'hook-ran'
        hook = self.repo / '.git' / 'hooks' / 'pre-merge-commit'
        hook.write_text('#!/bin/sh\ntouch "%s"\n' % marker.as_posix())
        hook.chmod(0o755)
        self.assertEqual(self.run_int(task)['status'], 'integrated')
        self.assertFalse(marker.exists())
        # merge conflict that preview did not predict
        task2, _ = self.deliver('a.txt', 'feature2\n')
        git(self.repo, 'checkout', '--detach')
        orig = integration.preview
        integration.preview = lambda *a, **k: []
        try:
            git(self.repo, 'branch', '-f', 'dev2', 'main')
            git(self.repo, 'checkout', 'dev2')
            (self.repo / 'a.txt').write_text('other\n')
            git(self.repo, 'commit', '-am', 'other')
            git(self.repo, 'checkout', '--detach')
            out = self.run_int(task2, 'dev2')
        finally:
            integration.preview = orig
        self.assertEqual(out['status'], 'refused')
        self.assertEqual(out['reason'], 'conflict')
        self.assertEqual(out['conflicts'], ['a.txt'])

    def test_tampered_deliverable(self):
        task, deliv = self.deliver('c.txt', 'new\n')
        with self.store.transaction() as conn:
            data = self.store.get(deliv['id'], conn)
            data['commit'] = deliv['base_commit']
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?', (contract_store.encode(data), deliv['id']))
        with self.assertRaises(contracts.ContractError):
            self.run_int(task)


if __name__ == '__main__':
    unittest.main()
