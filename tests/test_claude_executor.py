"""Executor claude headless (dispatch --executor claude) com um claude FALSO (script stub).

Nenhum teste chama o claude real: dispatcher.CLAUDE_BIN aponta para um script Python que le o brief do
stdin e simula o comportamento pedido em FAKE_CLAUDE_MODE.
"""
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_registry
import budget
import dispatcher
import fabrica
from contracts import ContractError
from test_dispatcher import DispatchBase, git

STUB = r'''
import json, os, sys, time
from pathlib import Path
brief = sys.stdin.buffer.read().decode('utf-8')
log = Path(os.environ['FAKE_CLAUDE_LOG'])
log.write_text(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'brief': brief,
                           'api_key': 'ANTHROPIC_API_KEY' in os.environ}), encoding='utf-8')
mode = os.environ.get('FAKE_CLAUDE_MODE', 'edit')
if mode == 'sleep':
    time.sleep(60)
elif mode == 'edit':
    Path('m.py').write_text('x = 2\n')
elif mode == 'outside':
    Path('m.py').write_text('x = 2\n')
    Path('check.py').write_text('pass\n')
elif mode == 'utf8':  # bytes crus UTF-8 com acentos e um byte invalido, como o CLI no Windows
    Path('m.py').write_text('x = 2\n')
    sys.stderr.buffer.write('aviso: atenção \xff\n'.encode('utf-8').replace(b'\xc3\xbf', b'\xff'))
    line = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'num_turns': 1,
                       'result': 'Alteração concluída: função ok — byte X fim'}, ensure_ascii=False)
    sys.stdout.buffer.write(line.encode('utf-8').replace(b'X', b'\xff') + b'\n')
    sys.exit(0)
elif mode == 'fail':
    print(json.dumps({'type': 'result', 'subtype': 'error_max_turns', 'is_error': True}))
    sys.exit(1)
print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'num_turns': 2,
                  'result': 'feito'}))
'''


