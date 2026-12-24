"""Trava de check por Attempt e semaforo global de suites (rodada 9: ate 4 suites concorrentes, 3 em timeout).

Um segundo `check` do mesmo Attempt devolve 'em andamento desde X' sem rodar outra suite; no maximo uma
suite roda por vez no painel. O check avulso recusa na hora; o do proprio dispatch (queue) espera a vaga.
"""
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
from test_dispatcher import DispatchBase, git, panel, budget  # noqa: E402


class CheckLockTests(DispatchBase):
    def delivered(self):
        """Attempt externo com entrega commitada, reportada e com snapshot: pronto para o check."""
        budget.allow_subscription(self.store, 'claude')
        task = self.admitted('ux')
        out = self.call('dispatch', task_id=task)
        (Path(out['worktree']) / 'm.py').write_text('x = 2\n')
        git(out['worktree'], 'commit', '-qam', 'entrega')
        self.call('attempt_report', attempt_id=out['attempt_id'])
        self.call('gate_snapshot', attempt_id=out['attempt_id'])
        return out['attempt_id']

    def blocking_profile(self):
        """run_profile que so termina quando o teste solta; conta quantas suites comecaram."""
        started, release, real = [], threading.Event(), panel.gate_profiles.run_profile

        def slow(*args, **kwargs):
            started.append(time.monotonic())
            release.wait(20)
            return real(*args, **kwargs)
        self.enterContext(patch.object(panel.gate_profiles, 'run_profile', side_effect=slow))
        self.addCleanup(release.set)
        return started, release

    def background_check(self, attempt, **extra):
        box = {}
        thread = threading.Thread(target=lambda: box.update(out=self.call(
            'gate_check', attempt_id=attempt, profile='tests', criterion_ids=['c1'], **extra)))
        thread.start()
        self.addCleanup(thread.join, 30)
        return thread, box

    def until(self, predicate, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(0.02)
        self.fail('condicao nao alcancada')

    def test_second_check_of_the_same_attempt_does_not_start_another_suite(self):
        attempt = self.delivered()
        started, release = self.blocking_profile()
        thread, box = self.background_check(attempt)
        self.until(lambda: started)
        again = self.call('gate_check', attempt_id=attempt, profile='tests', criterion_ids=['c1'])
        self.assertEqual((again['decision'], again['suite_started'], again['state']),
                         ('check_in_progress', False, 'running'))
        self.assertRegex(again['message'], r'^check do attempt 1 ja em andamento desde \S+Z \(perfil tests')
        self.assertIn('Nao relance check nem unittest', again['message'])
        self.assertIn('status --task', again['message'])
        release.set()
        thread.join(30)
        self.assertEqual(box['out']['result'], 'pass')
        self.assertEqual(len(started), 1)  # uma suite so
        self.assertEqual(panel.checks_running(), {})
        # terminado, um novo check do mesmo Attempt volta a rodar (a trava nao vaza)
        self.assertEqual(self.call('gate_check', attempt_id=attempt, profile='tests',
                                   criterion_ids=['c1'])['result'], 'pass')
        self.assertEqual(len(started), 2)

    def test_global_semaphore_allows_one_suite_and_refuses_the_ad_hoc_check(self):
        attempt = self.delivered()
        started, _ = self.blocking_profile()
        other = {'id': '00000000-0000-4000-8000-000000000001', 'number': 3,
                 'task_id': 'abcdef12-0000-4000-8000-000000000000'}
        self.assertIsNone(panel.check_claim(other, 'tests', False))  # outra suite ocupa a vaga
        try:
            busy = self.call('gate_check', attempt_id=attempt, profile='tests', criterion_ids=['c1'])
            self.assertEqual((busy['decision'], busy['suite_started']), ('check_busy', False))
            self.assertIn('attempt 3 da tarefa abcdef12', busy['message'])
            self.assertIn('no maximo 1 suite por vez', busy['message'])
            self.assertEqual(busy['running']['attempt_id'], other['id'])
            self.assertEqual(started, [])
            self.assertNotIn(attempt, panel.checks_running())  # a recusa nao deixa trava
        finally:
            panel.check_release(other['id'])
        self.assertEqual(panel.checks_running(), {})

    def test_queued_check_waits_for_the_slot_then_runs(self):
        attempt = self.delivered()
        other = {'id': '00000000-0000-4000-8000-000000000002', 'number': 1,
                 'task_id': 'fedcba98-0000-4000-8000-000000000000'}
        self.assertIsNone(panel.check_claim(other, 'tests', False))
        thread, box = self.background_check(attempt, queue=True)
        self.until(lambda: panel.checks_running().get(attempt, {}).get('state') == 'waiting_slot')
        self.assertTrue(thread.is_alive())
        panel.check_release(other['id'])
        thread.join(30)
        self.assertEqual(box['out']['result'], 'pass')
        self.assertEqual(panel.checks_running(), {})

    def test_queued_wait_is_bounded(self):
        attempt = self.delivered()
        other = {'id': '00000000-0000-4000-8000-000000000003', 'number': 1,
                 'task_id': 'fedcba98-0000-4000-8000-000000000000'}
        self.assertIsNone(panel.check_claim(other, 'tests', False))
        try:
            with patch.object(panel, 'CHECK_QUEUE_WAIT', 0.2):
                out = self.call('gate_check', attempt_id=attempt, profile='tests', criterion_ids=['c1'], queue=True)
            self.assertEqual(out['decision'], 'check_busy')
        finally:
            panel.check_release(other['id'])

    def test_failed_suite_releases_lock_and_slot(self):
        attempt = self.delivered()
        with patch.object(panel.gate_profiles, 'run_profile', side_effect=RuntimeError('perfil quebrou')):
            with self.assertRaises(RuntimeError):
                self.call('gate_check', attempt_id=attempt, profile='tests', criterion_ids=['c1'])
        self.assertEqual(panel.checks_running(), {})
        self.assertEqual(self.call('gate_check', attempt_id=attempt, profile='tests',
                                   criterion_ids=['c1'])['result'], 'pass')
