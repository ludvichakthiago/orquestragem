"""Despacho automatico da dependente liberada pela aprovacao do dono (decisao de 24/12).

Mesma base hermetica do dispatcher (repo temporario, Ollama falso, estado temporario): o banco real e o
painel real nunca sao tocados.
"""
import json
import sys
import threading
import time
import unittest
from pathlib import Path
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
from test_dispatcher import DispatchBase, dispatcher, fabrica, panel  # noqa: E402
import agent_registry  # noqa: E402
import auto_dispatch  # noqa: E402
import fabrica_status  # noqa: E402
import painel_acoes  # noqa: E402

CRIT = [{'id': 'c1', 'description': 'm.py atualizado', 'required_evidence_kinds': ['test']}]
AUTO = {'mechanical': True, 'context_files': ['m.py']}


class AutoDispatchTests(DispatchBase):
    def until(self, predicate, timeout=30.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(0.05)
        self.fail('condicao nao alcancada')

    def settle(self, task):
        self.until(lambda: dispatcher.running(task) is None)

    def base_completed(self):
        """Base entregue pelo coder local, revisada por outro agente e aceita pelo gate; entrega pendente."""
        base = self.admitted()
        out = self.call('dispatch', task_id=base, mechanical=True, context_files=['m.py'])
        self.assertEqual(out['decision'], 'reported')
        token = agent_registry.register(self.store, 'claude-revisor', ['reviewer'], family='claude')['token']
        self.call('gate_review', agent_id='claude-revisor', token=token, attempt_id=out['attempt_id'],
                  result='pass', criterion_ids=['c1'], notes='conferido')
        self.assertEqual(self.call('gate_apply', task_id=base)['task_state'], 'completed')
        return base

    def dependent(self, base, auto=None, role='dev'):
        body = dict(kind='implementation', role=role, max_attempts=2, acceptance_criteria=CRIT,
                    requirements=[{'id': 'r1', 'text': 'usar x em m.py'}], dependencies=[{'task_id': base}])
        if auto is not None:
            body['auto_dispatch'] = auto
        return self.call('task_create', **body)['task_id']

    def approve(self, task):
        """O dono aprova a entrega pelo painel (a parte do Windows Hello e testada em test_painel_acoes)."""
        binding = dict(project='app', project_id=self.pid, task_id=task, action='aprovar',
                       revision=self.store.get(task)['revision'])
        return painel_acoes.execute(binding, str(uuid.uuid4()))

    def attempts(self, task):
        return [e['data'] for e in self.store.catalog().values()
                if e['kind'] == 'Attempt' and e['data']['task_id'] == task]

    def event(self, task):
        return auto_dispatch.events(self.store).get(task)

    # ------------------------------------------------------------------ casos

    def test_approval_releases_and_dispatches_the_dependent(self):
        base = self.base_completed()
        dep = self.dependent(base, AUTO)
        self.assertEqual(self.store.get(dep)['state'], 'ready')
        self.assertEqual(self.call('dispatch_status', task_id=dep)['auto_dispatch']['enabled'], True)
        out = self.approve(base)
        self.assertEqual(out['delivery_decision'], 'approved')
        self.assertEqual([(a['task'], a['code']) for a in out['auto_dispatch']], [(dep[:8], 'dispatched')])
        self.settle(dep)
        [attempt] = self.attempts(dep)
        self.assertEqual(attempt['executor']['agent'], 'ollama')  # mesmos parametros do gestor (--mechanical)
        self.assertEqual(self.store.get(dep)['retry_budget']['used_attempts'], 1)
        event = self.event(dep)
        self.assertEqual(event['code'], 'dispatched')
        self.assertIn('despachada automaticamente apos sua aprovacao de %s' % base[:8], event['message'])
        status = self.call('dispatch_status', task_id=dep)
        self.assertEqual(status['auto_dispatch']['code'], 'dispatched')
        card = next(t for g in fabrica_status.snapshot(self.store, self.pid)['tasks'].values() for t in g
                    if t['id'] == dep[:8])
        self.assertEqual(card['auto']['code'], 'dispatched')
        self.assertEqual(painel_acoes.detail('app', dep[:8])['auto_dispatch']['code'], 'dispatched')

    def test_without_params_records_awaiting_gestor(self):
        base = self.base_completed()
        dep = self.dependent(base)
        out = self.approve(base)
        self.assertEqual([a['code'] for a in out['auto_dispatch']], ['awaiting_gestor'])
        self.assertEqual((self.store.get(dep)['state'], self.attempts(dep)), ('ready', []))
        status = self.call('dispatch_status', task_id=dep)
        self.assertEqual((status['status'], status['auto_dispatch']['enabled']), ('ready', False))
        self.assertIn('liberada, aguardando gestor', status['message'])
        self.assertIn('admit --task', status['next'])
        self.assertIn(dep, self.call('task_plan')['auto_dispatch'])

    def test_security_cannot_store_auto_dispatch(self):
        base = self.admitted()
        with self.assertRaises(ValueError):
            self.dependent(base, AUTO, role='security')

    def test_modo_jogo_does_not_dispatch_until_the_sweeper_after_it(self):
        base = self.base_completed()
        dep = self.dependent(base, AUTO)
        flag = self.state / 'orquestragem' / 'modo-jogo.json'
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(json.dumps({'ativo': True, 'desde': '2026-12-24T00:00:00Z', 'forcar': False}))
        out = self.approve(base)
        self.assertEqual([a['code'] for a in out['auto_dispatch']], ['modo_jogo'])
        self.assertEqual(auto_dispatch.sweep_all()['app'][0]['code'], 'modo_jogo')
        self.assertEqual((self.store.get(dep)['state'], self.attempts(dep)), ('ready', []))
        flag.unlink()  # fim do modo jogo: o varredor despacha
        self.assertEqual(auto_dispatch.sweep_all()['app'][0]['code'], 'dispatched')
        self.settle(dep)
        self.assertEqual(len(self.attempts(dep)), 1)
        self.assertIn('varredor', self.event(dep)['message'])

    def test_repeated_trigger_and_sweeper_never_duplicate(self):
        self.ollama.delay = 1.0
        base = self.base_completed()
        dep = self.dependent(base, AUTO)
        self.approve(base)
        # enquanto o primeiro roda: gatilho repetido, varredor e chamadas simultaneas
        threads = [threading.Thread(target=auto_dispatch.release, args=(self.root, self.pid),
                                    kwargs={'source': 'approval', 'trigger': base}) for _ in range(3)]
        threads += [threading.Thread(target=auto_dispatch.sweep_all) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.settle(dep)
        self.assertEqual(auto_dispatch.release(self.root, self.pid, source='approval', trigger=base), [])
        self.assertEqual(auto_dispatch.sweep_all(), {})
        self.assertEqual(len(self.attempts(dep)), 1)
        self.assertEqual(self.store.get(dep)['retry_budget']['used_attempts'], 1)

    def test_full_capacity_waits_then_sweeper_dispatches(self):
        base = self.base_completed()
        dep = self.dependent(base, AUTO)
        other = self.admitted()  # ocupa a unica vaga (max_parallel=1)
        out = self.approve(base)
        self.assertEqual([a['code'] for a in out['auto_dispatch']], ['capacity'])
        self.assertEqual((self.store.get(dep)['state'], self.attempts(dep)), ('ready', []))
        status = self.call('dispatch_status', task_id=dep)
        self.assertIn('aguardando vaga', status['message'])
        self.assertIn('so acompanhe', status['next'])
        for state in ('validating', 'ready', 'cancelled'):  # libera a vaga
            self.store.transition('Task', other, state, self.store.get(other)['revision'], reason='teste')
        self.assertEqual(auto_dispatch.sweep_all()['app'][0]['code'], 'dispatched')
        self.settle(dep)
        self.assertEqual(len(self.attempts(dep)), 1)

    # ------------------------------------------------------------------ dicas next do status
    def status(self, task):
        return self.call('dispatch_status', task_id=task)

    def assertAutomatic(self, status):
        self.assertNotIn('admit --task', status['next'])
        self.assertNotIn('dispatch --task', status['next'])

    def test_hint_waiting_on_gate_says_it_leaves_alone(self):
        base = self.admitted()
        dep = self.dependent(base, AUTO)
        status = self.status(dep)
        self.assertEqual(status['status'], 'waiting_dependency')
        self.assertIn('aguardando %s (falta: gate); sai sozinha' % base[:8], status['next'])
        self.assertEqual(status['waiting_on'], [{'task_id': base, 'missing': 'gate'}])
        self.assertAutomatic(status)

    def test_hint_waiting_on_owner_approval_says_it_leaves_alone(self):
        base = self.base_completed()
        dep = self.dependent(base, AUTO)
        status = self.status(dep)
        self.assertEqual(status['status'], 'waiting_dependency')
        self.assertIn('aguardando %s (falta: aprovacao do dono); sai sozinha' % base[:8], status['next'])
        self.assertAutomatic(status)

    def test_hint_waiting_without_params_tells_gestor_to_admit_after_release(self):
        base = self.base_completed()
        dep = self.dependent(base)
        status = self.status(dep)
        self.assertEqual(status['status'], 'waiting_dependency')
        self.assertIn('admit recusa ate liberar', status['next'])
        self.assertIn('admit --task %s' % dep, status['next'])

    def test_hint_cancelled_base_escalates_to_owner(self):
        base = self.admitted()
        dep = self.dependent(base, AUTO)
        for state in ('validating', 'ready', 'cancelled'):
            self.store.transition('Task', base, state, self.store.get(base)['revision'], reason='teste')
        status = self.status(dep)
        self.assertIn('falta: base cancelled', status['next'])
        self.assertIn('informe o dono', status['next'])
        self.assertAutomatic(status)

    def test_hint_released_and_ready_is_dispatched_by_the_sweeper(self):
        base = self.base_completed()
        dep = self.dependent(base, AUTO)
        self.admitted()  # ocupa a vaga: a aprovacao libera, mas o motor espera vaga
        self.assertEqual([a['code'] for a in self.approve(base)['auto_dispatch']], ['capacity'])
        status = self.status(dep)
        self.assertEqual(status['status'], 'ready')
        self.assertIn('sera despachada automaticamente (varredor a cada 180 s)', status['next'])
        self.assertAutomatic(status)
        with self.store.transaction() as db:  # liberada, varredor ainda nao passou: mesma dica
            db.execute('DELETE FROM auto_dispatch_events')
        status = self.status(dep)
        self.assertIn('sera despachada automaticamente (varredor a cada 180 s)', status['next'])
        self.assertAutomatic(status)

    def test_hint_released_without_params_is_admit_and_dispatch(self):
        base = self.base_completed()
        dep = self.dependent(base)
        self.approve(base)
        status = self.status(dep)
        self.assertIn('liberada, aguardando gestor', status['message'])
        self.assertIn('admit --task %s' % dep, status['next'])
        self.assertIn('depois dispatch', status['next'])

    def test_hint_waiting_retry_with_auto_dispatch_is_the_sweeper(self):
        base = self.base_completed()
        dep = self.dependent(base, AUTO)
        with self.store.transaction() as db:  # o motor pediu espera antes do open (nenhum Attempt)
            dispatcher._waits_table(db)
            db.execute('INSERT INTO dispatch_waits VALUES(?,?,?,?,?)',
                       (dep, 1, 'gpu ocupada', dispatcher._epoch() + 60, '2026-12-24T00:00:00Z'))
        status = self.status(dep)
        self.assertEqual(status['status'], 'waiting_retry')
        self.assertIn('o varredor tenta de novo sozinho', status['next'])
        self.assertAutomatic(status)

    def test_cli_create_records_dispatch_params_only_with_auto_dispatch(self):
        parse = fabrica.parser().parse_args
        base = ['create', '--requirement', 'x', '--criterion', 'c1|a|test']
        body = fabrica.build(parse(base + ['--auto-dispatch', '--mechanical', '--context', 'm.py']))
        self.assertEqual(body['auto_dispatch'], AUTO)
        self.assertNotIn('auto_dispatch', fabrica.build(parse(base)))
        with self.assertRaises(SystemExit):
            fabrica.build(parse(base + ['--mechanical']))


if __name__ == '__main__':
    unittest.main()
