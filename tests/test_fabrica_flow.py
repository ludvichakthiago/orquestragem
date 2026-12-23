"""Hermes-facing flow through the panel actions and the fabrica CLI, on temporary state only."""
import gc
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_contracts import task
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import controle as panel
import contract_runtime
import task_admission
import agent_registry
import gate_signing
import fabrica
from contracts import ContractError

DIGEST = {'algorithm': 'sha256', 'value': 'e' * 64}
HERMES = {'agent': 'hermes', 'model': 'qwen3.8:27b'}


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=str(cwd),
                          check=True, capture_output=True, text=True).stdout


class FlowTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(gc.collect)
        self.root, self.state = temp / 'app', temp / 'state'
        self.root.mkdir()
        git(self.root, 'init', '-q', '-b', 'main')
        (self.root / 'm.py').write_text('x = 1\n')
        (self.root / 'check.py').write_text("assert open('m.py').read().strip() == 'x = 2'\n")
        git(self.root, 'add', '.')
        git(self.root, 'commit', '-qm', 'base')
        profiles = temp / 'profiles.json'
        profiles.write_text(json.dumps({'version': 1, 'projects': {'app': {'tests': {
            'argv': [sys.executable, 'check.py'], 'kind': 'test', 'timeout': 60}}}}))
        self.enterContext(patch.dict(os.environ, {'ORQUESTRAGEM_GATE_KEY': str(temp / 'gate.key'),
                                                  'ORQUESTRAGEM_GATE_PROFILES': str(profiles)}))
        gate_signing.reset_cache()
        self.addCleanup(gate_signing.reset_cache)
        self.book = self.state / 'local.sqlite'
        self.enterContext(patch.multiple(panel, ROOT=self.root, STATE=self.state, BOOK=self.book))
        self.store = contract_runtime.store(self.book)
        self.pid = str(uuid.uuid5(uuid.NAMESPACE_URL, str(self.root.resolve()).casefold()))
        self.reviewer = agent_registry.register(self.store, 'revisor-claude', ['reviewer'])['token']
        self.executor_token = agent_registry.register(self.store, 'hermes', ['executor', 'reviewer'])['token']
        value = task()
        value.update(project_id=self.pid, state='draft', dependencies=[], kind='implementation',
                     delivery_decision='pending',
                     acceptance_criteria=[{'id': 'c1', 'description': 'm.py atualizado', 'required_evidence_kinds': ['test']}])
        self.store.insert('Task', value)
        self.store.transition('Task', value['id'], 'ready', expected_revision=1)
        self.task = value['id']

    def call(self, action, **fields):
        return panel.control(dict(project='app', action=action, **fields))

    def deliver_until_report(self):
        admitted = self.call('task_admit', task_id=self.task, expected_revision=2, request_id=str(uuid.uuid4()))
        self.assertEqual(admitted['state'], 'running')
        opened = self.call('attempt_open', task_id=self.task, executor=HERMES, request_id=str(uuid.uuid4()),
                           input_digest=DIGEST, expected_revision=self.store.get(self.task)['revision'])
        self.attempt = opened['attempt']['id']
        wt = self.call('worktree_create', task_id=self.task, number=1)
        (Path(wt['path']) / 'm.py').write_text('x = 2\n')
        git(wt['path'], 'commit', '-qam', 'entrega')
        self.call('attempt_confirm', attempt_id=self.attempt, expected_revision=1, provider_refs={'orca_session_id': 's1'})

    def deliver(self):
        self.deliver_until_report()
        self.assertEqual(self.call('attempt_report', attempt_id=self.attempt)['state'], 'reported')
        self.call('gate_snapshot', attempt_id=self.attempt)

    def _rows(self):
        import task_metrics
        with self.store.transaction() as db:
            task_metrics._ensure(db)
            return db.execute('SELECT request_id, latency_ms, model, outcome FROM contract_task_metrics '
                              'WHERE attempt_id=?', (self.attempt,)).fetchall()

    def test_attempt_report_records_one_metric_and_is_idempotent(self):
        self.deliver()
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertIn(':engine:report:' + self.attempt, rows[0][0])
        self.assertGreaterEqual(rows[0][1], 0)
        self.assertEqual((rows[0][2], rows[0][3]), (HERMES['model'], 'success'))
        self.call('attempt_report', attempt_id=self.attempt)  # repeated call: no duplicate, no error
        self.assertEqual(len(self._rows()), 1)

    def test_failed_metric_rolls_back_report_and_retry_records_it(self):
        import task_metrics
        self.deliver_until_report()
        with patch.object(task_metrics, 'record', side_effect=ContractError('falha simulada')):
            with self.assertRaises(ContractError):
                self.call('attempt_report', attempt_id=self.attempt)
        self.assertNotEqual(self.store.get(self.attempt)['state'], 'reported')  # atomic: nothing half-written
        self.assertEqual(self._rows(), [])
        self.assertEqual(self.call('attempt_report', attempt_id=self.attempt)['state'], 'reported')
        self.assertEqual(len(self._rows()), 1)

    def test_already_reported_without_metric_gets_it_on_retry(self):
        import attempt_leases, attempt_dispatch
        self.deliver_until_report()
        current = attempt_leases.claim(self.store, self.attempt)
        attempt_dispatch.report(self.store, self.attempt, current['fencing_token'])  # legacy: reported, no metric
        self.assertEqual(self._rows(), [])
        self.call('attempt_report', attempt_id=self.attempt)
        self.assertEqual(len(self._rows()), 1)

    def test_manual_metrics_cannot_occupy_the_engine_request_id(self):
        self.deliver()
        for rid in ('engine:report:' + self.attempt, 'engine:x'):
            with self.assertRaises(ValueError):
                self.call('metrics_record', attempt_id=self.attempt, latency_ms=1, outcome='success',
                          tokens=0, model='m', request_id=rid)
        self.assertEqual(len(self._rows()), 1)

    def test_full_flow_ends_completed_only_through_the_gate(self):
        self.deliver()
        self.assertEqual(self.call('gate_check', attempt_id=self.attempt, profile='tests',
                                   criterion_ids=['c1'])['result'], 'pass')
        self.assertEqual(self.call('gate_evaluate', task_id=self.task)['decision'], 'wait')
        self.call('gate_review', agent_id='revisor-claude', token=self.reviewer, attempt_id=self.attempt,
                  result='pass', criterion_ids=['c1'], notes='conferido')
        done = self.call('gate_apply', task_id=self.task)
        self.assertEqual((done['decision'], done['task_state']), ('accept', 'completed'))
        self.assertEqual(self.store.get(self.attempt)['state'], 'validated')

    def test_task_create_makes_a_ready_task_that_completes_through_the_gate(self):
        made = self.call('task_create', kind='implementation', max_attempts=2,
                         requirements=[{'id': 'r1', 'text': 'atualizar m.py'}],
                         acceptance_criteria=[{'id': 'c1', 'description': 'm.py atualizado',
                                               'required_evidence_kinds': ['test']}])
        created = self.store.get(made['task_id'])
        self.assertEqual((created['state'], created['retry_budget']), ('ready', {'max_attempts': 2, 'used_attempts': 0}))
        self.assertEqual(made['revision'], created['revision'])
        self.store.transition('Task', self.task, 'cancelled', expected_revision=2, reason='libera o unico slot')
        self.task = made['task_id']
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        self.call('gate_review', agent_id='revisor-claude', token=self.reviewer, attempt_id=self.attempt,
                  result='pass', criterion_ids=['c1'], notes='conferido')
        done = self.call('gate_apply', task_id=self.task)
        self.assertEqual((done['decision'], done['task_state']), ('accept', 'completed'))
    def test_task_create_with_request_id_is_idempotent(self):
        body = dict(requirements=[{'id': 'r1', 'text': 'x'}], request_id='req-1',
                    acceptance_criteria=[{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}])
        first = self.call('task_create', **body)
        again = self.call('task_create', **body)
        self.assertEqual(first['task_id'], again['task_id'])
        self.assertTrue(again['replay'])
        self.assertEqual(sum(1 for e in self.store.catalog().values() if e['kind'] == 'Task'), 2)
        other = dict(body, requirements=[{'id': 'r1', 'text': 'diferente'}])
        with self.assertRaises(ValueError):
            self.call('task_create', **other)
        with self.assertRaises(ValueError):
            self.call('task_create', **dict(body, request_id=''))
    def test_p12_context_package_approval_and_integration_through_the_panel(self):
        import release_package
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        self.call('gate_review', agent_id='revisor-claude', token=self.reviewer, attempt_id=self.attempt,
                  result='pass', criterion_ids=['c1'], notes='conferido')
        self.assertEqual(self.call('gate_apply', task_id=self.task)['task_state'], 'completed')
        saved = self.call('context_save', notes={'resumo': 'entrega concluida'}, author='hermes')
        self.assertEqual(saved['version'], 1)
        self.assertEqual(self.call('context_briefing')['briefing']['context']['version'], 1)
        with self.assertRaises(ValueError):
            self.call('context_save', notes={'api_key': 'x'}, author='hermes')
        package = self.call('package_build', task_id=self.task)
        self.assertEqual(self.call('package_build', task_id=self.task)['digest'], package['digest'])
        approver = agent_registry.register(self.store, 'dono-aprovador', ['approver'])['token']
        with self.assertRaises((ValueError, ContractError)):
            self.call('package_approve', artifact_id=package['id'], approver_id='hermes',
                      token=self.executor_token, decision='approved')
        self.call('package_approve', artifact_id=package['id'], approver_id='dono-aprovador',
                  token=approver, decision='approved')
        self.assertTrue(release_package.is_approved(self.store, package['id']))
        git(self.root, 'branch', 'integra')
        done = self.call('integrate', task_id=self.task, target_branch='integra')
        self.assertEqual(done['status'], 'integrated')
        self.assertTrue(self.call('integrate', task_id=self.task, target_branch='integra')['replay'])
        with self.assertRaises((ValueError, ContractError)):
            self.call('integrate', task_id=self.task, target_branch='main', allow_protected=True)
    def test_task_create_refuses_bad_input(self):
        good = dict(requirements=[{'id': 'r1', 'text': 'x'}],
                    acceptance_criteria=[{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}])
        empty = [{'id': 'c1', 'description': 'd', 'required_evidence_kinds': []}]
        for bad in (dict(good, acceptance_criteria=empty), dict(good, max_attempts=True), dict(good, kind='nope'), dict(good, max_attempts=0), dict(good, max_attempts=99),
                    dict(good, max_attempts='2'), dict(good, requirements=[]),
                    dict(good, acceptance_criteria=[{'id': 'c1', 'description': 'd', 'required_evidence_kinds': 'test'}]),
                    dict(good, acceptance_criteria=[{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}] * 2)):
            before = len(self.store.catalog())
            with self.assertRaises((ValueError, ContractError)):
                self.call('task_create', **bad)
            self.assertEqual(len(self.store.catalog()), before)
    def test_executor_cannot_review_its_own_work_even_if_registered(self):
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        with self.assertRaises(ContractError):
            self.call('gate_review', agent_id='hermes', token=self.executor_token, attempt_id=self.attempt,
                      result='pass', criterion_ids=['c1'], notes='eu mesmo aprovo')
        self.assertEqual(self.call('gate_apply', task_id=self.task)['task_state'], 'validating')

    def test_bad_credentials_share_one_generic_error(self):
        self.deliver()
        messages = set()
        for agent, token in (('revisor-claude', 'errado'), ('ninguem', self.reviewer), ('revisor-claude', None)):
            with self.assertRaises(ContractError) as caught:
                self.call('gate_review', agent_id=agent, token=token, attempt_id=self.attempt,
                          result='pass', criterion_ids=['c1'], notes='x')
            messages.add(str(caught.exception))
        self.assertEqual(messages, {'invalid agent credentials'})

    def test_caller_cannot_choose_the_command(self):
        self.deliver()
        with self.assertRaises(ContractError):
            self.call('gate_check', attempt_id=self.attempt, profile='rm -rf', criterion_ids=['c1'])
        with self.assertRaises(ContractError):
            self.call('gate_check', attempt_id=self.attempt, profile='nao-existe', criterion_ids=['c1'])
        evidence = [e for e in self.store.catalog().values() if e['kind'] == 'Evidence']
        self.assertEqual(evidence, [])

    def test_snapshot_without_worktree_is_refused(self):
        self.call('task_admit', task_id=self.task, expected_revision=2, request_id=str(uuid.uuid4()))
        opened = self.call('attempt_open', task_id=self.task, executor=HERMES, request_id=str(uuid.uuid4()),
                           input_digest=DIGEST, expected_revision=self.store.get(self.task)['revision'])
        with self.assertRaises(ContractError):
            self.call('gate_snapshot', attempt_id=opened['attempt']['id'])

    def test_cli_builds_the_expected_actions_and_never_prints_the_token(self):
        token_file = self.root.parent / 'rev.token'
        token_file.write_text(self.reviewer)
        args = fabrica.parser().parse_args(['review', '--agent', 'revisor-claude', '--token-file', str(token_file),
                                            '--attempt', 'A', '--result', 'pass', '--criteria', 'c1,c2', '--notes', 'ok'])
        body = fabrica.build(args)
        self.assertEqual((body['action'], body['criterion_ids'], body['token']),
                         ('gate_review', ['c1', 'c2'], self.reviewer))
        with patch.object(fabrica, 'call', return_value={'ok': True}) as call, redirect_stdout(io.StringIO()) as out:
            code = fabrica.main(['--project', 'app', 'review', '--agent', 'revisor-claude', '--token-file', str(token_file),
                                 '--attempt', 'A', '--result', 'pass', '--notes', 'ok'])
        self.assertEqual(code, 0)
        self.assertNotIn(self.reviewer, out.getvalue())
        self.assertEqual(call.call_args.args[0]['project'], 'app')

    def test_p2_route_metrics_and_budget_through_panel(self):
        local = self.call('route', task_kind='analysis')
        self.assertFalse(local['external'])
        self.deliver()
        recorded = self.call('metrics_record', attempt_id=self.attempt, latency_ms=1200, outcome='success',
                             tokens=500, model='qwen3.8:27b', request_id='m1')
        self.assertFalse(recorded.get('replay', False))
        self.assertEqual(self.call('metrics_summary', task_id=self.task)[self.task]['attempts'], 2)  # report automatico + registro manual
        with self.assertRaises(ValueError):
            self.call('metrics_summary', task_id='outra-tarefa')
        owner = agent_registry.register(self.store, 'dono', ['approver'])['token']
        self.call('budget_grant', provider='externo', max_tokens=1000, max_cost_micro_usd=100,
                  expires_in_h=1, approver_id='dono', token=owner, now='2000-01-01')
        status = self.call('budget_status')
        self.assertEqual(len(status['grants']), 1)
        self.assertTrue(status['grants'][0]['active'])
        self.call('budget_call', provider='externo', tokens=400, request_id='b1', attempt_id=self.attempt)
        with self.assertRaises(ValueError):
            self.call('budget_call', provider='externo', tokens=1, request_id='b0')
        with self.assertRaises(ValueError):
            self.call('metrics_summary', task_id=['x'])
        with self.assertRaises(Exception):
            self.call('metrics_record', attempt_id=self.attempt, latency_ms=1, outcome='success', tokens=2**70,
                      model='m', request_id='big')
        self.assertFalse(self.call('route', task_kind='analysis', requirements={'tokens': 10**6})['external'])
        with self.assertRaises(Exception):
            self.call('budget_call', provider='externo', tokens=900, request_id='b2', attempt_id=self.attempt)

    def test_incident_and_rule_ops_through_panel(self):
        digest = 'a' * 64
        first = self.call('incident_report', source='monitor', severity='high', summary='falha no monitor',
                          evidence_digest=digest, request_id=str(uuid.uuid4()))
        again = self.call('incident_report', source='monitor', severity='high', summary='falha no monitor',
                          evidence_digest=digest, request_id=str(uuid.uuid4()))
        self.assertEqual(first['task_id'], again['task_id'])
        self.assertEqual(len(self.call('incident_list')), 1)
        with self.assertRaises(Exception):
            self.call('incident_report', source='x', severity='high', summary='token=ghp_' + 'a' * 36,
                      evidence_digest=digest, request_id=str(uuid.uuid4()))
        with self.assertRaises(Exception):
            self.call('rule_propose', text='sempre usar commit nomeado', source_task_ids=['inexistente'], request_id='r1')

    def test_capacity_check_is_measured_by_the_engine(self):
        with patch.object(panel.medicao, 'measure', return_value=None):
            refused = self.call('capacity_check', model='qwen3.5:4b')
        self.assertFalse(refused['admit'])
        self.assertEqual(refused['reason'], 'measurement_unavailable')
        fake = dict(vram_used_mb=1000, vram_total_mb=24576, ram_used_mb=8000, ram_total_mb=40000,
                    source='test', measured_at='2026-12-23T00:00:00Z')
        with patch.object(panel.medicao, 'measure', return_value=fake):
            ok = self.call('capacity_check', model='qwen3.5:4b', measured={'vram_used_mb': 0}, limits={'vram_mb': 10**9})
        self.assertTrue(ok['admit'])
        self.assertLess(ok['free_vram_mb'], 24576)
        with self.assertRaises(ValueError):
            self.call('capacity_check')

    def test_cli_reports_engine_errors_as_json_with_exit_one(self):
        with patch.object(fabrica, 'call', return_value={'error': 'motor: retry budget exhausted'}), \
                redirect_stdout(io.StringIO()) as out:
            code = fabrica.main(['gate-eval', '--task', 'T'])
        self.assertEqual((code, json.loads(out.getvalue())['error']), (1, 'motor: retry budget exhausted'))


if __name__ == '__main__':
    unittest.main()
