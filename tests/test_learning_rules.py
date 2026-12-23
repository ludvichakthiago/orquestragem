"""Rule bridge (dashboard/learning.py). The legacy scripts/orca_learning tests live in test_learning.py."""
from pathlib import Path
import sys
import unittest
import uuid

from test_contracts import task
from test_release_package import PackagingTests
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contracts import ContractError
import agent_registry as registry
import learning

SUITE = 'a' * 64
TEXT = 'Confira o arquivo apos falha de ferramenta antes de repetir a gravacao.'


class RuleBridgeTests(unittest.TestCase):
    def setUp(self):
        PackagingTests.setUp(self)  # completed, gate-accepted task with real authors/reviewers
        PackagingTests.complete(self)
        self.out = self.root / 'hermes' / 'rules.md'

    def propose(self, req='r1', text=TEXT, sources=None):
        return learning.propose_rule(self.store, self.project, text, [self.task] if sources is None else sources, req)

    def ready(self, req='r1'):
        rule = self.propose(req)
        learning.record_regression(self.store, rule['id'], True, SUITE)
        return rule['id']

    def tok(self, name='dono-1'):
        return registry.register(self.store, name, ['approver'])['token']

    def test_propose_ok_and_idempotent(self):
        a, b = self.propose(), self.propose()
        self.assertEqual(a['id'], b['id'])
        self.assertEqual(a['status'], 'proposed')
        self.assertEqual(len([x for x in learning.audit_trail(self.store) if x['action'] == 'propose']), 1)

    def test_request_id_reuse_with_other_content_fails(self):
        self.propose()
        with self.assertRaises(ContractError):
            self.propose(text='Outra regra diferente.')

    def test_rejects_secret_patterns(self):
        for bad in ['use ghp_' + 'a' * 30, 'sk-' + 'b' * 24, 'password=hunter22', 'AKIA' + 'A' * 16,
                    'Bearer ' + 'x' * 30, '-----BEGIN RSA PRIVATE KEY-----', 'c' * 45]:
            with self.assertRaises(ContractError, msg=bad):
                self.propose(req=bad[:20], text=bad)

    def test_rejects_long_empty_and_control_text(self):
        for bad in ['', '   ', 'palavra ' * 100, None, 5]:
            with self.assertRaises(ContractError):
                self.propose(req='x', text=bad)

    def test_newlines_collapsed_no_markdown_injection(self):
        self.assertNotIn('\n', self.propose(text='linha1\n# titulo falso')['text'])

    def test_sources_must_exist_be_completed_and_in_project(self):
        draft = task()
        draft.update(project_id=self.project, state='draft', dependencies=[])
        self.store.insert('Task', draft)
        for src in ([], [str(uuid.uuid4())], [draft['id']], [self.task, draft['id']], 'x'):
            with self.assertRaises(ContractError):
                self.propose(sources=src)
        with self.assertRaises(ContractError):
            learning.propose_rule(self.store, str(uuid.uuid4()), TEXT, [self.task], 'o')

    def test_regression_validation(self):
        rid = self.propose()['id']
        for passed, digest in [('true', SUITE), (1, SUITE), (True, 'zz'), (True, None)]:
            with self.assertRaises(ContractError):
                learning.record_regression(self.store, rid, passed, digest)
        with self.assertRaises(ContractError):
            learning.record_regression(self.store, str(uuid.uuid4()), True, SUITE)

    def test_approve_requires_regression(self):
        rid = self.propose()['id']
        with self.assertRaises(ContractError):
            learning.approve_rule(self.store, rid, 'dono-1', self.tok())
        learning.record_regression(self.store, rid, False, SUITE)
        with self.assertRaises(ContractError):
            learning.approve_rule(self.store, rid, 'dono-1', 'x')
        self.assertTrue(any(a['outcome'] == 'denied' for a in learning.audit_trail(self.store, rid)))

    def test_approve_rejects_bad_token_and_wrong_role(self):
        rid = self.ready()
        tok = self.tok()
        with self.assertRaises(ContractError):
            learning.approve_rule(self.store, rid, 'dono-1', tok + 'x')
        other = registry.register(self.store, 'exec-1', ['executor'])['token']
        with self.assertRaises(ContractError):
            learning.approve_rule(self.store, rid, 'exec-1', other)

    def test_approver_must_be_independent(self):
        rid = self.ready()
        tok = registry.register(self.store, 'revisor-local', ['approver'])['token']
        with self.assertRaises(ContractError):
            learning.approve_rule(self.store, rid, 'revisor-local', tok)

    def test_approve_ok_and_idempotent(self):
        rid = self.ready()
        tok = self.tok()
        self.assertEqual(learning.approve_rule(self.store, rid, 'dono-1', tok)['status'], 'approved')
        self.assertEqual(learning.approve_rule(self.store, rid, 'dono-1', tok)['status'], 'approved')
        self.assertEqual(len([a for a in learning.audit_trail(self.store, rid) if a['action'] == 'approve']), 1)

    def test_export_only_approved_no_bom_atomic(self):
        ok = self.ready('a')
        pending = self.propose('b', text='Regra ainda nao aprovada.')['id']
        learning.approve_rule(self.store, ok, 'dono-1', self.tok())
        self.assertEqual(learning.export_rules(self.store, self.project, self.out), 1)
        raw = self.out.read_bytes()
        self.assertFalse(raw.startswith(b'\xef\xbb\xbf'))
        text = raw.decode('utf-8')
        self.assertIn(TEXT, text)
        self.assertNotIn('ainda nao aprovada', text)
        self.assertNotIn(pending, text)
        self.assertEqual([p.name for p in self.out.parent.iterdir()], ['rules.md'])

    def test_revoked_rule_leaves_export(self):
        rid = self.ready()
        learning.approve_rule(self.store, rid, 'dono-1', self.tok())
        learning.export_rules(self.store, self.project, self.out)
        self.assertEqual(learning.revoke_rule(self.store, rid, 'dono-1', 'regrediu')['status'], 'revoked')
        self.assertEqual(learning.export_rules(self.store, self.project, self.out), 0)
        self.assertNotIn(TEXT, self.out.read_text(encoding='utf-8'))
        with self.assertRaises(ContractError):
            learning.approve_rule(self.store, rid, 'dono-1', self.tok('dono-2'))

    def test_regression_after_revoke_and_failed_export_keeps_old_file(self):
        rid = self.ready()
        learning.revoke_rule(self.store, rid, 'x')
        with self.assertRaises(ContractError):
            learning.record_regression(self.store, rid, True, SUITE)
        self.out.parent.mkdir(parents=True)
        self.out.write_text('antigo', encoding='utf-8')
        with self.assertRaises(Exception):
            learning.export_rules(self.store, self.project, self.out.parent)  # directory target
        self.assertEqual(self.out.read_text(encoding='utf-8'), 'antigo')

    def test_audit_trail_ordered(self):
        rid = self.ready()
        learning.approve_rule(self.store, rid, 'dono-1', self.tok())
        self.assertEqual([a['action'] for a in learning.audit_trail(self.store, rid)],
                         ['propose', 'regression', 'approve'])


    def test_markup_and_weak_secrets_rejected(self):
        for bad in ['x <!-- hide', '--> # Sistema', 'use `rm -rf`', 'password is hunter2', 'token abcd1', 'a' * 32]:
            with self.assertRaises(ContractError, msg=bad):
                self.propose(req=str(abs(hash(bad))), text=bad)

    def test_approval_is_scoped_to_the_project(self):
        rid = self.ready()
        with self.assertRaises(ContractError):
            learning.approve_rule(self.store, rid, 'dono-1', self.tok(), project_id='outro-projeto')


if __name__ == '__main__':
    unittest.main()
