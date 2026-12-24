"""Papeis da fabrica: tabela papel->modelo, familias, revisao cruzada e migracao de banco antigo."""
from contextlib import redirect_stderr
import gc
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_contracts import task
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import contracts
import contract_store
import fabrica
import fabrica_status
import roles
import router
from contracts import ContractError

IDLE = {'vram_used_mb': 0, 'ram_used_mb': 0, 'active': []}
BUSY = {'vram_used_mb': 4200, 'ram_used_mb': 2000, 'active': [{'model': 'qwen3.5:4b'}]}
PAID = dict(external_authorized=True, budget_left_tokens=1000)


class FamilyTests(unittest.TestCase):
    def test_families_from_model_then_agent(self):
        cases = {('hermes', 'qwen3.8:27b'): 'local-qwen', ('hermes', 'gemma4:12b'): 'local-gemma',
                 ('claude', 'claude-opus'): 'claude', ('x', 'claude-opus-5-5'): 'claude',
                 ('x', 'claude-sonnet-4-5-20250929'): 'claude', ('claude', None): 'claude',
                 ('codex', None): 'codex', ('x', 'gpt-5-codex'): 'codex', ('hermes', None): 'local-qwen',
                 ('independent', None): None, ('revisor-claude', None): None}
        for (agent, model), family in cases.items():
            self.assertEqual(roles.family_of(agent, model), family, (agent, model))

    def test_regression_local_models_never_look_like_subscription(self):
        # Bug 1: free startswith turned gpt-oss and *-gptq into codex.
        # Bug 2: token order turned local fine-tunes/agents with 'claude'/'opus'/'haiku' into claude.
        for agent, model in ((None, 'gpt-oss:20b'), (None, 'llama3-70b-gptq'), (None, 'qwen3-14b-claude-distill'),
                             (None, 'hf.co/x/qwen3-opus-reasoning'), ('hermes-claude', None),
                             ('ollama-opus', None), ('hermes', 'claude-sonnet'), (None, 'mistral-claude'),
                             (None, 'claude-opus:14b'), (None, 'deepseek-codex'), (None, 'x-awq')):
            family = roles.family_of(agent, model)
            self.assertIn(family, roles.LOCAL_FAMILIES, (agent, model))
            self.assertFalse(roles.author_allowed('security', family, verified=True)[0])
            self.assertFalse(roles.review_allowed('security', 'claude', family)[0])
        for name in ('haikunator', 'opus', 'claudette', 'my-claude', 'codexy', 'gpt-4o'):
            self.assertIsNone(roles.family_of(name, None), name)
            self.assertFalse(roles.review_allowed('security', 'claude', None)[0])

    def test_regression_unicode_names_are_normalized_or_refused(self):
        self.assertEqual(roles.family_of(None, 'q\u200bwen3:14b'), 'local-qwen')  # zero-width space removed
        self.assertEqual(roles.family_of(None, '\uff47emma4:12b'), 'local-gemma')  # fullwidth g -> NFKC
        self.assertEqual(roles.family_of('L L A M A', None), 'local-other')     # spaces removed
        self.assertEqual(roles.family_of(None, 'claude-\u200bopus'), 'claude')
        for name in ('qwen*', 'qwen3 (local)', 'qwen2.5+tools', 'Qwen2.5-Coder 14B (Q4)', 'claude-opus (gemma)'):
            self.assertIn(roles.family_of(None, name), roles.LOCAL_FAMILIES, name)  # local mark beats charset
            self.assertFalse(roles.security_model_matches(name, 'claude'), name)
        for name in ('q\u051den3', '', 'provider-selected', 'claude-opus5'):
            self.assertFalse(roles.security_model_matches(name, 'claude'), name)
        self.assertTrue(roles.security_model_matches('claude-opus-5-5', 'claude'))
        self.assertFalse(roles.security_model_matches('claude-opus-5-5', None))
        self.assertFalse(roles.security_model_matches('claude-opus-5-5', 'codex'))
        for name in ('q\u051den3', 'cl\u0430ude', 'claude-opus\u00e9'):  # Cyrillic homoglyphs etc.
            self.assertIsNone(roles.family_of(None, name), name)
            self.assertIsNone(roles.family_of('claude', name), name)  # one bad name poisons the pair
            self.assertFalse(roles.author_allowed('security', roles.family_of(None, name), verified=True)[0])

    def test_regression_declared_subscription_is_unknown_when_cross_family_on(self):
        claude = {'executor': {'agent': 'claude', 'model': 'claude-opus'}}
        local = {'executor': {'agent': 'hermes', 'model': 'qwen3.8:27b'}}
        self.assertEqual(roles.executor_family(claude), 'claude')
        with patch.object(roles, 'CROSS_FAMILY_REQUIRED', True):
            self.assertIsNone(roles.executor_family(claude))
            self.assertEqual(roles.executor_family(local), 'local-qwen')
            verified = dict(claude, extensions={roles.EXECUTOR_FAMILY_KEY: 'claude'})
            self.assertEqual(roles.executor_family(verified), 'claude')
            self.assertFalse(roles.review_allowed('dev', roles.executor_family(claude), 'claude')[0])

    def test_codex_declared_but_unavailable_is_refused_where_family_matters(self):
        self.assertFalse(roles.author_allowed('security', 'codex', verified=True)[0])
        self.assertFalse(roles.review_allowed('security', 'claude', 'codex')[0])
        with patch.object(roles, 'CROSS_FAMILY_REQUIRED', True):
            self.assertFalse(roles.review_allowed('dev', 'claude', 'codex')[0])

    def test_roles_match_the_contract_and_cli(self):
        self.assertEqual(roles.ROLES, contracts.TASK_ROLES)
        self.assertEqual(roles.ROLES, fabrica.ROLES)
        self.assertEqual(set(roles.PROFILES), set(roles.ROLES))
        self.assertNotIn('codex', roles.AVAILABLE_FAMILIES)

    def test_cross_family_constant_keeps_current_behaviour(self):
        self.assertIs(roles.CROSS_FAMILY_REQUIRED, False)
        self.assertTrue(roles.review_allowed('dev', 'claude', 'claude')[0])
        self.assertTrue(roles.review_allowed('dev', 'local-qwen', 'claude')[0])
        # Local author: reviewer must be a registered non-local family, even without cross-family.
        self.assertFalse(roles.review_allowed('dev', 'local-qwen', None)[0])
        self.assertFalse(roles.review_allowed('dev', 'local-qwen', 'local-qwen')[0])
        self.assertFalse(roles.review_allowed('ux', 'local-gemma', 'local-other')[0])
        self.assertTrue(roles.review_allowed('dev', 'claude', None)[0])

    def test_cross_family_on_requires_different_known_family(self):
        with patch.object(roles, 'CROSS_FAMILY_REQUIRED', True):
            self.assertFalse(roles.review_allowed('dev', 'claude', 'claude')[0])
            self.assertFalse(roles.review_allowed('dev', 'local-qwen', None)[0])
            self.assertFalse(roles.review_allowed('dev', None, 'claude')[0])
            self.assertTrue(roles.review_allowed('dev', 'local-qwen', 'claude')[0])
            with patch.object(roles, 'AVAILABLE_FAMILIES', roles.AVAILABLE_FAMILIES | {'codex'}):
                self.assertTrue(roles.review_allowed('dev', 'claude', 'codex')[0])

    def test_security_forbids_local_author_and_reviewer(self):
        for family in ('local-qwen', 'local-gemma', 'local-other', None):
            self.assertFalse(roles.author_allowed('security', family, verified=True)[0])
            self.assertFalse(roles.review_allowed('security', 'claude', family)[0])
        self.assertTrue(roles.author_allowed('security', 'claude', verified=True)[0])
        self.assertFalse(roles.author_allowed('security', 'claude')[0])  # declared only: refused
        self.assertTrue(roles.review_allowed('security', 'claude', 'claude')[0])
        self.assertTrue(roles.author_allowed('dev', 'local-qwen')[0])

    def test_reviewer_is_another_family_when_possible(self):
        self.assertEqual(roles.reviewer_for('local-qwen'), {'family': 'claude', 'cross_family': True})
        self.assertEqual(roles.reviewer_for('claude'), {'family': 'claude', 'cross_family': False})
        self.assertIsNone(roles.reviewer_for(None))  # unknown author: cross_family cannot be claimed
        with patch.object(roles, 'CROSS_FAMILY_REQUIRED', True):
            self.assertIsNone(roles.reviewer_for('claude'))
            with patch.object(roles, 'AVAILABLE_FAMILIES', roles.AVAILABLE_FAMILIES | {'codex'}):
                self.assertEqual(roles.reviewer_for('claude')['family'], 'codex')

    def test_old_task_reads_as_dev_and_bad_role_refused(self):
        self.assertEqual(roles.role_of(task()), 'dev')
        self.assertEqual(contracts.validate('Task', dict(task(), role='security'))['role'], 'security')
        for bad in ('chefe', '', None, 1):
            with self.assertRaises(ContractError):
                contracts.validate('Task', dict(task(), role=bad))


