"""Panel adapter reads exact Orca sessions and never resends interrupted work."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import controle as panel
from contract_store import Store


class ReconcileAdapterTests(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder=root/'app';self.folder.mkdir();self.state=root/'state';self.book=self.state/'panel.sqlite'
        self.enterContext(patch.multiple(panel,ROOT=self.folder,STATE=self.state,BOOK=self.book,LOCAL={},PENDING=set()))
        self.orca=self.enterContext(patch.object(panel,'orca'))
        self.store=panel.contract_runtime.store(self.book)
        self.task=uuid.uuid4().hex;self.prompt='synthetic interrupted request';self.session=str(uuid.uuid4())
        self.attempt=str(uuid.uuid5(uuid.UUID(self.task),'attempt-1'))
        with panel.db() as conn:
            panel.contract_runtime.begin(self.store,conn,self.task,self.folder,self.prompt)
            panel.contract_runtime.advance(self.store,conn,self.task,'dispatched')
            panel.contract_runtime.receipt(self.store,conn,self.task,self.session)
            panel.contract_runtime.advance(self.store,conn,self.task,'running')
            panel.contract_runtime.settle(self.store,conn,self.task,'unknown')

    def test_exact_transcript_read_recovers_and_never_sends(self):
        self.orca.return_value={'orcaSessionId':self.session,'state':'done','limited':False,
            'entries':[{'role':'user','text':self.prompt},{'role':'assistant','text':'synthetic response'}]}
        result=panel.reconcile(self.folder,self.attempt)
        self.assertEqual(result['results'][0]['decision'],'reported_inconclusive')
        self.assertEqual(self.store.get(str(uuid.UUID(self.task)))['state'],'validating')
        self.orca.assert_called_once_with(self.folder,'agent','read',self.session,'--limit','100')
        self.assertTrue(all(c.args[2] == 'read' for c in self.orca.call_args_list))

    def test_mismatched_transcript_and_unknown_state_stay_blocked(self):
        before=self.store.catalog()
        self.orca.return_value={'orcaSessionId':self.session,'state':'done','limited':False,
            'entries':[{'role':'user','text':'different request'},{'role':'assistant','text':'response'}]}
        result=panel.reconcile(self.folder,self.attempt)
        self.assertEqual(result['results'][0]['decision'],'uncertain')
        self.assertEqual(self.store.catalog(),before)

    def test_ambiguous_or_truncated_prompt_is_not_reconciled(self):
        before=self.store.catalog()
        self.orca.return_value={'orcaSessionId':self.session,'state':'done','limited':False,
            'entries':[{'role':'user','text':self.prompt},{'role':'user','text':self.prompt},
                       {'role':'assistant','text':'response'}]}
        result=panel.reconcile(self.folder,self.attempt)
        self.assertEqual(result['results'][0]['decision'],'uncertain')
        self.assertEqual(self.store.catalog(),before)
        self.orca.return_value={'orcaSessionId':self.session,'state':'done','limited':True,
            'entries':[{'role':'user','text':self.prompt},{'role':'assistant','text':'response'}]}
        panel.reconcile(self.folder,self.attempt)
        self.assertEqual(self.store.catalog(),before)

    def test_targeted_attempt_filter_does_not_read_another_candidate(self):
        result=panel.reconcile(self.folder,str(uuid.uuid4()))
        self.assertEqual(result,{'checked':0,'results':[]})
        self.orca.assert_not_called()
        self.assertEqual(self.store.get(str(uuid.UUID(self.task)))['state'],'blocked')


if __name__=='__main__':
    unittest.main()
