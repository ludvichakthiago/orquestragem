"""Checkpoint durability and integrity on isolated SQLite databases."""
from pathlib import Path
import copy
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import contract_runtime as runtime
from contract_store import Store
from contracts import ContractError
import checkpoints


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'state.sqlite'
        self.store = Store(self.path)
        self.task = uuid.uuid4().hex
        self.aid = str(uuid.uuid5(uuid.UUID(self.task), 'attempt-1'))
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, self.task, self.root, 'synthetic checkpoint fixture')
        self.context = dict(objective='Synthetic objective', completed=['Inspected fixture'],
                            pending=['Implement next step'], constraints=['Local only'], artifact_ids=[])

    def save(self, context=None, **kwargs):
        return checkpoints.save(self.store, self.aid, self.context if context is None else context,
                                expected_revision=self.store.get(self.aid, conn=kwargs.get('conn'))['revision'], **kwargs)

    def test_roundtrip_survives_store_reopen(self):
        artifact = self.save()
        self.assertEqual(artifact['kind'], 'checkpoint')
        self.assertEqual(checkpoints.load(Store(self.path), self.aid), self.context)
        self.assertEqual(self.store.get(self.aid)['checkpoint_ref'], artifact['id'])
        self.assertEqual(self.store.get(self.aid)['state'], 'prepared')

    def test_stale_revision_is_rejected_without_mutation(self):
        self.save()
        before = self.store.catalog()
        with self.assertRaises(ContractError):
            checkpoints.save(self.store, self.aid, self.context, expected_revision=1)
        self.assertEqual(self.store.catalog(), before)

    def test_malformed_or_oversized_context_does_not_mutate(self):
        malformed = [dict(self.context, objective=''), dict(self.context, pending='not a list'),
                     dict(self.context, extra='unexpected'), dict(self.context, objective='x' * 65537)]
        for context in malformed:
            with self.subTest(context_type=list(context)):
                before = self.store.catalog()
                with self.assertRaises(ContractError):
                    self.save(context)
                self.assertEqual(self.store.catalog(), before)

    def test_nonexistent_artifact_reference_is_rejected(self):
        before = self.store.catalog()
        with self.assertRaises(ContractError):
            self.save(dict(self.context, artifact_ids=[str(uuid.uuid4())]))
        self.assertEqual(self.store.catalog(), before)

    def test_tampered_payload_is_refused(self):
        artifact = self.save()
        with self.store.transaction() as conn:
            conn.execute('UPDATE contract_checkpoints SET data=? WHERE id=?', ('{}', artifact['id']))
        with self.assertRaises(ContractError):
            checkpoints.load(self.store, self.aid)

    def test_outer_transaction_rollback_discards_checkpoint(self):
        before = self.store.catalog()
        with self.assertRaisesRegex(RuntimeError, 'synthetic rollback'):
            with self.store.transaction() as conn:
                self.save(conn=conn)
                raise RuntimeError('synthetic rollback')
        self.assertEqual(self.store.catalog(), before)
        self.assertNotIn('checkpoint_ref', self.store.get(self.aid))

    def test_new_version_retains_previous_immutable_artifact(self):
        first = self.save()
        old = copy.deepcopy(first)
        second = self.save(dict(self.context, completed=['Implemented step']))
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(self.store.get(first['id']), old)
        self.assertEqual(self.store.get(self.aid)['checkpoint_ref'], second['id'])
        self.assertEqual(checkpoints.load(self.store, self.aid)['completed'], ['Implemented step'])

    def test_cross_task_artifact_reference_is_rejected(self):
        other = uuid.uuid4().hex
        other_aid = str(uuid.uuid5(uuid.UUID(other), 'attempt-1'))
        other_root = self.root / 'other'
        other_root.mkdir()
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, other, other_root, 'other task')
        artifact = checkpoints.save(self.store, other_aid, self.context, expected_revision=1)
        before = self.store.catalog()
        with self.assertRaises(ContractError):
            self.save(dict(self.context, artifact_ids=[artifact['id']]))
        self.assertEqual(self.store.catalog(), before)

    def test_failed_update_rolls_back_even_when_outer_catches_error(self):
        self.save()
        before = self.store.catalog()
        with self.store.transaction() as conn:
            blobs = conn.execute('SELECT id,data FROM contract_checkpoints ORDER BY id').fetchall()
            with patch.object(self.store, 'update', side_effect=RuntimeError('synthetic update failure')):
                with self.assertRaisesRegex(RuntimeError, 'synthetic update failure'):
                    self.save(dict(self.context, pending=['Changed plan']), conn=conn)
            self.assertEqual(self.store.catalog(conn), before)
            self.assertEqual(conn.execute('SELECT id,data FROM contract_checkpoints ORDER BY id').fetchall(), blobs)
        self.assertEqual(self.store.catalog(), before)


if __name__ == '__main__':
    unittest.main()
