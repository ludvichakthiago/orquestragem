"""Abrupt process death and durable identity checks, using only temporary DBs."""
import copy
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
import sqlite3

from test_contracts import task
from contract_store import Store
from contracts import ContractError
import contract_runtime as runtime


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'state.sqlite'
        self.store = Store(self.path)

    def child(self, code, *args):
        bootstrap = "import sys; sys.path.insert(0,sys.argv[1]); "
        result = subprocess.run([sys.executable, '-I', '-B', '-c', bootstrap + code,
                                 str(Path(__file__).resolve().parents[1] / 'dashboard'),
                                 str(self.path), *args], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 17, result.stderr.decode(errors='replace'))

    def test_abrupt_exit_rolls_back_state_and_event(self):
        value = task()
        self.store.insert('Task', value)
        self.child("import os; from contract_store import Store; s=Store(sys.argv[2]); "
                   "cm=s.transaction(); c=cm.__enter__(); "
                   "s.transition('Task',sys.argv[3],'ready',expected_revision=1,conn=c); os._exit(17)",
                   value['id'])
        reopened = Store(self.path)
        self.assertEqual(reopened.get(value['id'])['state'], 'draft')
        self.assertFalse(any(v['kind']=='Event' for v in reopened.catalog().values()))

    def test_committed_intent_survives_death_and_blocks_resend(self):
        tid = uuid.uuid4().hex
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, tid, self.root, 'synthetic request')
        self.child("import os; from contract_store import Store; import contract_runtime as r; "
                   "s=Store(sys.argv[2]); cm=s.transaction(); c=cm.__enter__(); "
                   "r.advance(s,c,sys.argv[3],'dispatched'); cm.__exit__(None,None,None); os._exit(17)", tid)
        reopened = Store(self.path)
        with self.assertRaises(ValueError), reopened.transaction() as conn:
            runtime.begin(reopened, conn, uuid.uuid4().hex, self.root, 'another request')
        attempts = [v['data'] for v in reopened.catalog().values() if v['kind']=='Attempt']
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]['state'], 'dispatched')

    def test_idempotency_key_and_confirmed_provider_cannot_be_reassigned(self):
        tid = uuid.uuid4().hex
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, tid, self.root, 'synthetic request')
        attempt = next(v['data'] for v in self.store.catalog().values() if v['kind']=='Attempt')
        duplicate = copy.deepcopy(attempt)
        duplicate['id'] = str(uuid.uuid4())
        with self.assertRaises(ContractError):
            self.store.insert('Attempt', duplicate)
        with self.store.transaction() as conn:
            runtime.receipt(self.store, conn, tid, str(uuid.uuid4()))
        original = self.store.get(attempt['id'])
        changed = dict(original, revision=original['revision']+1, provider_refs={})
        with self.assertRaises(ContractError):
            self.store.update('Attempt', changed, original['revision'])
        self.assertEqual(self.store.get(attempt['id']), original)

    def test_additive_schema_preserves_legacy_and_refuses_future_version(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('CREATE TABLE legacy_notes(id TEXT PRIMARY KEY, value TEXT)')
            conn.execute('INSERT INTO legacy_notes VALUES(?,?)', ('existing', 'keep'))
        Store(self.path)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(conn.execute('SELECT value FROM legacy_notes').fetchone()[0], 'keep')
            conn.execute('UPDATE contract_schema SET version=2')
        with self.assertRaises(ContractError):
            Store(self.path)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(conn.execute('SELECT version FROM contract_schema').fetchone()[0], 2)
            self.assertEqual(conn.execute('SELECT value FROM legacy_notes').fetchone()[0], 'keep')
