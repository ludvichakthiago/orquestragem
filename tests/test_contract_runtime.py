"""Runtime bridge persists intent and uncertainty without conversation content."""
from pathlib import Path
import tempfile
import unittest
import uuid

from test_contracts import task
from contract_store import Store
import contract_runtime as runtime


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.folder / 'runtime.sqlite')
        self.task = uuid.uuid4().hex

    def begin(self):
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, self.task, self.folder, 'private synthetic request')

    def attempt(self):
        return next(v['data'] for v in self.store.catalog().values() if v['kind']=='Attempt')

    def test_intent_is_durable_before_dispatch_and_private_text_absent(self):
        self.begin()
        reopened = Store(self.folder / 'runtime.sqlite')
        self.assertEqual(reopened.get(runtime.ident(self.task))['state'], 'running')
        self.assertEqual(self.attempt()['state'], 'prepared')
        self.assertNotIn('private synthetic request', str(reopened.catalog()))

    def test_external_failure_remains_unknown_without_completion(self):
        self.begin()
        with self.store.transaction() as conn:
            runtime.advance(self.store, conn, self.task, 'dispatched')
        with self.store.transaction() as conn:
            runtime.settle(self.store, conn, self.task, 'unknown')
        self.assertEqual(self.attempt()['state'], 'unknown')
        self.assertEqual(self.store.get(runtime.ident(self.task))['state'], 'blocked')
        self.assertEqual(len([v for v in self.store.catalog().values() if v['kind']=='Attempt']), 1)

    def test_provider_done_does_not_approve_product(self):
        self.begin()
        with self.store.transaction() as conn:
            runtime.advance(self.store, conn, self.task, 'dispatched')
            runtime.receipt(self.store, conn, self.task, str(uuid.uuid4()))
            runtime.advance(self.store, conn, self.task, 'running')
            runtime.settle(self.store, conn, self.task, 'done', reply='synthetic report')
        self.assertEqual(self.attempt()['state'], 'reported')
        value = self.store.get(runtime.ident(self.task))
        self.assertEqual(value['state'], 'validating')
        self.assertEqual(value['delivery_decision'], 'pending')
        self.assertEqual(value['kind'], 'implementation')
        evidence = [v['data'] for v in self.store.catalog().values() if v['kind']=='Evidence']
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['result'], 'inconclusive')
