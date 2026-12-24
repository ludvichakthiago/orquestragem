"""painel_acoes: detalhe da tarefa e decisoes do dono com codigo no terminal (sem push, sem rede)."""
import base64
from datetime import datetime, timedelta, timezone
import gc as _gc
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import uuid

from test_gate_flow import _isolate_key
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import controle as panel
import contract_runtime
import attempt_dispatch as dispatch
import attempt_leases as leases
import gate_checks as gc
import gate_signing
import agent_registry as registry
import resource_policy
import painel_acoes as acoes
import painel_local
import fabrica_status
import quality_gate as gate
import worktrees
from contracts import ContractError

CRIT = [{'id': 'c1', 'description': 'soma', 'required_evidence_kinds': ['test']}]
DIGEST = {'algorithm': 'sha256', 'value': 'd' * 64}
PY = sys.executable


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=str(cwd),
                   check=True, capture_output=True, text=True)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeHello:
    """Stands in for Windows Hello: the tests decide what the owner answers."""

    def __init__(self):
        self.state, self.answer, self.asked, self.checks = 'Available', 'Verified', [], 0

    def available(self):
        self.checks += 1
        return self.state

    def verify(self, message):
        self.asked.append(message)
        return self.answer


class Base(unittest.TestCase):
    def setUp(self):
        _isolate_key(self)
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(_gc.collect)
        self.dirs = {}
        for name in ('proja', 'projb'):
            d = temp / name
            d.mkdir()
            git(d, 'init', '-q', '-b', 'main')
            (d / 'mod.py').write_text('def soma(a, b):\n    return a + b\n')
            git(d, 'add', '.')
            git(d, 'commit', '-qm', 'base')
            self.dirs[name] = d
        self.state = temp / 'state'
        self.book = self.state / 'local.sqlite'
        self.enterContext(mock.patch.multiple(panel, ROOT=self.dirs['proja'], STATE=self.state, BOOK=self.book))
        self.store = contract_runtime.store(self.book)
        self.pid = {n: str(uuid.uuid5(uuid.NAMESPACE_URL, str(d.resolve()).casefold())) for n, d in self.dirs.items()}
        self.hello = FakeHello()
        self.clock = Clock()
        self.enterContext(mock.patch.object(acoes, 'PROOF', acoes.OwnerProof(self.hello, self.clock)))
        self.token = acoes.PROOF.mint()[0]

    # --- fabrica helpers -------------------------------------------------------------------
    def call(self, proj, action, **kw):
        return panel.control(dict(project=proj, action=action, **kw))

    def attempt(self, proj, tid, executor='codex'):
        if self.store.get(tid)['state'] == 'ready':
            self.call(proj, 'task_admit', task_id=tid, expected_revision=self.store.get(tid)['revision'],
                      request_id=str(uuid.uuid4()))
        adm_rev = self.store.get(tid)['revision']
        opened = dispatch.open_attempt(self.store, self.pid[proj], tid, executor={'agent': executor, 'model': 'm'},
                                       request_id=str(uuid.uuid4()), input_digest=DIGEST,
                                       expected_task_revision=adm_rev)
        aid = opened['attempt']['id']
        dispatch.confirm_dispatch(self.store, aid, expected_revision=1, provider_refs={'s': '1'})
        token = leases.claim(self.store, aid)['fencing_token']
        number = self.store.get(aid)['number']
        wt = worktrees.create(self.dirs[proj], self.state / 'orquestragem/worktrees', tid, number)
        path = Path(wt['path'])
        (path / 'mod.py').write_text('def soma(a, b):\n    return a + b\n\nprint("SOMA-OK")\nassert soma(2, 3) == 5\n')
        git(path, 'commit', '-qam', 'entrega')
        gc.snapshot_worktree(self.store, aid, path, wt['base_commit'], author_id=executor)
        gc.run_check(self.store, aid, [PY, 'mod.py'], path, kind='test', criterion_ids=['c1'])
        return aid, token

    def escalated(self, proj='proja', reviewer='revisor-a'):
        """Good code, passing test, failing independent review, budget 1 -> gate escalates (blocked)."""
        tid = self.call(proj, 'task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                        acceptance_criteria=CRIT, max_attempts=1)['task_id']
        aid, token = self.attempt(proj, tid)
        gc.record_review(self.store, aid, reviewer, 'fail', ['c1'], 'nao gostei')
        dispatch.report(self.store, aid, token)
        out = gate.apply(self.store, self.pid[proj], tid)
        self.assertEqual((out['decision'], out['task_state']), ('escalate', 'blocked'))
        return tid, aid

    def ask(self, proj, ref, action, token=None):
        return acoes.prepare(proj, ref, action, token=token or self.token)

    def ok(self, nonce, token=None):
        return acoes.confirm(nonce, token=token or self.token)

    def owner(self, action, tid, proj='proja'):
        nonce = self.ask(proj, tid[:8], action)['nonce']
        return self.ok(nonce)


class DetailTests(Base):
    def test_detail_explains_the_gate_and_attempts(self):
        tid, aid = self.escalated()
        d = acoes.detail('proja', tid[:8])
        self.assertEqual(d['task']['state'], 'blocked')
        self.assertEqual((d['task']['attempts_used'], d['task']['attempts_max'], d['task']['role']), (1, 1, 'dev'))
        self.assertIn('orcamento esgotado', d['task']['reason'])
        self.assertEqual((d['gate']['decision'], d['gate']['preview']), ('escalate', True))
        self.assertEqual([f['kind'] for f in d['gate']['failed']], ['review'])
        self.assertEqual({e['kind']: e['status'] for e in d['evidence']}, {'test': 'usada', 'review': 'falhou'})
        a = d['attempts'][0]
        self.assertEqual((a['number'], a['state'], a['agent'], a['worktree_exists']), (1, 'reported', 'codex', True))
        self.assertTrue(a['worktree'].endswith(str(Path(tid) / 'a1')))
        self.assertEqual((d['last_check']['result'], d['last_check']['exit_code']), ('pass', 0))
        self.assertIn('SOMA-OK', d['last_check']['tail'])
        self.assertEqual(sorted(d['actions']), ['cancelar', 'reabrir'])  # gate would not accept: no aprovar
        self.assertNotIn(tid, json.dumps({k: v for k, v in d.items() if k != 'attempts'}))  # short ids only

    def test_detail_rejected_review_is_listed(self):
        tid, aid = self.escalated()
        with self.assertRaises(ContractError):  # the engine itself refuses a self review
            gc.record_review(self.store, aid, 'codex', 'pass', ['c1'], 'eu mesmo')
        # A family-bearing review whose reviewer is not (or no longer) in the registry is rejected.
        ev = gc.record_review(self.store, aid, 'revisor-x', 'pass', ['c1'], 'ok', reviewer_family='claude')
        d = acoes.detail('proja', tid[:8])
        self.assertEqual(d['gate']['rejected_reviews'], [ev['id'][:8]])
        self.assertEqual({e['id']: e['status'] for e in d['evidence']}[ev['id'][:8]], 'rejeitada')
        self.assertEqual(d['gate']['decision'], 'escalate')  # the rejected pass does not override the fail
        self.assertNotIn('aprovar', d['actions'])

    def test_detail_is_project_isolated(self):
        tid, _ = self.escalated('proja')
        with self.assertRaisesRegex(ValueError, 'Tarefa inválida'):
            acoes.detail('projb', tid[:8])
        with self.assertRaisesRegex(ValueError, 'Tarefa inválida'):
            self.ask('projb', tid, 'cancelar')
        with self.assertRaisesRegex(ValueError, 'Projeto inválido'):
            acoes.detail('nao-existe', tid[:8])
        for bad in ('', 'abc', "x' OR 1=1", '../' * 4):
            with self.assertRaises(ValueError):
                acoes.detail('proja', bad)

    def test_detail_is_read_only(self):
        tid, _ = self.escalated()
        before = json.dumps(self.store.catalog(), sort_keys=True)
        acoes.detail('proja', tid[:8])
        self.assertEqual(json.dumps(self.store.catalog(), sort_keys=True), before)


class ProofTests(Base):
    def test_hello_prompt_shows_action_full_task_id_and_page_code(self):
        tid, _ = self.escalated()
        out = self.ask('proja', tid[:8], 'cancelar')
        self.assertEqual(self.hello.asked, [])  # nothing is prompted before the owner confirms
        self.assertEqual(out['confirm'], 'Windows Hello neste PC')
        self.assertRegex(out['code'], '^[A-Z2-9]{4}$')
        self.ok(out['nonce'])
        prompt = self.hello.asked[-1]
        self.assertEqual(prompt, 'Orquestragem [%s]: cancelar a tarefa %s' % (out['code'], tid))
        self.assertNotIn('proja', prompt)

    def test_session_cookie_is_required_and_binds_the_nonce(self):
        tid, _ = self.escalated()
        for token in (None, '', 'inventado', 7):
            with self.assertRaisesRegex(ValueError, 'Sessão do painel'):
                acoes.post('/api/fabrica/acao/pedir', {'project': 'proja', 'task': tid[:8], 'action': 'cancelar'}, token)
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        other = acoes.PROOF.mint()[0]
        with self.assertRaisesRegex(ValueError, 'Confirmação inválida'):
            self.ok(nonce, token=other)  # a nonce only exists inside the session that asked
        self.assertEqual(self.hello.asked, [])
        self.clock.now += acoes.SESSION_TTL + 1
        with self.assertRaisesRegex(ValueError, 'Sessão do painel'):
            self.ok(nonce)
        self.assertEqual(self.store.get(tid)['state'], 'blocked')

    def test_refused_hello_never_executes_and_quota_is_per_nonce(self):
        tid, _ = self.escalated()
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.hello.answer = 'Timeout'
        for _ in range(acoes.MAX_TRIES):
            with self.assertRaisesRegex(ValueError, 'expirou'):
                self.ok(nonce)
        self.hello.answer = 'Verified'
        with self.assertRaisesRegex(ValueError, 'Confirmação inválida'):
            self.ok(nonce)  # quota spent: the nonce is gone
        refused = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.hello.answer = 'Canceled'
        with self.assertRaisesRegex(ValueError, 'recusada ou cancelada'):
            self.ok(refused)
        self.hello.answer = 'Verified'
        with self.assertRaisesRegex(ValueError, 'Confirmação inválida'):
            self.ok(refused)  # an owner refusal burns the nonce at once
        self.assertEqual(self.store.get(tid)['state'], 'blocked')

    def test_replay_of_a_used_nonce_is_refused(self):
        tid, _ = self.escalated()
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.assertEqual(self.ok(nonce)['state'], 'cancelled')
        with self.assertRaisesRegex(ValueError, 'Confirmação inválida'):
            self.ok(nonce)
        self.assertEqual(len(self.hello.asked), 1)

    def test_expired_nonce_is_refused_by_the_server_clock(self):
        tid, _ = self.escalated()
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.clock.now += acoes.TTL + 1
        with self.assertRaisesRegex(ValueError, 'Confirmação inválida'):
            self.ok(nonce)
        self.assertEqual((self.store.get(tid)['state'], self.hello.asked), ('blocked', []))

    def test_queues_and_rates_are_per_session(self):
        tid, _ = self.escalated()
        first = self.ask('proja', tid[:8], 'cancelar')['nonce']
        for _ in range(acoes.MAX_PENDING - 1):
            self.ask('proja', tid[:8], 'reabrir')
        with self.assertRaisesRegex(ValueError, 'Muitos pedidos'):
            self.ask('proja', tid[:8], 'reabrir')
        agent = acoes.PROOF.mint()[0]  # another page session (e.g. an agent faking a navigation)
        for _ in range(acoes.MAX_PENDING):
            self.ask('proja', tid[:8], 'reabrir', token=agent)
        for _ in range(acoes.ASK_RATE[0] - acoes.MAX_PENDING):
            with self.assertRaisesRegex(ValueError, 'Muitos pedidos'):
                self.ask('proja', tid[:8], 'reabrir', token=agent)
        with self.assertRaisesRegex(ValueError, 'Aguarde antes'):
            self.ask('proja', tid[:8], 'reabrir', token=agent)
        self.assertEqual(self.ok(first)['state'], 'cancelled')  # the owner's queue was never touched

    def test_availability_checked_after_queue_and_rate_and_cached(self):
        tid, _ = self.escalated()
        for _ in range(acoes.MAX_PENDING):
            self.ask('proja', tid[:8], 'reabrir')
        self.assertEqual(self.hello.checks, 1)  # cached: one helper process, not one per request
        with self.assertRaises(ValueError):
            self.ask('proja', tid[:8], 'reabrir')  # queue full: refused before any helper call
        self.assertEqual(self.hello.checks, 1)
        self.clock.now += acoes.AVAILABILITY_CACHE + 1
        self.ask('proja', tid[:8], 'cancelar', token=acoes.PROOF.mint()[0])
        self.assertEqual(self.hello.checks, 2)

    def test_foreign_refusals_do_not_pause_the_owner(self):
        tid, _ = self.escalated()
        agent = acoes.PROOF.mint()[0]
        self.hello.answer = 'Canceled'  # the owner cancels prompts whose code is not on his page
        for _ in range(acoes.REFUSALS[0]):
            nonce = self.ask('proja', tid[:8], 'cancelar', token=agent)['nonce']
            with self.assertRaises(ValueError):
                self.ok(nonce, token=agent)
            self.clock.now += 1
        self.hello.answer = 'Verified'
        nonce = self.ask('proja', tid[:8], 'cancelar', token=agent)['nonce']
        with self.assertRaisesRegex(ValueError, 'pausadas'):
            self.ok(nonce, token=agent)
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.assertEqual(self.ok(nonce)['state'], 'cancelled')

    def test_owner_refusals_pause_only_that_session(self):
        tid, _ = self.escalated()
        self.hello.answer = 'Canceled'
        for _ in range(acoes.REFUSALS[0]):
            nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
            with self.assertRaises(ValueError):
                self.ok(nonce)
            self.clock.now += 1
        self.hello.answer = 'Verified'
        self.clock.now += acoes.ASK_RATE[1]
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        with self.assertRaisesRegex(ValueError, 'pausadas'):
            self.ok(nonce)
        self.clock.now += acoes.REFUSALS[2] + 1
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.assertEqual(self.ok(nonce)['state'], 'cancelled')

    def fill(self, proof, count):
        tokens = []
        while len(tokens) < count:
            token, new = proof.mint()
            if token is None:
                self.clock.now += acoes.MINT_RATE[1] + 1
                continue
            tokens.append(token)
        return tokens

    def test_session_minting_is_rate_limited(self):
        proof = acoes.OwnerProof(FakeHello(), self.clock)
        tokens = [proof.mint()[0] for _ in range(acoes.MINT_RATE[0])]
        self.assertEqual(proof.mint(), (None, False))
        # a navigation that carries a valid cookie neither mints nor spends the rate
        for _ in range(3):
            self.assertEqual(proof.mint(tokens[0]), (tokens[0], False))
        self.assertEqual(len(proof.sessions), acoes.MINT_RATE[0])
        self.assertEqual(proof.mint('inventado'), (None, False))  # unknown cookie: limited like a new one
        self.clock.now += acoes.MINT_RATE[1] + 1
        token, new = proof.mint('inventado')
        self.assertTrue(new)
        self.assertNotEqual(token, 'inventado')

    def test_eviction_spares_busy_and_recent_sessions(self):
        self.assertEqual(acoes.MAX_SESSIONS, 64)
        proof = acoes.OwnerProof(FakeHello(), self.clock)
        tokens = self.fill(proof, acoes.MAX_SESSIONS)
        busy, recent, old = tokens[0], tokens[1], tokens[2]
        proof.sessions[busy]['pending']['n'] = dict(expires=self.clock.now + 10 ** 6, tries=0, binding={}, prompt='x')
        proof.sessions[busy]['used'] = self.clock.now - 10 ** 5
        proof.sessions[old]['used'] = self.clock.now - acoes.SESSION_RECENT - 1
        proof.sessions[recent]['used'] = self.clock.now
        fresh = self.fill(proof, 1)  # evicts a never-used session, not the used ones
        self.assertEqual(len(proof.sessions), acoes.MAX_SESSIONS)
        for kept in (busy, recent, old, fresh[0]):
            self.assertIn(kept, proof.sessions)
        self.assertNotIn(tokens[3], proof.sessions)  # oldest never-used session went first
        for token in list(proof.sessions):  # everything used: only the idle one may go
            if token not in (busy, recent, old):
                proof.sessions[token]['used'] = self.clock.now
        newest = self.fill(proof, 1)[0]
        proof.sessions[newest]['used'] = self.clock.now
        self.assertNotIn(old, proof.sessions)
        self.assertIn(busy, proof.sessions)
        self.clock.now += acoes.MINT_RATE[1] + 1
        self.assertEqual(proof.mint(), (None, False))  # nobody idle: no eviction, no new session
        self.assertIn(busy, proof.sessions)
        self.assertIn(recent, proof.sessions)

    def test_global_prompt_cap_keeps_a_slot_for_the_latest_navigation(self):
        tid, _ = self.escalated()
        self.hello.answer = 'DeviceBusy'  # keeps the task unchanged
        others = [acoes.PROOF.mint()[0] for _ in range(2)]
        self.clock.now += acoes.MINT_RATE[1] + 1
        others += [acoes.PROOF.mint()[0] for _ in range(2)]
        self.clock.now += 1
        acoes.PROOF.mint(self.token)  # the owner reloads the page: latest real navigation
        nonces = {s: [self.ask('proja', tid[:8], 'cancelar', token=s)['nonce'] for _ in range(2)] for s in others}
        prompted = 0
        for s in others:
            for n in nonces[s]:
                if prompted == acoes.GLOBAL_PROMPTS[0] - 1:
                    break
                with self.assertRaisesRegex(ValueError, 'ocupado'):
                    self.ok(n, token=s)
                prompted += 1
        with self.assertRaisesRegex(ValueError, 'limite de confirmações'):
            self.ok(nonces[others[-1]][-1], token=others[-1])
        self.hello.answer = 'Verified'
        late = self.ask('proja', tid[:8], 'cancelar', token=others[0])['nonce']
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.assertEqual(self.ok(nonce)['state'], 'cancelled')  # the owner still gets the reserved slot
        nonce = late
        with self.assertRaisesRegex(ValueError, 'limite de confirmações'):
            self.ok(nonce, token=others[0])
        self.clock.now += acoes.GLOBAL_PROMPTS[1] + 1
        with self.assertRaisesRegex(ContractError, 'revision conflict'):
            self.ok(nonce, token=others[0])  # cap reset; the task already changed since that request

    def test_hello_prompt_timeout_is_60_seconds(self):
        self.assertEqual(acoes.HELLO_TIMEOUT, 60)
        self.assertIn('Wait(55000)', acoes.HELLO_SCRIPT)

    def test_two_session_cookies_are_refused(self):
        tid, _ = self.escalated()
        for headers in (['painel_dono=a; painel_dono=b'], ['painel_dono=a', 'outro=1; painel_dono=a']):
            token = acoes.session_token(headers)
            self.assertIs(token, acoes.DUPLICATE)
            with self.assertRaisesRegex(ValueError, 'duplicada'):
                acoes.post('/api/fabrica/acao/pedir', {'project': 'proja', 'task': tid[:8], 'action': 'cancelar'}, token)
        self.assertEqual(acoes.session_token(['x=1; painel_dono=abc']), 'abc')
        self.assertIsNone(acoes.session_token(['x=1']))

    def test_one_prompt_at_a_time(self):
        tid, _ = self.escalated()
        other = self.ask('proja', tid[:8], 'reabrir')['nonce']
        seen = []

        def nested(message):
            with self.assertRaisesRegex(ValueError, 'em andamento'):
                self.ok(other)
            seen.append(message)
            return 'Verified'
        self.hello.verify = nested
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.assertEqual(self.ok(nonce)['state'], 'cancelled')
        self.assertEqual(len(seen), 1)

    def test_hello_unavailable_is_refused_clearly(self):
        tid, _ = self.escalated()
        for state in ('NotConfiguredForUser', 'DeviceNotPresent', 'DisabledByPolicy', 'Unavailable'):
            self.hello.state = state
            self.clock.now += acoes.AVAILABILITY_CACHE + 1
            with self.assertRaisesRegex(ValueError, 'Windows Hello indisponível ou não configurado'):
                self.ask('proja', tid[:8], 'cancelar', token=acoes.PROOF.mint()[0])
        self.hello.state = 'Available'
        self.clock.now += acoes.AVAILABILITY_CACHE + 1
        nonce = self.ask('proja', tid[:8], 'cancelar')['nonce']
        self.hello.answer = 'NotConfiguredForUser'
        with self.assertRaisesRegex(ValueError, 'Windows Hello indisponível'):
            self.ok(nonce)
        self.hello.answer = 'Timeout'
        with self.assertRaisesRegex(ValueError, 'expirou'):
            self.ok(nonce)
        self.assertEqual(self.store.get(tid)['state'], 'blocked')

    def test_hello_helper_is_embedded_and_reads_only_child_stdout(self):
        hello = acoes.Hello()
        calls = []

        def run(args, **kw):
            calls.append((args, kw))
            return subprocess.CompletedProcess(args, run.code, run.out, b'')
        with mock.patch.object(acoes.subprocess, 'run', run), \
                mock.patch.object(acoes, 'POWERSHELL', Path(sys.executable)):
            for code, out, want in ((0, b'Verified', 'Verified'), (1, b'Verified', 'Unavailable'),
                                    (0, b'yes', 'Unavailable'), (0, b'Canceled\r\n', 'Canceled')):
                run.code, run.out = code, out
                self.assertEqual(hello.verify("Orquestragem [AB2C]: x'; Remove-Item C:\\ $(evil)"), want)
        args, kw = calls[0]
        self.assertNotIn('-File', args)
        script = base64.b64decode(args[args.index('-EncodedCommand') + 1]).decode('utf-16-le')
        self.assertIn('UserConsentVerifier', script)
        self.assertIn("$Mensagem = 'Orquestragem [AB2C]: x Remove-Item C: (evil)'", script)
        self.assertIn('$Disponibilidade = $false', script)
        for word in ('Out-File', 'Set-Content', 'Get-Content'):
            self.assertNotIn(word, script)
        self.assertEqual((kw['timeout'], kw['stdin'], kw['stderr']),
                         (acoes.HELLO_TIMEOUT, subprocess.DEVNULL, subprocess.DEVNULL))
        self.assertFalse((Path(acoes.__file__).parent / 'hello_dono.ps1').exists())

        def slow(args, **kw):
            raise subprocess.TimeoutExpired(args, kw['timeout'])
        with mock.patch.object(acoes.subprocess, 'run', slow), \
                mock.patch.object(acoes, 'POWERSHELL', Path(sys.executable)):
            self.assertEqual(hello.verify('x'), 'Timeout')
        for missing in (Path('C:/nao/existe.exe'), None):
            with mock.patch.object(acoes, 'POWERSHELL', missing):
                self.assertEqual(hello.available(), 'Unavailable')

    @unittest.skipUnless(sys.platform == 'win32', 'Windows API')
    def test_powershell_comes_from_the_system_directory_api(self):
        with mock.patch.dict(os.environ, {'SystemRoot': 'C:\\falso', 'windir': 'C:\\falso'}):
            folder = acoes.system_directory()
        self.assertTrue(str(folder).lower().endswith('system32'))
        self.assertNotIn('falso', str(folder).lower())
        self.assertEqual(acoes.POWERSHELL, folder / 'WindowsPowerShell/v1.0/powershell.exe')

    def test_revision_change_between_request_and_confirm_is_refused(self):
        tid, _ = self.escalated()
        nonce = self.ask('proja', tid[:8], 'reabrir')['nonce']
        task = self.store.get(tid)
        self.store.transition('Task', tid, 'ready', task['revision'], reason='outro agente')
        with self.assertRaisesRegex(ContractError, 'revision conflict'):
            self.ok(nonce)
        self.assertEqual(self.store.get(tid)['retry_budget']['max_attempts'], 1)


class ActionTests(Base):
    def approvals(self, tid):
        return [e['data'] for e in self.store.catalog().values() if e['kind'] == 'Approval'
                and e['data']['task_id'] == tid]

    def test_reopen_grants_one_attempt_and_records_owner_approval(self):
        tid, aid = self.escalated()
        out = self.owner('reabrir', tid)
        task = self.store.get(tid)
        self.assertEqual((task['state'], task['retry_budget']['max_attempts']), ('ready', 2))
        self.assertEqual(self.store.get(aid)['state'], 'failed')
        [approval] = self.approvals(tid)
        self.assertEqual((approval['actor_id'], approval['operation']['name'], out['approval']),
                         (acoes.OWNER, 'reopen_task', approval['id'][:8]))
        # The reopened task runs a new attempt through the normal path.
        aid2, _ = self.attempt('proja', tid)
        self.assertEqual(self.store.get(aid2)['number'], 2)

    def test_approval_cannot_be_reused_by_the_store(self):
        tid, _ = self.escalated()
        self.owner('reabrir', tid)
        [approval] = self.approvals(tid)
        task = self.store.get(tid)
        with self.assertRaisesRegex(ContractError, 'approval already used|reopen needs'):
            self.store.owner_decision(tid, approval['id'], task['revision'])

    def test_store_refuses_foreign_or_expired_approval(self):
        tid, _ = self.escalated()
        other, _ = self.escalated(reviewer='revisor-b')
        self.owner('reabrir', other)
        [foreign] = self.approvals(other)
        task = self.store.get(tid)
        with self.assertRaisesRegex(ContractError, 'Approval of this task'):
            self.store.owner_decision(tid, foreign['id'], task['revision'])
        subject = gate.subject(self.store.catalog(), tid)
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat().replace('+00:00', 'Z')
        base = {k: v for k, v in foreign.items() if k != 'extensions'}

        def put(**change):
            value = dict(base, id=str(uuid.uuid4()), task_id=tid, subject_ref=subject['id'],
                         subject_digest=subject['digest'], operation=dict(base['operation'], scope='task:' + tid))
            value.update(change)
            signed = change.pop('_unsigned', None) is None
            value.pop('_unsigned', None)
            return self.store.insert('Approval', gate_signing.attach_approval(value) if signed else value)
        cases = (({'expires_at': past}, 'expired'),
                 ({'_unsigned': True}, 'signature invalid'),
                 ({'actor_id': 'revisor-b'}, 'does not authorize'),
                 ({'operation': {'name': 'reopen_task', 'destination': 'release', 'scope': 'task:' + tid}},
                  'does not authorize'))
        for change, why in cases:
            approval = put(**change)
            with self.assertRaisesRegex(ContractError, why):
                self.store.owner_decision(tid, approval['id'], task['revision'])
        forged = put()  # tampering after signing breaks the HMAC
        with self.store.transaction() as conn:
            conn.execute('UPDATE contract_objects SET data=? WHERE id=?',
                         (json.dumps(dict(forged, decision='approved', policy_revision=2)), forged['id']))
        with self.assertRaisesRegex(ContractError, 'signature invalid'):
            self.store.owner_decision(tid, forged['id'], task['revision'])
        self.assertEqual(self.store.get(tid)['retry_budget']['max_attempts'], 1)
        # update() still refuses the budget change without the dedicated authorization
        bumped = dict(task, revision=task['revision'] + 1, retry_budget={'max_attempts': 5, 'used_attempts': 1})
        with self.assertRaisesRegex(ContractError, 'dedicated authorization'):
            self.store.update('Task', bumped, task['revision'])

    def test_approve_escalated_needs_the_gate_to_accept(self):
        tid, _ = self.escalated()
        self.assertNotIn('aprovar', acoes.detail('proja', tid[:8])['actions'])
        with self.assertRaisesRegex(ValueError, 'indisponível'):
            self.ask('proja', tid[:8], 'aprovar')
        binding = dict(project='proja', project_id=self.pid['proja'], task_id=tid, action='aprovar',
                       revision=self.store.get(tid)['revision'])
        with self.assertRaisesRegex(ValueError, 'indisponível'):
            acoes.execute(binding, 'forjado')  # even a forged binding cannot skip the gate
        self.assertEqual(self.store.get(tid)['state'], 'blocked')
        self.assertEqual(self.approvals(tid), [])
        self.assertFalse(self.store.acceptances(tid))

    def test_owner_approval_is_not_a_review(self):
        tid, _ = self.escalated()
        self.owner('reabrir', tid)
        approval_ids = {a['id'] for a in self.approvals(tid)}
        catalog = self.store.catalog()
        self.assertFalse(any(e['kind'] == 'Evidence' and e['data'].get('reviewer_id') == acoes.OWNER
                             for e in catalog.values()))
        aid2, token = self.attempt('proja', tid)
        dispatch.report(self.store, aid2, token)
        verdict = gate.evaluate(self.store, self.pid['proja'], tid)
        self.assertEqual(verdict['decision'], 'wait')  # approval present, review still missing
        self.assertIn({'criterion_id': None, 'kind': 'review'}, verdict['missing'])
        self.assertFalse(approval_ids & set(verdict['evidence_ids']))

    def test_approve_after_independent_review_completes_through_the_gate(self):
        tid, aid = self.escalated()
        gc.record_review(self.store, aid, 'revisor-b', 'pass', ['c1'], 'ok agora')
        d = acoes.detail('proja', tid[:8])
        self.assertEqual((d['gate']['decision'], d['actions'][0]), ('accept', 'aprovar'))
        out = self.owner('aprovar', tid)
        task = self.store.get(tid)
        self.assertEqual((out['gate'], task['state'], task['delivery_decision']), ('accept', 'completed', 'approved'))
        [approval] = self.approvals(tid)
        self.assertEqual((task['delivery_approval_ref'], approval['operation']['name']),
                         (approval['id'], 'approve_delivery'))
        basis = self.store.acceptances(tid)[-1]['basis']
        self.assertEqual(basis['gate'], 'quality_gate')
        self.assertNotIn(approval['id'], basis['evidence_ids'])
        self.assertEqual(self.store.get(aid)['state'], 'validated')

    def test_approve_delivery_of_a_gate_completed_task(self):
        tid = self.call('proja', 'task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                        acceptance_criteria=CRIT)['task_id']
        aid, token = self.attempt('proja', tid)
        gc.record_review(self.store, aid, 'revisor-a', 'pass', ['c1'], 'ok')
        dispatch.report(self.store, aid, token)
        self.assertEqual(gate.apply(self.store, self.pid['proja'], tid)['task_state'], 'completed')
        self.assertEqual(acoes.detail('proja', tid[:8])['actions'], ['aprovar'])
        self.owner('aprovar', tid)
        self.assertEqual(self.store.get(tid)['delivery_decision'], 'approved')
        self.assertEqual(acoes.detail('proja', tid[:8])['actions'], [])

    def test_cancel_blocked_task_and_its_reported_attempt(self):
        tid, aid = self.escalated()
        resource_policy.reserve(self.store, self.pid['proja'], aid, 'r-a', model='qwen3.5:4b', tokens=100)
        wt = self.state / 'orquestragem/worktrees' / tid / 'a1'
        self.assertTrue(wt.is_dir())
        out = self.owner('cancelar', tid)
        self.assertEqual((out['state'], out['cleanup_pending']), ('cancelled', []))
        self.assertEqual(self.store.get(aid)['state'], 'cancelled')
        self.assertEqual(resource_policy.usage(self.store)['active'], [])
        self.assertFalse(wt.exists())
        self.assertEqual(acoes.detail('proja', tid[:8])['actions'], [])

    def test_cancel_releases_every_terminal_attempt_and_records_dirty_worktrees(self):
        tid, aid = self.escalated()
        self.owner('reabrir', tid)  # attempt 1 failed (terminal) with its reservation still active
        resource_policy.reserve(self.store, self.pid['proja'], aid, 'r-a', model='qwen3.5:4b', tokens=100)
        wt = self.state / 'orquestragem/worktrees' / tid / 'a1'
        (wt / 'mod.py').write_text('trabalho nao salvo\n')
        out = self.owner('cancelar', tid)
        self.assertEqual(out['state'], 'cancelled')
        self.assertEqual(resource_policy.usage(self.store)['active'], [])
        self.assertEqual([p['attempt'] for p in out['cleanup_pending']], [1])
        self.assertTrue(wt.is_dir())  # uncommitted work is never thrown away
        with self.store.transaction() as conn:
            rows = conn.execute('SELECT task_id FROM painel_limpeza_pendente').fetchall()
        self.assertEqual(rows, [(tid,)])

    def test_cancel_refused_while_an_attempt_is_running(self):
        tid = self.call('proja', 'task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                        acceptance_criteria=CRIT)['task_id']
        self.attempt('proja', tid)
        with self.assertRaisesRegex(ValueError, 'indisponível'):
            self.ask('proja', tid[:8], 'cancelar')

    def test_reserved_owner_name_refused_as_executor_author_and_reviewer(self):
        tid, aid = self.escalated()
        with self.assertRaisesRegex(ContractError, 'reserved'):
            gc.record_review(self.store, aid, 'Dono-Painel', 'pass', ['c1'], 'eu')
        other = self.call('proja', 'task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                          acceptance_criteria=CRIT)['task_id']
        self.call('proja', 'task_admit', task_id=other, expected_revision=2, request_id=str(uuid.uuid4()))
        with self.assertRaisesRegex(ContractError, 'reserved'):
            dispatch.open_attempt(self.store, self.pid['proja'], other, executor={'agent': 'dono-painel', 'model': 'm'},
                                  request_id=str(uuid.uuid4()), input_digest=DIGEST,
                                  expected_task_revision=self.store.get(other)['revision'])
        artifact = next(e['data'] for e in self.store.catalog().values() if e['kind'] == 'Artifact')
        with self.assertRaisesRegex(ContractError, 'reserved'):
            self.store.insert('Artifact', dict(artifact, id=str(uuid.uuid4()), author_id=' dono-painel'))

    def test_owner_must_be_independent(self):
        tid, aid = self.escalated()
        review = next(e['data'] for e in self.store.catalog().values()
                      if e['kind'] == 'Evidence' and e['data']['kind'] == 'review')
        legacy = dict(review, id=str(uuid.uuid4()), reviewer_id=acoes.OWNER)  # row planted before the rule
        with self.store.transaction() as conn:
            conn.execute('INSERT INTO contract_objects VALUES(?,?,?,?,?)',
                         (legacy['id'], 'Evidence', legacy['project_id'], None, json.dumps(legacy)))
        self.assertEqual(acoes.detail('proja', tid[:8])['actions'], [])
        with self.assertRaisesRegex(ValueError, 'indisponível'):
            self.ask('proja', tid[:8], 'reabrir')
        binding = dict(project='proja', project_id=self.pid['proja'], task_id=tid, action='reabrir',
                       revision=self.store.get(tid)['revision'])
        with self.assertRaisesRegex(ContractError, 'independent'):
            acoes.execute(binding, 'forjado')
        self.assertEqual(self.store.get(tid)['state'], 'blocked')

    def test_owner_name_is_reserved_in_the_registry(self):
        for name in ('dono-painel', 'Dono-Painel', ' dono-painel '):
            with self.assertRaisesRegex(ContractError, 'reserved'):
                registry.register(self.store, name, ['reviewer'])

    def test_actions_isolated_between_projects(self):
        ta, _ = self.escalated('proja')
        nonce = self.ask('proja', ta[:8], 'cancelar')['nonce']
        with mock.patch.object(acoes, 'resolve', return_value=(self.dirs['projb'], self.pid['projb'])):
            with self.assertRaisesRegex(ValueError, 'Projeto inválido'):
                self.ok(nonce)
        self.assertEqual(self.store.get(ta)['state'], 'blocked')


class HttpTests(Base):
    def setUp(self):
        super().setUp()
        self.server = painel_local.ThreadingHTTPServer((painel_local.HOST, 0), painel_local.Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie = None

    def navigate(self, cookie=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        try:
            headers = {'Host': painel_local.ADDRESS, 'Sec-Fetch-Mode': 'navigate',
                       'Sec-Fetch-Dest': 'document', 'Sec-Fetch-Site': 'none'}
            if cookie:
                headers['Cookie'] = cookie
            conn.request('GET', '/', headers=headers)
            res = conn.getresponse()
            res.read()
            self.cleared = [h for h in res.headers.get_all('Set-Cookie') or [] if 'Max-Age=0' in h]
            return next((h for h in res.headers.get_all('Set-Cookie') or [] if 'Max-Age=0' not in h), None)
        finally:
            conn.close()

    def session(self):
        header = self.navigate()
        self.cookie = header.split(';')[0]
        return header

    def request(self, path, method='GET', body=None, **headers):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        try:
            data = json.dumps(body).encode() if body is not None else None
            base = {'Host': painel_local.ADDRESS}
            if method == 'POST':
                base.update({'Origin': painel_local.ORIGIN, 'X-Painel': '1', 'Content-Type': 'application/json'})
                if self.cookie:
                    base['Cookie'] = self.cookie
            base.update(headers)
            conn.request(method, path, body=data, headers={k: v for k, v in base.items() if v is not None})
            res = conn.getresponse()
            return res.status, json.loads(res.read() or b'{}')
        finally:
            conn.close()

    def test_detail_over_http_uses_local_guard(self):
        tid, _ = self.escalated()
        code, body = self.request('/api/fabrica/tarefa?project=proja&task=' + tid[:8])
        self.assertEqual((code, body['task']['id']), (200, tid[:8]))
        self.assertEqual(self.request('/api/fabrica/tarefa?project=projb&task=' + tid[:8])[0], 400)
        for headers in ({'Host': 'evil.invalid'}, {'Origin': 'https://evil.invalid'}, {'Sec-Fetch-Site': 'cross-site'}):
            self.assertEqual(self.request('/api/fabrica/tarefa?project=proja&task=' + tid[:8], **headers)[0], 403)

    def test_navigation_issues_a_strict_session_cookie(self):
        header = self.session()
        name, _, rest = header.partition('=')
        token = rest.split(';')[0]
        self.assertEqual(name, acoes.COOKIE)
        self.assertGreaterEqual(len(token), 40)
        for part in ('HttpOnly', 'SameSite=Strict', 'Path=/;', 'Max-Age=%d' % acoes.SESSION_TTL):
            self.assertIn(part, header)
        self.assertTrue(any('Path=/api/fabrica/acao' in h for h in self.cleared))  # old-path cookie expired
        self.assertNotEqual(self.navigate().split(';')[0], header.split(';')[0])  # random per page
        before = len(acoes.PROOF.sessions)
        self.assertIsNone(self.navigate(self.cookie))  # reload with a valid cookie: same session
        self.assertEqual(len(acoes.PROOF.sessions), before)
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        try:  # a plain fetch of the page (no document navigation) gets no session
            conn.request('GET', '/', headers={'Host': painel_local.ADDRESS})
            res = conn.getresponse()
            res.read()
            self.assertIsNone(res.getheader('Set-Cookie'))
        finally:
            conn.close()

    def test_requests_without_session_cookie_refused(self):
        tid, _ = self.escalated()
        req = {'project': 'proja', 'task': tid[:8], 'action': 'cancelar'}
        code, out = self.request('/api/fabrica/acao/pedir', 'POST', req)
        self.assertEqual((code, out['error']), (403, acoes.MESSAGES['session']))
        self.cookie = acoes.COOKIE + '=inventado'
        self.assertEqual(self.request('/api/fabrica/acao/pedir', 'POST', req)[0], 400)
        self.session()
        code, body = self.request('/api/fabrica/acao/pedir', 'POST', req)
        self.assertEqual(code, 200)
        first = self.cookie
        self.cookie = first + '; ' + first
        code, out = self.request('/api/fabrica/acao/pedir', 'POST', req)
        self.assertEqual((code, out['error']), (400, acoes.MESSAGES['duplicate']))
        self.session()  # another page: the nonce stays bound to the first session
        self.assertEqual(self.request('/api/fabrica/acao/confirmar', 'POST', {'nonce': body['nonce']})[0], 400)
        self.assertEqual((self.hello.asked, self.store.get(tid)['state']), ([], 'blocked'))

    def test_owner_flow_over_http(self):
        tid, _ = self.escalated()
        self.session()
        code, body = self.request('/api/fabrica/acao/pedir', 'POST', {'project': 'proja', 'task': tid[:8], 'action': 'cancelar'})
        self.assertEqual((code, self.hello.asked), (200, []))
        code, done = self.request('/api/fabrica/acao/confirmar', 'POST', {'nonce': body['nonce']})
        self.assertEqual((code, done['state']), (200, 'cancelled'))
        code, again = self.request('/api/fabrica/acao/confirmar', 'POST', {'nonce': body['nonce']})
        self.assertEqual(code, 400)

    def test_refused_hello_over_http(self):
        tid, _ = self.escalated()
        self.session()
        self.hello.answer = 'Canceled'
        code, body = self.request('/api/fabrica/acao/pedir', 'POST', {'project': 'proja', 'task': tid[:8], 'action': 'cancelar'})
        code, out = self.request('/api/fabrica/acao/confirmar', 'POST', {'nonce': body['nonce']})
        self.assertEqual((code, out['error']), (400, acoes.MESSAGES['refused']))
        self.hello.state = 'NotConfiguredForUser'
        acoes.PROOF.availability = None
        code, out = self.request('/api/fabrica/acao/pedir', 'POST', {'project': 'proja', 'task': tid[:8], 'action': 'cancelar'})
        self.assertEqual((code, out['error']), (400, acoes.MESSAGES['unavailable']))
        self.assertEqual(self.store.get(tid)['state'], 'blocked')

    def test_csrf_and_extra_fields_refused(self):
        tid, _ = self.escalated()
        self.session()
        req = {'project': 'proja', 'task': tid[:8], 'action': 'cancelar'}
        for headers in ({'X-Painel': None}, {'Origin': None}, {'Origin': 'https://evil.invalid'},
                        {'Origin': 'null'}, {'Host': 'evil.invalid'}, {'Sec-Fetch-Site': 'cross-site'},
                        {'Content-Type': 'text/plain'}):
            self.assertEqual(self.request('/api/fabrica/acao/pedir', 'POST', req, **headers)[0], 403, headers)
        self.assertEqual(self.hello.asked, [])
        for extra in ({'now': '2030-01-01T00:00:00Z'}, {'revision': 99}, {'actor_id': 'x'}, {'task_id': tid}):
            self.assertEqual(self.request('/api/fabrica/acao/pedir', 'POST', dict(req, **extra))[0], 400)
        code, body = self.request('/api/fabrica/acao/pedir', 'POST', req)
        self.assertEqual(self.request('/api/fabrica/acao/confirmar', 'POST',
                                      {'nonce': body['nonce'], 'now': 'x'})[0], 400)
        self.assertEqual(self.request('/api/fabrica/acao/confirmar', 'POST',
                                      {'nonce': body['nonce'], 'code': 'AAAA-AAAA'})[0], 400)
        self.assertEqual(self.request('/api/fabrica/acao/confirmar', 'GET')[0], 404)
        self.assertEqual(self.store.get(tid)['state'], 'blocked')

    def test_old_cookie_after_a_restart_reads_as_session_expired(self):
        tid, _ = self.escalated()
        self.session()
        with mock.patch.object(acoes, 'PROOF', acoes.OwnerProof(self.hello, self.clock)):  # panel restarted
            code, out = self.request('/api/fabrica/acao/pedir', 'POST',
                                     {'project': 'proja', 'task': tid[:8], 'action': 'cancelar'})
        self.assertEqual((code, out['error']), (400, acoes.MESSAGES['session']))
        self.assertEqual((self.hello.asked, self.store.get(tid)['state']), ([], 'blocked'))


class CompletedLabelTests(Base):
    def test_completed_task_reads_as_completed_by_the_gate(self):
        tid = self.call('proja', 'task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                        acceptance_criteria=CRIT)['task_id']
        self.call('proja', 'task_admit', task_id=tid, expected_revision=2, request_id=str(uuid.uuid4()))
        aid, token = self.attempt('proja', tid)
        gc.record_review(self.store, aid, 'revisor-a', 'pass', ['c1'], 'ok')
        dispatch.report(self.store, aid, token)
        gate.apply(self.store, self.pid['proja'], tid)
        snap = fabrica_status.snapshot(self.store, self.pid['proja'])
        self.assertEqual(snap['verdicts'][tid[:8]]['decision'], 'completed')
        self.assertEqual(acoes.detail('proja', tid[:8])['gate']['decision'], 'completed')
        html = (Path(__file__).resolve().parents[1] / 'dashboard.html').read_text(encoding='utf-8')
        self.assertIn("completed:'concluída pelo gate'", html)


class AwaitingOwnerTests(Base):
    """'Aguardando voce': same actions as allowed(), dependencies explain what is missing."""

    def completed(self, proj='proja', **kw):
        tid = self.call(proj, 'task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                        acceptance_criteria=CRIT, **kw)['task_id']
        aid, token = self.attempt(proj, tid)
        gc.record_review(self.store, aid, 'revisor-a', 'pass', ['c1'], 'ok')
        dispatch.report(self.store, aid, token)
        self.assertEqual(gate.apply(self.store, self.pid[proj], tid)['task_state'], 'completed')
        return tid

    def dependent(self, dep, condition='completed', proj='proja'):
        return self.call(proj, 'task_create', requirements=[{'id': 'r1', 'text': 'y'}], acceptance_criteria=CRIT,
                         dependencies=[{'task_id': dep, 'condition': condition}])['task_id']

    def snap(self, proj='proja'):
        return fabrica_status.snapshot(self.store, self.pid[proj])

    def card(self, snap, tid):
        return next(t for g in snap['tasks'].values() for t in g if t['id'] == tid[:8])

    def test_accepted_delivery_waits_for_the_owner_and_holds_the_dependent(self):
        a = self.completed()
        b = self.dependent(a)
        s = self.snap()
        self.assertEqual(s['awaiting_owner'], [{'id': a[:8], 'kind': 'implementation', 'role': 'dev',
                                                'state': 'completed', 'actions': ['aprovar'], 'why': 'entrega'}])
        self.assertEqual(self.card(s, a)['delivery'], 'pending')
        self.assertEqual(self.card(s, b)['waiting_on'], [{'task': a[:8], 'missing': 'dono'}])
        self.assertEqual(acoes.detail('proja', b[:8])['task']['waiting_on'], [{'task': a[:8], 'missing': 'dono'}])
        # the list reads exactly what allowed() offers
        self.assertEqual(acoes.detail('proja', a[:8])['actions'], s['awaiting_owner'][0]['actions'])
        self.owner('aprovar', a)
        s = self.snap()
        self.assertEqual(s['awaiting_owner'], [])
        self.assertEqual(self.card(s, a)['delivery'], 'approved')
        self.assertEqual(self.card(s, b)['waiting_on'], [])
        self.assertEqual(acoes.detail('proja', b[:8])['task']['waiting_on'], [])

    def test_dependency_not_accepted_yet_is_missing_the_gate(self):
        a = self.call('proja', 'task_create', requirements=[{'id': 'r1', 'text': 'x'}],
                      acceptance_criteria=CRIT)['task_id']
        b = self.dependent(a, 'approved')
        s = self.snap()
        self.assertEqual(self.card(s, b)['waiting_on'], [{'task': a[:8], 'missing': 'gate'}])
        self.assertEqual(self.card(s, a)['waiting_on'], [])
        self.assertEqual(s['awaiting_owner'], [])  # 'cancelar' alone on a ready task is not a wait

    def test_escalated_with_exhausted_budget_asks_to_reopen(self):
        tid, aid = self.escalated()
        [item] = self.snap()['awaiting_owner']
        self.assertEqual((item['id'], item['actions'], item['why']), (tid[:8], ['reabrir'], 'tentativas'))
        gc.record_review(self.store, aid, 'revisor-b', 'pass', ['c1'], 'ok agora')
        [item] = self.snap()['awaiting_owner']
        self.assertEqual((item['actions'], item['why']), (['aprovar', 'reabrir'], 'reavaliar'))
        self.assertEqual(item['actions'], [a for a in acoes.detail('proja', tid[:8])['actions'] if a != 'cancelar'])

    def test_awaiting_owner_is_read_only_and_project_isolated(self):
        a = self.completed()
        before = self.store.get(a)['revision']
        self.assertEqual(self.snap('projb')['awaiting_owner'], [])
        self.assertEqual(len(self.snap()['awaiting_owner']), 1)
        self.assertEqual(self.store.get(a)['revision'], before)
        self.assertEqual(self.hello.asked, [])

    def test_missing_follows_the_scheduler_rule(self):
        task = {'state': 'completed', 'delivery_decision': 'pending'}
        cases = [({'state': 'running', 'delivery_decision': 'pending'}, 'completed', 'gate'),
                 (task, 'completed', 'dono'),
                 (dict(task, delivery_decision='approved'), 'approved', None),
                 (dict(task, delivery_decision='not_applicable'), 'completed', None),
                 (dict(task, delivery_decision='rejected'), 'completed', 'rejeitada'),
                 ({'state': 'cancelled', 'delivery_decision': 'pending'}, 'completed', 'encerrada'),
                 (None, 'completed', 'gate')]
        for dep, condition, expected in cases:
            self.assertEqual(acoes.missing_of({'task_id': 'x', 'condition': condition}, dep), expected, dep)

    def test_page_shows_owner_card_delivery_and_reload_hint(self):
        html = (Path(__file__).resolve().parents[1] / 'dashboard.html').read_text(encoding='utf-8')
        for text in ('id="ownerCard"', 'Aguardando você', "pending:'pendente de você'",
                     "approved:'aprovada por você'", "'esperando '", "' (falta: '", "dono:'sua aprovação'",
                     'recarregue a página', "label:'Recarregar'", '/^Sessão do painel/'):
            self.assertIn(text, html)
        self.assertTrue(acoes.MESSAGES['session'].startswith('Sessão do painel'))
        self.assertTrue(acoes.MESSAGES['duplicate'].startswith('Sessão do painel'))


class SecretTests(unittest.TestCase):
    def test_clean_masks_more_token_shapes(self):
        samples = ['key AIza' + 'Sy' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7',
                   'jwt eyJ' + 'hbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N',
                   'aws wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',
                   'npm npm_' + 'a' * 36, 'gitlab glpat-' + 'x1y2z3' * 4, 'hf hf_' + 'AbCdEfGhIj' * 4]
        for line in samples:
            self.assertEqual(panel.clean(line), '[linha protegida]', line)
        sha = 'commit 3f2a9c1b7e4d6a8f0b2c4e6a8d0f1b3c5e7a9d2f'
        self.assertEqual(panel.clean(sha), sha)


if __name__ == '__main__':
    unittest.main()
