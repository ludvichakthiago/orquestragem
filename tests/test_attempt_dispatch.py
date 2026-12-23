"""Attempt dispatch, fencing, outbox and executor handoff on temporary databases."""
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

from test_contracts import task
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import attempt_dispatch as dispatch
import attempt_leases as leases
import checkpoints
import task_admission

DIGEST = {'algorithm': 'sha256', 'value': 'a' * 64}
AGENT_A = {'agent': 'codex', 'model': 'gpt-a'}
AGENT_B = {'agent': 'hermes', 'model': 'qwen-local'}
CONTEXT = {'objective': 'entregar modulo', 'completed': ['parte 1'], 'pending': ['parte 2'],
           'constraints': ['sem rede'], 'artifact_ids': []}


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'state.sqlite'
        self.store = Store(self.path)
        self.project = str(uuid.uuid4())

    def running_task(self, max_attempts=3):
        value = task()
        value.update(project_id=self.project, state='draft', dependencies=[],
                     retry_budget={'max_attempts': max_attempts, 'used_attempts': 0})
        self.store.insert('Task', value)
        self.store.transition('Task', value['id'], 'ready', expected_revision=1)
        task_admission.admit(self.store, self.project, value['id'], expected_revision=2,
                             request_id=str(uuid.uuid4()))
        return value['id']

    def open(self, ident, executor=AGENT_A, request=None):
        revision = self.store.get(ident)['revision']
        return dispatch.open_attempt(self.store, self.project, ident, executor=executor,
                                     request_id=request or str(uuid.uuid4()), input_digest=DIGEST,
                                     expected_task_revision=revision)

    def live(self, ident, executor=AGENT_A):
        attempt = self.open(ident, executor)['attempt']
        dispatch.confirm_dispatch(self.store, attempt['id'], expected_revision=1,
                                  provider_refs={'session': 'abc'})
        claimed = leases.claim(self.store, attempt['id'])
        return attempt['id'], claimed['fencing_token']

    def test_open_consumes_budget_and_replay_does_not(self):
        ident = self.running_task()
        request = str(uuid.uuid4())
        first = self.open(ident, request=request)
        self.assertFalse(first['replay'])
        self.assertEqual(first['attempt']['state'], 'prepared')
        self.assertEqual(self.store.get(ident)['retry_budget']['used_attempts'], 1)
        again = dispatch.open_attempt(self.store, self.project, ident, executor=AGENT_A,
                                      request_id=request, input_digest=DIGEST,
                                      expected_task_revision=1)
        self.assertTrue(again['replay'])
        self.assertEqual(again['attempt']['id'], first['attempt']['id'])
        self.assertEqual(self.store.get(ident)['retry_budget']['used_attempts'], 1)

    def test_reused_request_with_other_executor_is_refused(self):
        ident = self.running_task()
        request = str(uuid.uuid4())
        self.open(ident, request=request)
        with self.assertRaises(ContractError):
            self.open(ident, AGENT_B, request=request)

    def test_requires_running_task_and_single_open_attempt(self):
        value = task()
        value.update(project_id=self.project, state='draft', dependencies=[])
        self.store.insert('Task', value)
        with self.assertRaises(ContractError):
            self.open(value['id'])
        ident = self.running_task()
        self.open(ident)
        with self.assertRaises(ContractError):
            self.open(ident)

    def test_retry_budget_blocks_extra_attempts(self):
        ident = self.running_task(max_attempts=1)
        attempt = self.open(ident)['attempt']
        self.store.transition('Attempt', attempt['id'], 'failed', 1, reason='falhou')
        with self.assertRaises(ContractError):
            self.open(ident)

    def test_confirm_dispatch_persists_refs_and_state(self):
        ident = self.running_task()
        attempt = self.open(ident)['attempt']
        done = dispatch.confirm_dispatch(Store(self.path), attempt['id'], expected_revision=1,
                                         provider_refs={'session': 's1'})
        self.assertEqual((done['state'], done['provider_refs']), ('dispatched', {'session': 's1'}))
        with self.assertRaises(ContractError):
            dispatch.confirm_dispatch(self.store, attempt['id'], expected_revision=1,
                                      provider_refs={'session': 's2'})

    def test_stale_token_is_fenced_and_report_is_not_completion(self):
        ident = self.running_task()
        aid, token = self.live(ident)
        with self.assertRaises(ContractError):
            dispatch.fence(self.store, aid, token + 1)
        reported = dispatch.report(self.store, aid, token)
        self.assertEqual(reported['state'], 'reported')
        self.assertEqual(self.store.get(ident)['state'], 'running')
        with self.assertRaises(ContractError):
            dispatch.report(self.store, aid, token)

    def test_outbox_pending_replay_is_not_repeated(self):
        ident = self.running_task()
        aid, token = self.live(ident)
        effect = str(uuid.uuid4())
        first = dispatch.begin_effect(self.store, aid, token, effect, 'push', {'branch': 'x'})
        self.assertFalse(first['replay'])
        second = dispatch.begin_effect(self.store, aid, token, effect, 'push', {'branch': 'x'})
        self.assertEqual((second['replay'], second['status']), (True, 'pending'))
        with self.assertRaises(ContractError):
            dispatch.begin_effect(self.store, aid, token, effect, 'push', {'branch': 'other'})
        dispatch.finish_effect(self.store, aid, token, effect, 'confirmed')
        self.assertEqual(dispatch.pending_effects(self.store, aid), [])

    def test_handoff_carries_checkpoint_to_new_executor(self):
        ident = self.running_task()
        aid, _ = self.live(ident)
        old = self.store.get(aid)
        checkpoints.save(self.store, aid, CONTEXT, expected_revision=old['revision'])
        request = str(uuid.uuid4())
        moved = dispatch.replace_executor(self.store, self.project, ident, new_executor=AGENT_B,
                                          request_id=request, reason='cota esgotada',
                                          input_digest=DIGEST)
        new = moved['attempt']
        self.assertEqual((new['number'], new['executor'], new['state']), (2, AGENT_B, 'prepared'))
        self.assertEqual(self.store.get(aid)['state'], 'cancelled')
        self.assertEqual(checkpoints.load(self.store, new['id']), CONTEXT)
        again = dispatch.replace_executor(self.store, self.project, ident, new_executor=AGENT_B,
                                          request_id=request, reason='cota esgotada',
                                          input_digest=DIGEST)
        self.assertTrue(again['replay'])
        self.assertEqual(self.store.get(ident)['retry_budget']['used_attempts'], 2)

    def test_old_executor_is_fenced_after_handoff(self):
        ident = self.running_task()
        aid, token = self.live(ident)
        dispatch.replace_executor(self.store, self.project, ident, new_executor=AGENT_B,
                                  request_id=str(uuid.uuid4()), reason='cota esgotada',
                                  input_digest=DIGEST, fallback_context=CONTEXT)
        with self.assertRaises(ContractError):
            dispatch.report(self.store, aid, token)
        with self.assertRaises(ContractError):
            dispatch.begin_effect(self.store, aid, token, str(uuid.uuid4()), 'push', {})

    def test_handoff_refused_with_uncertain_effect_until_reconciled(self):
        ident = self.running_task()
        aid, token = self.live(ident)
        effect = str(uuid.uuid4())
        dispatch.begin_effect(self.store, aid, token, effect, 'push', {})
        args = dict(new_executor=AGENT_B, request_id=str(uuid.uuid4()), reason='cota esgotada',
                    input_digest=DIGEST, fallback_context=CONTEXT)
        with self.assertRaises(ContractError):
            dispatch.replace_executor(self.store, self.project, ident, **args)
        self.assertEqual(self.store.get(aid)['state'], 'dispatched')
        dispatch.reconcile_effect(self.store, effect, 'failed', 'remoto sem o commit')
        moved = dispatch.replace_executor(self.store, self.project, ident, **args)
        self.assertEqual(moved['attempt']['number'], 2)

    def test_handoff_without_any_context_is_refused_and_atomic(self):
        ident = self.running_task()
        aid, _ = self.live(ident)
        before = self.store.catalog()
        with self.assertRaises(ContractError):
            dispatch.replace_executor(self.store, self.project, ident, new_executor=AGENT_B,
                                      request_id=str(uuid.uuid4()), reason='cota esgotada',
                                      input_digest=DIGEST)
        self.assertEqual(self.store.catalog(), before)


if __name__ == '__main__':
    unittest.main()
