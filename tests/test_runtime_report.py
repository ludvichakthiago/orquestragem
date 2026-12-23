"""Provider observation is durable evidence, never delivery approval."""
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dashboard'))
import contract_runtime as runtime
from contract_store import Store


class ProviderReportTests(unittest.TestCase):
    def test_report_hash_only_and_atomic_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            store=Store(Path(temp)/'state.sqlite')
            task=uuid.uuid4().hex
            with store.transaction() as conn:
                runtime.begin(store,conn,task,Path(temp),'private request')
                runtime.advance(store,conn,task,'dispatched')
                runtime.receipt(store,conn,task,str(uuid.uuid4()))
                runtime.advance(store,conn,task,'running')
            with self.assertRaises(RuntimeError):
                with store.transaction() as conn:
                    runtime.settle(store,conn,task,'done',reply='private response')
                    raise RuntimeError('abort')
            self.assertFalse(any(x['kind']=='Artifact' for x in store.catalog().values()))
            with store.transaction() as conn:
                runtime.settle(store,conn,task,'done',reply='private response')
            catalog=store.catalog()
            self.assertNotIn('private response',str(catalog))
            self.assertNotIn('private request',str(catalog))
            self.assertEqual(store.get(runtime.ident(task))['state'],'validating')
            self.assertEqual(store.get(runtime.ident(task))['delivery_decision'],'pending')
            evidence=[x['data'] for x in catalog.values() if x['kind']=='Evidence']
            self.assertEqual(len(evidence),1)
            self.assertEqual(evidence[0]['result'],'inconclusive')

    def test_missing_attempt_refuses_dispatch(self):
        with tempfile.TemporaryDirectory() as temp:
            store=Store(Path(temp)/'state.sqlite')
            with store.transaction() as conn,self.assertRaises(ValueError):
                runtime.advance(store,conn,uuid.uuid4().hex,'dispatched')
