"""Project context versioning, chain integrity and briefing on isolated SQLite databases."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import contract_runtime as runtime
import project_context as pc
from contract_store import Store
from contracts import ContractError


class ProjectContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'state.sqlite'
        self.store = Store(self.path)
        self.pid = str(uuid.uuid5(uuid.NAMESPACE_URL, str(self.root.resolve()).casefold()))

    def raw(self, sql, params=()):
        conn = sqlite3.connect(self.path)
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.fetchall()
        finally:
            conn.close()

    def test_versioning_and_chain(self):
        a = pc.save(self.store, self.pid, {'goal': 'x'}, 'hermes')
        b = pc.save(self.store, self.pid, {'goal': 'y'}, 'hermes')
        self.assertEqual((a['version'], b['version']), (1, 2))
        self.assertEqual(pc.latest(self.store, self.pid)['notes'], {'goal': 'y'})
        self.assertEqual(pc.get(self.store, self.pid, 1)['notes'], {'goal': 'x'})
        self.assertEqual(pc.get(self.store, self.pid, 2)['prev_digest'], a['digest'])
        self.assertEqual([h['version'] for h in pc.history(self.store, self.pid)], [1, 2])
        self.assertTrue(pc.verify_chain(self.store, self.pid)['ok'])
        self.assertIsNone(pc.latest(self.store, 'other'))
        with self.assertRaises(ContractError):
            pc.get(self.store, self.pid, 9)

    def test_append_only(self):
        pc.save(self.store, self.pid, {'goal': 'x'}, 'a')
        for sql in ("UPDATE contract_project_context SET author='z'", 'DELETE FROM contract_project_context'):
            with self.assertRaises(sqlite3.DatabaseError):
                self.raw(sql)
        self.assertEqual(pc.latest(self.store, self.pid)['author'], 'a')

    def test_tampered_chain_detected(self):
        pc.save(self.store, self.pid, {'goal': 'x'}, 'a')
        pc.save(self.store, self.pid, {'goal': 'y'}, 'a')
        pc.save(self.store, self.pid, {'goal': 'z'}, 'a')
        self.raw('DROP TRIGGER contract_project_context_no_update')
        self.raw("UPDATE contract_project_context SET body='{\"goal\":\"evil\"}' WHERE version=2")
        result = pc.verify_chain(self.store, self.pid)
        self.assertFalse(result['ok'])
        self.assertIn('version 2', result['error'])

    def test_deleted_middle_version_detected(self):
        for n in 'abc':
            pc.save(self.store, self.pid, {'n': n}, 'a')
        self.raw('DROP TRIGGER contract_project_context_no_delete')
        self.raw('DELETE FROM contract_project_context WHERE version=2')
        self.assertFalse(pc.verify_chain(self.store, self.pid)['ok'])

    def test_secrets_refused(self):
        for notes in ({'api_key': 'x'}, {'a': {'Password': 'x'}}, {'a': [{'my_token': 1}]},
                      {'note': 'ghp_' + 'a' * 30}, {'note': 'Bearer ' + 'a' * 20}):
            with self.assertRaises(ContractError):
                pc.save(self.store, self.pid, notes, 'a')
        self.assertIsNone(pc.latest(self.store, self.pid))

    def test_invalid_input_and_size_limit(self):
        for notes in ({}, 'x', {'a': object()}, {1: 'a'}):
            with self.assertRaises(ContractError):
                pc.save(self.store, self.pid, notes, 'a')
        with self.assertRaises(ContractError):
            pc.save(self.store, self.pid, {'a': 1}, '')
        with self.assertRaises(ContractError):
            pc.save(self.store, self.pid, {'a': 'x' * (pc.MAX_BYTES + 1)}, 'a')
        pc.save(self.store, self.pid, {'a': 'x' * (pc.MAX_BYTES - 20)}, 'a')

    def test_briefing_reflects_real_tasks_and_is_deterministic(self):
        empty = pc.briefing(self.store, self.pid)['briefing']
        self.assertEqual(empty['tasks_by_state'], {})
        self.assertIsNone(empty['context'])
        task = uuid.uuid4().hex
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, task, self.root, 'SEGREDO-PROMPT-XYZ')
        pc.save(self.store, self.pid, {'goal': 'retomar'}, 'hermes')
        one = pc.briefing(self.store, self.pid)
        two = pc.briefing(self.store, self.pid)
        self.assertEqual(one, two)
        body = one['briefing']
        self.assertEqual(body['tasks_by_state'], {'running': 1})
        self.assertEqual(len(body['open_attempts']), 1)
        self.assertEqual(body['open_attempts'][0]['state'], 'prepared')
        self.assertEqual(body['context']['notes'], {'goal': 'retomar'})
        self.assertNotIn('SEGREDO-PROMPT-XYZ', str(one))
        pc.save(self.store, self.pid, {'goal': 'novo'}, 'hermes')
        self.assertNotEqual(pc.briefing(self.store, self.pid)['digest'], one['digest'])
        other = pc.briefing(self.store, 'outro-projeto')['briefing']
        self.assertEqual(other['tasks_by_state'], {})

    def seed(self, n=3):
        for i in range(n):
            pc.save(self.store, self.pid, {'n': i}, 'a')

    def test_briefing_latest_get_refuse_corrupted_chain(self):
        self.seed()
        self.raw('DROP TRIGGER contract_project_context_no_update')
        self.raw("UPDATE contract_project_context SET body='{\"n\":99}' WHERE version=3")
        for call in (lambda: pc.briefing(self.store, self.pid), lambda: pc.latest(self.store, self.pid),
                     lambda: pc.get(self.store, self.pid, 1)):
            with self.assertRaisesRegex(ContractError, 'context chain corrupted'):
                call()

    def test_insert_or_replace_blocked_and_detected_by_anchor(self):
        self.seed()
        with self.assertRaises(sqlite3.DatabaseError):
            self.raw("INSERT OR REPLACE INTO contract_project_context VALUES(?,?,?,?,?,?,?)",
                     (self.pid, 3, 'x', 'y', '{}', 'a', 't'))
        self.raw('DROP TRIGGER contract_project_context_no_replace')
        self.raw('DROP TRIGGER contract_project_context_no_delete')
        row = pc.get(self.store, self.pid, 3)
        body = '{"n":"evil"}'
        digest = pc._entry_digest(self.pid, 3, row['prev_digest'], body, 'a', row['created_at'])
        self.raw("INSERT OR REPLACE INTO contract_project_context VALUES(?,?,?,?,?,?,?)",
                 (self.pid, 3, digest, row['prev_digest'], body, 'a', row['created_at']))
        result = pc.verify_chain(self.store, self.pid)
        self.assertFalse(result['ok'])
        self.assertIn('anchor', result['error'])

    def test_tail_removal_detected(self):
        self.seed()
        self.raw('DROP TRIGGER contract_project_context_no_delete')
        self.raw('DELETE FROM contract_project_context WHERE version=3')
        self.assertFalse(pc.verify_chain(self.store, self.pid)['ok'])
        with self.assertRaises(ContractError):
            pc.latest(self.store, self.pid)
        self.raw('DELETE FROM contract_project_context')
        self.assertFalse(pc.verify_chain(self.store, self.pid)['ok'])

    def test_secret_key_bypass_and_false_positives(self):
        bad = ({'to\u200bken': 1}, {'ＡＰＩ_ＫＥＹ': 1}, {'T\u0301oken': 1}, {'apiToken': 1}, {'token': 1},
               {'api_token': 1}, {'access_token': 1}, {'pwd': 1}, {'passwd': 1}, {'auth': 1}, {'Cookie': 1},
               {'session': 1}, {'access_key': 1}, {'ssh_key': 1}, {'client_secret': 1}, {'credential': 1},
               {'a': {'x': [{'my-Password': 1}]}})
        for notes in bad:
            with self.assertRaises(ContractError, msg=notes):
                pc.save(self.store, self.pid, notes, 'a')
        for notes in ({'tokens_used': 5}, {'max_tokens': 5}, {'token_count': 3}, {'author': 'x'}):
            pc.save(self.store, self.pid, notes, 'a')

    def test_secret_value_bypass(self):
        values = ('ghp\u200b_' + 'a' * 30, 'password=hunter2', 'PASSWORD: abc', 'eyJhbGciOi.eyJzdWIiOiIx.sig',
                  'xoxb-1234567890-abc', 'xoxp-1234567890-abc', 'AIza' + 'a' * 35, 'gho_' + 'a' * 30,
                  'ghs_' + 'a' * 30, 'ghu_' + 'a' * 30, 'ghr_' + 'a' * 30, 'https://user:pw@host/x',
                  'postgres://host/db', 'ｇｈｐ_' + 'a' * 30)
        for v in values:
            with self.assertRaises(ContractError, msg=v):
                pc.save(self.store, self.pid, {'note': v}, 'a')
            with self.assertRaises(ContractError, msg=v):
                pc.save(self.store, self.pid, {'note': ['ok', v]}, 'a')
        with self.assertRaises(ContractError):
            pc.save(self.store, self.pid, {'n': ['ghp_', 'a' * 30]}, 'a')
        with self.assertRaises(ContractError):
            pc.save(self.store, self.pid, {'n': {'m': ['Bearer ', 'a' * 20]}}, 'a')
        self.assertIsNone(pc.latest(self.store, self.pid))

    def test_recent_validation_basis_surrogate_and_no_ddl(self):
        self.assertEqual(pc.briefing(self.store, self.pid, recent=0)['briefing']['recent_decisions'], [])
        for bad in (-1, 101, True, '5', 1.5, None):
            with self.assertRaises(ContractError, msg=bad):
                pc.briefing(self.store, self.pid, recent=bad)
        for notes in ({'a': '\ud800'}, {'\ud800': 1}, {'a': ['\udc00']}):
            with self.assertRaises(ContractError):
                pc.save(self.store, self.pid, notes, 'a')
        tables = lambda: {r[0] for r in self.raw("SELECT name FROM sqlite_master")}
        before = tables()
        self.assertIsNone(pc.latest(self.store, self.pid))
        pc.briefing(self.store, self.pid)
        pc.history(self.store, self.pid)
        self.assertEqual(tables(), before)
        self.assertNotIn('contract_project_context', before)

    def test_non_dict_basis_rejected(self):
        task = uuid.uuid4().hex
        with self.store.transaction() as conn:
            runtime.begin(self.store, conn, task, self.root, 'p')
        with self.store.transaction() as conn:
            catalog = self.store.catalog(conn)
            mine = [i for i, e in catalog.items() if e['data'].get('project_id') == self.pid]
            if not mine:
                self.skipTest('no project-scoped object')
            conn.execute('CREATE TABLE IF NOT EXISTS contract_acceptances(object_id TEXT NOT NULL, '
                         'revision INTEGER NOT NULL, basis TEXT NOT NULL, created_at TEXT NOT NULL, '
                         'PRIMARY KEY(object_id, revision))')
            conn.execute('INSERT INTO contract_acceptances VALUES(?,?,?,?)', (mine[0], 1, '[1]', 't'))
        with self.assertRaises(ContractError):
            pc.briefing(self.store, self.pid)


if __name__ == '__main__':
    unittest.main()
