"""Base do Attempt de tarefa dependente: o worktree contem as entregas aprovadas das dependencias.

Rota local com o stub de Ollama de test_dispatcher; nenhum modelo real, banco temporario.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_registry
import dispatcher
import gate_checks
import painel_acoes
import worktrees
from contracts import ContractError
from test_dispatcher import DispatchBase, GOOD, git


def new_file(name, body):
    return ('```diff\ndiff --git a/{0} b/{0}\nnew file mode 100644\n--- /dev/null\n+++ b/{0}\n'
            '@@ -0,0 +1 @@\n+{1}\n```\n').format(name, body)


SET_THREE = ('```diff\ndiff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n'
             '@@ -1 +1 @@\n-x = 1\n+x = 3\n```\n')
BODY = dict(kind='implementation', role='dev', max_attempts=2,
            requirements=[{'id': 'r1', 'text': 'mudanca pequena'}],
            acceptance_criteria=[{'id': 'c1', 'description': 'suite passa', 'required_evidence_kinds': ['test']}])


class DependencyBaseTests(DispatchBase):
    def setUp(self):
        super().setUp()
        (self.root / 'check.py').write_text('pass\n')  # o perfil do dono so precisa rodar
        git(self.root, 'commit', '-qam', 'check neutro')
        self.reviewer = agent_registry.register(self.store, 'claude-revisor', ['reviewer'], family='claude')['token']

    def owner_head(self):
        return git(self.root, 'rev-parse', 'HEAD').strip()

    def create(self, deps=()):
        return self.call('task_create', dependencies=[{'task_id': d} for d in deps] or None, **BODY)

    def admit(self, made):
        return self.call('task_admit', task_id=made['task_id'], expected_revision=made['revision'],
                         request_id=str(uuid.uuid4()))

    def dispatch(self, task_id, reply):
        self.ollama.reply = reply
        return self.call('dispatch', task_id=task_id, mechanical=True)

    def deliver(self, reply, deps=()):
        """Tarefa de implementacao concluida pelo gate e com a entrega aprovada pelo dono."""
        made = self.create(deps)
        self.admit(made)
        out = self.dispatch(made['task_id'], reply)
        self.assertEqual(out['decision'], 'reported', out)
        self.call('gate_review', agent_id='claude-revisor', token=self.reviewer, attempt_id=out['attempt_id'],
                  result='pass', criterion_ids=['c1'], notes='conferido')
        self.assertEqual(self.call('gate_apply', task_id=made['task_id'])['task_state'], 'completed')
        tid = made['task_id']
        with self.store.transaction() as conn:
            task = self.store.get(tid, conn)
            subject = self.store.get(self.store.acceptances(tid, conn)[-1]['basis']['subject_id'], conn)
            approval = painel_acoes._approval(self.store, conn, self.pid, task, subject, 'approve_delivery',
                                              'approved', 'teste')
            self.store.owner_decision(tid, approval['id'], task['revision'], conn=conn)
        return tid, out['commit']

    def attempts(self, task_id):
        return [e['data'] for e in self.store.catalog().values()
                if e['kind'] == 'Attempt' and e['data']['task_id'] == task_id]

    def meta(self, out):
        return json.loads((Path(out['worktree']).parent / 'a1.json').read_text(encoding='utf8'))

    def changed(self, out):
        deliverable = gate_checks.current_deliverable(self.store, out['attempt_id'])
        names = git(out['worktree'], 'diff', '--name-only', deliverable['base_commit'], deliverable['commit'])
        return deliverable, names.split()

    def base_refs(self):
        return git(self.root, 'for-each-ref', '--format=%(refname)', 'refs/fabrica/base/').split()

    def assert_owner_untouched(self, head):
        self.assertEqual(self.owner_head(), head)
        self.assertEqual(git(self.root, 'status', '--porcelain'), '')
        self.assertEqual(git(self.root, 'branch', '--show-current').strip(), 'main')

    # ------------------------------------------------------------------ casos

    def test_task_without_dependencies_keeps_owner_head_as_base(self):
        head = self.owner_head()
        made = self.create()
        self.assertEqual(self.call('worktree_base', task_id=made['task_id'])['base_commit'], None)
        self.admit(made)
        out = self.dispatch(made['task_id'], GOOD)
        self.assertEqual(out['decision'], 'reported')
        self.assertNotIn('base', out)
        meta = self.meta(out)
        self.assertEqual((meta['base_commit'], meta['base_ref'], meta['dependencies']), (head, None, []))
        self.assertEqual(self.changed(out)[1], ['m.py'])
        self.assertEqual(self.base_refs(), [])
        self.assert_owner_untouched(head)

    def test_single_dependency_worktree_has_its_file_and_diff_is_only_own_work(self):
        head = self.owner_head()
        first, commit = self.deliver(new_file('a.py', 'A = 1'))
        self.assertFalse((self.root / 'a.py').exists())  # a entrega aprovada nao foi integrada no dono
        made = self.create([first])
        self.admit(made)
        out = self.dispatch(made['task_id'], new_file('b.py', 'B = 1'))
        self.assertEqual(out['decision'], 'reported', out)
        wt = Path(out['worktree'])
        self.assertEqual((wt / 'a.py').read_text(), 'A = 1\n')  # codigo da dependencia presente
        self.assertEqual((wt / 'b.py').read_text(), 'B = 1\n')
        self.assertEqual(out['base']['base_commit'], commit)  # descende do HEAD: o proprio commit
        self.assertIsNone(out['base']['ref'])
        self.assertEqual([d['task_id'] for d in out['base']['dependencies']], [first])
        self.assertEqual(self.meta(out)['base_commit'], commit)
        deliverable, names = self.changed(out)
        self.assertEqual((deliverable['base_commit'], names, out['paths']), (commit, ['b.py'], ['b.py']))
        self.assert_owner_untouched(head)

    def test_two_dependencies_are_integrated_in_an_engine_ref(self):
        head = self.owner_head()
        first, one = self.deliver(new_file('a.py', 'A = 1'))
        second, two = self.deliver(new_file('c.py', 'C = 1'))
        made = self.create([first, second])
        self.admit(made)
        out = self.dispatch(made['task_id'], new_file('b.py', 'B = 1'))
        self.assertEqual(out['decision'], 'reported', out)
        wt = Path(out['worktree'])
        self.assertTrue((wt / 'a.py').is_file() and (wt / 'c.py').is_file() and (wt / 'b.py').is_file())
        base = out['base']['base_commit']
        self.assertEqual(self.base_refs(), [out['base']['ref']])
        self.assertTrue(out['base']['ref'].startswith('refs/fabrica/base/' + made['task_id'][:8] + '-'))
        self.assertEqual(git(self.root, 'rev-parse', out['base']['ref']).strip(), base)
        for parent in (one, two):  # merge sem fast-forward a partir do HEAD do dono
            subprocess.run(['git', 'merge-base', '--is-ancestor', parent, base], cwd=str(self.root), check=True)
        subprocess.run(['git', 'merge-base', '--is-ancestor', head, base], cwd=str(self.root), check=True)
        deliverable, names = self.changed(out)
        self.assertEqual((deliverable['base_commit'], names), (base, ['b.py']))
        self.assertEqual(self.meta(out)['base_ref'], out['base']['ref'])
        self.assert_owner_untouched(head)

    def test_conflicting_dependencies_wait_without_opening_an_attempt(self):
        head = self.owner_head()
        first, _ = self.deliver(GOOD)       # m.py: x = 2
        second, _ = self.deliver(SET_THREE)  # m.py: x = 3, tambem a partir do HEAD do dono
        made = self.create([first, second])
        self.admit(made)
        used = self.store.get(made['task_id'])['retry_budget']['used_attempts']
        out = self.dispatch(made['task_id'], new_file('b.py', 'B = 1'))
        self.assertEqual((out['decision'], out['code'], out['attempt_spent']), ('wait', 'dependency_conflict', False))
        self.assertTrue(out['escalate'])
        self.assertEqual(out['conflicts'], ['m.py'])
        self.assertIn('m.py', out['reason'])
        self.assertEqual(self.attempts(made['task_id']), [])
        task = self.store.get(made['task_id'])
        self.assertEqual((task['state'], task['retry_budget']['used_attempts']), ('ready', used))
        self.assertEqual(self.base_refs(), [])
        self.assertFalse((self.state / 'orquestragem/worktrees' / made['task_id']).exists())
        self.assert_owner_untouched(head)
        with self.assertRaisesRegex(ContractError, 'conflict'):  # o caminho manual tambem recusa
            self.call('worktree_create', task_id=made['task_id'], number=1)

    def test_analysis_dependency_does_not_change_the_base(self):
        task = {'dependencies': [{'task_id': 'a', 'condition': 'completed'}]}

        class Store:
            def get(self, ident):
                return {'id': ident, 'kind': 'analysis', 'state': 'completed', 'delivery_decision': 'not_applicable'}

        self.assertEqual(dispatcher.dependency_deliveries(Store(), task), [])

    def test_analysis_dependency_end_to_end_keeps_owner_head(self):
        head = self.owner_head()
        analysis = self.call('task_create', **dict(BODY, kind='analysis'))
        self.admit(analysis)
        out = self.dispatch(analysis['task_id'], GOOD)
        self.call('gate_review', agent_id='claude-revisor', token=self.reviewer, attempt_id=out['attempt_id'],
                  result='pass', criterion_ids=['c1'], notes='conferido')
        self.assertEqual(self.call('gate_apply', task_id=analysis['task_id'])['task_state'], 'completed')
        made = self.create([analysis['task_id']])
        self.admit(made)
        self.assertEqual(self.call('worktree_base', task_id=made['task_id'])['base_commit'], None)
        out = self.dispatch(made['task_id'], new_file('b.py', 'B = 1'))
        self.assertEqual(out['decision'], 'reported', out)
        self.assertEqual(self.meta(out)['base_commit'], head)
        self.assertFalse((Path(out['worktree']) / 'm.py').read_text() == 'x = 2\n')
        self.assert_owner_untouched(head)


class DependencyBaseGitTests(unittest.TestCase):
    """worktrees.dependency_base sozinho: so refs do motor mudam."""

    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'm.py').write_text('x = 1\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')

    def branch(self, name, path, text):
        git(self.repo, 'checkout', '-q', '-b', name, 'main')
        (self.repo / path).write_text(text)
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', name)
        sha = git(self.repo, 'rev-parse', 'HEAD').strip()
        git(self.repo, 'checkout', '-q', 'main')
        return sha

    def test_single_dependency_behind_a_moved_owner_head_is_merged(self):
        dep = self.branch('dep', 'a.py', 'A = 1\n')
        (self.repo / 'o.py').write_text('O = 1\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'dono andou')
        head = git(self.repo, 'rev-parse', 'HEAD').strip()
        made = worktrees.dependency_base(self.repo, [dep], label='0123abcd')
        self.assertTrue(made['ref'].startswith('refs/fabrica/base/0123abcd-'))
        parents = git(self.repo, 'show', '-s', '--format=%P', made['base_commit']).split()
        self.assertEqual(parents, [head, dep])
        again = worktrees.dependency_base(self.repo, [dep], label='0123abcd')
        self.assertEqual(again['base_commit'], made['base_commit'])  # reproduzivel
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD').strip(), head)
        self.assertEqual(git(self.repo, 'status', '--porcelain'), '')

    def test_dependency_already_in_owner_head_keeps_head(self):
        dep = self.branch('dep', 'a.py', 'A = 1\n')
        git(self.repo, 'merge', '-q', '--ff-only', 'dep')
        made = worktrees.dependency_base(self.repo, [dep], label='0123abcd')
        self.assertEqual((made['base_commit'], made['ref']), (dep, None))

    def test_conflict_writes_nothing(self):
        one = self.branch('one', 'm.py', 'x = 2\n')
        two = self.branch('two', 'm.py', 'x = 3\n')
        with self.assertRaises(worktrees.DependencyConflict) as caught:
            worktrees.dependency_base(self.repo, [one, two], label='0123abcd')
        self.assertEqual(caught.exception.paths, ['m.py'])
        self.assertEqual(git(self.repo, 'for-each-ref', 'refs/fabrica/'), '')

    def test_unsafe_label_is_refused(self):
        with self.assertRaises(ContractError):
            worktrees.dependency_base(self.repo, [], label='../x')


if __name__ == '__main__':
    unittest.main()