class RoleRouterTests(unittest.TestCase):
    def route(self, role, usage=IDLE, kind='implementation', author=None, **kw):
        req = {'complexity': kw.pop('complexity', 'medium')}
        req.update(kw.pop('req', {}))
        return router.route(kind, req, usage=usage, role=role, author_family=author, **kw)

    def test_gestor_uses_local_27b_and_waits_when_gpu_busy(self):
        r = self.route('gestor')
        self.assertEqual((r['model'], r['family'], r['external']), ('qwen3.8:27b', 'local-qwen', False))
        self.assertEqual(self.route('gestor', usage=BUSY, **PAID)['decision'], 'wait')

    def test_dev_mechanical_local_else_claude(self):
        r = self.route('dev', req={'mechanical': True})
        self.assertEqual((r['model'], r['external']), ('qwen2.5-coder:14b', False))
        self.assertEqual(self.route('dev')['decision'], 'wait')  # owner authorization still required
        r = self.route('dev', external_authorized=True)  # subscription: no token budget needed
        self.assertEqual((r['agent'], r['family'], r['external'], r['subscription']), ('claude', 'claude', True, True))
        full = {'vram_used_mb': 20000, 'ram_used_mb': 0, 'active': [{'model': 'gemma4:12b'}]}
        self.assertEqual(self.route('dev', usage=full, req={'mechanical': True}, **PAID)['agent'], 'claude')

    def test_ux_and_security_only_claude(self):
        for role in ('ux', 'security'):
            for kind in ('analysis', 'maintenance', 'implementation'):
                for level in ('low', 'medium', 'high'):
                    r = self.route(role, kind=kind, complexity=level, req={'mechanical': True}, **PAID)
                    self.assertEqual(r['family'], 'claude')
                    self.assertNotIn(r['family'], roles.LOCAL_FAMILIES)
            self.assertEqual(self.route(role)['decision'], 'wait')
            self.assertEqual(self.route(role, external_authorized=True)['family'], 'claude')

    def test_security_never_local_even_without_budget(self):
        for kw in ({}, PAID, dict(external_authorized=True, budget_left_tokens=0)):
            r = self.route('security', req={'mechanical': True}, **kw)
            self.assertNotIn(r.get('model'), router.MODEL_PROFILES)

    def test_subscription_skips_budget_but_paid_families_still_need_it(self):
        self.assertEqual(roles.SUBSCRIPTION_FAMILIES, frozenset({'claude', 'codex'}))
        self.assertEqual(self.route('ux', req={'tokens': 5000}, **PAID)['family'], 'claude')
        # Regression A: subscription skips only the token budget, never the owner's authorization.
        for budget in (None, 0, 10 ** 6):
            self.assertEqual(self.route('ux', budget_left_tokens=budget)['decision'], 'wait')
            self.assertEqual(self.route('security', budget_left_tokens=budget)['decision'], 'wait')
        self.assertEqual(self.route('ux', external_authorized=True, budget_left_tokens=0)['family'], 'claude')
        with patch.object(roles, 'SUBSCRIPTION_FAMILIES', frozenset()):
            self.assertEqual(self.route('ux', req={'tokens': 5000}, **PAID)['decision'], 'wait')
            self.assertEqual(self.route('ux')['decision'], 'wait')
            self.assertEqual(self.route('ux', **PAID)['family'], 'claude')

    def test_regression_authorization_only_from_grant_of_same_provider(self):
        self.assertEqual(self.route('ux', external_authorized=True,
                                    authorized_providers={'openai-api'})['decision'], 'wait')
        self.assertEqual(self.route('ux', external_authorized=True,
                                    authorized_providers=frozenset())['decision'], 'wait')
        self.assertEqual(self.route('ux', external_authorized=True,
                                    authorized_providers={'claude', 'openai-api'})['family'], 'claude')
        with self.assertRaises(ValueError):
            self.route('ux', external_authorized=True, authorized_providers='claude')

    def test_revisor_differs_from_author_family(self):
        r = self.route('revisor', author='local-qwen', **PAID)
        self.assertEqual((r['family'], r['cross_family']), ('claude', True))
        same = self.route('revisor', author='claude', **PAID)
        self.assertEqual((same['family'], same['cross_family']), ('claude', False))
        with patch.object(roles, 'CROSS_FAMILY_REQUIRED', True):
            self.assertEqual(self.route('revisor', author='claude', **PAID)['decision'], 'wait')
        self.assertEqual(self.route('revisor', **PAID)['decision'], 'wait')  # author unknown

    def test_invalid_role_inputs(self):
        for fn in (lambda: self.route('chefe'), lambda: self.route('revisor', author='gpt'),
                   lambda: self.route('dev', req={'mechanical': 'sim'})):
            with self.assertRaises(ValueError):
                fn()

    def test_without_role_routing_is_unchanged(self):
        self.assertEqual(router.route('analysis', {'complexity': 'low'}, usage=IDLE)['model'], 'qwen3.5:4b')


