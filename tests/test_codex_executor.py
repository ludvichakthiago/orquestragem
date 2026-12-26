"""Executor codex headless (dispatch --executor codex) com um codex FALSO (script stub).

Nenhum teste chama o codex real (gastaria a cota do dono): dispatcher.CODEX_BIN aponta para um script
Python que le o brief do stdin, grava argv/cwd/ambiente e simula o comportamento de FAKE_CODEX_MODE.
"""
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_registry
import budget
import dispatcher
import fabrica
import roles
import router
from contracts import ContractError
from test_dispatcher import DispatchBase, git

STUB = r'''
import json, os, subprocess, sys, time
from pathlib import Path
brief = sys.stdin.buffer.read().decode('utf-8')
argv = sys.argv[1:]
log = Path(os.environ['FAKE_CODEX_LOG'])
log.write_text(json.dumps({'argv': argv, 'cwd': os.getcwd(), 'brief': brief,
                           'api_key': 'OPENAI_API_KEY' in os.environ}), encoding='utf-8')
mode = os.environ.get('FAKE_CODEX_MODE', 'edit')
last = Path(argv[argv.index('--output-last-message') + 1])
print(json.dumps({'type': 'thread.started', 'thread_id': 't'}))
if mode == 'sleep':
    time.sleep(60)
elif mode == 'edit':
    Path('m.py').write_text('x = 2\n')
elif mode == 'commit':  # o codex tenta commitar sozinho: o motor recusa
    Path('m.py').write_text('x = 2\n')
    subprocess.run(['git', '-c', 'user.name=x', '-c', 'user.email=x@x', 'commit', '-qam', 'proprio'], check=True)
elif mode == 'fail':
    print(json.dumps({'type': 'turn.failed', 'error': {'message': 'usage limit reached'}}))
    sys.exit(1)
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 3}}))
last.write_text('feito: x = 2', encoding='utf-8')
'''


