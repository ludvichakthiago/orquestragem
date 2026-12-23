"""Dois projetos na mesma base SQLite: nenhuma operacao do motor pode cruzar a fronteira."""
import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import controle as panel
import contract_runtime
import agent_registry
import gate_signing
import worktrees
from contracts import ContractError

DIGEST = {'algorithm': 'sha256', 'value': 'e' * 64}
HERMES = {'agent': 'hermes', 'model': 'qwen3.8:27b'}
SMALL = {'agent': 'hermes', 'model': 'qwen3.5:4b'}
ERR = (ValueError, ContractError)


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=str(cwd),
                          check=True, capture_output=True, text=True).stdout


def criteria():
    return [{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}]


class IsolationTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(gc.collect)
        self.dirs = {}
        for name in ('proja', 'projb'):
            d = temp / name
            d.mkdir()
            git(d, 'init', '-q', '-b', 'main')
            (d / 'm.py').write_text('x = 1\n')
            git(d, 'add', '.')
            git(d, 'commit', '-qm', 'base')
            self.dirs[name] = d
        self.state = temp / 'state'
        self.enterContext(patch.dict(os.environ, {'ORQUESTRAGEM_GATE_KEY': str(temp / 'gate.key')}))
        gate_signing.reset_cache()
        self.addCleanup(gate_signing.reset_cache)
        self.book = self.state / 'local.sqlite'
        self.enterContext(patch.multiple(panel, ROOT=self.dirs['proja'], STATE=self.state, BOOK=self.book))
        self.store = contract_runtime.store(self.book)
        self.pid = {n: str(uuid.uuid5(uuid.NAMESPACE_URL, str(d.resolve()).casefold())) for n, d in self.dirs.items()}

    def call(self, proj, action, **kw):
        return panel.control(dict(project=proj, action=action, **kw))

    def new_task(self, proj, request_id=None):
        body = dict(requirements=[{'id': 'r1', 'text': 'x'}], acceptance_criteria=criteria())
        if request_id:
            body['request_id'] = request_id
        return self.call(proj, 'task_create', **body)['task_id']

    def running_attempt(self, proj, executor=HERMES):
        tid = self.new_task(proj)
        adm = self.call(proj, 'task_admit', task_id=tid, expected_revision=2, request_id=str(uuid.uuid4()))
        op = self.call(proj, 'attempt_open', task_id=tid, executor=executor, request_id=str(uuid.uuid4()),
                       input_digest=DIGEST, expected_revision=adm['revision'])
        return tid, op['attempt']['id']

    # --- tarefas / attempts ---
    def test_task_belongs_to_creating_project_only(self):
        a, b = self.new_task('proja'), self.new_task('projb')
        self.assertEqual(self.store.get(a)['project_id'], self.pid['proja'])
        self.assertEqual(self.store.get(b)['project_id'], self.pid['projb'])

    def test_same_request_id_creates_distinct_tasks_per_project(self):
        a, b = self.new_task('proja', 'req-1'), self.new_task('projb', 'req-1')
        self.assertNotEqual(a, b)

    def test_admit_refuses_foreign_task(self):
        b = self.new_task('projb')
        with self.assertRaises(ERR):
            self.call('proja', 'task_admit', task_id=b, expected_revision=2, request_id=str(uuid.uuid4()))
        self.assertEqual(self.store.get(b)['state'], 'ready')

    def test_attempt_open_refuses_foreign_task(self):
        b = self.new_task('projb')
        self.call('projb', 'task_admit', task_id=b, expected_revision=2, request_id=str(uuid.uuid4()))
        with self.assertRaises(ERR):
            self.call('proja', 'attempt_open', task_id=b, executor=HERMES, request_id=str(uuid.uuid4()),
                      input_digest=DIGEST, expected_revision=3)

    def test_attempt_ops_refuse_foreign_attempt(self):
        _, att = self.running_attempt('projb')
        for action, extra in (('attempt_confirm', dict(expected_revision=1, provider_refs={'s': '1'})),
                              ('attempt_report', {}), ('metrics_record', dict(latency_ms=1, outcome='success', tokens=1, model='m', request_id='r')),
                              ('resource_release', {}), ('resource_charge', dict(tokens=1)),
                              ('gate_snapshot', {}), ('budget_call', dict(provider='p', tokens=1, request_id='r'))):
            with self.subTest(action=action), self.assertRaises(ERR):
                self.call('proja', action, attempt_id=att, **extra)

    def test_replace_and_handoff_refuse_foreign_task(self):
        tid, _ = self.running_attempt('projb')
        with self.assertRaises(ERR):
            self.call('proja', 'attempt_replace', task_id=tid, executor=SMALL, request_id=str(uuid.uuid4()),
                      reason='x', input_digest=DIGEST)
        with self.assertRaises(ERR):
            self.call('proja', 'handoff_check', task_id=tid, chain=[SMALL], request_id=str(uuid.uuid4()),
                      input_digest=DIGEST, signal_text='quota exceeded')

    def test_gate_evaluate_and_apply_refuse_foreign_task(self):
        tid, _ = self.running_attempt('projb')
        for action in ('gate_evaluate', 'gate_apply'):
            with self.subTest(action=action), self.assertRaises(ERR):
                self.call('proja', action, task_id=tid)

    # --- contexto ---
    def test_context_is_separate_per_project(self):
        self.call('proja', 'context_save', notes={'resumo': 'segredo-de-A'}, author='hermes')
        self.call('projb', 'context_save', notes={'resumo': 'so-de-B'}, author='hermes')
        brief_b = json.dumps(self.call('projb', 'context_briefing'))
        self.assertIn('so-de-B', brief_b)
        self.assertNotIn('segredo-de-A', brief_b)
        self.assertEqual(self.call('projb', 'context_save', notes={'resumo': 'b2'}, author='hermes')['version'], 2)
        self.assertEqual(self.call('proja', 'context_save', notes={'resumo': 'a2'}, author='hermes')['version'], 2)

    # --- orcamento / grants ---
    def grant(self, proj, tokens=1000):
        name = 'dono-' + proj
        tok = agent_registry.register(self.store, name, ['approver'])['token']
        return self.call(proj, 'budget_grant', provider='externo', max_tokens=tokens, max_cost_micro_usd=100,
                         expires_in_h=1, approver_id=name, token=tok)

    def test_grant_of_one_project_is_invisible_and_unusable_by_other(self):
        self.grant('proja')
        self.assertEqual(self.call('projb', 'budget_status')['grants'], [])
        _, att = self.running_attempt('projb')
        with self.assertRaises(ERR):
            self.call('projb', 'budget_call', provider='externo', tokens=10, request_id='b1', attempt_id=att)

    def test_route_external_only_with_own_grant(self):
        self.grant('proja')
        self.assertFalse(self.call('projb', 'route', task_kind='analysis')['external'])

    def test_budget_spend_does_not_drain_other_project(self):
        self.grant('proja', 1000)
        self.grant('projb', 1000)
        _, att = self.running_attempt('proja')
        self.call('proja', 'budget_call', provider='externo', tokens=900, request_id='x1', attempt_id=att)
        self.assertEqual(self.call('projb', 'budget_status')['grants'][0]['remaining_tokens'], 1000)

    def test_budget_call_same_request_id_does_not_collide_across_projects(self):
        self.grant('proja')
        self.grant('projb')
        _, aa = self.running_attempt('proja')
        _, ab = self.running_attempt('projb')
        self.call('proja', 'budget_call', provider='externo', tokens=10, request_id='same', attempt_id=aa)
        again = self.call('projb', 'budget_call', provider='externo', tokens=20, request_id='same', attempt_id=ab)
        self.assertFalse(again.get('replay', False))

    # --- metricas ---
    def test_metrics_summary_isolated(self):
        ta, aa = self.running_attempt('proja')
        tb, ab = self.running_attempt('projb')
        self.call('proja', 'metrics_record', attempt_id=aa, latency_ms=5, outcome='success', tokens=7,
                  model='qwen3.8:27b', request_id='m1')
        self.assertEqual(self.call('projb', 'metrics_summary'), {})
        with self.assertRaises(ERR):
            self.call('projb', 'metrics_summary', task_id=ta)
        self.assertIn(ta, self.call('proja', 'metrics_summary'))
        self.assertNotIn(tb, self.call('proja', 'metrics_summary'))

    def test_metrics_request_id_not_shared_across_projects(self):
        _, aa = self.running_attempt('proja')
        _, ab = self.running_attempt('projb')
        kw = dict(latency_ms=5, outcome='success', model='m', request_id='m1')
        self.call('proja', 'metrics_record', attempt_id=aa, tokens=7, **kw)
        r = self.call('projb', 'metrics_record', attempt_id=ab, tokens=9, **kw)
        self.assertFalse(r.get('replay', False))

    # --- aprovacoes / pacotes / integracao ---
    def test_package_and_integrate_refuse_foreign_task(self):
        tid, _ = self.running_attempt('projb')
        with self.assertRaises(ERR):
            self.call('proja', 'package_build', task_id=tid)
        git(self.dirs['proja'], 'branch', 'integra')
        with self.assertRaises(ERR):
            self.call('proja', 'integrate', task_id=tid, target_branch='integra')

    def test_package_approve_refuses_foreign_artifact(self):
        tok = agent_registry.register(self.store, 'aprov', ['approver'])['token']
        with self.assertRaises(ERR):
            self.call('proja', 'package_approve', artifact_id=str(uuid.uuid4()), approver_id='aprov',
                      token=tok, decision='approved')

    # --- worktrees ---
    def test_worktree_dirs_do_not_collide_between_projects(self):
        ta, _ = self.running_attempt('proja')
        tb, _ = self.running_attempt('projb')
        wa = self.call('proja', 'worktree_create', task_id=ta, number=1)
        wb = self.call('projb', 'worktree_create', task_id=tb, number=1)
        self.assertNotEqual(wa['path'], wb['path'])
        self.assertNotIn(Path(wb['path']).as_posix(), git(self.dirs['proja'], 'worktree', 'list'))

    # --- concorrencia / recursos globais ---
    def test_concurrency_limit_is_per_project(self):
        self.running_attempt('proja')
        tb = self.new_task('projb')
        self.assertEqual(self.call('projb', 'task_admit', task_id=tb, expected_revision=2,
                                   request_id=str(uuid.uuid4()))['state'], 'running')
        ta2 = self.new_task('proja')
        with self.assertRaises(ERR):
            self.call('proja', 'task_admit', task_id=ta2, expected_revision=2, request_id=str(uuid.uuid4()))

    def test_vram_is_shared_globally_across_projects(self):
        _, aa = self.running_attempt('proja', HERMES)
        _, ab = self.running_attempt('projb', SMALL)
        self.call('proja', 'resource_reserve', attempt_id=aa, request_id='ra', model='qwen3.8:27b', tokens=100)
        with self.assertRaises(ERR):
            self.call('projb', 'resource_reserve', attempt_id=ab, request_id='rb', model='qwen3.5:4b', tokens=100)
        usage_b = self.call('projb', 'resource_usage')
        self.assertEqual(usage_b['vram_used_mb'], 21000)
        self.call('proja', 'resource_release', attempt_id=aa)
        self.call('projb', 'resource_reserve', attempt_id=ab, request_id='rb', model='qwen3.5:4b', tokens=100)

    def test_worktree_create_refuses_foreign_task(self):
        tid, _ = self.running_attempt('projb')
        with self.assertRaises(ERR):
            self.call('proja', 'worktree_create', task_id=tid, number=1)
        self.assertEqual(git(self.dirs['proja'], 'branch', '--list').split().count('main'), 1)
        self.assertNotIn(tid, git(self.dirs['proja'], 'worktree', 'list'))


    def test_resource_request_id_does_not_leak_or_collide_across_projects(self):
        _, aa = self.running_attempt('proja', SMALL)
        _, ab = self.running_attempt('projb', SMALL)
        self.call('proja', 'resource_reserve', attempt_id=aa, request_id='dup', model='qwen3.5:4b', tokens=100)
        try:
            r = self.call('projb', 'resource_reserve', attempt_id=ab, request_id='dup', model='qwen3.5:4b', tokens=100)
        except ERR as e:
            self.fail('request_id de A bloqueia B: %s' % e)
        self.assertEqual(r['attempt_id'], ab)


    def test_resource_usage_does_not_list_other_project_attempts(self):
        _, aa = self.running_attempt('proja', SMALL)
        self.call('proja', 'resource_reserve', attempt_id=aa, request_id='ra', model='qwen3.5:4b', tokens=100)
        ids = [r['attempt_id'] for r in self.call('projb', 'resource_usage')['active']]
        self.assertNotIn(aa, ids)


if __name__ == '__main__':
    unittest.main()
