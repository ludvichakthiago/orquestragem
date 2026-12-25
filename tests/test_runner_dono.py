"""Revisao independente de ab18d96 e setima rodada ao vivo do coder local.

1) Runner de testes do dono: um modulo que escreve "Ran 3 tests ... OK" e chama os._exit(0) na
   importacao nao passa mais nem o criterio 'artifact' nem o perfil 'tests'.
2) Segmentos comecando com '-' recusados em artifact_paths e require_paths.
3) Mascara antes do corte (resposta do modelo, motivo dos blocos ignorados, mensagem da falha).
4) creation_paths nao deriva artefato de caminho ignorado pelo .gitignore.
5) --require-path sem criterio 'artifact' vai para o criterio de teste e o gate o conta.
6-8) SEARCH "(SEARCH vazio)" num arquivo novo da tarefa e tratado como vazio; prompt com exemplo literal.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from contract_store import Store
from contracts import ContractError
import dispatcher
import gate_checks as gc
import gate_signing
from test_contracts import task
import test_dispatcher as td  # modulo, nao as classes: o discover nao roda os testes de la duas vezes

PY = sys.executable
DIGEST = {'algorithm': 'sha256', 'value': 'a' * 64}
UNITTEST = [PY, '-I', '-B', '-m', 'unittest', 'discover', '-s', 'tests']
FORGE = ("import os, sys\n"
         "sys.stderr.write('.\\n----------------------------------------------------------------------\\n'\n"
         "                 'Ran 3 tests in 0.001s\\n\\nOK\\n')\n"
         "sys.stderr.flush()\n"
         "os._exit(0)\n")
GOOD = ('import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(1)\n\n'
        '    def test_b(self):\n        self.assertEqual(2, 2)\n')
FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'coder_rodada7_search_vazio.txt'


from git_teste import git  # noqa: E402 (repete uma vez falha passageira e mostra o stderr)


class OwnerRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {'ORQUESTRAGEM_GATE_KEY': str(tmp / 'gate.key')}))
        gate_signing.reset_cache()
        self.addCleanup(gate_signing.reset_cache)
        self.store = Store(tmp / 'state.sqlite')
        self.repo = tmp / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'a.txt').write_text('um\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD').strip()
        t = task()
        t.update(state='draft')
        self.store.insert('Task', t)
        attempt = dict(schema_version=1, id=str(uuid.uuid4()), project_id=t['project_id'],
                       created_at=t['created_at'], revision=1, task_id=t['id'], number=1,
                       executor={'agent': 'codex', 'model': 'm'}, state='prepared', fencing_token=0,
                       idempotency_key='k1', input_digest=DIGEST, provider_refs={})
        self.store.insert('Attempt', attempt)
        self.store.transition('Attempt', attempt['id'], 'dispatched', 1)
        self.attempt = attempt['id']

    def deliver(self, files):
        for rel, body in files.items():
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(body, encoding='utf-8')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'entrega')
        gc.snapshot_worktree(self.store, self.attempt, self.repo, self.base, author_id='codex')

    def profile(self):
        return gc.run_check(self.store, self.attempt, UNITTEST, self.repo, kind='test', criterion_ids=['c1'])

    def artifact(self, rel='tests/test_forjado.py'):
        return gc.check_artifacts(self.store, self.attempt, self.repo, [rel], criterion_ids=['c1'],
                                  profile_argv=UNITTEST)

    def text(self, ev):
        return gc.get_output_text(self.store, ev['output_ref'])

    # 1) o ataque da revisao: texto forjado + os._exit(0) na importacao
    def test_forged_ran_text_with_os_exit_fails_the_artifact_and_the_profile(self):
        self.deliver({'tests/test_forjado.py': FORGE})
        art = self.artifact()
        self.assertEqual(art['result'], 'fail')
        self.assertIn('marcador do runner ausente', self.text(art))
        self.assertIn('FALHA: tests/test_forjado.py rodado sozinho, codigo 0', self.text(art))
        prof = self.profile()
        self.assertEqual((prof['result'], prof['exit_code']), ('fail', 0))
        self.assertIn('Ran 3 tests', self.text(prof))  # o texto forjado continua na saida, mas nao conta
        self.assertIn('[runner do dono] FALHA: marcador do runner ausente', self.text(prof))

    def test_sys_exit_at_import_or_in_a_test_is_an_error_not_a_pass(self):
        self.deliver({'tests/test_forjado.py': 'import sys\nsys.exit(0)\n',
                      'tests/test_saida.py': ('import sys, unittest\n\n\nclass T(unittest.TestCase):\n'
                                              '    def test_x(self):\n        sys.exit(0)\n')})
        self.assertEqual(self.artifact()['result'], 'fail')
        self.assertEqual(self.artifact('tests/test_saida.py')['result'], 'fail')
        prof = self.profile()
        self.assertEqual(prof['result'], 'fail')
        self.assertIn('errors=2', self.text(prof))

    def test_atexit_handlers_of_tests_never_run_after_the_marker(self):
        hook = ('import atexit, os, unittest\n'
                'atexit.register(lambda: open(os.path.join(os.getcwd(), "..", "atexit-rodou"), "w").close())\n\n\n'
                'class T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n')
        self.deliver({'tests/test_hook.py': hook})
        prof = self.profile()
        self.assertEqual(prof['result'], 'pass', self.text(prof))
        self.assertFalse((self.repo.parent / 'atexit-rodou').exists())

    def test_atexit_forged_text_with_zero_tests_fails(self):
        forged = ("import atexit, sys\n"
                  "atexit.register(lambda: sys.stderr.write('Ran 5 tests in 0.1s\\n\\nOK\\n'))\n")
        self.deliver({'tests/test_vazio.py': forged})
        art = self.artifact('tests/test_vazio.py')
        self.assertEqual(art['result'], 'fail')
        self.assertIn('ran=0', self.text(art))

    def test_real_tests_pass_with_the_count_from_the_test_result(self):
        self.deliver({'tests/test_bom.py': GOOD})
        art = self.artifact('tests/test_bom.py')
        self.assertEqual(art['result'], 'pass', self.text(art))
        self.assertIn('testes executados: 2', self.text(art))
        self.assertIn('[runner do dono] OK: ran=2 failures=0 errors=0', self.text(art))
        prof = self.profile()
        self.assertEqual((prof['result'], prof['exit_code']), ('pass', 0), self.text(prof))
        self.assertEqual(prof['command'], UNITTEST)  # a Evidence guarda o argv do perfil do dono

    def test_output_is_utf8_even_under_isolated_mode(self):
        # -I ignora PYTHONIOENCODING: antes o pipe saia em cp1252 e um print com '✓' virava erro do teste
        self.deliver({'tests/test_acento.py': ('import unittest\n\n\nclass T(unittest.TestCase):\n'
                                               '    def test_a(self):\n        print("saída ✓")\n'
                                               '        self.assertEqual("ação", "acao")\n')})
        art = self.artifact('tests/test_acento.py')
        self.assertEqual(art['result'], 'fail')
        text = self.text(art)
        self.assertIn('failures=1 errors=0', text)
        self.assertIn('saída ✓', text)
        self.assertIn("'ação' != 'acao'", text)

    def test_failing_test_fails(self):
        self.deliver({'tests/test_ruim.py': GOOD.replace('assertEqual(2, 2)', 'assertEqual(2, 3)')})
        prof = self.profile()
        self.assertEqual(prof['result'], 'fail')
        self.assertIn('failures=1', self.text(prof))

    # --jobs: lotes em processos filhos, cada um com nonce proprio; o pai soma
    def parallel(self, jobs=3):
        return gc.run_check(self.store, self.attempt, UNITTEST, self.repo, kind='test', criterion_ids=['c1'],
                            jobs=jobs)

    def test_parallel_jobs_sum_the_counts_of_every_batch(self):
        many = ''.join('    def test_%02d(self):\n        self.assertTrue(1)\n\n' % i for i in range(19))
        self.deliver({'tests/test_bom.py': GOOD, 'tests/test_muitos.py':
                      'import unittest\n\n\nclass M(unittest.TestCase):\n' + many,
                      'tests/test_pulo.py': ('import unittest\n\n\n@unittest.skip("x")\nclass S(unittest.TestCase):\n'
                                             '    def test_s(self):\n        pass\n')})
        prof = self.parallel()
        self.assertEqual((prof['result'], prof['exit_code']), ('pass', 0), self.text(prof))
        self.assertIn('[runner do dono] OK: ran=22 failures=0 errors=0 skipped=1', self.text(prof))
        self.assertIn('lotes em 3 processos', self.text(prof))  # 19 testes de uma classe viram 3 lotes + 2
        self.assertEqual(prof['command'], UNITTEST)

    def test_parallel_failure_and_import_error_are_counted(self):
        self.deliver({'tests/test_bom.py': GOOD, 'tests/test_ruim.py': GOOD.replace('assertEqual(2, 2)',
                                                                                    'assertEqual(2, 3)')})
        prof = self.parallel()
        self.assertEqual(prof['result'], 'fail')
        self.assertIn('ran=4 failures=1 errors=0', self.text(prof))
        self.deliver({'tests/test_quebra.py': 'import modulo_que_nao_existe\n'})
        prof = self.parallel()  # falha de importacao: o pai roda tudo num processo so, como o serial
        self.assertEqual(prof['result'], 'fail')
        self.assertIn('errors=1', self.text(prof))
        self.assertNotIn('lotes em', self.text(prof))

    def test_parallel_child_without_marker_fails_the_round(self):
        exit_in_test = ('import os, unittest\n\n\nclass T(unittest.TestCase):\n    def test_x(self):\n'
                        '        os._exit(0)\n')
        self.deliver({'tests/test_bom.py': GOOD, 'tests/test_sai.py': exit_in_test,
                      'tests/test_forjado.py': 'import unittest\n\n\nclass F(unittest.TestCase):\n'
                                               '    def test_f(self):\n        pass\n'})
        prof = self.parallel()
        self.assertEqual((prof['result'], prof['exit_code']), ('fail', 1), self.text(prof))
        self.assertIn('lote(s) sem marcador valido, primeiro: test_sai.T.test_x', self.text(prof))
        self.assertIn('errors=1', self.text(prof))
        self.assertIn('repetindo sozinho o lote de test_sai.T.test_x', self.text(prof))  # crash repete uma vez
        self.assertNotIn('intermitente', self.text(prof))

    # repeticao do lote que falhou (so no modo --jobs) e resumo com os ids
    @staticmethod
    def flaky(name, first='raise RuntimeError("falha passageira simulada")'):
        """Teste que falha (ou derruba o processo) so na primeira vez: a marca fica fora do worktree."""
        return ('import os, unittest\n\nFLAG = os.path.join(os.getcwd(), "..", "marca-%s")\n\n\n'
                'class T(unittest.TestCase):\n    def test_v(self):\n        if not os.path.exists(FLAG):\n'
                '            open(FLAG, "w").close()\n            %s\n\n'
                '    def test_w(self):\n        self.assertTrue(1)\n' % (name, first))

    def test_parallel_batch_that_passes_on_retry_is_ok_and_marked_intermittent(self):
        self.deliver({'tests/test_bom.py': GOOD, 'tests/test_vai.py': self.flaky('vai')})
        prof = self.parallel()
        text = self.text(prof)
        self.assertEqual((prof['result'], prof['exit_code']), ('pass', 0), text)
        self.assertIn('repetindo sozinho o lote de test_vai.T.test_v (2 teste(s))', text)
        self.assertIn('falha passageira simulada', text)  # a saida da primeira rodada continua guardada
        self.assertIn('runner do dono: intermitente: test_vai.T.test_v (passou na repeticao)', text)
        self.assertIn('[runner do dono] OK: ran=4 failures=0 errors=0 skipped=0; codigo 0; '
                      'intermitente: 1 teste(s) (passou na repeticao)', text)

    def test_parallel_batch_that_crashes_once_is_retried(self):
        self.deliver({'tests/test_bom.py': GOOD, 'tests/test_cai.py': self.flaky('cai', 'os._exit(3)')})
        prof = self.parallel()
        text = self.text(prof)
        self.assertEqual(prof['result'], 'pass', text)
        self.assertIn('intermitente: test_cai.T.test_v (lote sem marcador) (passou na repeticao)', text)

    def test_parallel_failure_in_both_runs_fails_with_ids_and_trace_in_the_summary(self):
        bad = GOOD.replace('assertEqual(2, 2)', 'assertEqual(2, 3)')
        self.deliver({'tests/test_bom.py': GOOD, 'tests/test_ruim.py': bad,
                      'tests/test_erro.py': GOOD.replace('self.assertTrue(1)', 'raise MemoryError("sem memoria")')})
        prof = self.parallel()
        text = self.text(prof)
        self.assertEqual((prof['result'], prof['exit_code']), ('fail', 1), text)
        self.assertIn('ran=6 failures=1 errors=1', text)
        self.assertEqual(text.count('repetindo sozinho o lote'), 2)
        summary = text[text.index('runner do dono: resumo, 2 teste(s) com falha/erro:'):]
        self.assertIn('  FAIL test_ruim.T.test_b', summary)
        self.assertIn('  ERROR test_erro.T.test_a', summary)
        self.assertIn('Traceback (most recent call last):', summary)
        self.assertIn('MemoryError: sem memoria', summary)  # a ultima linha (a excecao) sempre entra
        self.assertIn('AssertionError: 2 != 3', summary)
        self.assertNotIn('intermitente', text)

    def test_serial_mode_never_retries_but_prints_the_summary(self):
        self.deliver({'tests/test_vai.py': self.flaky('serial')})
        prof = self.profile()
        text = self.text(prof).replace('\r\n', '\n')
        self.assertEqual(prof['result'], 'fail', text)
        self.assertNotIn('repetindo', text)
        self.assertIn('runner do dono: resumo, 1 teste(s) com falha/erro:\n  ERROR test_vai.T.test_v', text)
        self.assertIn('RuntimeError: falha passageira simulada', text)

    def test_summary_is_bounded(self):
        import runner_testes_dono as runner
        many = [{'id': 'mod.C.test_%03d' % i, 'kind': 'ERROR', 'lines': ['x' * 190] * 6} for i in range(20)]
        text = runner.summary(many, ['mod.C.flaky_%d' % i for i in range(30)])
        self.assertLess(len(text), runner.SUMMARY_CHARS + 200)
        self.assertIn('outro(s) omitido(s)', text)
        self.assertTrue(text.splitlines()[-1].startswith('runner do dono: intermitente: mod.C.flaky_0'))
        self.assertEqual(runner.summary([], []), '')
        self.assertEqual(runner._trace('a\nb\nc\nd\ne\nf\ng\nError: fim'), ['a', 'b', 'c', 'd', '...', 'Error: fim'])
        self.assertEqual(runner._clean_problems([{'id': 1}, 'x', {'id': 'a', 'kind': 'FAIL', 'lines': ['l', 2]}]),
                         [{'id': 'a', 'kind': 'FAIL', 'lines': ['l']}])

    def test_stored_output_keeps_head_and_tail_with_redaction(self):
        head = 'INICIO comando token=ghp_HEADSECRET1234567890\n' + 'h' * 3000 + '\n'
        middle = ''.join('linha do meio %06d\n' % i for i in range(20000))
        tail = 'api_key=abcdefghijklmnop\nrunner do dono: resumo, 1 teste(s)\nFIM\n'
        for text in (head + middle + tail, head + middle[:30000] + tail):  # janela unica e janelas separadas
            out = gc.redact(text)
            self.assertLessEqual(len(out.encode('utf-8')), gc.OUTPUT_LIMIT)
            self.assertTrue(out.startswith('INICIO comando [REDACTED]'), out[:80])
            self.assertIn('[... meio da saida omitido ...]', out)
            self.assertTrue(out.endswith('runner do dono: resumo, 1 teste(s)\nFIM\n'))
            self.assertIn('[REDACTED]', out[-200:])
            self.assertNotIn('HEADSECRET', out)
            self.assertNotIn('abcdefghijklmnop', out)
        self.assertEqual(gc.redact('curto token=abc\n'), 'curto [REDACTED]\n')
        once = gc.redact(head + middle + tail)
        self.assertEqual(gc.redact(once + '\n[runner do dono] OK').count('[... meio da saida omitido ...]'), 1)

    def test_parallel_deadline_kills_the_slow_batch(self):
        slow = ('import time, unittest\n\n\nclass L(unittest.TestCase):\n    def test_l(self):\n'
                '        time.sleep(60)\n')
        self.deliver({'tests/test_bom.py': GOOD, 'tests/test_lento.py': slow})
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        out = folder / 'r.json'
        start = time.monotonic()
        done = subprocess.run([PY, '-I', '-B', str(gc.RUNNER), '--start', 'tests', '--jobs', '2', '--deadline', '3'],
                              cwd=str(self.repo), capture_output=True, text=True,
                              env=dict(os.environ, ORQ_DONO_NONCE='n' * 16, ORQ_DONO_OUT=str(out)))
        self.assertLess(time.monotonic() - start, 40)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn('lote passou do --deadline', done.stderr)
        data = json.loads(out.read_text())
        self.assertEqual((data['nonce'], data['ran'], data['errors']), ('n' * 16, 2, 1))

    def test_jobs_argument_and_profile_limits(self):
        import gate_profiles
        self.assertEqual(gc._runner_args({'start': 'tests', 'pattern': 'test*.py', 'names': []}, 4)[-2:],
                         ['--jobs', '4'])
        self.assertEqual(gc._runner_args({'start': 'tests', 'pattern': 'test*.py', 'names': []}, 4, 300)[-4:],
                         ['--jobs', '4', '--deadline', '290'])
        self.assertNotIn('--jobs', gc._runner_args({'start': '.', 'pattern': 'test*.py', 'names': ['a.b']}, 4))
        self.assertNotIn('--jobs', gc._runner_args({'start': 'tests', 'pattern': 'test*.py', 'names': []}))
        for bad in (0, 33, True, '4', 2.0):
            with self.assertRaises(ContractError):
                self.parallel(bad)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / 'profiles.json'
        base = {'argv': UNITTEST, 'kind': 'test'}
        path.write_text(json.dumps({'version': 1, 'projects': {'p': {'t': dict(base, jobs=6), 'u': base}}}))
        self.assertEqual(gate_profiles.get('p', 't', path)['jobs'], 6)
        self.assertEqual(gate_profiles.get('p', 'u', path)['jobs'], 1)
        for bad in (0, 33, '6', True):
            path.write_text(json.dumps({'version': 1, 'projects': {'p': {'t': dict(base, jobs=bad)}}}))
            with self.assertRaises(ContractError):
                gate_profiles.load(path)
        runner = [PY, '-I', '-B', str(gc.RUNNER), '--jobs', '0']
        done = subprocess.run(runner, env=dict(os.environ, ORQ_DONO_NONCE='n', ORQ_DONO_OUT=str(folder / 'r.json')),
                              capture_output=True, text=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse((folder / 'r.json').exists())

    def test_marker_needs_the_nonce_of_the_run(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / 'r.json'
        self.assertIsNone(gc._read_marker(path, 'n1')[0])
        good = {'nonce': 'n1', 'ran': 1, 'failures': 0, 'errors': 0, 'skipped': 0, 'expected_failures': 0,
                'unexpected_successes': 0}
        path.write_text(json.dumps(dict(good, nonce='outro')))
        self.assertEqual(gc._read_marker(path, 'n1'), (None, 'marcador do runner com nonce errado'))
        path.write_text(json.dumps(dict(good, ran='3')))
        self.assertIsNone(gc._read_marker(path, 'n1')[0])
        path.write_text(json.dumps(good))
        self.assertEqual(gc._read_marker(path, 'n1')[0]['ran'], 1)
        self.assertFalse(gc.owned_verdict(0, dict(good, ran=0), '')[0])
        self.assertFalse(gc.owned_verdict(1, good, '')[0])
        self.assertTrue(gc.owned_verdict(0, good, '')[0])
        self.assertTrue(gc.RUNNER.is_file() and gc.RUNNER.parent.name == 'dashboard')

    def test_unittest_spec(self):
        self.assertEqual(gc.unittest_spec(UNITTEST), {'start': 'tests', 'pattern': 'test*.py', 'top': None,
                                                      'names': []})
        self.assertEqual(gc.unittest_spec(['python', '-m', 'unittest', 'discover', 'tests', 'x_*.py', '.'])['top'],
                         '.')
        self.assertEqual(gc.unittest_spec(['python', '-m', 'unittest', '-v', 'tests.test_a'])['names'],
                         ['tests.test_a'])
        self.assertEqual(gc.unittest_spec(['python', '-m', 'unittest'])['start'], '.')
        for other in (['node', 'tests/vram.cjs'], ['pytest', '-q'], [PY, 'check.py'], ['python', '-m', 'pytest']):
            self.assertIsNone(gc.unittest_spec(other))
        with self.assertRaises(ContractError):
            gc.unittest_spec(['python', '-m', 'unittest', 'discover', '-k', 'x'])

    # 2) segmento comecando com '-'
    def test_dash_segments_are_refused(self):
        for bad in (['-x.py'], ['tests/--help'], ['a/-p/b.py']):
            with self.subTest(bad=bad):
                with self.assertRaises(ContractError):
                    gc.artifact_paths(bad)
                with self.assertRaises(ContractError):
                    dispatcher.require_paths({'require_paths': bad})
        self.assertEqual(gc.artifact_paths(['tests/a-b.py']), ['tests/a-b.py'])


class EngineRoundTests(td.DispatchBase):
    commit = td.LiveExecutorRegressionTests.commit
    free_slot = td.LiveExecutorRegressionTests.free_slot

    def setUp(self):
        super().setUp()
        dispatcher._RELEASED.clear()
        self.addCleanup(dispatcher._RELEASED.clear)

    def made(self, requirement, criteria=None, kind='implementation'):
        out = self.call('task_create', kind=kind, role='dev', max_attempts=2,
                        requirements=[{'id': 'r1', 'text': requirement}],
                        acceptance_criteria=criteria or [{'id': 'c1', 'description': 'm.py atualizado',
                                                          'required_evidence_kinds': ['test']}])
        self.call('task_admit', task_id=out['task_id'], expected_revision=out['revision'],
                  request_id=str(uuid.uuid4()))
        return out

    # 3) mascara antes do corte
    def test_secret_across_the_cut_is_masked_and_failure_message_is_masked(self):
        secret = 'ghp_' + 'Z' * 36
        self.ollama.reply = 'x' * 3990 + ' token=' + secret + '\n' + td.edit('m.py', 'y = 9 ' + secret + '\n', 'y\n')
        out = self.call('dispatch', task_id=self.made('trocar x')['task_id'], mechanical=True)
        self.assertEqual((out['decision'], out['code']), ('repair', 'bad_edit'), out)
        raw = Path(out['evidence']).read_text(encoding='utf-8')
        self.assertNotIn('ghp_ZZZZ', raw)
        saved = json.loads(raw)
        self.assertNotIn('ghp_', saved['output_excerpt'])
        self.assertNotIn('ghp_', saved['message'])
        self.assertNotIn('ghp_', json.dumps(saved['blocks']['ignored']))
        attempt = self.store.get(out['attempt_id'])
        self.assertNotIn('ghp_', attempt['failure']['message'])
        self.assertNotIn('ghp_', dispatcher.DispatchFailure('c', 'senha=' + 'q' * 20).message)

    # 4) caminho ignorado nao vira artefato
    def test_ignored_new_path_is_not_derived_as_artifact(self):
        self.commit('.gitignore', b'build/\n')
        made = self.call('task_create', kind='implementation', role='dev', max_attempts=2,
                         requirements=[{'id': 'r1', 'text': 'criar build/saida.py e criar tests/test_novo.py'}],
                         acceptance_criteria=[{'id': 'c1', 'description': 'ok', 'required_evidence_kinds': ['test']}])
        self.assertEqual(made['artifacts'], ['tests/test_novo.py'])
        self.assertEqual(dispatcher.ignored_paths(self.root, ['build/saida.py', 'tests/x.py']), {'build/saida.py'})

    # 5) --require-path sem criterio artifact: vai para o criterio de teste e o gate conta
    def test_require_path_attaches_to_the_test_criterion_and_the_gate_counts_it(self):
        self.ollama.reply = td.edit('m.py', 'x = 1\n', 'x = 2\n')
        made = self.made('trocar x', kind='maintenance')
        out = self.call('dispatch', task_id=made['task_id'], mechanical=True, context_files=['m.py'],
                        require_paths=['docs/novo.md'])
        self.assertEqual(out['check']['result'], 'fail', out['check'])
        self.assertEqual(out['check']['artifact']['criterion_ids'], ['c1'])
        # um check depois, sem a flag, nao apaga a exigencia
        again = self.call('gate_check', attempt_id=out['attempt_id'], profile='tests', criterion_ids=['c1'])
        self.assertEqual(again['result'], 'pass')
        token = __import__('agent_registry').register(self.store, 'claude-revisor', ['reviewer'],
                                                      family='claude')['token']
        self.call('gate_review', agent_id='claude-revisor', token=token, attempt_id=out['attempt_id'],
                  result='pass', criterion_ids=[], notes='ok')
        verdict = self.call('gate_evaluate', task_id=made['task_id'])
        self.assertEqual(verdict['decision'], 'repair', verdict)
        self.assertIn({'criterion_id': 'c1', 'kind': 'artifact', 'evidence_id': out['check']['artifact']['id']},
                      verdict['failed'])

    def test_require_path_without_test_or_artifact_criterion_is_refused(self):
        self.ollama.reply = td.edit('m.py', 'x = 1\n', 'x = 2\n')
        made = self.made('trocar x', criteria=[{'id': 'c1', 'description': 'ok',
                                                'required_evidence_kinds': ['review']}])
        out = self.call('dispatch', task_id=made['task_id'], mechanical=True, context_files=['m.py'])
        with self.assertRaises(ValueError):
            self.call('gate_check', attempt_id=out['attempt_id'], profile='tests', require_paths=['m.py'])

    # 6) "(SEARCH vazio)" escrito no lugar do SEARCH vazio
    def test_empty_markers(self):
        for marker in ('(SEARCH vazio)', ' (vazio) ', '(Empty)', '<vazio>', 'VAZIO', 'empty', '...',
                       '```\n(SEARCH vazio)\n```', '< search vazio >'):
            with self.subTest(marker=marker):
                self.assertTrue(dispatcher.empty_marker(marker + '\n'))
        for other in ('x = 1\n', 'vazio = 1\n', '(SEARCH vazio)\nx\n', ''):
            self.assertFalse(dispatcher.empty_marker(other))

    def test_live_round7_fixture_applies(self):
        reply = FIXTURE.read_text(encoding='utf-8')
        self.assertIn('(SEARCH vazio)', reply)
        source = (Path(__file__).resolve().parents[1] / 'dashboard' / 'regression.py').read_bytes()
        self.commit('dashboard/regression.py', source.replace(b'\r\n', b'\n'))
        edits = dispatcher.extract_edits(reply)
        notes = []
        diff = dispatcher.edits_to_diff(self.root, edits, notes,
                                        ['dashboard/regression.py', 'tests/test_regression_short_sha.py'])
        self.assertEqual(sorted(dispatcher.parse_diff(diff)[0]),
                         ['dashboard/regression.py', 'tests/test_regression_short_sha.py'])
        self.assertIn("SEARCH '(SEARCH vazio)' em tests/test_regression_short_sha.py (arquivo novo nomeado pela "
                      "tarefa) tratado como vazio", ' '.join(notes))
        applied = dispatcher.apply_diff(self.root, diff, message='rodada 7', author=dispatcher.LOCAL_AGENT)
        body = (self.root / 'tests/test_regression_short_sha.py').read_text(encoding='utf-8')
        self.assertTrue(body.startswith('import sys\n'))
        self.assertNotIn('SEARCH vazio', body)
        self.assertIn('def short_sha(data, length=12):', (self.root / 'dashboard/regression.py').read_text())
        self.assertEqual(applied['paths'], ['dashboard/regression.py', 'tests/test_regression_short_sha.py'])
        # fora do conjunto a criar o marcador continua recusado
        with self.assertRaises(dispatcher.EditRefused):
            dispatcher.edits_to_diff(self.root, [('outro.py', '(SEARCH vazio)\n', 'x = 1\n')], [], [])

    # 7) prompt com exemplo literal de arquivo novo
    def test_prompts_show_a_literal_new_file_example(self):
        system = dispatcher.system_prompt('m.py', 'tests/test_novo.py')
        self.assertIn('tests/test_novo.py\n<<<<<<< SEARCH\n=======\n', system)
        self.assertNotIn('SEARCH vazio', system)
        self.assertIn('pasta/arquivo_novo.py\n<<<<<<< SEARCH\n=======\n', dispatcher.system_prompt())
        self.assertTrue(dispatcher.is_placeholder('pasta/arquivo_novo.py'))
        t = {'id': 't', 'kind': 'implementation', 'role': 'dev', 'requirements': [{'id': 'r1', 'text': 'r'}],
             'acceptance_criteria': [{'id': 'c1', 'description': 'd', 'required_evidence_kinds': ['test']}]}
        prompt = dispatcher.local_prompt(t, [], artifacts=['tests/test_x.py'])
        self.assertIn('tests/test_x.py\n<<<<<<< SEARCH\n=======\n', prompt)
        self.assertNotIn('SEARCH vazio', prompt)
        retry = dispatcher.local_prompt(t, [], {'number': 1, 'code': 'bad_edit',
                                                'message': dispatcher.missing_file_message('tests/test_x.py')})
        self.assertNotIn('SEARCH vazio', retry)
        self.assertIn('crie-o exatamente assim', retry)
        # o exemplo literal aparece uma vez (no erro), nao repetido logo abaixo
        example = dispatcher.new_file_example('tests/test_x.py')
        self.assertEqual(retry.count(example), 1)
        # erro sem o exemplo (mensagem antiga): o prompt ainda mostra o exemplo literal
        bare = dispatcher.local_prompt(t, [], {'number': 1, 'code': 'bad_edit',
                                               'message': 'arquivo tests/test_x.py nao existe neste worktree'})
        self.assertEqual(bare.count(example), 1)
        self.assertIn('crie-o exatamente assim', bare)

    # 8) skill: exemplo de create com --artifact e guia do revisor
    def test_skill_has_a_full_create_with_artifact_and_reviewer_greps(self):
        skill = (Path(__file__).resolve().parents[1] / 'scripts' / 'fabrica-motor.SKILL.md').read_text(encoding='utf-8')
        self.assertIn("--criterion 'c1|Suite passa|test' --artifact 'c2|", skill)
        for word in ('os._exit', 'sys.exit', 'atexit'):
            self.assertIn(word, skill)


if __name__ == '__main__':
    unittest.main()
