"""Automatic recovery metadata contains no conversation text."""
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import contract_runtime as runtime
import checkpoints
from contract_store import Store


class AutoCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'state.sqlite'
        self.store = Store(self.path)
        self.task = uuid.uuid4().hex
        self.aid = str(uuid.uuid5(uuid.UUID(self.task), 'attempt-1'))
        self.session = str(uuid.uuid4())
        self.prompt = 'PRIVATE_SYNTHETIC_PROMPT_MUST_NOT_BE_STORED'
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, self.task, self.root, self.prompt)

    def capture(self, phase):
        with self.store.transaction() as conn:
            runtime.capture_checkpoint(self.store, conn, self.task, phase)

    def test_prepared_and_confirmed_metadata_survives_reopen(self):
        self.capture('prepared')
        context = checkpoints.load(Store(self.path), self.aid)
        self.assertTrue(any('prepared' in item for item in context['completed']))
        with self.store.transaction() as conn:
            runtime.advance(self.store, conn, self.task, 'dispatched')
            runtime.receipt(self.store, conn, self.task, self.session)
            runtime.advance(self.store, conn, self.task, 'running')
            runtime.capture_checkpoint(self.store, conn, self.task, 'provider_confirmed')
        context = checkpoints.load(Store(self.path), self.aid)
        self.assertTrue(any('provider_confirmed' in item for item in context['completed']))
        self.assertTrue(any(self.session in item for item in context['completed']))
        with self.store.transaction() as conn:
            rows = conn.execute('SELECT data FROM contract_checkpoints').fetchall()
        self.assertNotIn(self.prompt, str(rows))
        self.assertNotIn(self.prompt, str(self.store.catalog()))

    def test_repeated_phase_is_idempotent(self):
        self.capture('prepared')
        before = self.store.catalog()
        with self.store.transaction() as conn:
            rows = conn.execute('SELECT id,data FROM contract_checkpoints ORDER BY id').fetchall()
        self.capture('prepared')
        self.assertEqual(self.store.catalog(), before)
        with self.store.transaction() as conn:
            self.assertEqual(conn.execute('SELECT id,data FROM contract_checkpoints ORDER BY id').fetchall(), rows)

    def test_settlement_captures_report_reference_without_reply_text(self):
        with self.store.transaction() as conn:
            runtime.advance(self.store,conn,self.task,'dispatched')
            runtime.receipt(self.store,conn,self.task,self.session)
            runtime.advance(self.store,conn,self.task,'running')
            runtime.settle(self.store,conn,self.task,'done',reply='PRIVATE_SYNTHETIC_REPLY')
        context=checkpoints.load(Store(self.path),self.aid)
        self.assertIn('phase:reported',context['completed'])
        self.assertTrue(context['artifact_ids'])
        self.assertNotIn('PRIVATE_SYNTHETIC_REPLY',str(context))
        self.assertEqual(self.store.get(self.aid)['state'],'reported')
        self.assertEqual(self.store.get(runtime.ident(self.task))['delivery_decision'],'pending')

    def test_checkpoint_failure_rolls_back_runtime_transaction(self):
        before = self.store.catalog()
        with patch.object(checkpoints, 'save', side_effect=RuntimeError('synthetic checkpoint failure')):
            with self.assertRaisesRegex(RuntimeError, 'synthetic checkpoint failure'):
                with self.store.transaction() as conn:
                    runtime.advance(self.store, conn, self.task, 'dispatched')
                    runtime.capture_checkpoint(self.store, conn, self.task, 'dispatched')
        self.assertEqual(self.store.catalog(), before)


if __name__ == '__main__':
    unittest.main()
