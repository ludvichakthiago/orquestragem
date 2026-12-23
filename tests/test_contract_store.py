"""Durability and transaction boundary tests using isolated SQLite databases."""
import copy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from test_contracts import task, fixtures
from contracts import ContractError
from contract_store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'contracts.sqlite'
        self.store = Store(self.path)

    def test_insert_durable_and_duplicate_conflict(self):
        value = task()
        self.store.insert('Task', value)
        self.store.insert('Task', copy.deepcopy(value))
        self.assertEqual(Store(self.path).get(value['id']), value)
        changed = dict(value, policy_ref='different')
        with self.assertRaises(ContractError):
            self.store.insert('Task', changed)
        self.assertEqual(self.store.get(value['id']), value)

    def test_transaction_rolls_back_insert_and_transition(self):
        value = task()
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            with self.store.transaction() as conn:
                self.store.insert('Task', value, conn=conn)
                raise RuntimeError('injected')
        self.assertNotIn(value['id'], self.store.catalog())
        self.store.insert('Task', value)
        before = self.store.catalog()
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            with self.store.transaction() as conn:
                self.store.transition('Task', value['id'], 'ready', expected_revision=1, conn=conn)
                raise RuntimeError('injected')
        self.assertEqual(self.store.catalog(), before)

    def test_only_one_concurrent_revision_wins(self):
        value = task()
        self.store.insert('Task', value)
        def update(_):
            try:
                Store(self.path).transition('Task', value['id'], 'ready', expected_revision=1)
                return 'won'
            except ContractError:
                return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(update, range(2)))
        self.assertCountEqual(results, ['won', 'conflict'])
        saved = self.store.get(value['id'])
        self.assertEqual(saved['revision'], 2)
        self.assertEqual(saved['state'], 'ready')
        events = [v for v in self.store.catalog().values() if v['kind'] == 'Event']
        self.assertEqual(len(events), 1)

    def test_no_completion_without_evidence(self):
        value = task()
        self.store.insert('Task', value)
        for revision, state in enumerate(('ready','running','validating'), 1):
            self.store.transition('Task', value['id'], state, expected_revision=revision)
        with self.assertRaises(ContractError):
            self.store.transition('Task', value['id'], 'completed', expected_revision=4)
        self.assertEqual(self.store.get(value['id'])['state'], 'validating')

    def test_cross_project_reference_and_immutable_evidence(self):
        values = fixtures()
        for kind in ('Task','Attempt','Artifact','Evidence'):
            self.store.insert(kind, values[kind])
        changed = copy.deepcopy(values['Evidence'])
        changed['result'] = 'fail'
        with self.assertRaises(ContractError):
            self.store.insert('Evidence', changed)
        other = copy.deepcopy(values['Attempt'])
        other['project_id'] = task()['project_id']
        other['id'] = task()['id']
        with self.assertRaises(ContractError):
            self.store.insert('Attempt', other)
