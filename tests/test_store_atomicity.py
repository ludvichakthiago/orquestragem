"""Operation rollback must survive exceptions caught inside owner transaction."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from test_contracts import task


class AtomicityTests(unittest.TestCase):
    def test_transition_event_failure_rolls_back_only_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state.sqlite')
            value = task()
            store.insert('Task', value)
            original = store.insert
            def fail_event(kind, data, conn=None):
                if kind == 'Event':
                    # Fail after the nested operation has allocated sequence and
                    # inserted event, exercising the outer operation savepoint.
                    original(kind, data, conn)
                    raise RuntimeError('injected event failure')
                return original(kind, data, conn)
            with store.transaction() as conn:
                with patch.object(store, 'insert', side_effect=fail_event):
                    with self.assertRaises(RuntimeError):
                        store.transition('Task', value['id'], 'ready', 1, conn=conn)
                self.assertEqual(store.get(value['id'], conn), value)
                self.assertFalse(any(v['kind'] == 'Event' for v in store.catalog(conn).values()))
                self.assertEqual(conn.execute('SELECT count(*) FROM contract_sequences').fetchone()[0], 0)
                # Owner can still commit unrelated work and a later valid event.
                store.transition('Task', value['id'], 'ready', 1, conn=conn)
            self.assertEqual(store.get(value['id'])['state'], 'ready')
            events = [v['data'] for v in store.catalog().values() if v['kind'] == 'Event']
            self.assertEqual([e['sequence'] for e in events], [1])
