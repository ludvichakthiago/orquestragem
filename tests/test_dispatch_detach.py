"""Dispatch que nao bloqueia o gestor: --wait/--detach, status --task e already_dispatched legivel.

O Hermes chama o CLI por uma ferramenta que desiste aos 600 s; o dispatch real leva ~15 min. Aqui o
Ollama falso atrasa a resposta para que o dispatch fique 'running' enquanto o teste consulta o motor.
"""
import io
import json
import socket
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
from test_dispatcher import DispatchBase, STALE, dispatcher, fabrica  # noqa: E402  (mesma base hermetica)
import painel_local  # noqa: E402


class DetachTests(DispatchBase):
    def until(self, predicate, timeout=30.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        self.fail('condicao nao alcancada em %.0fs' % timeout)

    def status(self, task):
        return self.call('dispatch_status', task_id=task)

    def finished(self, task):
        return self.until(lambda: (lambda s: s if dispatcher.running(task) is None and s['status'] != 'running'
                                   else None)(self.status(task)))

    def test_detach_returns_running_and_the_engine_finishes_alone(self):
        self.ollama.delay = 1.5
        task = self.admitted()
        started = time.monotonic()
        out = self.call('dispatch', task_id=task, mechanical=True, context_files=['m.py'], wait=0)
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual((out['decision'], out['task_id'], out['status'], out['detached']),
                         ('running', task, 'running', True))
        self.assertIn('status --task ' + task, out['next'])
        self.assertEqual(out['attempts']['max'], 2)
        # enquanto roda: fase e desde quando, numero de tentativas do motor
        live = self.until(lambda: (lambda s: s if s.get('dispatch', {}).get('phase') == 'executor' else None)(
            self.status(task)))
        self.assertEqual((live['status'], live['attempts']['used'], live['attempts']['left']), ('running', 1, 1))
        self.assertTrue(live['dispatch']['started_at'] and live['dispatch']['phase_since'])
        self.assertEqual(live['dispatch']['number'], 1)
        self.assertIn('Nao rode dispatch de novo', live['message'])
        # segundo dispatch durante o trabalho: volta na hora, sem abrir outro Attempt nem gastar tentativa
        started = time.monotonic()
        again = self.call('dispatch', task_id=task, mechanical=True, context_files=['m.py'], wait=0)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((again['decision'], again['attempt_spent'], again['in_progress']),
                         ('already_dispatched', False, True))
        self.assertEqual((again['attempt_number'], again['attempts_used'], again['attempts_max']), (1, 1, 2))
        self.assertRegex(again['message'], r'^attempt 1 ja em andamento desde \S+, fase \w+ desde ')
        self.assertIn('tentativas usadas 1/2', again['message'])
        self.assertIn('status --task ' + task, again['message'])
        done = self.finished(task)
        self.assertEqual(done['status'], 'delivered_awaiting_review')
        self.assertEqual(done['last_dispatch']['decision'], 'reported')
        self.assertEqual(done['last_dispatch']['check']['result'], 'pass')
        self.assertEqual(done['gate']['decision'], 'wait')  # falta a revisao independente
        self.assertEqual(done['attempts']['used'], 1)
        self.assertEqual([h['state'] for h in done['history']], ['reported'])
        self.assertNotIn('dispatch', done)

    def test_wait_long_enough_returns_the_full_result(self):
        task = self.admitted()
        out = self.call('dispatch', task_id=task, mechanical=True, context_files=['m.py'], wait=60)
        self.assertEqual((out['decision'], out['check']['result']), ('reported', 'pass'))
        self.assertEqual((out['attempts_used'], out['attempts_max']), (1, 2))

    def test_already_dispatched_after_delivery_explains_and_spends_nothing(self):
        task = self.admitted()
        self.call('dispatch', task_id=task, mechanical=True, context_files=['m.py'])
        out = self.call('dispatch', task_id=task, mechanical=True)
        self.assertEqual((out['decision'], out['attempt_spent'], out['in_progress']),
                         ('already_dispatched', False, False))
        self.assertIn('attempt 1 (aberto em ', out['message'])
        self.assertIn('ja foi entregue (reported) e aguarda revisao independente', out['message'])
        self.assertIn('tentativas usadas 1/2', out['message'])
        self.assertEqual(self.store.get(task)['retry_budget']['used_attempts'], 1)

    def test_status_reports_wait_repair_and_owner_states(self):
        task = self.admitted()
        self.assertEqual(self.status(task)['status'], 'admitted')
        with patch.object(dispatcher, 'OLLAMA_PORT', 1):
            self.call('dispatch', task_id=task, mechanical=True, wait=30)
        waiting = self.status(task[:8])  # prefixo unico aceito
        self.assertEqual((waiting['status'], waiting['attempts']['used']), ('waiting_retry', 0))
        self.assertIn('next_retry_at', waiting['wait'])
        self.ollama.reply = STALE
        self.call('dispatch', task_id=task, mechanical=True, wait=30)  # readmite sozinho e falha no diff
        repair = self.status(task)
        self.assertEqual((repair['status'], repair['attempts']['used'], repair['attempts']['left']), ('repair', 1, 1))
        self.assertIn('bad_diff', repair['message'])
        self.assertEqual(repair['last_dispatch']['decision'], 'repair')
        with self.assertRaises(ValueError):
            self.status('curto')

    def test_detached_error_is_kept_for_status(self):
        task = self.admitted()
        gate = threading.Event()

        def slow(*args, **kwargs):
            gate.wait(10)
            raise dispatcher.ContractError('falha de teste')
        with patch.object(dispatcher, '_dispatch_locked', side_effect=slow):
            out = self.call('dispatch', task_id=task, mechanical=True, wait=0)
            self.assertEqual((out['decision'], out['status'], out['dispatch']['phase']),
                             ('running', 'running', 'preparo'))
            gate.set()
            self.until(lambda: dispatcher.running(task) is None)
        last = self.until(lambda: self.status(task).get('last_dispatch'))
        self.assertEqual(last['decision'], 'error')
        self.assertIn('falha de teste', last['error'])

    def test_invalid_wait_is_refused(self):
        task = self.admitted()
        for bad in (-1, 'x', True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call('dispatch', task_id=task, mechanical=True, wait=bad)
        self.assertEqual(self.store.get(task)['retry_budget']['used_attempts'], 0)


class ClientDropTests(DispatchBase):
    """O dispatch roda no processo do painel: o cliente que desiste (timeout da ferramenta) nao aborta nada."""

    def setUp(self):
        super().setUp()
        class Quiet(painel_local.ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass  # o socket fechado pelo cliente e o proprio cenario do teste

        self.server = Quiet(('127.0.0.1', 0), painel_local.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def drop(self, body):
        """POST /api/control e fecha o socket antes da resposta, como a ferramenta que desiste."""
        data = json.dumps(body).encode()
        head = ('POST /api/control HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nX-Painel: 1\r\n'
                'Content-Type: application/json\r\nContent-Length: %d\r\n\r\n'
                % (painel_local.ADDRESS, painel_local.ORIGIN, len(data))).encode()
        sock = socket.create_connection(self.server.server_address, timeout=5)
        sock.sendall(head + data)
        time.sleep(0.3)
        sock.close()

    def wait_reported(self, task, timeout=30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if dispatcher.running(task) is None and self.call('dispatch_status', task_id=task)['status'] \
                    == 'delivered_awaiting_review':
                return self.call('dispatch_status', task_id=task)
            time.sleep(0.05)
        self.fail('dispatch abortado com o cliente')

    def dropped(self, **extra):
        self.ollama.delay = 1.0
        task = self.admitted()
        self.drop(dict(project='app', action='dispatch', task_id=task, mechanical=True, context_files=['m.py'],
                       **extra))
        done = self.wait_reported(task)
        self.assertEqual(done['attempts']['used'], 1)
        self.assertEqual(self.store.get(done['current']['attempt_id'])['state'], 'reported')
        self.assertEqual(len(self.ollama.chats), 1)  # uma chamada so: nada foi repetido

    def test_dropping_the_client_does_not_abort_a_blocking_dispatch(self):
        self.dropped()

    def test_dropping_the_client_does_not_abort_a_detached_dispatch(self):
        self.dropped(wait=0)


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        with patch.object(fabrica, 'call', return_value={'decision': 'running'}) as call, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(fabrica.main(list(argv)), 0)
        return call.call_args

    def test_dispatch_defaults_to_a_safe_wait_below_600s(self):
        args = self.run_cli('dispatch', '--task', 't1', '--mechanical')
        self.assertEqual(args.args[0]['wait'], fabrica.DISPATCH_WAIT)
        self.assertLess(args.kwargs['timeout'], 600)
        self.assertEqual(self.run_cli('dispatch', '--task', 't1', '--detach').args[0]['wait'], 0)
        self.assertEqual(self.run_cli('dispatch', '--once', '--wait', '30').args[0]['wait'], 30)
        blocking = self.run_cli('dispatch', '--task', 't1', '--block')
        self.assertNotIn('wait', blocking.args[0])
        self.assertEqual(blocking.kwargs['timeout'], 2400)
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()):
            fabrica.main(['dispatch', '--task', 't1', '--wait', '900'])

    def test_status_command(self):
        args = self.run_cli('status', '--task', 'abcdef12')
        self.assertEqual((args.args[0]['action'], args.args[0]['task_id']), ('dispatch_status', 'abcdef12'))


if __name__ == '__main__':
    unittest.main()
