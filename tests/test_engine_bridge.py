"""Panel bridge to the durable engine, on temporary state only."""
import gc
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_contracts import task
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import controle as panel
import contract_runtime
import task_admission

DIGEST = {'algorithm': 'sha256', 'value': 'b' * 64}
AGENT_A = {'agent': 'codex', 'model': 'gpt-a'}
AGENT_B = {'agent': 'hermes', 'model': 'qwen3.8:27b'}
CONTEXT = {'objective': 'o', 'completed': [], 'pending': ['x'], 'constraints': [], 'artifact_ids': []}



def _isolate_key(case):
    import gate_signing
    import os
    from unittest import mock
    tmp = Path(case.enterContext(tempfile.TemporaryDirectory()))
    case.enterContext(mock.patch.dict(os.environ, {'ORQUESTRAGEM_GATE_KEY': str(tmp / 'gate.key')}))
    gate_signing.reset_cache()
    case.addCleanup(gate_signing.reset_cache)

class BridgeTests(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(gc.collect)
        self.root, self.other, self.state = temp / 'app', temp / 'other', temp / 'state'
        for folder in (self.root, self.other):
            folder.mkdir()
            subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=folder, check=True)
            (folder / 'f.txt').write_text('x')
            subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'add', '.'], cwd=folder, check=True)
            subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'i'], cwd=folder, check=True)
        self.book = self.state / 'local.sqlite'
        self.enterContext(patch.multiple(panel, ROOT=self.root, STATE=self.state, BOOK=self.book))
        self.store = contract_runtime.store(self.book)
        self.pid = panel.uuid.uuid5(panel.uuid.NAMESPACE_URL, str(self.root.resolve()).casefold()).__str__()

    def running_task(self):
        value = task()
        value.update(project_id=self.pid, state='draft', dependencies=[])
        self.store.insert('Task', value)
        self.store.transition('Task', value['id'], 'ready', expected_revision=1)
        task_admission.admit(self.store, self.pid, value['id'], expected_revision=2,
                             request_id=str(uuid.uuid4()))
        return value['id']

    def call(self, action, **fields):
        return panel.control(dict(project='app', action=action, **fields))

    def test_open_confirm_and_replace_through_panel_action(self):
        ident = self.running_task()
        opened = self.call('attempt_open', task_id=ident, executor=AGENT_A, request_id=str(uuid.uuid4()),
                           input_digest=DIGEST, expected_revision=self.store.get(ident)['revision'])
        aid = opened['attempt']['id']
        done = self.call('attempt_confirm', attempt_id=aid, expected_revision=1, provider_refs={'orca_session_id': 's'})
        self.assertEqual(done['state'], 'dispatched')
        moved = self.call('attempt_replace', task_id=ident, executor=AGENT_B, request_id=str(uuid.uuid4()),
                          input_digest=DIGEST, reason='cota esgotada', fallback_context=CONTEXT)
        self.assertEqual(moved['attempt']['number'], 2)
        self.assertEqual(self.store.get(aid)['state'], 'cancelled')

    def test_attempt_of_another_project_is_refused(self):
        ident = self.running_task()
        opened = self.call('attempt_open', task_id=ident, executor=AGENT_A, request_id=str(uuid.uuid4()),
                           input_digest=DIGEST, expected_revision=self.store.get(ident)['revision'])
        with self.assertRaises(ValueError):
            panel.control(dict(project='other', action='attempt_confirm', attempt_id=opened['attempt']['id'],
                               expected_revision=1, provider_refs={'s': 'x'}))
        self.assertEqual(self.store.get(opened['attempt']['id'])['state'], 'prepared')

    def test_malformed_fields_are_value_errors(self):
        for fields in ({'executor': 'texto'}, {'input_digest': []}, {'provider_refs': 3}):
            with self.assertRaises(ValueError):
                self.call('attempt_open', task_id=str(uuid.uuid4()), request_id=str(uuid.uuid4()), **fields)

    def opened(self):
        ident = self.running_task()
        attempt = self.call('attempt_open', task_id=ident, executor=AGENT_A, request_id=str(uuid.uuid4()),
                            input_digest=DIGEST, expected_revision=self.store.get(ident)['revision'])['attempt']
        return ident, attempt['id']

    def test_quota_signal_hands_off_and_frees_old_reservation(self):
        ident, aid = self.opened()
        self.call('resource_reserve', attempt_id=aid, request_id=str(uuid.uuid4()),
                  model='qwen2.5-coder:14b', tokens=1000)
        self.assertEqual(len(self.call('resource_usage')['active']), 1)
        result = self.call('handoff_check', task_id=ident, chain=[AGENT_A, AGENT_B],
                           request_id=str(uuid.uuid4()), input_digest=DIGEST,
                           signal_text='Error: rate limit exceeded, try again in 5 minutes',
                           fallback_context=CONTEXT)
        self.assertEqual((result['action'], result['attempt']['executor']), ('replace', AGENT_B))
        self.assertEqual(self.store.get(aid)['state'], 'cancelled')
        self.assertEqual(self.call('resource_usage')['active'], [])

    def test_healthy_attempt_is_left_alone(self):
        ident, aid = self.opened()
        result = self.call('handoff_check', task_id=ident, chain=[AGENT_A, AGENT_B],
                           request_id=str(uuid.uuid4()), input_digest=DIGEST, signal_text='tudo certo')
        self.assertEqual(result['action'], 'none')
        self.assertEqual(self.store.get(aid)['state'], 'prepared')

    def test_resource_actions_refuse_foreign_attempt_and_bad_chain(self):
        ident, aid = self.opened()
        with self.assertRaises(ValueError):
            panel.control(dict(project='other', action='resource_reserve', attempt_id=aid,
                               request_id=str(uuid.uuid4()), model='qwen3.5:4b', tokens=10))
        with self.assertRaises(ValueError):
            self.call('handoff_check', task_id=ident, chain='x', request_id=str(uuid.uuid4()),
                      input_digest=DIGEST)
        self.assertEqual(self.call('resource_usage')['active'], [])

    def test_gate_actions_never_complete_without_evidence(self):
        ident, aid = self.opened()
        before = self.store.catalog()
        verdict = self.call('gate_evaluate', task_id=ident)
        self.assertEqual(verdict['decision'], 'not_ready')
        self.assertEqual(self.call('gate_apply', task_id=ident)['decision'], 'not_ready')
        self.assertEqual(self.store.catalog(), before)
        with self.assertRaises(ValueError):
            panel.control(dict(project='other', action='gate_apply', task_id=ident))

    def test_worktree_action_creates_isolated_branch(self):
        ident = self.running_task()
        made = self.call('worktree_create', task_id=ident, number=1)
        self.assertTrue((Path(made['path']) / 'f.txt').exists())
        self.assertTrue(Path(made['path']).is_relative_to(self.state))

    def test_heavy_model_requires_other_models_released(self):
        with patch.object(panel, 'inventory', return_value=['qwen3.8:27b']), \
                patch.object(panel, 'ollama') as ollama:
            ollama.return_value = {'models': [{'name': 'qwen3.5:9b-hermes-fast'}]}
            with self.assertRaises(ValueError):
                panel.model_action('qwen3.8:27b', True)
            ollama.return_value = {'models': []}
            ollama.side_effect = [{'models': []}, {'done': True}]
            self.assertEqual(panel.model_action('qwen3.8:27b', True), {'ok': True})


if __name__ == '__main__':
    unittest.main()
