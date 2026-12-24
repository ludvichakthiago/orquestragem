"""C6: check em outra conta pela fila contract_check_jobs, com um runner falso (thread) ou o
scripts/check_runner.py de verdade rodando na mesma conta (o aceite com orq-teste e do dono)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_contracts import task
from test_gate_checks import _isolate_key, DIGEST
from git_teste import git
from contract_store import Store
from contracts import ContractError
import agent_registry
import check_queue
import check_runner
import controle
import gate_checks as gc

PY = sys.executable
TEST_FILE = 'import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n'


class QueueBase(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.root / 'trabalho'
        self.repo = self.work / 'repo'
        self.repo.mkdir(parents=True)
        git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'a.txt').write_text('um\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD').strip()
        (self.repo / 'test_x.py').write_text(TEST_FILE)
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'entrega')
        self.store = Store(self.root / 'state.sqlite')
        t = task()
        t.update(state='draft')
        self.store.insert('Task', t)
        attempt = dict(schema_version=1, id=str(uuid.uuid4()), project_id=t['project_id'],
                       created_at=t['created_at'], revision=1, task_id=t['id'], number=1,
                       executor={'agent': 'codex', 'model': 'm'}, state='prepared', fencing_token=0,
                       idempotency_key='k1', input_digest=DIGEST, provider_refs={})
        self.store.insert('Attempt', attempt)
        self.store.transition('Attempt', attempt['id'], 'dispatched', 1)
        self.attempt = attempt['id']
        gc.snapshot_worktree(self.store, self.attempt, self.repo, self.base, author_id='codex')
        self.enterContext(patch.dict(os.environ, {'ORQUESTRAGEM_CHECK_RUNNER': 'remote',
                                                  'ORQUESTRAGEM_CHECK_CLAIM_WAIT': '5',
                                                  'ORQUESTRAGEM_WORK_ROOT': str(self.work)}))
        self.enterContext(patch.object(check_queue, 'POLL', 0.02))

    def runner(self, handle, agent='orq-teste'):
        """Thread que reivindica um job e entrega handle(job) -> resultado (ou None para nao entregar)."""
        seen = {}

        def loop():
            end = time.time() + 10
            while time.time() < end:
                job = check_queue.claim(self.store, agent)
                if job:
                    seen['job'] = job
                    res = handle(job)
                    if res is not None:
                        try:
                            seen['reply'] = check_queue.result(self.store, agent, job['id'], job['claim_token'], **res)
                        except ContractError as exc:
                            seen['error'] = str(exc)
                    return
                time.sleep(0.02)
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        return seen

    def real(self, job):
        return check_runner.run_job(job, self.work)

    def owned(self):
        return gc.run_check(self.store, self.attempt, [PY, '-I', '-B', '-m', 'unittest', 'discover', '-s', '.'],
                            self.repo, kind='test', criterion_ids=['c1'], timeout=60)


class RemoteCheckTests(QueueBase):
    def test_owned_job_runs_in_runner_and_engine_verifies_nonce(self):
        seen = self.runner(self.real)
        ev = self.owned()
        self.assertEqual(ev['result'], 'pass')
        self.assertEqual(seen['job']['kind'], 'owned')
        self.assertEqual(seen['job']['cwd'], str(self.repo))
        self.assertEqual(seen['reply']['state'], 'done')
        self.assertIn('[runner do dono] OK: ran=1', gc.get_output_text(self.store, ev['output_ref']))

    def test_plain_job_and_secret_redaction_stay_in_engine(self):
        (self.repo / 'p.py').write_text('print("token=abcdef123456")\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'p')
        gc.snapshot_worktree(self.store, self.attempt, self.repo, self.base, author_id='codex')
        self.runner(self.real)
        ev = gc.run_check(self.store, self.attempt, [PY, 'p.py'], self.repo, kind='test', criterion_ids=['c1'])
        self.assertEqual(ev['result'], 'pass')
        text = gc.get_output_text(self.store, ev['output_ref'])
        self.assertIn('[REDACTED]', text)
        self.assertNotIn('abcdef123456', text)

    def test_wrong_nonce_fails(self):
        def forged(job):
            res = self.real(dict(job))
            marker = json.loads(res['marker'])
            res['marker'] = json.dumps(dict(marker, nonce='0' * 64))
            return res
        self.runner(forged)
        ev = self.owned()
        self.assertEqual(ev['result'], 'fail')
        self.assertIn('nonce errado', gc.get_output_text(self.store, ev['output_ref']))

    def test_missing_marker_fails_even_with_exit_zero(self):
        self.runner(lambda job: {'exit_code': 0, 'output': 'Ran 1 test\nOK', 'duration_ms': 1, 'marker': None})
        self.assertEqual(self.owned()['result'], 'fail')

    def test_no_runner_fails(self):
        with patch.dict(os.environ, {'ORQUESTRAGEM_CHECK_CLAIM_WAIT': '0.2'}):
            ev = self.owned()
        self.assertEqual(ev['result'], 'fail')
        self.assertIn('runner ausente', gc.get_output_text(self.store, ev['output_ref']))

    def test_deadline_fails_and_late_result_refused(self):
        hold = threading.Event()
        self.addCleanup(hold.set)

        def slow(job):
            hold.wait(5)
            return {'exit_code': 0, 'output': '', 'duration_ms': 1, 'marker': None}
        with patch.object(check_queue, 'GRACE', 0.0):
            seen = self.runner(slow)
            ev = gc.run_check(self.store, self.attempt, [PY, '-I', '-B', '-m', 'unittest', 'discover', '-s', '.'],
                              self.repo, kind='test', criterion_ids=['c1'], timeout=0.3)
        self.assertEqual(ev['result'], 'fail')
        self.assertIn('prazo estourado', gc.get_output_text(self.store, ev['output_ref']))
        hold.set()
        time.sleep(0.2)
        self.assertIn('not claimed', seen.get('error', ''))  # o job ja falhou: resultado recusado

    def test_other_agent_and_wrong_token_refused(self):
        job_id = check_queue.enqueue(self.store, self.attempt, 'plain', [PY, 'x.py'], self.repo, 10)
        job = check_queue.claim(self.store, 'orq-teste')
        self.assertEqual(job['id'], job_id)
        self.assertIsNone(check_queue.claim(self.store, 'orq-teste'))
        res = dict(exit_code=0, output='', duration_ms=1)
        with self.assertRaises(ContractError):
            check_queue.result(self.store, 'outro', job_id, job['claim_token'], **res)
        with self.assertRaises(ContractError):
            check_queue.result(self.store, 'orq-teste', job_id, 'x' * 48, **res)
        with self.assertRaises(ContractError):
            check_queue.result(self.store, 'orq-teste', job_id, job['claim_token'], exit_code='0', output='',
                               duration_ms=1)
        self.assertEqual(check_queue.result(self.store, 'orq-teste', job_id, job['claim_token'], **res)['state'], 'done')
        with self.assertRaises(ContractError):  # uma vez so
            check_queue.result(self.store, 'orq-teste', job_id, job['claim_token'], **res)

    def test_restart_fails_pending_jobs_of_previous_boot(self):
        job_id = check_queue.enqueue(self.store, self.attempt, 'plain', [PY, 'x.py'], self.repo, 10)
        with patch.object(check_queue, 'BOOT', str(uuid.uuid4())):
            self.assertIsNone(check_queue.claim(self.store, 'orq-teste'))
        found = check_queue.job(self.store, job_id)
        self.assertEqual(found['state'], 'failed')
        self.assertIn('reiniciado', found['reason'])

    def test_flag_off_runs_locally(self):
        with patch.dict(os.environ, {'ORQUESTRAGEM_CHECK_RUNNER': ''}), \
                patch.object(check_queue, 'enqueue', side_effect=AssertionError('queued')):
            self.assertEqual(self.owned()['result'], 'pass')

    def test_artifact_check_runs_test_file_remotely(self):
        self.runner(self.real)
        ev = gc.check_artifacts(self.store, self.attempt, self.repo, ['test_x.py'], criterion_ids=['c1'],
                                profile_argv=[PY, '-m', 'unittest'])
        self.assertEqual(ev['result'], 'pass')


class RunnerTests(QueueBase):
    def test_cwd_outside_work_root_refused(self):
        outside = self.root / 'fora'
        outside.mkdir()
        for cwd in (outside, self.work / '..' / 'fora', self.work, self.root / 'nao-existe'):
            res = check_runner.run_job({'kind': 'plain', 'argv': [PY, '-V'], 'cwd': str(cwd), 'timeout': 10},
                                       self.work)
            self.assertEqual(res['exit_code'], -1, cwd)
            self.assertIn('ORQUESTRAGEM_WORK_ROOT', res['output'])

    def test_argv_outside_allowlist_refused(self):
        res = check_runner.run_job({'kind': 'plain', 'argv': ['powershell', '-c', 'x'], 'cwd': str(self.repo),
                                    'timeout': 10}, self.work)
        self.assertEqual(res['exit_code'], -1)
        self.assertIn('argv recusado', res['output'])

    def test_result_body_fits_the_panel_limit(self):
        job = {'id': 'j', 'claim_token': 't'}
        body = check_runner.result_body('p', job, {'exit_code': 1, 'output': 'é\n' * 50000, 'duration_ms': 1,
                                                   'marker': '{"nonce":"n"}'})
        self.assertLessEqual(len(json.dumps(body).encode('utf-8')), check_runner.BODY_LIMIT)
        self.assertIn('omitido', body['output'])

    def test_once_with_injected_call(self):
        job_id = check_queue.enqueue(self.store, self.attempt, 'plain', [PY, '-c', 'print(1)'], self.repo, 10)
        calls = []

        def call(body):
            calls.append(body['action'])
            if body['action'] == 'check_claim':
                job = check_queue.claim(self.store, 'orq-teste')
                return {'job': job}
            return check_queue.result(self.store, 'orq-teste', body['job_id'], body['claim_token'],
                                      body['exit_code'], body['output'], body['duration_ms'], body['marker'])
        # python -c e codigo inline: a allowlist do runner recusa (mesma regra do motor) e devolve -1
        self.assertEqual(check_runner.once(call, 'p', self.work)['state'], 'done')
        self.assertEqual(calls, ['check_claim', 'check_result'])
        self.assertEqual(check_queue.job(self.store, job_id)['result']['exit_code'], -1)
        self.assertIsNone(check_runner.once(call, 'p', self.work))


class AgentApiTests(QueueBase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(controle.contract_runtime, 'store', return_value=self.store))
        reg = agent_registry.register
        self.tok = {n: reg(self.store, n, r)['token'] for n, r in (('orq-teste', ['checker']), ('exec', ['executor']))}

    def test_checker_claims_and_returns_through_agent_api(self):
        job_id = check_queue.enqueue(self.store, self.attempt, 'plain', [PY, 'x.py'], self.repo, 10)
        got = controle.agent_control({'action': 'check_claim', 'agent_id': 'spoof'}, 'orq-teste', self.tok['orq-teste'])
        job = got['job']
        self.assertEqual(job['id'], job_id)
        out = controle.agent_control({'action': 'check_result', 'job_id': job_id, 'claim_token': job['claim_token'],
                                      'exit_code': 0, 'output': 'ok', 'duration_ms': 3}, 'orq-teste',
                                     self.tok['orq-teste'])
        self.assertEqual(out['state'], 'done')
        self.assertEqual(check_queue.job(self.store, job_id)['claimed_by'], 'orq-teste')

    def test_non_checker_and_owner_path_refused(self):
        for op in ('check_claim', 'check_result'):
            with self.assertRaises(controle.AgentRefused):
                controle.agent_control({'action': op}, 'exec', self.tok['exec'])
            with self.assertRaises(controle.AgentRefused):
                controle.agent_control({'action': op}, 'orq-teste', 'x' * 43)
            with self.assertRaises(ValueError):  # control() (dono sem cabecalhos) nunca serve a fila
                controle.control({'project': controle.ROOT.name, 'action': op})


if __name__ == '__main__':
    unittest.main()
