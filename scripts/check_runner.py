"""Runner de check em outra conta (etapa C6 do isolamento). Roda como orq-teste.

Reivindica jobs da fila do painel (check_claim, papel checker, token em ORQ_AGENTE_TOKEN_FILE como em
fabrica.py), roda o comando e devolve o resultado (check_result). O painel precisa de
ORQUESTRAGEM_CHECK_RUNNER=remote e ORQUESTRAGEM_PEER_CHECK=1.

Antes de rodar: o cwd do job precisa ser uma pasta existente dentro de ORQUESTRAGEM_WORK_ROOT (padrao
C:\\Orquestragem\\trabalho) e o argv passa pela mesma allowlist do motor, resolvida nesta conta. Job
'owned' roda o runner do dono (dashboard/runner_testes_dono.py) com nonce e arquivo de resultado num
diretorio temporario fora do cwd; o marcador volta compacto e o motor confere o nonce. A redacao de
segredos e a checagem de arquivos ignorados ficam no motor.

Uso: python -I -B scripts/check_runner.py [--once] [--interval S] [--project NOME]
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ / 'dashboard'))
sys.path.insert(0, str(RAIZ / 'scripts'))
import gate_checks  # noqa: E402
from contracts import ContractError  # noqa: E402

WORK_ROOT_DEFAULT = r'C:\Orquestragem\trabalho'
BODY_LIMIT = 17000  # o painel aceita ate 18000 bytes no corpo da API de agente
HEAD_CHARS = 1500
CUT = '\n[... meio da saida omitido pelo check_runner ...]\n'
COMPACT_KEYS = gate_checks.MARKER_KEYS + ('intermittent',)


def work_root(environ=None):
    environ = os.environ if environ is None else environ
    return Path(environ.get('ORQUESTRAGEM_WORK_ROOT') or WORK_ROOT_DEFAULT)


def _key(path):
    text = str(path)
    return text.casefold() if os.name == 'nt' else text


def inside_work_root(cwd, root):
    """Pasta existente dentro de root (resolvida, sem escapar por .. ou link)."""
    try:
        real, base = Path(cwd).resolve(strict=True), Path(root).resolve(strict=True)
    except (OSError, RuntimeError, TypeError):
        return False
    if not real.is_dir():
        return False
    parts, base_parts = [_key(p) for p in real.parts], [_key(p) for p in base.parts]
    return len(parts) > len(base_parts) and parts[:len(base_parts)] == base_parts


def compact_marker(raw):
    """So nonce e contagens: o resto (lista de problemas) ja sai no resumo da saida."""
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError, AttributeError):
        return None
    if type(data) is not dict:
        return None
    return json.dumps({k: data[k] for k in ('nonce',) + COMPACT_KEYS if k in data}, separators=(',', ':'))


def _fail(message):
    return {'exit_code': -1, 'output': '[check_runner] ' + message, 'duration_ms': 0, 'marker': None}


def run_job(job, root=None):
    """Executa um job reivindicado. Devolve {exit_code, output, duration_ms, marker}."""
    root = work_root() if root is None else Path(root)
    if not inside_work_root(job.get('cwd') or '', root):
        return _fail('cwd fora de ORQUESTRAGEM_WORK_ROOT (%s): recusado' % root)
    try:
        command, real = gate_checks._clean_argv(job.get('argv'))
    except ContractError as exc:
        return _fail('argv recusado: %s' % exc)
    timeout = job.get('timeout')
    if type(timeout) not in (int, float) or timeout <= 0:
        return _fail('timeout invalido')
    cwd = str(Path(job['cwd']).resolve())
    if job.get('kind') == 'plain':
        code, text, ms = _execute(real, cwd, timeout)
        return {'exit_code': code, 'output': text, 'duration_ms': ms, 'marker': None}
    if job.get('kind') != 'owned' or type(job.get('spec')) is not dict or type(job.get('nonce')) is not str:
        return _fail('job invalido')
    scratch = Path(tempfile.mkdtemp(prefix='orq-check-'))
    try:
        if _key(scratch.resolve()).startswith(_key(Path(cwd)) + os.sep):
            return _fail('diretorio temporario dentro do cwd')
        out = scratch / ('r-%s.json' % secrets.token_hex(8))
        jobs = job.get('jobs') if type(job.get('jobs')) is int else 1
        argv = [real[0], '-I', '-B', str(gate_checks.RUNNER),
                *gate_checks._runner_args(job['spec'], jobs, timeout)]
        code, text, ms = _execute(argv, cwd, timeout, {gate_checks.NONCE_ENV: job['nonce'],
                                                       gate_checks.OUT_ENV: str(out)})
        try:
            raw = out.read_bytes()[:1 << 16]
        except OSError:
            raw = None
        return {'exit_code': code, 'output': text, 'duration_ms': ms,
                'marker': compact_marker(raw) if raw is not None else None}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _execute(real, cwd, timeout, extra_env=None):
    """Como gate_checks._execute, sem redacao (o motor redige) e com ambiente minimo."""
    start = time.monotonic()
    notes = ''
    try:
        done = subprocess.run(real, cwd=cwd, env=gate_checks._env() | dict(extra_env or {}), shell=False,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout)
        code, raw = done.returncode, done.stdout
    except subprocess.TimeoutExpired as exc:
        code, raw, notes = -1, exc.stdout or b'', 'timeout'
    except OSError as exc:
        code, raw, notes = -1, b'', 'spawn failed: %s' % exc.__class__.__name__
    text = raw.decode('utf-8', 'replace')
    if notes:
        text += ('\n' if text else '') + '[' + notes + ']'
    return code, text, int((time.monotonic() - start) * 1000)


def result_body(project, job, res, limit=BODY_LIMIT):
    """Corpo do check_result com a saida cortada (inicio + fim) ate caber em `limit` bytes."""
    output = res['output']
    head, tail = HEAD_CHARS, len(output)
    while True:
        text = output if len(output) <= head + tail else (
            output[:head] + CUT + (output[-tail:] if tail else ''))
        body = {'project': project, 'action': 'check_result', 'job_id': job['id'],
                'claim_token': job['claim_token'], 'exit_code': res['exit_code'], 'output': text,
                'duration_ms': res['duration_ms'], 'marker': res.get('marker')}
        if len(json.dumps(body).encode('utf-8')) <= limit or not (head or tail):
            return body
        if tail:
            tail //= 2
        else:
            head //= 2


def once(call, project, root=None):
    """Um ciclo: reivindica, roda e devolve. None se nao havia job."""
    claimed = call({'project': project, 'action': 'check_claim'})
    if not isinstance(claimed, dict) or 'error' in claimed:
        raise RuntimeError('check_claim recusado: %s' % (claimed or {}).get('error'))
    job = claimed.get('job')
    if not job:
        return None
    res = run_job(job, root)
    return call(result_body(project, job, res))


def main(argv=None):
    p = argparse.ArgumentParser(prog='check_runner', description=__doc__.split('\n')[0])
    p.add_argument('--project', default='orquestragem')
    p.add_argument('--once', action='store_true', help='um ciclo e sai')
    p.add_argument('--interval', type=float, default=2.0, help='segundos entre check_claim vazios')
    args = p.parse_args(argv)
    import fabrica
    call = lambda body: fabrica.call(body, timeout=60)
    while True:
        try:
            done = once(call, args.project)
        except RuntimeError as exc:
            print(json.dumps({'error': str(exc)}), flush=True)
            if args.once:
                return 1
            time.sleep(max(args.interval, 5))
            continue
        if done is not None:
            print(json.dumps({'result': done}, ensure_ascii=False), flush=True)
        if args.once:
            return 0
        if done is None:
            time.sleep(args.interval)


if __name__ == '__main__':
    sys.exit(main())