class ClaudeExecutorTests(DispatchBase):
    def setUp(self):
        super().setUp()
        folder = self.state.parent / 'stub'
        folder.mkdir()
        stub = folder / 'claude_stub.py'
        stub.write_text(STUB, encoding='utf-8')
        self.log = folder / 'log.json'
        self.enterContext(patch.object(dispatcher, 'CLAUDE_BIN', [sys.executable, '-I', '-B', str(stub)]))
        self.enterContext(patch.dict(os.environ, {'FAKE_CLAUDE_LOG': str(self.log), 'FAKE_CLAUDE_MODE': 'edit',
                                                  'ANTHROPIC_API_KEY': 'nao-deve-vazar'}))
        budget.allow_subscription(self.store, 'claude')

    def run_claude(self, mode='edit', **extra):
        os.environ['FAKE_CLAUDE_MODE'] = mode
        task = self.admitted('dev')
        out = self.call('dispatch', task_id=task, executor='claude', context_files=['m.py'], **extra)
        return task, out

    def seen(self):
        return json.loads(self.log.read_text(encoding='utf-8'))

    def test_success_engine_commits_reports_checks_and_another_agent_reviews(self):
        task, out = self.run_claude('edit')
        self.assertEqual((out['decision'], out['adapter'], out['agent']), ('reported', 'claude', 'claude'))
        self.assertEqual((out['paths'], out['check']['result']), (['m.py'], 'pass'))
        attempt = self.attempt(out)
        self.assertEqual((attempt['state'], attempt['provider_refs']['executor']), ('reported', 'claude_cli'))
        self.assertEqual(self.outbox(attempt['id']), [('claude_cli', 'confirmed')])
        worktree = Path(out['worktree'])
        self.assertIn('(claude ', git(worktree, 'log', '-1', '--format=%s'))  # commit do motor
        self.assertEqual(git(worktree, 'status', '--porcelain'), '')
        self.assertEqual((self.root / 'm.py').read_text(), 'x = 1\n')  # checkout principal intacto
        seen = self.seen()
        self.assertEqual(Path(seen['cwd']).resolve(), worktree)
        self.assertFalse(seen['api_key'])  # credencial de API paga nunca vai para o filho
        argv = seen['argv']
        for flag in ('-p', '--restricted', '--no-session-persistence', '--strict-mcp-config'):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index('--permission-mode') + 1], 'dontAsk')
        self.assertNotIn('Bash', argv[argv.index('--tools') + 1])
        self.assertIn('Bash', argv[argv.index('--disallowedTools') + 1])
        self.assertIn('--max-turns', argv)
        self.assertIn('m.py', seen['brief'])
        self.assertIn('NAO rode git', seen['brief'])
        self.assertNotIn('nao-deve-vazar', json.dumps(out))
        # o mesmo agente nunca revisa; outro agente registrado da familia claude revisa e o gate fecha
        self.assertEqual(out['reviewer']['decision'], 'wait')
        same = agent_registry.register(self.store, 'claude', ['reviewer'], family='claude')['token']
        with self.assertRaises(ContractError):
            self.call('gate_review', agent_id='claude', token=same, attempt_id=attempt['id'], result='pass',
                      criterion_ids=['c1'], notes='eu mesmo')
        other = agent_registry.register(self.store, 'claude-revisor', ['reviewer'], family='claude')['token']
        self.call('gate_review', agent_id='claude-revisor', token=other, attempt_id=attempt['id'],
                  result='pass', criterion_ids=['c1'], notes='conferido')
        self.assertEqual(self.call('gate_apply', task_id=task)['task_state'], 'completed')

    def test_utf8_output_reaches_the_evidence_with_accents_and_invalid_byte_replaced(self):
        task, out = self.run_claude('utf8')
        self.assertEqual(out['decision'], 'reported')
        expected = 'Alteração concluída: função ok — byte \ufffd fim'
        self.assertEqual(out['claude']['result_excerpt'], expected)
        saved = json.loads(Path(out['evidence']).read_text(encoding='utf-8'))
        self.assertEqual(saved['result']['result_excerpt'], expected)
        self.assertEqual(saved['stderr_excerpt'], 'aviso: atenção \ufffd')
        self.assertIn('m.py', self.seen()['brief'])  # o stub decodifica o brief em UTF-8 estrito

    def test_brief_goes_to_stdin_as_utf8(self):
        code, out, err = dispatcher.run_claude(
            [sys.executable, '-I', '-B', '-c', 'import sys; b = sys.stdin.buffer.read(); '
             'sys.stdout.buffer.write(b); sys.stderr.buffer.write(b"\\xe9")'], 'ação ✓', self.root, 30)
        self.assertEqual((code, out, err), (0, 'ação ✓', '\ufffd'))

    def test_timeout_kills_escalates_and_marks_the_effect_failed(self):
        with patch.object(dispatcher, 'CLAUDE_TIMEOUT', 1):
            task, out = self.run_claude('sleep')
        self.assertEqual((out['decision'], out['code'], out['task_state']), ('escalate', 'claude_timeout', 'blocked'))
        self.assertEqual(self.outbox(out['attempt_id']), [('claude_cli', 'failed')])
        self.assertEqual(self.attempt(out)['state'], 'failed')
        self.assertEqual(git(out['worktree'], 'status', '--porcelain'), '')

    def test_no_changes_is_a_repair_without_commit(self):
        task, out = self.run_claude('none')
        self.assertEqual((out['decision'], out['code'], out['task_state']), ('repair', 'no_changes', 'ready'))
        self.assertTrue(self.attempt(out)['failure']['retryable'])
        self.assertEqual(git(out['worktree'], 'rev-list', '--count', 'HEAD'), '1\n')

    def test_edit_outside_the_approved_set_is_refused_and_escalated(self):
        task, out = self.run_claude('outside')
        self.assertEqual((out['decision'], out['code'], out['task_state']),
                         ('escalate', 'outside_approved', 'blocked'))
        self.assertIn('check.py', out['message'])
        worktree = Path(out['worktree'])
        self.assertEqual(git(worktree, 'status', '--porcelain'), '')  # nada aplicado, arvore descartada
        self.assertEqual((worktree / 'm.py').read_text(), 'x = 1\n')
        self.assertFalse(self.attempt(out)['failure']['retryable'])

    def test_claude_error_exit_is_a_repair(self):
        task, out = self.run_claude('fail')
        self.assertEqual((out['decision'], out['code']), ('repair', 'claude_error'))
        self.assertIn('error_max_turns', out['message'])

    def test_missing_cli_is_refused_before_open_without_spending(self):
        with patch.object(dispatcher, 'CLAUDE_BIN', None), \
                patch.dict(os.environ, {'ORQUESTRAGEM_CLAUDE_BIN': str(self.state.parent / 'nao-existe.exe')}):
            task, out = self.run_claude('edit')
        self.assertEqual((out['decision'], out['code'], out['attempt_spent']), ('refused', 'claude_cli_missing', False))
        self.assertEqual(self.store.get(task)['retry_budget']['used_attempts'], 0)
        self.assertFalse(self.log.exists())

    def test_cli_vanishing_after_open_fails_closed(self):
        with patch.object(dispatcher, 'CLAUDE_BIN', [str(self.state.parent / 'sumiu.exe')]):
            task, out = self.run_claude('edit')
        self.assertEqual((out['decision'], out['code']), ('escalate', 'claude_cli_missing'))
        self.assertEqual(self.outbox(out['attempt_id']), [('claude_cli', 'failed')])

    def test_guards_before_open(self):
        made = self.call('task_create', kind='implementation', role='dev', max_attempts=2,
                         requirements=[{'id': 'r1', 'text': 'melhorar a mensagem'}],
                         acceptance_criteria=[{'id': 'c1', 'description': 'ok', 'required_evidence_kinds': ['test']}])
        task = made['task_id']
        self.call('task_admit', task_id=task, expected_revision=made['revision'], request_id=str(uuid.uuid4()))
        with self.assertRaises(ValueError):  # mechanical vai para o local, nunca para o claude
            self.call('dispatch', task_id=task, executor='claude', mechanical=True)
        with self.assertRaises(ValueError):
            self.call('dispatch', task_id=task, executor='outro')
        out = self.call('dispatch', task_id=task, executor='claude')  # nenhum arquivo aprovado
        self.assertEqual((out['decision'], out['code'], out['attempt_spent']), ('refused', 'no_approved_paths', False))
        self.assertEqual(self.store.get(task)['retry_budget']['used_attempts'], 0)
        self.assertFalse(self.log.exists())

    def test_cli_passes_the_executor(self):
        with patch.object(fabrica, 'call', return_value={'decision': 'wait'}) as call, redirect_stdout(io.StringIO()):
            fabrica.main(['dispatch', '--task', 't1', '--executor', 'claude', '--context', 'm.py'])
            fabrica.main(['dispatch', '--task', 't1'])
        self.assertEqual(call.call_args_list[0].args[0]['executor'], 'claude')
        self.assertNotIn('executor', call.call_args_list[1].args[0])


if __name__ == '__main__':
    unittest.main()
