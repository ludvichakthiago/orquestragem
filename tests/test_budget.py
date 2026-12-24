"""Owner-defined external budget (tokens and micro-USD)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

from test_gate_flow import _isolate_key
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import agent_registry as registry
import budget

P = 'proj-1'


class BudgetTests(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        self.enterContext(mock.patch.object(registry, 'ROLES', frozenset({'executor', 'reviewer', 'approver'})))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root / 's.sqlite')
        owner = registry.register(self.store, 'dono', ['approver'])
        bot = registry.register(self.store, 'bot', ['executor'])
        self.owner, self.otoken, self.btoken = owner['agent_id'], owner['token'], bot['token']

    def grant(self, **kw):
        a = dict(project_id=P, provider='openai', max_tokens=1000, max_cost_micro_usd=500, expires_in_h=2,
                 approver_id=self.owner, token=self.otoken)
        a.update(kw)
        return budget.grant_external(self.store, **a)

    def test_grant_and_status(self):
        g = self.grant()
        s = budget.status(self.store, P)
        self.assertEqual(s['grants'][0]['grant_id'], g['grant_id'])
        self.assertEqual(s['grants'][0]['remaining_tokens'], 1000)
        self.assertTrue(s['grants'][0]['active'])

    def test_wrong_token_refused(self):
        with self.assertRaises(ContractError):
            self.grant(token='x' * 20)
        self.assertEqual(budget.status(self.store, P)['grants'], [])

    def test_non_approver_refused(self):
        with self.assertRaises(ContractError):
            self.grant(approver_id='bot', token=self.btoken)

    def test_no_grant_refuses_and_audits(self):
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'openai', 10, 'r1')
        a = budget.status(self.store, P)['audit']
        self.assertEqual([e['event'] for e in a], ['denied'])

    def test_debit(self):
        self.grant()
        r = budget.authorize_call(self.store, P, 'openai', 300, 'r1', cost_micro_usd=100)
        self.assertTrue(r['allowed'])
        g = budget.status(self.store, P)['grants'][0]
        self.assertEqual((g['used_tokens'], g['used_cost_micro_usd']), (300, 100))

    def test_idempotent_replay(self):
        self.grant()
        budget.authorize_call(self.store, P, 'openai', 300, 'r1')
        r = budget.authorize_call(self.store, P, 'openai', 300, 'r1')
        self.assertTrue(r['replayed'])
        self.assertEqual(budget.status(self.store, P)['grants'][0]['used_tokens'], 300)

    def test_request_id_reuse_with_other_params_refused(self):
        self.grant()
        budget.authorize_call(self.store, P, 'openai', 300, 'r1')
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'openai', 400, 'r1')
        self.assertEqual(budget.status(self.store, P)['grants'][0]['used_tokens'], 300)

    def test_token_overrun_refused(self):
        self.grant()
        budget.authorize_call(self.store, P, 'openai', 900, 'r1')
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'openai', 101, 'r2')
        budget.authorize_call(self.store, P, 'openai', 100, 'r3')

    def test_cost_overrun_refused(self):
        self.grant()
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'openai', 1, 'r1', cost_micro_usd=501)

    def test_other_provider_refused(self):
        self.grant()
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'anthropic', 1, 'r1')

    def test_other_project_refused(self):
        self.grant()
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, 'proj-2', 'openai', 1, 'r1')

    def test_expired_refused(self):
        self.grant()
        later = datetime.now(timezone.utc) + timedelta(hours=3)
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'openai', 1, 'r1', now=later)
        self.assertFalse(budget.status(self.store, P, now=later)['grants'][0]['active'])

    def test_expiry_bounds_and_types(self):
        for bad in (0, 73, True, 1.5, '2'):
            with self.assertRaises(ContractError):
                self.grant(expires_in_h=bad)

    def test_bool_and_invalid_values_refused(self):
        for kw in ({'max_tokens': True}, {'max_tokens': 0}, {'max_cost_micro_usd': -1}, {'max_cost_micro_usd': 1.0}):
            with self.assertRaises(ContractError):
                self.grant(**kw)
        self.grant()
        for tokens in (True, 0, -5, 1.5, '3'):
            with self.assertRaises(ContractError):
                budget.authorize_call(self.store, P, 'openai', tokens, 'rx')
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'openai', 1, 'rx', cost_micro_usd=True)

    def test_empty_request_id_refused(self):
        self.grant()
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'openai', 1, ' ')

    def test_regrant_supersedes(self):
        self.grant(max_tokens=10)
        self.grant(max_tokens=50)
        s = budget.status(self.store, P)
        self.assertEqual([g['max_tokens'] for g in s['grants']], [50])
        budget.authorize_call(self.store, P, 'openai', 40, 'r1')

    def test_audit_trail_records_everything(self):
        self.grant(max_tokens=10)
        budget.authorize_call(self.store, P, 'openai', 5, 'r1')
        with self.assertRaises(ContractError):
            budget.authorize_call(self.store, P, 'openai', 6, 'r2')
        a = budget.status(self.store, P)['audit']
        self.assertEqual([e['event'] for e in a], ['granted', 'allowed', 'denied'])
        self.assertEqual(a[2]['reason'], 'budget exceeded')


class SubscriptionMigrationTests(unittest.TestCase):
    """Banco antigo com budget_grants/budget_audit e sem subscription_auth: migracao aditiva."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / 'old.sqlite'
        conn = sqlite3.connect(self.path)
        conn.execute('CREATE TABLE budget_grants(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, '
                     'provider TEXT NOT NULL, max_tokens INTEGER NOT NULL, max_cost INTEGER NOT NULL, '
                     'used_tokens INTEGER NOT NULL DEFAULT 0, used_cost INTEGER NOT NULL DEFAULT 0, '
                     'approver_id TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, '
                     'superseded INTEGER NOT NULL DEFAULT 0)')
        conn.execute('CREATE TABLE budget_audit(seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, '
                     'project_id TEXT NOT NULL, provider TEXT, request_id TEXT, event TEXT NOT NULL, '
                     'tokens INTEGER, cost INTEGER, grant_id TEXT, reason TEXT)')
        conn.execute("INSERT INTO budget_grants VALUES('g1',?,'openai',10,1,0,0,'dono','2026-12-01T00:00:00Z',"
                     "'2999-01-01T00:00:00Z',0)", (P,))
        conn.commit()
        conn.close()
        self.store = Store(self.path)

    def test_old_database_gets_table_and_keeps_grants(self):
        self.assertEqual(budget.subscription_providers(self.store, P), frozenset())
        s = budget.status(self.store, P)
        self.assertEqual(([g['grant_id'] for g in s['grants']], s['subscriptions']), (['g1'], []))
        made = budget.allow_subscription(self.store, 'claude', P)
        self.assertEqual(budget.subscription_providers(self.store, P), frozenset({'claude'}))
        self.assertEqual(budget.subscription_providers(self.store, 'outro'), frozenset())
        self.assertEqual([a['event'] for a in budget.status(self.store, P)['audit']], ['subscription_allowed'])
        with self.assertRaises(ContractError):  # paid API stays grant-only
            budget.allow_subscription(self.store, 'openai', P)
        with self.assertRaises(ContractError):  # standing authorization is not a budget
            budget.authorize_call(self.store, P, 'claude', 1, 'r1')
        self.assertEqual(budget.revoke_subscription(self.store, 'claude')['revoked'], [made['id']])
        self.assertEqual(budget.subscription_providers(self.store, P), frozenset())


if __name__ == '__main__':
    unittest.main()
