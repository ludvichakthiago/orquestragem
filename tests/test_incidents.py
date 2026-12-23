import sys, tempfile, unittest, uuid, hashlib
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import incidents

D1 = hashlib.sha256(b'a').hexdigest()
D2 = hashlib.sha256(b'b').hexdigest()


class IncidentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'c.db')
        self.p = str(uuid.uuid4())

    def rep(self, source='monitor', sev='high', summary='falha no disco', digest=D1, rid=None):
        return incidents.report_incident(self.store, self.p, source, sev, summary, digest, rid or str(uuid.uuid4()))

    def test_creates_maintenance_task(self):
        r = self.rep()
        t = self.store.get(r['task_id'])
        self.assertEqual((t['kind'], t['state']), ('maintenance', 'ready'))
        self.assertTrue(r['created']); self.assertEqual(r['count'], 1)

    def test_acceptance_requires_test_evidence(self):
        t = self.store.get(self.rep()['task_id'])
        c = t['acceptance_criteria'][0]
        self.assertEqual(c['description'], 'incidente resolvido')
        self.assertEqual(c['required_evidence_kinds'], ['test'])

    def test_idempotent_request(self):
        rid = str(uuid.uuid4())
        a = self.rep(rid=rid); b = self.rep(rid=rid)
        self.assertTrue(b['replay']); self.assertEqual(a['task_id'], b['task_id'])
        self.assertEqual(incidents.list_incidents(self.store, self.p)[0]['count'], 1)

    def test_request_conflict(self):
        rid = str(uuid.uuid4()); self.rep(rid=rid)
        with self.assertRaises(ContractError): self.rep(rid=rid, summary='outro')

    def test_dedup_increments(self):
        a = self.rep(); b = self.rep()
        self.assertEqual(a['task_id'], b['task_id'])
        self.assertFalse(b['created']); self.assertEqual(b['count'], 2)
        self.assertEqual(len(incidents.list_incidents(self.store, self.p)), 1)

    def test_different_digest_new_task(self):
        self.assertNotEqual(self.rep()['task_id'], self.rep(digest=D2)['task_id'])

    def test_different_source_new_task(self):
        self.assertNotEqual(self.rep()['task_id'], self.rep(source='outro')['task_id'])

    def test_recurrence_records_event(self):
        a = self.rep(); b = self.rep()
        self.assertNotEqual(a['event_id'], b['event_id'])
        ev = self.store.get(b['event_id'])
        self.assertEqual(ev['payload']['task_id'], b['task_id'])
        self.assertEqual(ev['correlation_id'], b['incident_id'])

    def test_list_has_events_and_state(self):
        self.rep(); self.rep()
        row = incidents.list_incidents(self.store, self.p)[0]
        self.assertEqual(len(row['events']), 2); self.assertEqual(row['state'], 'ready')

    def test_reopen_after_closed(self):
        a = self.rep()
        self.store.transition('Task', a['task_id'], 'cancelled', expected_revision=self.store.get(a['task_id'])['revision'], reason='x')
        b = self.rep()
        self.assertTrue(b['created']); self.assertNotEqual(a['task_id'], b['task_id'])
        self.assertEqual(len(incidents.list_incidents(self.store, self.p)), 2)

    def test_invalid_severity(self):
        with self.assertRaises(ContractError): self.rep(sev='critical')

    def test_secret_rejected(self):
        for s in ('token=abc123', 'ghp_abcdefghijklmnop', 'sk-abcdefghijkl', 'Bearer abcdefghijk', 'x ' + 'A' * 45):
            with self.assertRaises(ContractError, msg=s): self.rep(summary=s)

    def test_summary_limits(self):
        with self.assertRaises(ContractError): self.rep(summary='a ' * 200)
        with self.assertRaises(ContractError): self.rep(summary='  ')
        with self.assertRaises(ContractError): self.rep(source='s' * 81)

    def test_bad_digest_and_ids(self):
        with self.assertRaises(ContractError): self.rep(digest='xyz')
        with self.assertRaises(ContractError): self.rep(rid='nao-uuid')
        with self.assertRaises(ContractError): incidents.report_incident(self.store, 'x', 's', 'low', 'a', D1, str(uuid.uuid4()))

    def test_projects_isolated(self):
        self.rep()
        self.assertEqual(incidents.list_incidents(self.store, str(uuid.uuid4())), [])

    def test_failed_validation_leaves_no_trace(self):
        with self.assertRaises(ContractError): self.rep(summary='password: hunter2')
        self.assertEqual(incidents.list_incidents(self.store, self.p), [])


    def test_dedupe_keeps_highest_severity_and_ignores_source_case(self):
        self.rep(source='Monitor', sev='low')
        again = self.rep(source='monitor', sev='high')
        self.assertFalse(again['created'])
        self.assertEqual(again['count'], 2)
        self.assertEqual(len(incidents.list_incidents(self.store, self.p)), 1)

    def test_weak_secret_forms_are_rejected(self):
        for bad in ['password hunter2', 'token abc123XYZ', 'Authorization Basic dXNlcjpwYXNz', 'postgres://u:pw@h/db',
                    'key is sk_live_abcdefgh']:
            with self.assertRaises(ContractError, msg=bad):
                self.rep(summary=bad)


    def test_open_incident_cap_per_project(self):
        for i in range(incidents.MAX_OPEN):
            self.rep(digest=hashlib.sha256(str(i).encode()).hexdigest())
        with self.assertRaises(ContractError):
            self.rep(digest=hashlib.sha256(b'novo').hexdigest())
        again = self.rep(digest=hashlib.sha256(b'0').hexdigest())  # dedupe of an open one is still allowed
        self.assertFalse(again['created'])

    def test_requirement_marks_summary_as_untrusted(self):
        task = self.store.get(self.rep()['task_id'])
        self.assertIn('DADO NAO CONFIAVEL', task['requirements'][0]['text'])

if __name__ == '__main__':
    unittest.main()
