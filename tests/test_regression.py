import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest import mock

from test_contracts import task

from contract_store import Store
from contracts import ContractError
import learning
import regression

PY = sys.executable


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / 'co'
        self.folder.mkdir()
        (self.folder / 'ok.py').write_text('import sys\nsys.exit(0)\n')
        (self.folder / 'bad.py').write_text('import sys\nprint("boom")\nsys.exit(1)\n')
        (self.folder / 'slow.py').write_text('import time\ntime.sleep(30)\n')
        self.store = Store(self.root / 's.sqlite')
        self.project = str(uuid.uuid4())
        self.profiles = {'version': 1, 'projects': {self.project: {
            'good': {'argv': [PY, 'ok.py'], 'kind': 'test'},
            'bad': {'argv': [PY, 'bad.py'], 'kind': 'test'},
            'slow': {'argv': [PY, 'slow.py'], 'kind': 'test', 'timeout': 1},
            'ghost': {'argv': ['git', '--version'], 'kind': 'build'}}}}
        self.write()
        self.rule = self.make_rule(self.project, 'r1')

    def write(self):
        path = self.root / 'profiles.json'
        path.write_text(json.dumps(self.profiles))
        if not hasattr(self, '_patched'):
            self._patched = True
            self.enterContext(mock.patch.dict(os.environ, {'ORQUESTRAGEM_GATE_PROFILES': str(path)}))

    def make_rule(self, project, req):
        value = task()
        value.update(project_id=project, state='draft', dependencies=[], kind='implementation',
                     delivery_decision='pending')
        self.store.insert('Task', value)
        return self.propose(project, req, value)

    def propose(self, project, req, value):
        entry_ok = {value['id']: {'kind': 'Task', 'data': {'project_id': project, 'state': 'completed'}}}
        with mock.patch.object(Store, 'catalog', return_value=entry_ok):
            return learning.propose_rule(self.store, project, 'Validar tipos antes de converter',
                                         [value['id']], req)['id']

    def rule_row(self, rid=None):
        with self.store.transaction() as c:
            return learning._row(c, rid or self.rule)

    def test_passing_profile_records_passed_true(self):
        out = regression.run_regression(self.store, self.project, self.rule, self.folder, 'good')
        self.assertEqual(out['regression_passed'], 1)
        self.assertRegex(out['suite_digest'], r'[0-9a-f]{64}')

    def test_failing_profile_records_passed_false(self):
        out = regression.run_regression(self.store, self.project, self.rule, self.folder, 'bad')
        self.assertEqual(out['regression_passed'], 0)

    def test_timeout_is_recorded_as_failure(self):
        out = regression.run_regression(self.store, self.project, self.rule, self.folder, 'slow')
        self.assertEqual(out['regression_passed'], 0)

    def test_missing_executable_is_recorded_as_failure(self):
        self.profiles['projects'][self.project]['good']['argv'] = [PY, 'nao_existe.py']
        self.write()
        out = regression.run_regression(self.store, self.project, self.rule, self.folder, 'good')
        self.assertEqual(out['regression_passed'], 0)

    def test_digest_depends_on_result(self):
        a = regression.run_regression(self.store, self.project, self.rule, self.folder, 'good')['suite_digest']
        b = regression.run_regression(self.store, self.project, self.rule, self.folder, 'bad')['suite_digest']
        self.assertNotEqual(a, b)

    def test_idempotent_for_same_digest(self):
        a = regression.run_regression(self.store, self.project, self.rule, self.folder, 'good')
        b = regression.run_regression(self.store, self.project, self.rule, self.folder, 'good')
        self.assertEqual(a['suite_digest'], b['suite_digest'])
        regs = [r for r in learning.audit_trail(self.store, self.rule) if r['action'] == 'regression']
        self.assertEqual(len(regs), 1)

    def test_signature_has_no_passed_or_digest_parameters(self):
        with self.assertRaises(TypeError):
            regression.run_regression(self.store, self.project, self.rule, self.folder, 'good', passed=True)
        with self.assertRaises(TypeError):
            regression.run_regression(self.store, self.project, self.rule, self.folder, 'good',
                                      suite_digest='a' * 64)

    def test_caller_cannot_inject_command(self):
        with self.assertRaises(ContractError):
            regression.run_regression(self.store, self.project, self.rule, self.folder, [PY, 'ok.py'])
        self.assertIsNone(self.rule_row()['regression_passed'])

    def test_unknown_profile_refused_and_audited(self):
        with self.assertRaises(ContractError):
            regression.run_regression(self.store, self.project, self.rule, self.folder, 'nope')
        self.assertTrue(any(r['outcome'] == 'denied' for r in learning.audit_trail(self.store, self.rule)))

    def test_non_test_profile_refused(self):
        with self.assertRaises(ContractError):
            regression.run_regression(self.store, self.project, self.rule, self.folder, 'ghost')

    def test_other_project_rule_refused(self):
        other = str(uuid.uuid4())
        with self.assertRaises(ContractError):
            regression.run_regression(self.store, other, self.rule, self.folder, 'good')
        self.assertIsNone(self.rule_row()['regression_passed'])

    def test_non_proposed_rule_refused(self):
        learning.revoke_rule(self.store, self.rule, 'dono')
        with self.assertRaises(ContractError):
            regression.run_regression(self.store, self.project, self.rule, self.folder, 'good')

    def test_bad_folder_refused(self):
        with self.assertRaises(ContractError):
            regression.run_regression(self.store, self.project, self.rule, self.root / 'x', 'good')

    def test_unknown_rule_refused(self):
        with self.assertRaises(ContractError):
            regression.run_regression(self.store, self.project, str(uuid.uuid4()), self.folder, 'good')

    def test_audit_records_run(self):
        regression.run_regression(self.store, self.project, self.rule, self.folder, 'bad')
        actions = [r['action'] for r in learning.audit_trail(self.store, self.rule)]
        self.assertIn('regression_run', actions)
        self.assertIn('regression', actions)


if __name__ == '__main__':
    unittest.main()
