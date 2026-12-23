"""Transactional admission on isolated real SQLite databases."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from test_contracts import task
from contract_store import Store
from contracts import ContractError
import task_admission


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path=self.root/'state.sqlite'
        self.store=Store(self.path)
        self.project=str(uuid.uuid4())

    def add(self,deps=(),state='ready'):
        value=task();value.update(project_id=self.project,state='draft',
            dependencies=[{'task_id':d,'condition':'completed'} for d in deps])
        self.store.insert('Task',value)
        if state=='ready':self.store.transition('Task',value['id'],'ready',expected_revision=1)
        return value['id']

    def admit(self,ident,request=None,revision=2,store=None):
        return task_admission.admit(store or self.store,self.project,ident,
            expected_revision=revision,request_id=request or str(uuid.uuid4()),max_parallel=1)

    def test_admission_is_durable_with_event_and_receipt(self):
        ident=self.add();request=str(uuid.uuid4());result=self.admit(ident,request)
        reopened=Store(self.path)
        self.assertEqual(reopened.get(ident)['state'],'running')
        self.assertEqual(result['task_id'],ident)
        self.assertEqual(result['request_id'],request)
        self.assertEqual(sum(e['kind']=='Event' for e in reopened.catalog().values()),2)
        with reopened.transaction() as c:
            self.assertEqual(c.execute('select count(*) from contract_admissions').fetchone()[0],1)

    def test_exact_replay_is_idempotent(self):
        ident=self.add();request=str(uuid.uuid4());first=self.admit(ident,request)
        before=self.store.catalog()
        self.assertEqual(self.admit(ident,request),first)
        self.assertEqual(self.store.catalog(),before)

    def test_reused_request_with_different_arguments_refused(self):
        ident=self.add();request=str(uuid.uuid4());self.admit(ident,request)
        before=self.store.catalog()
        with self.assertRaises(ContractError):self.admit(ident,request,revision=3)
        self.assertEqual(self.store.catalog(),before)

    def test_stale_revision_preserves_state(self):
        ident=self.add();before=self.store.catalog()
        with self.assertRaises(ContractError):self.admit(ident,revision=99)
        self.assertEqual(self.store.catalog(),before)

    def test_unfinished_dependencies_refused(self):
        dep=self.add(state='draft');ident=self.add([dep]);before=self.store.catalog()
        with self.assertRaises(ContractError):self.admit(ident)
        self.assertEqual(self.store.catalog(),before)

    def test_parallel_admissions_have_one_winner(self):
        ids=[self.add(),self.add()];barrier=threading.Barrier(2)
        def run(ident):
            store=Store(self.path);barrier.wait(timeout=5)
            try:self.admit(ident,store=store);return True
            except ContractError:return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(run,ids))
        self.assertEqual(sum(results),1)
        self.assertEqual(sum(self.store.get(i)['state']=='running' for i in ids),1)

    def test_failure_after_transition_rolls_back_state_and_event(self):
        ident=self.add();before=self.store.catalog();original=self.store.transition
        def fail(*args,**kwargs):
            original(*args,**kwargs)
            raise RuntimeError('synthetic receipt failure')
        with patch.object(self.store,'transition',side_effect=fail):
            with self.assertRaisesRegex(RuntimeError,'synthetic receipt failure'):self.admit(ident)
        self.assertEqual(self.store.catalog(),before)


if __name__=='__main__':unittest.main()
