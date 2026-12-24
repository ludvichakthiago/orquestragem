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
import roles
from contracts import ContractError

DIGEST = {'algorithm': 'sha256', 'value': 'e' * 64}
HERMES = {'agent': 'hermes', 'model': 'qwen3.8:27b'}
CLAUDE = {'agent': 'claude', 'model': 'claude-opus'}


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
        # hermetic: no WSL probe and no real Ollama behind capacity_check
        self.enterContext(patch.object(panel.medicao, 'wsl_ollama', return_value=None))
        self.enterContext(patch.object(panel.dispatcher, 'loaded_details', return_value=None))
        self.store = contract_runtime.store(self.book)
        self.pid = str(uuid.uuid5(uuid.NAMESPACE_URL, str(self.root.resolve()).casefold()))
        # Local author (hermes) needs a registered non-local reviewer family.
        self.reviewer = agent_registry.register(self.store, 'revisor-claude', ['reviewer'], family='claude')['token']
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
        auth = {'token': self.open_token} if getattr(self, 'open_token', None) else {}
        opened = self.call('attempt_open', task_id=self.task, executor=getattr(self, 'executor', HERMES),
                           request_id=str(uuid.uuid4()), input_digest=DIGEST,
                           expected_revision=self.store.get(self.task)['revision'], **auth)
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

    def use_role_task(self, role):
        made = self.call('task_create', kind='implementation', role=role,
                         requirements=[{'id': 'r1', 'text': 'atualizar m.py'}],
                         acceptance_criteria=[{'id': 'c1', 'description': 'm.py atualizado',
                                               'required_evidence_kinds': ['test']}])
        self.assertEqual(made['role'], role)
        self.store.transition('Task', self.task, 'cancelled', expected_revision=2, reason='libera o unico slot')
        self.task = made['task_id']

    def review(self, agent, token, result='pass'):
        return self.call('gate_review', agent_id=agent, token=token, attempt_id=self.attempt,
                         result=result, criterion_ids=['c1'], notes='conferido')

    def test_role_defaults_to_dev_and_shows_in_plan_and_status(self):
        import fabrica_status
        self.assertEqual(self.call('task_plan')['roles'][self.task], 'dev')  # legacy task
        self.use_role_task('ux')
        self.assertEqual(self.store.get(self.task)['role'], 'ux')
        self.assertEqual(self.call('task_plan')['roles'][self.task], 'ux')
        ready = fabrica_status.snapshot(self.store, self.pid)['tasks']['ready']
        self.assertEqual([t['role'] for t in ready], ['ux'])
        with self.assertRaises(ValueError):
            self.call('task_create', role='chefe', requirements=[{'id': 'r1', 'text': 'x'}],
                      acceptance_criteria=[{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}])

    def test_task_create_replay_with_other_role_is_refused(self):
        body = dict(requirements=[{'id': 'r1', 'text': 'x'}], request_id='req-role',
                    acceptance_criteria=[{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}])
        self.call('task_create', role='ux', **body)
        self.assertTrue(self.call('task_create', role='ux', **body)['replay'])
        with self.assertRaises(ValueError):
            self.call('task_create', role='security', **body)

    def admit_role_task(self, role):
        self.use_role_task(role)
        self.call('task_admit', task_id=self.task, expected_revision=2, request_id=str(uuid.uuid4()))
        return self.store.get(self.task)['revision']

    def open_with(self, executor, revision, **extra):
        return self.call('attempt_open', task_id=self.task, executor=executor, request_id=str(uuid.uuid4()),
                         input_digest=DIGEST, expected_revision=revision, **extra)

    def test_security_task_refuses_local_author(self):
        revision = self.admit_role_task('security')
        for local in (HERMES, {'agent': 'hermes', 'model': 'gemma4:12b'}, {'agent': 'x', 'model': 'y'},
                      {'agent': 'x', 'model': 'gpt-oss:20b'}, {'agent': 'x', 'model': 'qwen3-14b-claude-distill'}):
            with self.assertRaises(ContractError):
                self.open_with(local, revision)
        self.assertEqual(self.store.get(self.task)['retry_budget']['used_attempts'], 0)

    def test_security_author_must_authenticate_with_registered_family(self):
        revision = self.admit_role_task('security')
        with self.assertRaises(ContractError):  # declared claude, no token
            self.open_with(CLAUDE, revision)
        local = agent_registry.register(self.store, 'claude-falso', ['executor'], family='local-qwen')['token']
        with self.assertRaises(ContractError):  # name says claude, registry says local
            self.open_with({'agent': 'claude-falso', 'model': 'claude-opus'}, revision, token=local)
        unknown = agent_registry.register(self.store, 'sem-familia', ['executor'])['token']
        with self.assertRaises(ContractError):
            self.open_with({'agent': 'sem-familia', 'model': 'claude-opus'}, revision, token=unknown)
        real = agent_registry.register(self.store, 'claude', ['executor'], family='claude')['token']
        with self.assertRaises(ContractError):  # registered claude but declares a local model
            self.open_with({'agent': 'claude', 'model': 'qwen3.8:27b'}, revision, token=real)
        with self.assertRaises(ContractError):  # wrong token
            self.open_with(CLAUDE, revision, token=local)
        opened = self.open_with(CLAUDE, revision, token=real)
        self.assertEqual(opened['attempt']['extensions'], {roles.EXECUTOR_FAMILY_KEY: 'claude'})

    def test_dev_task_with_hermes_needs_no_token(self):
        self.deliver()
        self.assertNotIn('extensions', self.store.get(self.attempt))

    def deliver_security_by_claude(self):
        self.use_role_task('security')
        self.executor = CLAUDE
        self.open_token = agent_registry.register(self.store, 'claude', ['executor'], family='claude')['token']
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])

    def test_security_task_needs_registered_non_local_reviewer(self):
        self.deliver_security_by_claude()
        local = agent_registry.register(self.store, 'revisor-qwen', ['reviewer'], family='local-qwen')['token']
        with self.assertRaises(ContractError):
            self.review('revisor-qwen', local)
        unregistered = agent_registry.register(self.store, 'revisor-claude-2', ['reviewer'])['token']
        with self.assertRaises(ContractError):  # name says claude, but no family registered
            self.review('revisor-claude-2', unregistered)
        disguised = agent_registry.register(self.store, 'claude-opus-5-5', ['reviewer'], family='local-gemma')['token']
        with self.assertRaises(ContractError):  # name looks Anthropic, registry says local
            self.review('claude-opus-5-5', disguised)
        codex = agent_registry.register(self.store, 'codex', ['reviewer'], family='codex')['token']
        with self.assertRaises(ContractError):  # codex declared but not available yet
            self.review('codex', codex)
        self.assertEqual(self.call('gate_evaluate', task_id=self.task)['decision'], 'wait')
        other = agent_registry.register(self.store, 'auditor', ['reviewer'], family='claude')['token']
        self.review('auditor', other)  # claude reviewing claude: allowed while CROSS_FAMILY_REQUIRED is False
        done = self.call('gate_apply', task_id=self.task)
        self.assertEqual((done['decision'], done['task_state']), ('accept', 'completed'))

    def test_forged_reviewer_family_breaks_the_signature(self):
        self.deliver_security_by_claude()
        other = agent_registry.register(self.store, 'auditor', ['reviewer'], family='claude')['token']
        evidence = self.review('auditor', other)
        forged = dict(evidence, extensions=dict(evidence['extensions'], **{roles.REVIEWER_FAMILY_KEY: 'local-qwen'}))
        self.assertTrue(gate_signing.verify(evidence))
        self.assertFalse(gate_signing.verify(forged))

    def test_cross_family_flag_rejects_same_family_review(self):
        self.executor = CLAUDE
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        agent_registry.set_family(self.store, 'revisor-claude', 'claude')
        self.review('revisor-claude', self.reviewer)
        self.assertEqual(self.call('gate_evaluate', task_id=self.task)['decision'], 'accept')
        with patch.object(roles, 'CROSS_FAMILY_REQUIRED', True):
            verdict = self.call('gate_evaluate', task_id=self.task)
            self.assertEqual(verdict['decision'], 'wait')
            self.assertEqual(len(verdict['rejected_reviews']), 1)
            with self.assertRaises(ContractError):
                self.review('revisor-claude', self.reviewer, result='fail')
            self.assertEqual(self.call('gate_apply', task_id=self.task)['task_state'], 'validating')

    def test_claude_reviewing_local_author_stays_valid_with_cross_family(self):
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        agent_registry.set_family(self.store, 'revisor-claude', 'claude')
        with patch.object(roles, 'CROSS_FAMILY_REQUIRED', True):
            self.review('revisor-claude', self.reviewer)
            done = self.call('gate_apply', task_id=self.task)
        self.assertEqual((done['decision'], done['task_state']), ('accept', 'completed'))

    def revoke_after_review(self, change):
        self.deliver_security_by_claude()
        token = agent_registry.register(self.store, 'auditor', ['reviewer'], family='claude')['token']
        self.review('auditor', token)
        self.assertEqual(self.call('gate_evaluate', task_id=self.task)['decision'], 'accept')
        change()
        verdict = self.call('gate_evaluate', task_id=self.task)
        self.assertEqual((verdict['decision'], len(verdict['rejected_reviews'])), ('wait', 1))
        self.assertNotEqual(self.call('gate_apply', task_id=self.task)['task_state'], 'completed')

    def test_regression_disabled_reviewer_stops_counting(self):
        self.revoke_after_review(lambda: agent_registry.disable(self.store, 'auditor'))

    def test_regression_demoted_reviewer_stops_counting(self):
        self.revoke_after_review(lambda: agent_registry.set_family(self.store, 'auditor', 'local-qwen'))

    def test_regression_removed_reviewer_stops_counting(self):
        def remove():
            with self.store.transaction() as db:
                db.execute("DELETE FROM contract_agents WHERE agent_id='auditor'")
        self.revoke_after_review(remove)

    def test_regression_route_refuses_attempt_of_another_task(self):
        self.deliver()
        other = self.task
        made = self.call('task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                         acceptance_criteria=[{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}])
        with self.assertRaises(ValueError):
            self.call('route', task_kind='implementation', task_id=made['task_id'], attempt_id=self.attempt)
        self.assertEqual(self.call('route', task_kind='implementation', task_id=other,
                                   attempt_id=self.attempt)['role'], 'dev')

    def test_regression_security_model_must_match_registered_family(self):
        revision = self.admit_role_task('security')
        token = agent_registry.register(self.store, 'claude', ['executor'], family='claude')['token']
        for model in ('qwen3 (local)', 'qwen2.5+tools', 'Qwen2.5-Coder 14B (Q4)', 'qԝen3', '', '   ',
                      'provider-selected', 'gpt-5-codex', 'claude-opus (local)'):
            with self.subTest(model=model), self.assertRaises((ContractError, ValueError)):
                self.open_with({'agent': 'claude', 'model': model}, revision, token=token)
        self.assertEqual(self.store.get(self.task)['retry_budget']['used_attempts'], 0)
        self.assertEqual(self.open_with({'agent': 'claude', 'model': 'claude-opus-5-5'}, revision,
                                        token=token)['attempt']['executor']['model'], 'claude-opus-5-5')

    def test_regression_subscription_needs_a_grant_for_its_own_provider(self):
        self.use_role_task('ux')
        owner = agent_registry.register(self.store, 'dono', ['approver'])['token']
        self.call('budget_grant', provider='openai-api', max_tokens=1000, max_cost_micro_usd=100,
                  expires_in_h=1, approver_id='dono', token=owner)
        self.assertEqual(self.call('route', task_kind='implementation', task_id=self.task)['decision'], 'wait')
        self.call('budget_grant', provider='claude', max_tokens=1, max_cost_micro_usd=1,
                  expires_in_h=1, approver_id='dono', token=owner)
        self.assertEqual(self.call('route', task_kind='implementation', task_id=self.task)['family'], 'claude')

    def admin(self, *argv):
        import fabrica_admin
        with patch('sys.stdout', new=io.StringIO()) as out:
            code = fabrica_admin.main(['--db', str(self.book), '--tokens', str(self.state / 'tokens'), *argv])
        return code, json.loads(out.getvalue())

    def test_standing_subscription_authorizes_claude_without_grant_until_revoked(self):
        self.use_role_task('ux')
        route = lambda: self.call('route', task_kind='implementation', task_id=self.task)
        self.assertEqual(route()['decision'], 'wait')
        code, made = self.admin('subscription-allow', 'claude')
        self.assertEqual((code, made['project_id'], made['provider'], made['active']), (0, '*', 'claude', True))
        self.assertEqual(self.admin('subscription-allow', 'claude', '--all')[1]['created'], False)  # idempotent
        big = self.call('route', task_kind='implementation', task_id=self.task, requirements={'tokens': 10 ** 6})
        self.assertEqual((big['family'], big['subscription']), ('claude', True))
        self.assertEqual([s['provider'] for s in self.call('budget_status')['subscriptions']], ['claude'])
        self.assertEqual(self.call('budget_status')['grants'], [])
        # A standing subscription is no budget: generic external fallback and budget_call stay refused.
        self.assertFalse(self.call('route', task_kind='analysis', requirements={'tokens': 10 ** 6})['external'])
        code, listed = self.admin('subscriptions')
        self.assertEqual((code, len(listed['subscriptions'])), (0, 1))
        code, gone = self.admin('subscription-revoke', 'claude')
        self.assertEqual((code, len(gone['revoked'])), (0, 1))
        self.assertEqual(route()['decision'], 'wait')
        self.assertEqual(self.admin('subscriptions', '--active')[1]['subscriptions'], [])
        self.assertFalse(self.admin('subscriptions')[1]['subscriptions'][0]['active'])

    def test_subscription_scoped_to_project_and_paid_providers_refused(self):
        self.use_role_task('ux')
        route = lambda: self.call('route', task_kind='implementation', task_id=self.task)
        self.assertEqual(self.admin('subscription-allow', 'claude', '--project', 'outro')[0], 0)
        self.assertEqual(route()['decision'], 'wait')
        self.assertEqual(self.admin('subscription-allow', 'claude', '--project', self.pid)[0], 0)
        self.assertEqual(route()['family'], 'claude')
        self.admin('subscription-revoke', 'claude', '--project', self.pid)
        self.assertEqual(route()['decision'], 'wait')
        self.assertEqual(len(self.admin('subscriptions', '--active')[1]['subscriptions']), 1)  # 'outro' kept
        for bad in ('openai-api', 'externo', 'local-qwen', 'Claude ', ''):
            with self.subTest(provider=bad):
                code, out = self.admin('subscription-allow', bad)
                self.assertEqual(code, 1)
                self.assertIn('subscription family', out['error'])
        # Codex is a subscription family but has no agent yet: allowed, still routes nothing to codex.
        self.assertEqual(self.admin('subscription-allow', 'codex')[0], 0)
        self.assertEqual(route()['decision'], 'wait')

    def test_panel_cannot_create_or_revoke_standing_subscription(self):
        self.assertFalse([op for op in panel.ENGINE_OPS if 'subscription' in op])
        owner = agent_registry.register(self.store, 'dono', ['approver'])['token']
        for action in ('subscription_allow', 'subscription-allow', 'subscription_revoke', 'subscriptions'):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.call(action, provider='claude', approver_id='dono', token=owner)
        self.assertEqual(self.call('budget_status')['subscriptions'], [])
        self.use_role_task('ux')
        self.assertEqual(self.call('route', task_kind='implementation', task_id=self.task)['decision'], 'wait')

    def legacy_review(self):
        """A review recorded without reviewer family (as before roles existed)."""
        import gate_checks
        with patch.object(gate_checks.roles, 'review_allowed', return_value=(True, '')):
            return gate_checks.record_review(self.store, self.attempt, 'revisor-claude', 'pass', ['c1'], 'antigo')

    def test_regression_legacy_review_in_security_is_revocable_and_never_counts(self):
        self.deliver_security_by_claude()
        ev = self.legacy_review()
        self.assertNotIn(roles.REVIEWER_FAMILY_KEY, ev.get('extensions', {}))
        self.assertIn(ev['id'], self.call('gate_evaluate', task_id=self.task)['rejected_reviews'])
        agent_registry.disable(self.store, 'revisor-claude')
        verdict = self.call('gate_evaluate', task_id=self.task)
        self.assertEqual((verdict['decision'], verdict['rejected_reviews']), ('wait', [ev['id']]))

    def test_legacy_review_in_dev_keeps_counting_after_disable(self):
        self.executor = CLAUDE  # legacy reviews only count for non-local authors
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        self.legacy_review()
        agent_registry.disable(self.store, 'revisor-claude')
        self.assertEqual(self.call('gate_apply', task_id=self.task)['task_state'], 'completed')

    def test_legacy_reviewer_without_family_still_works_for_dev(self):
        self.executor = CLAUDE
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        plain = agent_registry.register(self.store, 'revisor-antigo', ['reviewer'])['token']
        self.review('revisor-antigo', plain)
        self.assertEqual(self.call('gate_apply', task_id=self.task)['task_state'], 'completed')

    def test_regression_local_author_needs_non_local_reviewer_family(self):
        self.deliver()  # author hermes / qwen3.8:27b: local-qwen
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        for name, family in (('revisor-qwen', 'local-qwen'), ('revisor-antigo', None)):
            token = agent_registry.register(self.store, name, ['reviewer'], family=family)['token']
            with self.assertRaises(ContractError):
                self.review(name, token)
        self.assertEqual(self.call('gate_evaluate', task_id=self.task)['decision'], 'wait')
        self.review('revisor-claude', self.reviewer)
        self.assertEqual(self.call('gate_apply', task_id=self.task)['task_state'], 'completed')

    def test_route_uses_task_role_and_author_family(self):
        self.use_role_task('ux')
        # Regression A: subscription still needs the owner's authorization (a live budget grant).
        self.assertEqual(self.call('route', task_kind='implementation', task_id=self.task)['decision'], 'wait')
        owner = agent_registry.register(self.store, 'dono', ['approver'])['token']
        self.call('budget_grant', provider='claude', max_tokens=1, max_cost_micro_usd=1,
                  expires_in_h=1, approver_id='dono', token=owner)
        big = self.call('route', task_kind='implementation', task_id=self.task, requirements={'tokens': 10 ** 6})
        self.assertEqual((big['family'], big['subscription']), ('claude', True))  # token limit skipped
        self.assertEqual(self.call('route', task_kind='implementation', role='gestor')['model'], 'qwen3.8:27b')
        with self.assertRaises(ValueError):
            self.call('route', task_kind='implementation', task_id=str(uuid.uuid4()))
        with self.assertRaises(ValueError):  # explicit role must match the stored one
            self.call('route', task_kind='implementation', task_id=self.task, role='gestor')
        self.assertEqual(self.call('route', task_kind='implementation', task_id=self.task, role='ux')['role'], 'ux')
        with self.assertRaises(ValueError):  # revisor needs the attempt to know the author family
            self.call('route', task_kind='implementation', role='revisor')
        for bad in (['x'], 1, {'a': 1}):
            with self.assertRaises(ValueError):
                self.call('route', task_kind='implementation', role='revisor', attempt_id=bad)
            with self.assertRaises(ValueError):
                self.call('route', task_kind='implementation', task_id=bad)
        self.deliver()  # authored by Hermes (local-qwen)
        pick = self.call('route', task_kind='implementation', role='revisor', attempt_id=self.attempt)
        self.assertEqual((pick['family'], pick['cross_family']), ('claude', True))

    def handoff(self, chain):
        return self.call('handoff_check', task_id=self.task, chain=chain, request_id=str(uuid.uuid4()),
                         input_digest=DIGEST, signal_text='Error: rate limit exceeded, try again in 5 minutes',
                         fallback_context={'objective': 'o', 'completed': [], 'pending': ['x'],
                                           'constraints': [], 'artifact_ids': []})

    def test_handoff_skips_forbidden_authors_and_escalates_for_security(self):
        revision = self.admit_role_task('security')
        token = agent_registry.register(self.store, 'claude', ['executor'], family='claude')['token']
        self.open_with(CLAUDE, revision, token=token)
        result = self.handoff([HERMES, {'agent': 'x', 'model': 'gpt-oss:20b'}, {'agent': 'outro', 'model': 'claude-opus'}])
        self.assertEqual((result['action'], result['attempt']), ('escalate', None))

    def test_handoff_for_dev_still_moves_to_next_executor(self):
        self.call('task_admit', task_id=self.task, expected_revision=2, request_id=str(uuid.uuid4()))
        self.open_with(HERMES, self.store.get(self.task)['revision'])
        result = self.handoff([HERMES, {'agent': 'hermes', 'model': 'qwen2.5-coder:14b'}])
        self.assertEqual((result['action'], result['attempt']['executor']['model']), ('replace', 'qwen2.5-coder:14b'))

    def test_cli_reports_engine_errors_as_json_with_exit_one(self):
        with patch.object(fabrica, 'call', return_value={'error': 'motor: retry budget exhausted'}), \
                redirect_stdout(io.StringIO()) as out:
            code = fabrica.main(['gate-eval', '--task', 'T'])
        self.assertEqual((code, json.loads(out.getvalue())['error']), (1, 'motor: retry budget exhausted'))

    # --- dependencias entre tarefas (task_create dependencies / fabrica create --depends-on) ---
    BODY = dict(requirements=[{'id': 'r1', 'text': 'depois da primeira'}],
                acceptance_criteria=[{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}])

    def accept_current(self):
        self.deliver()
        self.call('gate_check', attempt_id=self.attempt, profile='tests', criterion_ids=['c1'])
        self.call('gate_review', agent_id='revisor-claude', token=self.reviewer, attempt_id=self.attempt,
                  result='pass', criterion_ids=['c1'], notes='conferido')
        done = self.call('gate_apply', task_id=self.task)
        self.assertEqual((done['decision'], done['task_state']), ('accept', 'completed'))

    def approve_delivery(self, tid):
        import painel_acoes
        with self.store.transaction() as conn:
            task = self.store.get(tid, conn)
            subject = self.store.get(self.store.acceptances(tid, conn)[-1]['basis']['subject_id'], conn)
            approval = painel_acoes._approval(self.store, conn, self.pid, task, subject, 'approve_delivery',
                                              'approved', 'teste')
            self.store.owner_decision(tid, approval['id'], task['revision'], conn=conn)

    def test_dependent_task_waits_for_gate_and_delivery_approval_then_is_admitted(self):
        import fabrica_status
        first = self.task
        made = self.call('task_create', dependencies=[{'task_id': first, 'condition': 'completed'}], **self.BODY)
        dep = made['task_id']
        self.assertEqual(made['dependencies'], [{'task_id': first, 'condition': 'completed'}])
        self.assertEqual(self.store.get(dep)['dependencies'], [{'task_id': first, 'condition': 'completed'}])
        self.assertEqual(self.call('task_plan')['waiting'], {dep: [first]})
        listed = {t['id']: t for t in fabrica_status.snapshot(self.store, self.pid)['tasks']['ready']}
        self.assertEqual(listed[fabrica_status.short(dep)]['deps'], [fabrica_status.short(first)])  # o cartao Fabrica mostra a dependencia
        with self.assertRaisesRegex(ContractError, 'dependencies'):
            self.call('task_admit', task_id=dep, expected_revision=2, request_id=str(uuid.uuid4()))
        out = self.call('dispatch', task_id=dep)
        self.assertEqual(out['decision'], 'not_admitted')
        self.assertFalse([e for e in self.store.catalog().values()
                          if e['kind'] == 'Attempt' and e['data']['task_id'] == dep])
        self.accept_current()
        # implementacao concluida pelo gate ainda espera a aprovacao de entrega do dono (scheduler P0.3)
        self.assertEqual(self.call('task_plan')['waiting'], {dep: [first]})
        with self.assertRaises(ContractError):
            self.call('task_admit', task_id=dep, expected_revision=2, request_id=str(uuid.uuid4()))
        self.approve_delivery(first)
        self.assertEqual(self.call('task_plan')['ready'], [dep])
        admitted = self.call('task_admit', task_id=dep, expected_revision=2, request_id=str(uuid.uuid4()))
        self.assertEqual(admitted['state'], 'running')

    def test_dependency_on_analysis_task_is_released_by_the_gate_alone(self):
        self.store.transition('Task', self.task, 'cancelled', expected_revision=2, reason='libera o slot')
        first = self.call('task_create', kind='analysis', **self.BODY)['task_id']
        dep = self.call('task_create', dependencies=[{'task_id': first}], **self.BODY)['task_id']
        self.assertEqual(self.store.get(dep)['dependencies'], [{'task_id': first, 'condition': 'completed'}])
        with self.assertRaises(ContractError):
            self.call('task_admit', task_id=dep, expected_revision=2, request_id=str(uuid.uuid4()))
        self.task = first
        self.accept_current()
        self.assertEqual(self.call('task_admit', task_id=dep, expected_revision=2,
                                   request_id=str(uuid.uuid4()))['state'], 'running')

    def test_task_create_without_dependencies_keeps_the_old_shape(self):
        made = self.call('task_create', **self.BODY)
        self.assertEqual((made['dependencies'], self.store.get(made['task_id'])['dependencies']), ([], []))
        self.assertEqual(self.call('task_create', dependencies=None, **self.BODY)['dependencies'], [])

    def test_task_create_refuses_bad_dependencies(self):
        first = self.task
        own = str(uuid.uuid5(uuid.UUID(self.pid), 'task:auto'))
        cancelled = self.call('task_create', **self.BODY)['task_id']
        self.store.transition('Task', cancelled, 'cancelled', expected_revision=2, reason='teste')
        analysis = self.call('task_create', kind='analysis', **self.BODY)['task_id']
        other = task()
        other.update(project_id=str(uuid.uuid4()), state='draft', dependencies=[])
        self.store.insert('Task', other)
        cases = [
            ({'request_id': 'auto', 'dependencies': [{'task_id': own}]}, 'si mesma'),
            ({'dependencies': [{'task_id': str(uuid.uuid4())}]}, 'nao existe'),
            ({'dependencies': [{'task_id': other['id']}]}, 'nao existe'),
            ({'dependencies': [{'task_id': first, 'condition': 'done'}]}, 'condition'),
            ({'dependencies': [{'task_id': first, 'condition': None}]}, 'condition'),
            ({'dependencies': [{'task_id': first}, {'task_id': first, 'condition': 'approved'}]}, 'repetida'),
            ({'dependencies': [{'task_id': first[:8]}]}, 'task_id completo'),
            ({'dependencies': [{'task_id': first.upper()}]}, 'task_id completo'),
            ({'dependencies': [{'task_id': 7}]}, 'task_id'),
            ({'dependencies': [{'task_id': first, 'extra': 1}]}, 'cada item'),
            ({'dependencies': [first]}, 'cada item'),
            ({'dependencies': {'task_id': first}}, 'lista'),
            ({'dependencies': [{'task_id': str(uuid.uuid4())} for _ in range(17)]}, 'lista'),
            ({'dependencies': [{'task_id': cancelled}]}, 'cancelled'),
            ({'dependencies': [{'task_id': analysis, 'condition': 'approved'}]}, 'analysis'),
        ]
        for extra, message in cases:
            before = len(self.store.catalog())
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                self.call('task_create', **dict(self.BODY, **extra))
            self.assertEqual(len(self.store.catalog()), before)
        # replay do mesmo request_id com outras dependencias e recusado
        self.call('task_create', request_id='dep-1', dependencies=[{'task_id': first}], **self.BODY)
        with self.assertRaisesRegex(ValueError, 'request_id'):
            self.call('task_create', request_id='dep-1', **self.BODY)
        self.assertTrue(self.call('task_create', request_id='dep-1', dependencies=[{'task_id': first}],
                                  **self.BODY)['replay'])

    def test_dependency_cycle_is_refused(self):
        # o grafo gravado so aponta para tarefas que ja existiam, entao o ciclo nao nasce pela API;
        # a checagem cobre mesmo assim um catalogo em que uma tarefa ja aponta para o id novo
        new, a, b = (str(uuid.uuid4()) for _ in range(3))
        catalog = {a: {'kind': 'Task', 'data': {'id': a, 'project_id': self.pid, 'state': 'ready',
                                                 'delivery_decision': 'pending',
                                                 'dependencies': [{'task_id': b, 'condition': 'completed'}]}},
                   b: {'kind': 'Task', 'data': {'id': b, 'project_id': self.pid, 'state': 'ready',
                                                 'delivery_decision': 'pending',
                                                 'dependencies': [{'task_id': new, 'condition': 'completed'}]}}}
        with self.assertRaisesRegex(ValueError, 'ciclo'):
            panel.dependency_check(catalog, self.pid, new, [{'task_id': a, 'condition': 'completed'}])
        catalog[b]['data']['dependencies'] = []
        panel.dependency_check(catalog, self.pid, new, [{'task_id': a, 'condition': 'completed'}])

    def test_cli_create_depends_on_parses_id_and_condition(self):
        base = ['create', '--requirement', 'r', '--criterion', 'c1|ok|test']
        args = fabrica.parser().parse_args(base + ['--depends-on', 'A1', '--depends-on', 'B2:approved',
                                                   '--depends-on', 'C3:completed'])
        self.assertEqual(fabrica.build(args)['dependencies'],
                         [{'task_id': 'A1', 'condition': 'completed'}, {'task_id': 'B2', 'condition': 'approved'},
                          {'task_id': 'C3', 'condition': 'completed'}])
        self.assertNotIn('dependencies', fabrica.build(fabrica.parser().parse_args(base)))
        for bad in ('A1:done', ':approved', ''):
            with self.assertRaises(SystemExit):
                fabrica.build(fabrica.parser().parse_args(base + ['--depends-on', bad]))
        with patch.object(fabrica, 'call', return_value={'task_id': 'x'}) as sent, redirect_stdout(io.StringIO()):
            self.assertEqual(fabrica.main(base + ['--depends-on', self.task]), 0)
        self.assertEqual(sent.call_args[0][0]['dependencies'], [{'task_id': self.task, 'condition': 'completed'}])


if __name__ == '__main__':
    unittest.main()
