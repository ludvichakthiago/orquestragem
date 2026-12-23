"""Agent registry: token auth, lockout, persistence, secrecy."""
from datetime import datetime, timedelta, timezone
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


if __name__ == '__main__':
    unittest.main()