class CodexExecutorTests(DispatchBase):
    def setUp(self):
        super().setUp()
        folder = self.state.parent / 'stub'
        folder.mkdir()
        stub = folder / 'codex_stub.py'
        stub.write_text(STUB, encoding='utf-8')
        self.log = folder / 'log.json'
        self.binary = [sys.executable, '-I', '-B', str(stub)]
        self.enterContext(patch.object(dispatcher, 'CODEX_BIN', self.binary))
        self.enterContext(patch.dict(os.environ, {'FAKE_CODEX_LOG': str(self.log), 'FAKE_CODEX_MODE': 'edit',
                                                  'OPENAI_API_KEY': 'nao-deve-vazar'}))
        budget.allow_subscription(self.store, 'codex')

    def run_codex(self, mode='edit', role='dev', **extra):
        os.environ['FAKE_CODEX_MODE'] = mode
        task = self.admitted(role)
        out = self.call('dispatch', task_id=task, executor='codex', context_files=['m.py'], **extra)
        return task, out

    def seen(self):
        return json.loads(self.log.read_text(encoding='utf-8'))

    def test_exact_safety_argv(self):
        worktree, last = Path('W'), Path('L.txt')
        argv = dispatcher.codex_argv(['codex'], 'codex', worktree, last)
        self.assertEqual(argv, [
            'codex', 'exec', '--ephemeral', '--ignore-user-config', '--ignore-rules', '--no-subagents',
            '--sandbox', 'workspace-write', '--cd', str(worktree),
            '-c', 'windows.sandbox=elevated',
            '-c', 'approval_policy=never',
            '-c', 'sandbox_workspace_write.network_access=false',
            '-c', 'web_search=disabled',
            '-c', 'shell_environment_policy.inherit=core',
            '--disable', 'apps', '--disable', 'plugins', '--disable', 'remote_plugin',
            '--disable', 'browser_use', '--disable', 'browser_use_external', '--disable', 'in_app_browser',
            '--disable', 'computer_use', '--disable', 'image_generation', '--disable', 'hooks',
            '--disable', 'memories', '--disable', 'skill_mcp_dependency_install',
            '--color', 'never', '--json', '--output-last-message', str(last), '-'])
        for unsafe in ('danger-full-access', '--dangerously-bypass-approvals-and-sandbox', '--search',
                       '--approve-for-me', '--trust', '--add-dir', '--dangerously-bypass-hook-trust',
                       '--skip-git-repo-check', '--worktree', '--cloud', '--subagents'):
            self.assertNotIn(unsafe, argv)
        self.assertEqual(dispatcher.codex_argv(['codex'], 'gpt-5-codex', worktree, last)[-3:],
                         ['--model', 'gpt-5-codex', '-'])

    def test_success_engine_commits_reports_checks_and_another_agent_reviews(self):
        task, out = self.run_codex('edit')
        self.assertEqual((out['decision'], out['adapter'], out['agent']), ('reported', 'codex', 'codex'))
        self.assertEqual((out['paths'], out['check']['result']), (['m.py'], 'pass'))
        self.assertEqual(out['codex']['result_excerpt'], 'feito: x = 2')
        self.assertEqual(out['codex']['usage'], {'input_tokens': 10, 'output_tokens': 3})
        attempt = self.attempt(out)
        self.assertEqual((attempt['state'], attempt['provider_refs']['executor']), ('reported', 'codex_cli'))
        self.assertEqual(self.outbox(attempt['id']), [('codex_cli', 'confirmed')])
        worktree = Path(out['worktree'])
        # o commit e do motor (mensagem do motor), um so sobre a base; o stub nunca roda git neste modo
        subject = git(worktree, 'log', '-1', '--format=%s')
        self.assertTrue(subject.startswith('fabrica: tarefa '), subject)
        self.assertIn('(codex codex)', subject)
        self.assertEqual(git(worktree, 'rev-list', '--count', 'HEAD'), '2\n')
        self.assertEqual(git(worktree, 'status', '--porcelain'), '')
        self.assertEqual((self.root / 'm.py').read_text(), 'x = 1\n')  # checkout principal intacto
        seen = self.seen()
        self.assertEqual(Path(seen['cwd']).resolve(), worktree)
        argv = seen['argv']
        self.assertEqual(Path(argv[argv.index('--cd') + 1]).resolve(), worktree)
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'workspace-write')
        self.assertIn('approval_policy=never', argv)
        self.assertIn('sandbox_workspace_write.network_access=false', argv)
        self.assertEqual(argv[-1], '-')  # brief pelo stdin
        self.assertNotIn(str(worktree), str(Path(argv[argv.index('--output-last-message') + 1]).resolve().parent))
        self.assertFalse(seen['api_key'])  # credencial de API paga nunca vai para o filho
        self.assertIn('m.py', seen['brief'])
        self.assertIn('NAO rode git', seen['brief'])
        self.assertIn('sandbox', seen['brief'])
        self.assertNotIn('nao-deve-vazar', json.dumps(out))
        # o mesmo agente nunca revisa; outro agente (familia claude) revisa e o gate fecha
        same = agent_registry.register(self.store, 'codex', ['reviewer'], family='codex')['token']
        with self.assertRaises(ContractError):
            self.call('gate_review', agent_id='codex', token=same, attempt_id=attempt['id'], result='pass',
                      criterion_ids=['c1'], notes='eu mesmo')
        other = agent_registry.register(self.store, 'claude-revisor', ['reviewer'], family='claude')['token']
        self.call('gate_review', agent_id='claude-revisor', token=other, attempt_id=attempt['id'],
                  result='pass', criterion_ids=['c1'], notes='conferido')
        self.assertEqual(self.call('gate_apply', task_id=task)['task_state'], 'completed')

    def test_codex_committing_by_itself_is_refused(self):
        task, out = self.run_codex('commit')
        self.assertEqual(out['decision'], 'repair')
        self.assertIn('so o motor commita', out['message'])
        worktree = Path(out['worktree'])
        self.assertEqual(git(worktree, 'rev-list', '--count', 'HEAD'), '1\n')  # commit proprio descartado
        self.assertEqual(git(worktree, 'status', '--porcelain'), '')

    def test_timeout_kills_escalates_and_marks_the_effect_failed(self):
        with patch.object(dispatcher, 'CODEX_TIMEOUT', 1):
            task, out = self.run_codex('sleep')
        self.assertEqual((out['decision'], out['code'], out['task_state']), ('escalate', 'codex_timeout', 'blocked'))
        self.assertIn('codex exec excedeu 1s', out['message'])
        self.assertEqual(self.outbox(out['attempt_id']), [('codex_cli', 'failed')])
        self.assertEqual(self.attempt(out)['state'], 'failed')
        self.assertEqual(git(out['worktree'], 'status', '--porcelain'), '')

    def test_no_changes_is_a_repair_without_commit(self):
        task, out = self.run_codex('none')
        self.assertEqual((out['decision'], out['code'], out['task_state']), ('repair', 'no_changes', 'ready'))
        self.assertTrue(self.attempt(out)['failure']['retryable'])
        self.assertEqual(git(out['worktree'], 'rev-list', '--count', 'HEAD'), '1\n')

    def test_nonzero_exit_is_a_repair_with_the_error(self):
        task, out = self.run_codex('fail')
        self.assertEqual((out['decision'], out['code']), ('repair', 'codex_error'))
        self.assertIn('usage limit reached', out['message'])
        self.assertEqual(git(out['worktree'], 'status', '--porcelain'), '')

    def test_missing_cli_is_refused_before_open_without_spending(self):
        with patch.object(dispatcher, 'CODEX_BIN', None), \
                patch.dict(os.environ, {'ORQUESTRAGEM_CODEX_BIN': str(self.state.parent / 'nao-existe.exe')}):
            task, out = self.run_codex('edit')
        self.assertEqual((out['decision'], out['code'], out['attempt_spent']), ('refused', 'codex_cli_missing', False))
        self.assertIn('codex CLI nao encontrado', out['reason'])
        self.assertEqual(self.store.get(task)['retry_budget']['used_attempts'], 0)
        self.assertFalse(self.log.exists())

    def test_cli_vanishing_after_open_fails_closed(self):
        with patch.object(dispatcher, 'CODEX_BIN', [str(self.state.parent / 'sumiu.exe')]):
            task, out = self.run_codex('edit')
        self.assertEqual((out['decision'], out['code']), ('escalate', 'codex_cli_missing'))
        self.assertEqual(self.outbox(out['attempt_id']), [('codex_cli', 'failed')])

    def test_needs_the_owners_codex_subscription(self):
        budget.revoke_subscription(self.store, 'codex')
        budget.allow_subscription(self.store, 'claude')  # assinatura claude nao autoriza o codex
        task, out = self.run_codex('edit')
        self.assertEqual(out['decision'], 'wait')
        self.assertFalse(self.log.exists())

    def test_mechanical_is_refused(self):
        task = self.admitted('dev')
        with self.assertRaises(ValueError):
            self.call('dispatch', task_id=task, executor='codex', mechanical=True)

    def test_codex_stays_executor_only(self):
        self.assertNotIn('codex', roles.AVAILABLE_FAMILIES)
        self.assertFalse(roles.CROSS_FAMILY_REQUIRED)
        usage = {'vram_used_mb': 0, 'ram_used_mb': 0, 'active': []}
        picked = router.route('implementation', {'agent': 'codex'}, usage=usage, external_authorized=True,
                              role='dev', authorized_providers={'codex'})
        self.assertEqual((picked['agent'], picked['family']), ('codex', 'codex'))
        for role, req in (('security', {'agent': 'codex'}), ('gestor', {'agent': 'codex'}),
                          ('dev', {'agent': 'codex', 'mechanical': True}), ('dev', {'agent': 'claude'})):
            with self.assertRaises(ValueError):
                router.route('implementation', req, usage=usage, external_authorized=True, role=role,
                             authorized_providers={'codex', 'claude'})
        self.assertEqual(roles.reviewer_for('codex'), {'family': 'claude', 'cross_family': True})
        ok, _ = roles.author_allowed('security', 'codex', verified=True)
        self.assertFalse(ok)  # codex nunca e autor de security

    def test_shim_resolves_to_node_and_codex_js(self):
        folder = self.state.parent / 'npm'
        script = folder / 'node_modules' / '@openai' / 'codex' / 'bin' / 'codex.js'
        script.parent.mkdir(parents=True)
        script.write_text('', encoding='utf-8')
        (folder / 'codex.cmd').write_text('', encoding='utf-8')
        found = {'codex': str(folder / 'codex.cmd'), 'node': 'C:/node/node.exe'}
        with patch.object(dispatcher, 'CODEX_BIN', None), patch.dict(os.environ, {}, clear=False), \
                patch.object(dispatcher.shutil, 'which', side_effect=found.get):
            os.environ.pop('ORQUESTRAGEM_CODEX_BIN', None)
            self.assertEqual(dispatcher.codex_binary(), ['C:/node/node.exe', str(script)])

    def test_cli_passes_the_executor(self):
        with patch.object(fabrica, 'call', return_value={'decision': 'wait'}) as call, redirect_stdout(io.StringIO()):
            fabrica.main(['dispatch', '--task', 't1', '--executor', 'codex', '--context', 'm.py'])
        self.assertEqual(call.call_args_list[0].args[0]['executor'], 'codex')


if __name__ == '__main__':
    unittest.main()