class MigrationTests(unittest.TestCase):
    """Banco gravado antes dos papeis: o campo e opcional, nada e reescrito, a tarefa vale como dev."""

    def setUp(self):
        self.addCleanup(gc.collect)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'old.sqlite'
        self.old = dict(task(), kind='implementation', delivery_decision='pending')
        conn = sqlite3.connect(self.path)  # exactly the pre-role layout and payload
        conn.execute('CREATE TABLE contract_schema(version INTEGER PRIMARY KEY)')
        conn.execute('INSERT INTO contract_schema VALUES(1)')
        conn.execute('CREATE TABLE contract_objects(id TEXT PRIMARY KEY, kind TEXT NOT NULL, project TEXT NOT NULL, '
                     'revision INTEGER, data TEXT NOT NULL)')
        conn.execute('CREATE TABLE contract_sequences(project TEXT PRIMARY KEY, value INTEGER NOT NULL)')
        conn.execute('INSERT INTO contract_objects VALUES(?,?,?,?,?)',
                     (self.old['id'], 'Task', self.old['project_id'], 1, contract_store.encode(self.old)))
        conn.commit()
        conn.close()

    def test_old_database_opens_and_tasks_read_as_dev(self):
        store = contract_store.Store(self.path)
        stored = store.get(self.old['id'])
        self.assertNotIn('role', stored)
        self.assertEqual(roles.role_of(stored), 'dev')
        moved = store.transition('Task', self.old['id'], 'ready', expected_revision=1)
        self.assertNotIn('role', moved)
        snap = fabrica_status.snapshot(store, self.old['project_id'])
        self.assertEqual(snap['tasks']['ready'][0]['role'], 'dev')
        self.assertNotIn('tasks', snap['unavailable'])

    def test_role_is_frozen_once_task_leaves_draft(self):
        store = contract_store.Store(self.path)
        moved = store.transition('Task', self.old['id'], 'ready', expected_revision=1)
        with self.assertRaises(ContractError):
            store.update('Task', dict(moved, role='security', revision=moved['revision'] + 1), moved['revision'])
        new = dict(task(), project_id=self.old['project_id'], role='ux')
        store.insert('Task', new)
        conn = sqlite3.connect(self.path)
        try:
            row = conn.execute('SELECT data FROM contract_objects WHERE id=?', (new['id'],)).fetchone()
        finally:
            conn.close()
        self.assertEqual(json.loads(row[0])['role'], 'ux')


