"""Contract boundary tests, independent of workers and user databases."""
import copy
from pathlib import Path
import sys
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import contracts

NOW = '2026-12-21T18:00:00Z'


def envelope():
    return dict(schema_version=1, id=str(uuid4()), project_id=str(uuid4()), created_at=NOW)


def task():
    return dict(envelope(), revision=1, kind='analysis', requirements=[{'id':'r1','text':'Inspect'}],
                acceptance_criteria=[{'id':'c1','description':'Record findings','required_evidence_kinds':['report']}],
                dependencies=[], state='draft', delivery_decision='not_applicable',
                policy_ref=str(uuid4()), retry_budget={'max_attempts':3,'used_attempts':0})


def fixtures():
    t = task()
    def base():
        return dict(envelope(), project_id=t['project_id'])
    dg = {'algorithm':'sha256','value':'a'*64}
    a = dict(base(), revision=1, task_id=t['id'], number=1, executor={'agent':'local','model':'local'},
             state='prepared', fencing_token=0, idempotency_key='request-1', input_digest=dg, provider_refs={})
    artifact = dict(base(), task_id=t['id'], attempt_id=a['id'], kind='report', location='reports/result.txt',
                    digest=dg, author_id='worker')
    evidence = dict(base(), task_id=t['id'], attempt_id=a['id'], artifact_refs=[{'id':artifact['id'],'digest':dg}],
                    criterion_ids=['c1'], kind='review', validator={'id':'reviewer','version':'1'}, result='pass',
                    checked_at=NOW, output_ref=artifact['id'], reviewer_id='independent')
    approval = dict(base(), task_id=t['id'], subject_ref=artifact['id'], subject_digest=dg,
                    operation={'name':'deliver','destination':'local','scope':'report'}, actor_id='owner',
                    decision='approved', policy_revision=1, expires_at='2027-01-01T00:00:00Z')
    event = dict(base(), type='task.state_changed', sequence=1, correlation_id=str(uuid4()), causation_id=str(uuid4()),
                 occurred_at=NOW, recorded_at=NOW,
                 payload={'task_id':t['id'],'from_state':'draft','to_state':'ready'}, producer_id='engine')
    return dict(Task=t, Attempt=a, Artifact=artifact, Evidence=evidence, Approval=approval, Event=event)


class ContractTests(unittest.TestCase):
    def reject(self, kind, data, **kwargs):
        with self.assertRaises(contracts.ContractError):
            contracts.validate(kind, data, **kwargs)

    def test_analysis_task_valid_and_detached(self):
        value = task()
        result = contracts.validate('Task', value)
        self.assertEqual(result, value)
        result['requirements'][0]['text'] = 'changed'
        self.assertEqual(value['requirements'][0]['text'], 'Inspect')

    def test_unknown_fields_and_versions_rejected(self):
        for updates in ({'unknown':1}, {'schema_version':2}, {'schema_version':True}, {'revision':True},
                        {'id':'automatic'}, {'project_id':'bad'}, {'created_at':'2026-12-21'},
                        {'created_at':'2026-12-21T18:00:00+03:00'}):
            with self.subTest(updates=updates):
                self.reject('Task', dict(task(), **updates))

    def test_nested_types_and_duplicate_ids_rejected(self):
        for field, value in [('retry_budget', {'max_attempts':True,'used_attempts':0}),
                             ('retry_budget', {'max_attempts':1,'used_attempts':2}),
                             ('requirements', [{'id':'r','text':'a'},{'id':'r','text':'b'}]),
                             ('acceptance_criteria', [{'id':'c','description':'a','required_evidence_kinds':['report']},
                                                      {'id':'c','description':'b','required_evidence_kinds':['report']}])]:
            with self.subTest(field=field, value=value):
                self.reject('Task', dict(task(), **{field:value}))

    def test_dependencies_duplicate_and_self_rejected(self):
        value = task()
        dependency = {'task_id':str(uuid4()), 'condition':'completed'}
        self.reject('Task', dict(value, dependencies=[dependency, copy.deepcopy(dependency)]))
        self.reject('Task', dict(value, dependencies=[{'task_id':value['id'],'condition':'completed'}]))

    def test_unknown_kind_and_non_mapping_rejected(self):
        self.reject('NotAContract', task())
        self.reject('Task', [])

    def test_six_valid_contracts_with_catalog(self):
        values = fixtures()
        catalog = {value['id']:{'kind':kind,'data':value} for kind,value in values.items()}
        for kind,value in values.items():
            with self.subTest(kind=kind):
                self.assertEqual(contracts.validate(kind,value,catalog), value)

    def test_missing_cross_project_and_wrong_kind_references(self):
        values = fixtures()
        a = values['Attempt']
        self.reject('Attempt', a, catalog={})
        target = copy.deepcopy(values['Task'])
        target['project_id'] = str(uuid4())
        self.reject('Attempt', a, catalog={target['id']:{'kind':'Task','data':target}})
        target = values['Task']
        self.reject('Attempt', a, catalog={target['id']:{'kind':'Artifact','data':target}})

    def test_digest_and_self_review_rejected(self):
        values = fixtures()
        artifact = values['Artifact']
        self.reject('Artifact', dict(artifact, digest={'algorithm':'sha256','value':'bad'}))
        evidence = values['Evidence']
        catalog = {value['id']:{'kind':kind,'data':value} for kind,value in values.items()}
        self.reject('Evidence', dict(evidence,reviewer_id=artifact['author_id']), catalog=catalog)
        stale = copy.deepcopy(evidence)
        stale['artifact_refs'][0]['digest']['value'] = 'b'*64
        self.reject('Evidence', stale, catalog=catalog)

    def test_relation_consistency_and_event_types(self):
        values = fixtures()
        catalog = {v['id']:{'kind':k,'data':v} for k,v in values.items()}
        evidence = values['Evidence']
        self.reject('Evidence', dict(evidence, criterion_ids=['unknown']), catalog=catalog)
        malformed = copy.deepcopy(catalog)
        malformed[values['Task']['id']]['kind'] = []
        self.reject('Attempt', values['Attempt'], catalog=malformed)
        other_attempt = str(uuid4())
        wrong = copy.deepcopy(catalog)
        wrong[values['Artifact']['id']]['data']['attempt_id'] = other_attempt
        self.reject('Evidence', evidence, catalog=wrong)
        self.reject('Event', dict(values['Event'], type='invented.event'))
        self.reject('Event', dict(values['Event'], task_id=str(uuid4())))
        self.reject('Approval', dict(values['Approval'], subject_digest={
            'algorithm':'sha256','value':'b'*64}), catalog=catalog)

    def test_review_regressions(self):
        values = fixtures()
        evidence = values['Evidence']
        self.assertEqual(contracts.validate('Evidence', dict(evidence, command=['echo','echo']))['command'],
                         ['echo','echo'])
        for location in ('C:/private/file.txt', 'reports/invalid\0.txt'):
            with self.subTest(location=location):
                self.reject('Artifact', dict(values['Artifact'],location=location))
        self.reject('Attempt', values['Attempt'], catalog={values['Task']['id']:{'kind':'Task','data':[]}})
        self.reject('Task', dict(values['Task'],state='blocked'))
        self.reject('Evidence', dict(evidence,result='pass',exit_code=1))


if __name__ == '__main__':
    unittest.main()
