"""Offline panel-to-contract integration tests. No provider calls escape mocks."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_contracts import task
import controle as panel
from contract_store import Store


class RuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.other = root/'app', root/'other'
        self.root.mkdir(); self.other.mkdir()
        self.state = root/'state'
        self.book = self.state/'panel.sqlite'
        self.enterContext(patch.multiple(panel, ROOT=self.root, STATE=self.state,
                                        BOOK=self.book, PENDING=set(), LOCAL={}))
        self.thread = self.enterContext(patch.object(panel.threading, 'Thread'))
        self.orca = self.enterContext(patch.object(panel, 'orca'))
        self.enterContext(patch.object(panel, 'changes', return_value={}))
        self.enterContext(patch.object(panel.time, 'sleep'))

    def contracts(self):
        return Store(self.book).catalog()

    def test_chat_commits_legacy_and_contract_intent(self):
        tid = panel.chat(self.root, 'Inspect local request', True)['task']
        with panel.db() as conn:
            self.assertEqual(conn.execute('SELECT id FROM log').fetchone()[0], tid)
        value = Store(self.book).get(str(uuid.UUID(tid)))
        self.assertEqual(value['state'], 'running')
        self.assertEqual(len([v for v in self.contracts().values() if v['kind']=='Attempt']), 1)
        self.orca.assert_not_called()

    def test_dispatch_intent_committed_before_provider_effect_and_timeout_unknown(self):
        tid = panel.chat(self.root, 'Inspect', True)['task']
        def provider(*args):
            attempts = [v['data'] for v in self.contracts().values() if v['kind']=='Attempt']
            self.assertEqual(attempts[0]['state'], 'dispatched')
            raise TimeoutError('synthetic provider timeout')
        self.orca.side_effect = provider
        panel.monitor(tid, self.root, 'Inspect', True)
        attempts = [v['data'] for v in self.contracts().values() if v['kind']=='Attempt']
        self.assertEqual(attempts[0]['state'], 'unknown')
        self.assertEqual(Store(self.book).get(str(uuid.UUID(tid)))['state'], 'blocked')
        self.orca.assert_called_once()

    def test_reopen_without_memory_blocks_resend(self):
        panel.chat(self.root, 'Inspect', True)
        panel.PENDING.clear()
        panel.LOCAL.clear()
        with self.assertRaises(ValueError):
            panel.chat(self.root, 'Retry request', True)
        self.thread.assert_called_once()
        self.orca.assert_not_called()

    def test_begin_failure_rolls_back_contracts_and_legacy_log(self):
        original = panel.contract_runtime.begin
        def injected(*args):
            original(*args)
            raise RuntimeError('injected after contract writes')
        with patch.object(panel.contract_runtime, 'begin', side_effect=injected):
            with self.assertRaises(RuntimeError):
                panel.chat(self.root, 'Inspect', True)
        with panel.db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM log').fetchone()[0], 0)
        self.assertEqual(self.contracts(), {})
        self.thread.assert_not_called()

    def test_history_does_not_leak_another_project(self):
        panel.chat(self.root, 'Inspect', True)
        self.assertEqual(panel.history(self.other), [])

    def test_missing_persistent_attempt_refuses_provider_dispatch(self):
        # A legacy row alone does not authorize a new external effect.
        tid = uuid.uuid4().hex
        with panel.db() as conn:
            conn.execute("INSERT INTO log VALUES(?,?,?,NULL,'running','[]','')",
                         (tid, self.root.name, 1))
        panel.monitor(tid, self.root, 'Inspect', True)
        self.orca.assert_not_called()
        self.assertEqual(self.contracts(), {})
