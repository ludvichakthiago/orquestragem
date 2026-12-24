"""C5: entrega por bundle para executores externos (ORQUESTRAGEM_DELIVERY=bundle).

O "agente externo" aqui e o proprio teste: clona o base.bundle da caixa numa pasta sua, commita e
devolve um bundle na saida; o motor importa por `attempt_deliver` e segue report/snapshot/check.
"""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import budget
import dispatcher
import fabrica
import worktrees
from test_dispatcher import DispatchBase, git


class BundleDeliveryTests(DispatchBase):
    def setUp(self):
        super().setUp()
        self.box = self.state.parent / 'caixa'
        self.out = self.state.parent / 'entregas'
        self.enterContext(patch.dict(os.environ, {'ORQUESTRAGEM_DELIVERY': 'bundle',
                                                  'ORQUESTRAGEM_INBOX_ROOT': str(self.box),
                                                  'ORQUESTRAGEM_OUTBOX_ROOT': str(self.out)}))
        budget.allow_subscription(self.store, 'claude')

    def dispatched(self, **extra):
        task = self.admitted('ux')
        out = self.call('dispatch', task_id=task, context_files=['m.py'], **extra)
        self.assertEqual((out['decision'], out.get('delivery')), ('awaiting_external', 'bundle'), out)
        return task, out

    def clone(self, out, name='work'):
        work = self.state.parent / name
        git(self.state.parent, 'clone', '-q', '--branch', out['ref'].split('refs/heads/', 1)[1],
            str(Path(out['inbox']) / 'base.bundle'), str(work))
        return work

    def give(self, work, out, *refs):
        self.out.mkdir(parents=True, exist_ok=True)
        git(work, 'bundle', 'create', '-q', out['outbox'], *(refs or (out['ref'],)))

    def edit(self, work, name='m.py', text='x = 2\n'):
        (work / name).write_text(text)
        git(work, 'add', name)
        git(work, 'commit', '-qm', 'entrega')

    def deliver(self, out):
        return self.call('attempt_deliver', attempt_id=out['attempt_id'])

    # ---------------------------------------------------------------- caminho feliz

    def test_valid_bundle_is_imported_fast_forward_and_checked(self):
        task, out = self.dispatched()
        inbox = Path(out['inbox'])
        self.assertEqual(inbox, self.box / out['attempt_id'])
        brief = (inbox / 'brief.md').read_text(encoding='utf-8')
        self.assertIn('fabrica.py deliver --attempt %s' % out['attempt_id'], brief)
        self.assertIn('- m.py', brief)  # arquivos aprovados
        self.assertIn(out['outbox'], brief)
        self.assertTrue((inbox / 'base.bundle').is_file())
        self.assertEqual(Path(out['outbox']), self.out / ('%s.bundle' % out['attempt_id']))
        attempt = self.attempt(out)
        self.assertEqual(attempt['provider_refs'].get('delivery'), 'bundle')
        work = self.clone(out)
        self.edit(work)
        self.give(work, out)
        done = self.deliver(out)
        self.assertEqual(done['decision'], 'reported', done)
        self.assertEqual(done['check']['result'], 'pass')
        self.assertEqual(done['paths'], ['m.py'])
        worktree = Path(out['worktree'])
        self.assertEqual(worktrees.head(worktree), git(work, 'rev-parse', 'HEAD').strip())
        self.assertEqual((worktree / 'm.py').read_text(), 'x = 2\n')
        self.assertEqual((self.root / 'm.py').read_text(), 'x = 1\n')  # checkout do dono intacto
        self.assertEqual(self.attempt(out)['state'], 'reported')
        self.assertTrue((self.state / 'orquestragem' / 'entregas' / ('%s.bundle' % out['attempt_id'])).is_file())
        refs = git(self.root, 'for-each-ref', '--format=%(refname)', 'refs/orquestragem/')
        self.assertEqual(refs.strip(), '')  # ref temporario removido
        evidence = json.loads(Path(done['evidence']).read_text(encoding='utf-8'))
        self.assertEqual((evidence['executor'], evidence['commit']), ('bundle', done['commit']))

    def test_missing_bundle_is_refused_without_spending_the_attempt(self):
        _, out = self.dispatched()
        with self.assertRaises(ValueError):
            self.deliver(out)
        self.assertEqual(self.attempt(out)['state'], 'dispatched')

    def test_repo_hooks_never_run_in_engine_git(self):
        hooks = self.state.parent / 'hooks'
        hooks.mkdir()
        flag = self.state.parent / 'hook-ran'
        for name in ('post-merge', 'post-checkout', 'reference-transaction'):
            (hooks / name).write_text('#!/bin/sh\necho x > "%s"\n' % flag.as_posix())
        git(self.root, 'config', 'core.hooksPath', str(hooks))
        _, out = self.dispatched()
        work = self.clone(out)
        self.edit(work)
        self.give(work, out)
        self.assertEqual(self.deliver(out)['decision'], 'reported')
        self.assertFalse(flag.exists())

    # ---------------------------------------------------------------- recusas

    def assertRefused(self, done, code):
        self.assertEqual(done['code'], code, done)
        self.assertTrue(done['attempt_spent'])
        self.assertEqual(self.store.get(done['attempt_id'])['state'], 'failed')

    def test_rewritten_base_is_not_fast_forward_and_is_refused(self):
        _, out = self.dispatched()
        work = self.clone(out)
        (work / 'm.py').write_text('x = 2\n')
        git(work, 'commit', '-qa', '--amend', '-m', 'base reescrita')
        self.give(work, out)
        done = self.deliver(out)
        self.assertRefused(done, 'bundle_not_descendant')
        self.assertEqual(done['decision'], 'repair')
        self.assertEqual((Path(out['worktree']) / 'm.py').read_text(), 'x = 1\n')

    def test_unrelated_history_outside_the_base_is_refused(self):
        _, out = self.dispatched()
        work = self.state.parent / 'orfao'
        work.mkdir()
        git(work, 'init', '-q', '-b', out['ref'].split('refs/heads/', 1)[1])
        self.edit(work)
        self.give(work, out)
        self.assertRefused(self.deliver(out), 'bundle_not_descendant')

    def test_bundle_too_large_is_refused(self):
        _, out = self.dispatched()
        work = self.clone(out)
        self.edit(work)
        self.give(work, out)
        with patch.dict(os.environ, {'ORQUESTRAGEM_BUNDLE_MAX_BYTES': '64'}):
            self.assertRefused(self.deliver(out), 'bundle_too_large')

    def test_extra_refs_are_refused_and_escalated(self):
        _, out = self.dispatched()
        work = self.clone(out)
        self.edit(work)
        git(work, 'branch', 'outro')
        self.give(work, out, out['ref'], 'refs/heads/outro')
        done = self.deliver(out)
        self.assertRefused(done, 'bundle_refs')
        self.assertEqual(done['decision'], 'escalate')

    def test_wrong_ref_name_is_refused(self):
        _, out = self.dispatched()
        work = self.clone(out)
        self.edit(work)
        git(work, 'branch', 'outro')
        self.give(work, out, 'refs/heads/outro')
        self.assertRefused(self.deliver(out), 'bundle_refs')

    def test_change_outside_approved_paths_is_refused(self):
        _, out = self.dispatched()
        work = self.clone(out)
        self.edit(work, 'check.py', 'print(1)\n')
        self.give(work, out)
        done = self.deliver(out)
        self.assertRefused(done, 'outside_approved')
        self.assertEqual(done['decision'], 'escalate')

    def test_change_outside_approved_in_an_intermediate_commit_is_refused(self):
        _, out = self.dispatched()
        work = self.clone(out)
        self.edit(work, 'segredo.txt', 'x\n')
        git(work, 'rm', '-q', 'segredo.txt')
        git(work, 'commit', '-qm', 'apaga')
        self.edit(work)
        self.give(work, out)
        self.assertRefused(self.deliver(out), 'outside_approved')

    def test_garbage_bundle_is_refused(self):
        _, out = self.dispatched()
        self.out.mkdir(parents=True, exist_ok=True)
        Path(out['outbox']).write_bytes(b'# v2 git bundle\nnot really\n')
        self.assertRefused(self.deliver(out), 'bundle_invalid')

    def test_bundle_without_approved_paths_is_refused_before_open(self):
        made = self.call('task_create', kind='implementation', role='ux', max_attempts=2,
                         requirements=[{'id': 'r1', 'text': 'melhorar o texto da tela'}],
                         acceptance_criteria=[{'id': 'c1', 'description': 'texto melhor',
                                               'required_evidence_kinds': ['test']}])
        self.call('task_admit', task_id=made['task_id'], expected_revision=made['revision'],
                  request_id='5b0c2f3e-8a51-4c55-9f0e-2d7a1b6c9e41')
        out = self.call('dispatch', task_id=made['task_id'])
        self.assertEqual((out['decision'], out['code'], out['attempt_spent']), ('refused', 'no_approved_paths', False))
        self.assertEqual(self.store.get(made['task_id'])['retry_budget']['used_attempts'], 0)

    # ---------------------------------------------------------------- flag desligada e CLI

    def test_flag_off_keeps_the_brief_beside_the_worktree_and_refuses_deliver(self):
        with patch.dict(os.environ, {'ORQUESTRAGEM_DELIVERY': ''}):
            task = self.admitted('ux')
            out = self.call('dispatch', task_id=task)
            self.assertEqual(out['decision'], 'awaiting_external')
            self.assertNotIn('delivery', out)
            self.assertEqual(Path(out['brief']).parent, Path(out['worktree']).parent)
            self.assertFalse(self.box.exists())
            with self.assertRaises(ValueError):
                self.call('attempt_deliver', attempt_id=out['attempt_id'])

    def test_cli_builds_the_deliver_action(self):
        args = fabrica.parser().parse_args(['deliver', '--attempt', 'A1'])
        self.assertEqual(fabrica.build(args), {'project': 'orquestragem', 'action': 'attempt_deliver',
                                               'attempt_id': 'A1'})


class SafeGitTests(unittest.TestCase):
    def test_every_engine_git_disables_hooks_and_fsmonitor(self):
        argv = worktrees.git_argv('status')
        self.assertEqual(argv[:5], ['git', '-c', 'core.hooksPath=NUL', '-c', 'core.fsmonitor=false'])
        with patch.object(dispatcher.subprocess, 'run') as run:
            run.return_value.returncode, run.return_value.stdout, run.return_value.stderr = 0, '', ''
            dispatcher._git('.', 'status')
        self.assertEqual(run.call_args.args[0][:5], argv[:5])


if __name__ == '__main__':
    unittest.main()
