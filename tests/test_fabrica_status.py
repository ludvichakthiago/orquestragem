"""fabrica_status.snapshot: leitura somente, filtrada por projeto, sem segredos."""
import gc
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

from test_gate_flow import _isolate_key
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import controle as panel
import contract_runtime
import agent_registry as registry
import budget
import fabrica_status
import incidents
import learning
import resource_policy
import task_metrics

CRIT = [{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}]
HERMES = {'agent': 'hermes', 'model': 'qwen3.8:27b'}
DIGEST = {'algorithm': 'sha256', 'value': 'e' * 64}


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=str(cwd),
                   check=True, capture_output=True, text=True)


class FabricaStatusTests(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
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
        self.book = temp / 'state' / 'local.sqlite'
        self.enterContext(mock.patch.multiple(panel, ROOT=self.dirs['proja'], STATE=temp / 'state', BOOK=self.book))
        self.enterContext(mock.patch.object(registry, 'ROLES', frozenset({'executor', 'reviewer', 'approver'})))
        self.store = contract_runtime.store(self.book)
        self.pid = {n: str(uuid.uuid5(uuid.NAMESPACE_URL, str(d.resolve()).casefold())) for n, d in self.dirs.items()}

    def call(self, proj, action, **kw):
        return panel.control(dict(project=proj, action=action, **kw))

    def new_task(self, proj, **kw):
        return self.call(proj, 'task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                         acceptance_criteria=CRIT, **kw)['task_id']

    def running_attempt(self, proj):
        tid = self.new_task(proj)
        adm = self.call(proj, 'task_admit', task_id=tid, expected_revision=2, request_id=str(uuid.uuid4()))
        op = self.call(proj, 'attempt_open', task_id=tid, executor=HERMES, request_id=str(uuid.uuid4()),
                       input_digest=DIGEST, expected_revision=adm['revision'])
        return tid, op['attempt']['id']

    def snap(self, proj='proja'):
        return fabrica_status.snapshot(self.store, self.pid[proj])

    def test_empty_project(self):
        s = self.snap()
        self.assertEqual(s['counts'], {'ready': 0, 'running': 0, 'completed': 0, 'escalated': 0})
        self.assertEqual(s['incidents'], [])
        self.assertEqual(s['unavailable'], [])
        self.assertEqual(s['awaiting_owner'], [])

    def test_ready_task_with_short_id_and_attempts(self):
        tid = self.new_task('proja')
        t = self.snap()['tasks']['ready'][0]
        self.assertEqual(t['id'], tid[:8])
        self.assertEqual(t['kind'], 'implementation')
        self.assertEqual((t['attempts_used'], t['attempts_max'] > 0), (0, True))
        self.assertNotIn('full_id', t)
        self.assertEqual((t['delivery'], t['waiting_on']), ('pending', []))

    def test_ready_dependent_lists_what_its_dependency_lacks(self):
        dep = self.new_task('proja')
        tid = self.new_task('proja', dependencies=[{'task_id': dep, 'condition': 'approved'}])
        t = next(x for x in self.snap()['tasks']['ready'] if x['id'] == tid[:8])
        self.assertEqual(t['waiting_on'], [{'task': dep[:8], 'missing': 'gate'}])
        self.assertEqual(self.snap('projb')['awaiting_owner'], [])

    def test_running_task_group(self):
        self.running_attempt('proja')
        s = self.snap()
        self.assertEqual(s['counts']['running'], 1)
        self.assertEqual(s['counts']['ready'], 0)
        self.assertEqual(s['tasks']['running'][0]['attempts_used'], 1)

    def test_other_project_tasks_excluded(self):
        self.new_task('projb')
        self.assertEqual(sum(self.snap('proja')['counts'].values()), 0)
        self.assertEqual(self.snap('projb')['counts']['ready'], 1)

    def test_capacity_filters_project_but_global_totals(self):
        _, a = self.running_attempt('proja')
        _, b = self.running_attempt('projb')
        resource_policy.reserve(self.store, self.pid['proja'], a, 'r-a', model='qwen3.5:4b', tokens=100)
        resource_policy.reserve(self.store, self.pid['projb'], b, 'r-b', model='qwen3.5:4b', tokens=200)
        cap = self.snap('proja')['capacity']
        self.assertEqual(len(cap['reservations']), 1)
        self.assertEqual(cap['global_reservations'], 2)
        self.assertEqual(cap['project']['tokens_reserved'], 100)
        self.assertEqual(cap['global']['tokens_reserved'], 300)
        self.assertEqual(cap['reservations'][0]['attempt'], a[:8])

    def test_metrics_only_project_tasks(self):
        ta, aa = self.running_attempt('proja')
        tb, ab = self.running_attempt('projb')
        task_metrics.record(self.store, ta, aa, latency_ms=10, outcome='success', tokens=5, model='m', request_id='ra')
        task_metrics.record(self.store, tb, ab, latency_ms=20, outcome='success', tokens=7, model='m', request_id='rb')
        m = self.snap('proja')['metrics']
        self.assertEqual(list(m), [ta[:8]])
        self.assertEqual(m[ta[:8]]['tokens'], 5)

    def test_budget_has_no_tokens_or_approver(self):
        owner = registry.register(self.store, 'dono', ['approver'])
        budget.grant_external(self.store, self.pid['proja'], 'openai', 1000, 50, 2, owner['agent_id'], owner['token'])
        s = self.snap()
        g = s['budget']['grants'][0]
        self.assertEqual((g['provider'], g['remaining_tokens'], g['active']), ('openai', 1000, True))
        text = json.dumps(s)
        self.assertNotIn(owner['token'], text)
        self.assertNotIn(owner['agent_id'], text)
        self.assertNotIn('approver_id', text)

    def test_tasks_expose_short_dependency_links(self):
        tid = self.new_task('proja')
        t = self.snap()['tasks']['ready'][0]
        self.assertEqual((t['id'], t['deps'], t['parent']), (tid[:8], [], None))

    def test_budget_lists_subscriptions_without_ids(self):
        sub = budget.allow_subscription(self.store, 'claude')
        b = self.snap()['budget']
        self.assertEqual([(x['provider'], x['scope']) for x in b['subscriptions']], [('claude', 'all')])
        self.assertNotIn('id', b['subscriptions'][0])
        budget.revoke_subscription(self.store, 'claude')
        self.assertEqual(self.snap()['budget']['subscriptions'], [])

    def test_open_incidents_listed_per_project(self):
        d = hashlib.sha256(b'x').hexdigest()
        incidents.report_incident(self.store, self.pid['proja'], 'monitor', 'high', 'falha de teste', d, str(uuid.uuid4()))
        incidents.report_incident(self.store, self.pid['projb'], 'monitor', 'low', 'outro', d, str(uuid.uuid4()))
        inc = self.snap('proja')['incidents']
        self.assertEqual(len(inc), 1)
        self.assertEqual((inc[0]['severity'], inc[0]['summary']), ('high', 'falha de teste'))

    def test_rules_by_status(self):
        with self.store.transaction() as c:
            learning._ensure(c)
            for n, (proj, status) in enumerate((('proja', 'proposed'), ('proja', 'approved'), ('projb', 'proposed'))):
                c.execute('INSERT INTO contract_learning_rules VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                          (str(uuid.uuid4()), self.pid[proj], 'q%d' % n, 'Sempre rodar testes', 'd', '[]',
                           status, None, None, None, '2026-01-0%dT00:00:00Z' % (n + 1)))
        r = self.snap()['rules']
        self.assertEqual((r['counts']['proposed'], r['counts']['approved']), (1, 1))
        self.assertEqual(len(r['rules']), 2)
        self.assertNotIn('text', r['rules'][0])

    def test_gate_verdict_per_task(self):
        tid, _ = self.running_attempt('proja')
        v = self.snap()['verdicts']
        self.assertIn(tid[:8], v)
        self.assertIn(v[tid[:8]]['decision'], {'wait', 'not_ready', 'repair', 'escalate', 'accept'})

    def test_snapshot_does_not_change_catalog(self):
        self.running_attempt('proja')
        before = json.dumps(self.store.catalog(), sort_keys=True)
        self.snap()
        self.snap()
        self.assertEqual(json.dumps(self.store.catalog(), sort_keys=True), before)

    def test_section_failure_is_isolated(self):
        self.new_task('proja')
        with mock.patch.object(fabrica_status.budget, 'status', side_effect=RuntimeError('boom')):
            s = self.snap()
        self.assertIsNone(s['budget'])
        self.assertEqual(s['unavailable'], ['budget'])
        self.assertEqual(s['counts']['ready'], 1)
        self.assertNotIn('boom', json.dumps(s))

    def test_no_secret_shaped_fields(self):
        self.running_attempt('proja')
        text = json.dumps(self.snap()).lower()
        for word in ('token"', 'secret', 'password', 'authorization'):
            self.assertNotIn(word, text)


if __name__ == '__main__':
    unittest.main()
