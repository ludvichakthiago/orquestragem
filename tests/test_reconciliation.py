"""Safe recovery tests use a temporary SQLite store and observed Orca snapshots only."""
from hashlib import sha256
from pathlib import Path
import tempfile
import sys
import unittest
import uuid
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))

import contract_runtime
from contract_store import Store
from reconciliation import reconcile_attempt


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / 'state.sqlite')
        self.task_id = uuid.uuid4().hex
        self.prompt = 'Synthetic recovery request with no private content.'
        self.session = str(uuid.uuid4())
        with self.store.transaction() as conn:
            contract_runtime.begin(self.store, conn, self.task_id, self.root, self.prompt)
            contract_runtime.advance(self.store, conn, self.task_id, 'dispatched')
            contract_runtime.receipt(self.store, conn, self.task_id, self.session)
            contract_runtime.advance(self.store, conn, self.task_id, 'running')
            contract_runtime.settle(self.store, conn, self.task_id, 'unknown')
        self.attempt_id = str(uuid.uuid5(uuid.UUID(self.task_id), 'attempt-1'))

    def snapshot(self, state='done', *, session='default', prompt=True, complete=True):
        digest = (sha256(self.prompt.encode()).hexdigest() if prompt else None)
        return {'state': state, 'session_id': self.session if session == 'default' else session,
                'prompt_digest': digest, 'transcript_complete': complete}

    def test_exact_done_reconciliation_from_blocked_task(self):
        result = reconcile_attempt(self.store, self.attempt_id, self.snapshot(),
                                   reply_text='Synthetic provider response.')
        attempt = self.store.get(self.attempt_id)
        task = self.store.get(str(uuid.UUID(self.task_id)))
        catalog = self.store.catalog()
        evidence = [x['data'] for x in catalog.values() if x['kind'] == 'Evidence']
        self.assertEqual(attempt['state'], 'reported')
        self.assertEqual(task['state'], 'validating')
        self.assertEqual(task['delivery_decision'], 'pending')
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['result'], 'inconclusive')
        self.assertEqual(result['decision'], 'reported_inconclusive')
        self.assertNotIn(self.prompt, str(catalog))
        self.assertNotIn(self.prompt, str(catalog))

    def test_wrong_session_or_prompt_digest_does_not_mutate(self):
        before = self.store.catalog()
        cases = [self.snapshot(session=str(uuid.uuid4()))]
        for observed in cases:
            with self.subTest(observed=observed):
                result = reconcile_attempt(self.store, self.attempt_id, observed,
                                           reply_text='Synthetic response.',
                                           )
                self.assertEqual(self.store.catalog(), before)
                self.assertEqual(result['decision'], 'uncertain')

    def test_missing_session_or_unverified_request_stays_unknown(self):
        before = self.store.catalog()
        cases = [self.snapshot(session=None),
                 {'state':'not_found','session_id':None,'prompt_digest':None,'transcript_complete':False},
                 self.snapshot(prompt=False), self.snapshot(complete=False)]
        for observed in cases:
            with self.subTest(observed=observed):
                reconcile_attempt(self.store, self.attempt_id, observed,
                                  reply_text='Synthetic response.')
                self.assertEqual(self.store.catalog(), before)

    def test_running_or_failed_observation_never_resends_or_approves(self):
        before = self.store.catalog()
        for state in ('running', 'failed', 'unknown'):
            with self.subTest(state=state):
                result = reconcile_attempt(self.store, self.attempt_id,
                                           self.snapshot(state=state), reply_text=None)
                self.assertEqual(self.store.catalog(), before)
                self.assertNotEqual(result['decision'], 'reported_inconclusive')

    def test_repeated_verified_reconciliation_is_idempotent(self):
        observed = self.snapshot()
        reconcile_attempt(self.store, self.attempt_id, observed,
                          reply_text='Synthetic provider response.')
        first = self.store.catalog()
        result = reconcile_attempt(self.store, self.attempt_id, observed,
                                   reply_text='Synthetic provider response.')
        self.assertEqual(self.store.catalog(), first)
        self.assertEqual(result['decision'], 'unchanged')

    def test_running_task_after_crash_can_reconcile_verified_done_turn(self):
        # Simulate a crash after the durable provider session receipt but before
        # the task was settled to blocked. The turn itself is marked unknown.
        with self.store.transaction() as conn:
            task = self.store.get(str(uuid.UUID(self.task_id)), conn)
            self.store.transition('Task', task['id'], 'ready', expected_revision=task['revision'],
                                  reason='synthetic test reset', conn=conn)
            task = self.store.get(task['id'], conn)
            self.store.transition('Task', task['id'], 'running', expected_revision=task['revision'], conn=conn)
        result = reconcile_attempt(self.store, self.attempt_id, self.snapshot(),
                                   reply_text='Synthetic provider response.')
        self.assertEqual(result['decision'], 'reported_inconclusive')
        self.assertEqual(self.store.get(str(uuid.UUID(self.task_id)))['state'], 'validating')

    def test_partial_reconciliation_failure_rolls_back_all_contracts(self):
        before = self.store.catalog()
        original = self.store.insert

        def fail_evidence(kind, data, conn=None):
            if kind == 'Evidence':
                raise RuntimeError('synthetic evidence write failure')
            return original(kind, data, conn)

        with patch.object(self.store, 'insert', side_effect=fail_evidence):
            with self.assertRaises(RuntimeError):
                reconcile_attempt(self.store, self.attempt_id, self.snapshot(),
                                  reply_text='Synthetic provider response.')
        self.assertEqual(self.store.catalog(), before)


if __name__ == '__main__':
    unittest.main()
