"""Agent registry: token auth, lockout, persistence, secrecy."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
from contract_store import Store
from contracts import ContractError
import agent_registry as ar

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class AgentRegistryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 's.sqlite'
        self.store = Store(self.path)
        self.reg = ar.register(self.store, 'Codex', ['executor', 'reviewer'])

    def msg(self, *args, **kw):
        with self.assertRaises(ContractError) as cm:
            ar.authenticate(self.store, *args, **kw)
        return str(cm.exception)

    def test_register_and_authenticate(self):
        self.assertEqual(self.reg['agent_id'], 'codex')
        self.assertEqual(ar.authenticate(self.store, ' CODEX ', self.reg['token'], 'reviewer'), 'codex')

    def test_same_error_for_all_failures(self):
        ar.register(self.store, 'solo', ['executor'])
        ar.register(self.store, 'off', ['reviewer'])
        tok = ar.rotate(self.store, 'off')
        ar.disable(self.store, 'off')
        msgs = {self.msg('codex', 'wrong', 'reviewer'), self.msg('ghost', 'x', 'reviewer'),
                self.msg('solo', 'x', 'reviewer'), self.msg('off', tok, 'reviewer'),
                self.msg('bad/id', 'x', 'reviewer')}
        self.assertEqual(msgs, {'invalid agent credentials'})

    def test_identity_normalized(self):
        with self.assertRaises(ContractError):
            ar.register(self.store, ' codex ', ['executor'])
        for bad in ('', '   ', 'a\x00b', 'x' * 65, 'a/b', 'a\nb'):
            with self.assertRaises(ContractError):
                ar.register(self.store, bad, ['executor'])
        with self.assertRaises(ContractError):
            ar.register(self.store, 'new', ['admin'])

    def test_lockout_and_unlock(self):
        for _ in range(5):
            self.msg('codex', 'bad', 'reviewer', now=T0)
        self.msg('codex', self.reg['token'], 'reviewer', now=T0 + timedelta(seconds=59))
        self.assertEqual(ar.authenticate(self.store, 'codex', self.reg['token'], 'reviewer',
                                         now=T0 + timedelta(seconds=61)), 'codex')

    def test_success_resets_failures(self):
        for _ in range(4):
            self.msg('codex', 'bad', 'reviewer', now=T0)
        ar.authenticate(self.store, 'codex', self.reg['token'], 'reviewer', now=T0)
        for _ in range(4):
            self.msg('codex', 'bad', 'reviewer', now=T0)
        ar.authenticate(self.store, 'codex', self.reg['token'], 'reviewer', now=T0)

    def test_failures_persist_after_reopen(self):
        for _ in range(5):
            self.msg('codex', 'bad', 'reviewer', now=T0)
        store2 = Store(self.path)
        with self.assertRaises(ContractError):
            ar.authenticate(store2, 'codex', self.reg['token'], 'reviewer', now=T0 + timedelta(seconds=1))

    def test_naive_now_rejected(self):
        with self.assertRaises(ContractError):
            ar.authenticate(self.store, 'codex', self.reg['token'], 'reviewer', now=datetime(2026, 1, 1))

    def test_token_never_stored_or_listed(self):
        new = ar.rotate(self.store, 'codex')
        self.assertNotIn(new, repr(ar.list_agents(self.store)))
        self.assertNotIn(self.reg['token'], repr(ar.list_agents(self.store)))
        raw = b''.join(p.read_bytes() for p in self.root.glob('s.sqlite*'))
        for tok in (new, self.reg['token']):
            self.assertNotIn(tok.encode(), raw)
        for k in ('salt', 'token_hash', 'token'):
            self.assertNotIn(k, ar.list_agents(self.store)[0])

    def test_rotate_invalidates_old(self):
        new = ar.rotate(self.store, 'codex')
        self.msg('codex', self.reg['token'], 'reviewer')
        self.assertEqual(ar.authenticate(self.store, 'codex', new, 'reviewer'), 'codex')

    def test_token_file_no_overwrite(self):
        d = self.root / 'tok' / 'sub'
        p = ar.write_token_file(d, 'Codex', self.reg['token'])
        self.assertEqual(p.name, 'codex.token')
        self.assertEqual(p.read_text(), self.reg['token'])
        with self.assertRaises(ContractError):
            ar.write_token_file(d, 'codex', 'other')
        self.assertEqual(p.read_text(), self.reg['token'])
        ar.write_token_file(d, 'codex', 'other', replace=True)
        self.assertEqual(p.read_text(), 'other')

    def test_new_roles_gestor_and_checker(self):
        g = ar.register(self.store, 'Hermes', ['gestor'])
        c = ar.register(self.store, 'Juiz', ['checker', 'reviewer'])
        self.assertEqual(ar.authenticate(self.store, 'hermes', g['token'], 'gestor'), 'hermes')
        self.assertEqual(ar.authenticate(self.store, 'juiz', c['token'], 'checker'), 'juiz')
        self.assertEqual(self.msg('hermes', g['token'], 'executor'), 'invalid agent credentials')
        with self.assertRaises(ContractError):
            ar.register(self.store, 'x', ['root'])

    def test_authenticate_any(self):
        g = ar.register(self.store, 'Hermes', ['gestor', 'approver'])
        self.assertEqual(ar.authenticate_any(self.store, 'hermes', g['token'], ('gestor', 'executor', 'checker')),
                         ('hermes', ['gestor']))
        self.assertEqual(ar.authenticate_any(self.store, 'codex', self.reg['token'], ('executor', 'reviewer')),
                         ('codex', ['executor', 'reviewer']))
        for args in (('hermes', g['token'], ('executor',)), ('hermes', 'bad', ('gestor',)),
                     ('ghost', 'x', ('gestor',)), ('hermes', g['token'], ('root',)), ('hermes', g['token'], ())):
            with self.assertRaises(ContractError) as cm:
                ar.authenticate_any(self.store, *args)
            self.assertEqual(str(cm.exception), 'invalid agent credentials')

    def test_authenticate_any_counts_failures(self):
        g = ar.register(self.store, 'Hermes', ['gestor'])
        for _ in range(ar.MAX_FAILURES):
            with self.assertRaises(ContractError):
                ar.authenticate_any(self.store, 'hermes', 'wrong', ('gestor',), now=T0)
        with self.assertRaises(ContractError):  # locked, even with the right token
            ar.authenticate_any(self.store, 'hermes', g['token'], ('gestor',), now=T0)
        self.assertEqual(ar.authenticate_any(self.store, 'hermes', g['token'], ('gestor',),
                                             now=T0 + timedelta(seconds=ar.LOCK_SECONDS + 1)), ('hermes', ['gestor']))

    def test_cli_sends_agent_headers_without_printing_token(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
        import fabrica
        import fabrica_admin
        from unittest.mock import patch
        import io
        from contextlib import redirect_stdout
        tokens = self.root / 'tokens'
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(fabrica_admin.main(['--db', str(self.path), '--tokens', str(tokens),
                                                 'agent-add', 'Hermes', '--roles', 'gestor, checker']), 0)
        made = json.loads(out.getvalue())
        self.assertEqual(made['roles'], ['checker', 'gestor'])
        token = Path(made['token_file']).read_text()
        self.assertNotIn(token, out.getvalue())
        self.assertEqual(fabrica.agent_headers({}), {})
        env = {'ORQ_AGENTE_TOKEN_FILE': made['token_file']}
        self.assertEqual(fabrica.agent_headers(env), {'X-Orq-Agente': 'hermes', 'Authorization': 'Bearer ' + token})
        self.assertEqual(fabrica.agent_headers(dict(env, ORQ_AGENTE='Hermes'))['X-Orq-Agente'], 'Hermes')
        sent = {}

        class Reply(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake(request, timeout):
            sent.update(request.header_items())
            sent['body'] = request.data
            return Reply(b'{"ok": 1}')
        with patch.dict(fabrica.os.environ, env), patch.object(fabrica.urllib.request, 'urlopen', fake):
            self.assertEqual(fabrica.call({'action': 'task_plan'}), {'ok': 1})
        self.assertEqual(sent['Authorization'], 'Bearer ' + token)
        self.assertNotIn(token.encode(), sent['body'])
        with patch.dict(fabrica.os.environ, {'ORQ_AGENTE_TOKEN_FILE': str(self.root / 'missing.token')}):
            result = fabrica.call({'action': 'task_plan'})
        self.assertIn('ilegivel', result['error'])


if __name__ == '__main__':
    unittest.main()
