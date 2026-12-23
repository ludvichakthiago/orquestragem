"""Preflight transitions must not masquerade as persistent state updates."""
import copy
import unittest
from test_contracts import task, fixtures
from contract_transitions import validate_transition
from contracts import ContractError


class TransitionTests(unittest.TestCase):
    def test_unknown_attempt_requires_reconciliation(self):
        value = fixtures()['Attempt']
        value['state'] = 'unknown'
        with self.assertRaises(ContractError):
            validate_transition('Attempt', value, 'reported', expected_revision=1)
        validate_transition('Attempt', value, 'reported', expected_revision=1,
                            reconciliation='provider confirmed report identity')

    def test_valid_preflight_never_mutates(self):
        value = task()
        original = copy.deepcopy(value)
        self.assertIsNone(validate_transition('Task', value, 'ready', expected_revision=1))
        self.assertEqual(value, original)

    def test_invalid_jump_and_revision_rejected(self):
        for target, revision in [('completed',1), ('ready',True), ('ready',2)]:
            with self.subTest(target=target, revision=revision), self.assertRaises(ContractError):
                validate_transition('Task', task(), target, expected_revision=revision)

    def test_terminal_never_reopens(self):
        for state in ('completed','failed','cancelled'):
            value = task()
            value['state'] = state
            with self.subTest(state=state), self.assertRaises(ContractError):
                validate_transition('Task', value, 'ready', expected_revision=1)

    def test_failure_transition_requires_reason(self):
        value = task()
        value['state'] = 'running'
        with self.assertRaises(ContractError):
            validate_transition('Task', value, 'failed', expected_revision=1)
        validate_transition('Task', value, 'failed', expected_revision=1, reason='validated failure')