class RegistryFamilyTests(unittest.TestCase):
    """contract_agents antigo, sem coluna family: migracao aditiva, agentes antigos ficam sem familia."""

    def setUp(self):
        self.addCleanup(gc.collect)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'agents.sqlite'
        conn = sqlite3.connect(self.path)
        conn.execute('CREATE TABLE contract_agents(agent_id TEXT PRIMARY KEY, display TEXT NOT NULL, '
                     'roles TEXT NOT NULL, salt BLOB NOT NULL, token_hash BLOB NOT NULL, '
                     'disabled INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, '
                     'locked_until TEXT, created_at TEXT NOT NULL)')
        conn.execute("INSERT INTO contract_agents VALUES('antigo','antigo','[\"reviewer\"]',x'00',x'00',0,0,NULL,"
                     "'2026-12-01T00:00:00Z')")
        conn.commit()
        conn.close()
        self.store = contract_store.Store(self.path)

    def test_old_table_migrates_and_family_is_owner_defined(self):
        import agent_registry
        self.assertIsNone(agent_registry.family(self.store, 'antigo'))
        made = agent_registry.register(self.store, 'novo', ['reviewer'], family='claude')
        self.assertEqual(made['family'], 'claude')
        self.assertEqual(agent_registry.family(self.store, 'novo'), 'claude')
        agent_registry.set_family(self.store, 'antigo', 'local-gemma')
        listed = {a['agent_id']: a['family'] for a in agent_registry.list_agents(self.store)}
        self.assertEqual(listed, {'antigo': 'local-gemma', 'novo': 'claude'})
        for bad in ('gpt', '', 1):
            with self.assertRaises(ContractError):
                agent_registry.register(self.store, 'x%r' % bad, ['reviewer'], family=bad)
        self.assertIsNone(agent_registry.family(self.store, 'inexistente'))

    def test_admin_cli_sets_family(self):
        import fabrica_admin
        tokens = self.path.parent / 'tokens'
        with redirect_stderr(io.StringIO()), patch('sys.stdout', new=io.StringIO()) as out:
            code = fabrica_admin.main(['--db', str(self.path), '--tokens', str(tokens), 'agent-add', 'claude',
                                       '--roles', 'executor', '--family', 'claude'])
        self.assertEqual((code, json.loads(out.getvalue())['family']), (0, 'claude'))
        with patch('sys.stdout', new=io.StringIO()) as out:
            fabrica_admin.main(['--db', str(self.path), 'agent-family', 'antigo', 'claude'])
        self.assertEqual(json.loads(out.getvalue()), {'agent_id': 'antigo', 'family': 'claude'})


class CliTests(unittest.TestCase):
    def test_create_and_route_carry_the_role(self):
        args = fabrica.parser().parse_args(['create', '--role', 'security', '--requirement', 'x',
                                            '--criterion', 'c1|d|test'])
        self.assertEqual(fabrica.build(args)['role'], 'security')
        args = fabrica.parser().parse_args(['create', '--requirement', 'x', '--criterion', 'c1|d|test'])
        self.assertEqual(fabrica.build(args)['role'], 'dev')
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            fabrica.parser().parse_args(['create', '--role', 'chefe', '--requirement', 'x', '--criterion', 'c1|d|t'])
        body = fabrica.build(fabrica.parser().parse_args(['route', '--role', 'dev', '--mechanical']))
        self.assertEqual((body['action'], body['role'], body['requirements']['mechanical']), ('route', 'dev', True))


if __name__ == '__main__':
    unittest.main()
