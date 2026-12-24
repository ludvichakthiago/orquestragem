"""Fail-fast do check da entrega: o check de artefato (o teste novo rodado sozinho, <1 s) roda ANTES da
suite do perfil (minutos). Rodada 9: duas tentativas falharam por erro no teste novo, descoberto so
depois de 784 s e 715 s de suite.

- artefato reprovado: a suite nao roda, o criterio de teste fica sem Evidence (missing), o gate decide
  repair e o feedback do reparo traz a saida do teste que falhou;
- artefato aprovado: a suite roda como antes;
- sem criterio 'artifact': so a suite, como antes.
"""
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatcher
import gate_profiles
import test_dispatcher as td  # modulo, nao as classes: o discover nao roda os testes de la duas vezes

BROKEN_TEST = ('import unittest\n\n\nclass T(unittest.TestCase):\n    def test_novo(self):\n'
               "        self.assertEqual(1, 2, 'teste novo quebrado de proposito')\n")


class ArtifactFailFastTests(td.DispatchBase):
    commit = td.LiveExecutorRegressionTests.commit
    free_slot = td.LiveExecutorRegressionTests.free_slot
    reviewer = td.CoderComparativeRoundTests.reviewer
    task = td.CoderComparativeRoundTests.task

    def setUp(self):
        super().setUp()
        dispatcher._RELEASED.clear()
        self.addCleanup(dispatcher._RELEASED.clear)
        self.suite = self.enterContext(mock.patch.object(gate_profiles, 'run_profile',
                                                         wraps=gate_profiles.run_profile))

    def kinds(self, attempt_id):
        return sorted(e['data']['kind'] for e in self.store.catalog().values()
                      if e['kind'] == 'Evidence' and e['data']['attempt_id'] == attempt_id)

    def dispatch(self, reply, requirement='trocar x para 2 em m.py e criar tests/test_novo.py com um teste'):
        self.ollama.reply = reply
        made = self.task(requirement)
        out = self.call('dispatch', task_id=made['task_id'], mechanical=True, context_files=['m.py'])
        self.assertEqual(out['decision'], 'reported', out)
        return made['task_id'], out

    def test_failing_artifact_skips_the_suite_and_the_gate_repairs_with_the_test_output(self):
        task, out = self.dispatch(td.EDIT + td.edit('tests/test_novo.py', '', BROKEN_TEST))
        self.suite.assert_not_called()
        self.assertEqual(self.kinds(out['attempt_id']), ['artifact'])  # nenhuma Evidence de suite
        check = out['check']
        self.assertEqual((check['result'], check['test_result'], check['artifact']['result']),
                         ('fail', 'skipped', 'fail'), check)
        self.call('gate_review', agent_id='claude-revisor', token=self.reviewer(), attempt_id=out['attempt_id'],
                  result='pass', criterion_ids=[], notes='parece ok')
        verdict = self.call('gate_evaluate', task_id=task)
        self.assertEqual(verdict['decision'], 'repair', verdict)
        self.assertIn({'criterion_id': 'c1', 'kind': 'test'}, verdict['missing'])
        self.assertIn({'criterion_id': 'artifact', 'kind': 'artifact', 'evidence_id': check['artifact']['id']},
                      verdict['failed'])
        applied = self.call('gate_apply', task_id=task)
        self.assertEqual(applied['decision'], 'repair', applied)
        prev = dispatcher.previous_failure(self.store, self.state, task, 'outro')
        self.assertEqual(prev['check']['kind'], 'artifact')
        self.assertIn('teste novo quebrado de proposito', prev['check']['tail'])
        self.assertIn('FALHA: tests/test_novo.py rodado sozinho', prev['check']['tail'])
        # a proxima tentativa recebe a saida do teste no prompt
        self.ollama.reply = td.EDIT + td.edit('tests/test_novo.py', '', td.NEW_TEST)
        second = self.call('dispatch', task_id=task, mechanical=True, context_files=['m.py'])
        self.assertEqual(second['decision'], 'reported', second)
        retry = self.ollama.chats[1]['messages'][1]['content']
        self.assertIn('Fim da saida do check artifact', retry)
        self.assertIn('teste novo quebrado de proposito', retry)
        self.assertEqual(second['check']['result'], 'pass', second['check'])
        self.suite.assert_called_once()

    def test_passing_artifact_runs_the_suite(self):
        task, out = self.dispatch(td.EDIT + td.edit('tests/test_novo.py', '', td.NEW_TEST))
        self.suite.assert_called_once()
        self.assertEqual(self.kinds(out['attempt_id']), ['artifact', 'test'])
        self.assertEqual((out['check']['result'], out['check']['test_result']), ('pass', 'pass'), out['check'])
        self.call('gate_review', agent_id='claude-revisor', token=self.reviewer(), attempt_id=out['attempt_id'],
                  result='pass', criterion_ids=[], notes='conferido')
        self.assertEqual(self.call('gate_evaluate', task_id=task)['decision'], 'accept')

    def test_passing_artifact_with_failing_suite_fails_the_check(self):
        task, out = self.dispatch(td.edit('m.py', 'x = 1\n', 'x = 3\n') + td.edit('tests/test_novo.py', '', td.NEW_TEST))
        self.suite.assert_called_once()
        self.assertEqual((out['check']['result'], out['check']['test_result'], out['check']['artifact']['result']),
                         ('fail', 'fail', 'pass'), out['check'])

    def test_without_artifact_criterion_only_the_suite_runs(self):
        task, out = self.dispatch(td.EDIT, requirement='trocar x para 2 em m.py')
        self.suite.assert_called_once()
        self.assertEqual(self.kinds(out['attempt_id']), ['test'])
        self.assertEqual(out['check']['result'], 'pass', out['check'])
        self.assertNotIn('artifact', out['check'])


if __name__ == '__main__':
    unittest.main()
