"""Read-only scheduling decisions, independent of operational databases."""
import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contracts import ContractError
from test_contracts import task
import task_scheduler


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.project = str(uuid.uuid4())
        self.catalog = {}
        self.store = Mock()
        self.store.catalog.side_effect = lambda: copy.deepcopy(self.catalog)

    def add(self, state='ready', deps=(), decision='not_applicable', project=None):
        value = task()
        value.update(project_id=project or self.project, state=state,
                     dependencies=[{'task_id':d,'condition':'completed'} for d in deps], delivery_decision=decision)
        if state in {'blocked','failed','cancelled'}: value['blocked_reason']='synthetic reason'
        if decision != 'not_applicable': value['kind']='implementation'
        self.catalog[value['id']] = {'kind':'Task', 'data':value}
        return value['id']

    def plan(self, limit=1):
        return task_scheduler.plan(self.store, self.project, max_parallel=limit)

    def test_deterministic_capacity_and_no_writes(self):
        ids = sorted(self.add() for _ in range(3))
        before = copy.deepcopy(self.catalog)
        result = self.plan(2)
        self.assertEqual(result['ready'], ids[:2])
        self.assertEqual(result['deferred'], ids[2:])
        self.assertEqual(result['capacity'], 2)
        self.assertEqual(self.catalog, before)
        self.assertEqual(self.store.method_calls, [unittest.mock.call.catalog()])

    def test_dependencies_wait_for_approved_completion(self):
        completed = self.add('completed')
        ready = self.add(deps=[completed])
        failed = self.add('failed')
        waiting = self.add(deps=[failed])
        self.assertEqual(self.plan(3)['ready'], [ready])
        self.assertEqual(self.plan(3)['waiting'][waiting], [failed])
        self.catalog[completed]['data']['kind'] = 'implementation'
        self.catalog[completed]['data']['delivery_decision'] = 'pending'
        self.assertEqual(self.plan(3)['waiting'][ready], [completed])
        self.catalog[completed]['data']['delivery_decision'] = 'approved'
        self.assertIn(ready, self.plan(3)['ready'])

    def test_cycle_and_cross_project_reference_rejected(self):
        a = self.add(); b = self.add(deps=[a])
        self.catalog[a]['data']['dependencies'] = [{'task_id':b,'condition':'completed'}]
        with self.assertRaises(ContractError): self.plan()
        self.catalog[a]['data']['dependencies'] = []
        self.catalog[a]['data']['project_id'] = str(uuid.uuid4())
        with self.assertRaises(ContractError): self.plan()

    def test_approved_condition_requires_explicit_approval(self):
        dependency = self.add('completed')
        candidate = self.add(deps=[dependency])
        self.catalog[candidate]['data']['dependencies'][0]['condition'] = 'approved'
        self.assertNotIn(candidate, self.plan()['ready'])
        self.catalog[dependency]['data']['kind'] = 'implementation'
        self.catalog[dependency]['data']['delivery_decision'] = 'approved'
        self.assertIn(candidate, self.plan()['ready'])

    def test_missing_dependency_rejected(self):
        self.add(deps=[str(uuid.uuid4())])
        with self.assertRaises(ContractError): self.plan()

    def test_running_validating_and_unknown_blocked_consume_capacity(self):
        self.add('running'); self.add('validating')
        blocked = self.add('blocked')
        for _ in range(2):
            ident = str(uuid.uuid4())
            self.catalog[ident] = {'kind':'Attempt','data':dict(id=ident,
                task_id=blocked, project_id=self.project, state='unknown')}
        self.add()
        result = self.plan(4)
        self.assertEqual(result['capacity'], 1)
        self.assertEqual(len(result['ready']), 1)

    def test_other_projects_do_not_occupy_capacity(self):
        self.add('running', project=str(uuid.uuid4()))
        ready = self.add()
        self.assertEqual(self.plan()['ready'], [ready])

    def test_invalid_parallel_limits(self):
        for limit in (0, -1, True, 1.5, 33):
            with self.subTest(limit=limit), self.assertRaises(ContractError):
                self.plan(limit)


if __name__ == '__main__':
    unittest.main()
