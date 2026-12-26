"""Quality-gate evidence producers: deliverable snapshot, allowlisted checks, independent review.

Convention: Artifact 'deliverable' is the Attempt snapshot under validation; 'check_output' and
'review_notes' are auxiliary. Every Evidence references the current deliverable plus its own
auxiliary artifact. Decisions belong to quality_gate; this module only produces facts.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import UUID, uuid5

try:
    from .contracts import ContractError, same_actor
    from .contract_store import atomic_operation
    from . import worktrees, gate_signing, roles, check_queue
except ImportError:
    import roles
    import check_queue
    from contracts import ContractError, same_actor
    from contract_store import atomic_operation
    import worktrees
    import gate_signing

ALLOWLIST = frozenset({'python', 'python3', 'node', 'npm', 'pytest', 'git', 'dotnet', 'cargo', 'go'})
CHECK_KINDS = frozenset({'test', 'build', 'security'})
ENV_KEYS = ('PATH', 'SYSTEMROOT', 'TEMP', 'TMP', 'PYTHONIOENCODING')
OUTPUT_LIMIT = 8 * 1024
ACTIVE_STATES = {'dispatched', 'running', 'reported'}
CHECK_VALIDATOR = {'id': 'gate_checks.run_check', 'version': '1'}
REVIEW_VALIDATOR = {'id': 'gate_checks.record_review', 'version': '1'}
_SECRET = re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)'
    r'|\b(?:gh[pousr]_|github_pat_|sk-|xox[bap]-|AKIA)[A-Za-z0-9_\-]{8,}'
    r'|(?i:bearer)\s+[A-Za-z0-9._~+/=\-]{8,}'
    r'|(?i:[\w.-]*(?:token|passw(?:or)?d|secret|api[_-]?key|private[_-]?key|authorization|credential)[\w.-]*)'
    r'\s*[=:]\s*\S+', re.S)
# Mesma regra, mas a alternativa "chave=valor" so tenta no inicio de uma sequencia [\w.-]. Sem isso o
# re.sub tenta cada posicao de uma sequencia longa sem '=' e volta a sequencia inteira: O(n^2), ~5 s em
# 32 KiB de saida. Se a chave casasse no meio da sequencia, casaria tambem no inicio (o prefixo [\w.-]*
# absorve), entao so o inicio importa; o fim de um casamento anterior tambem e inicio (ver _mask).
_SECRET_FAST = re.compile(_SECRET.pattern.replace(r'|(?i:[\w.-]*(?:token', r'|(?<![\w.-])(?i:[\w.-]*(?:token'),
                          re.S)
if _SECRET_FAST.pattern == _SECRET.pattern:  # a regra mudou e o ancoramento nao foi aplicado
    raise RuntimeError('gate_checks: _SECRET_FAST desatualizado')


def _mask(text):
    """Equivale a _SECRET.sub('[REDACTED]', text) em tempo linear."""
    out, pos, n = [], 0, len(text)
    while pos < n:
        m = _SECRET.match(text, pos) if pos else None  # logo apos um casamento: regra completa, uma vez
        if m is None:
            m = _SECRET_FAST.search(text, pos)
        if m is None:
            break
        out.append(text[pos:m.start()])
        out.append('[REDACTED]')
        pos = m.end()
    out.append(text[pos:])
    return ''.join(out)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _digest(data):
    return {'algorithm': 'sha256', 'value': hashlib.sha256(data).hexdigest()}


HEAD_LIMIT = 2 * 1024  # inicio guardado da saida (comando, import, primeiro erro); o resto e a cauda
_CUT_MARK = b'\n[... meio da saida omitido ...]\n'


def redact(value):
    """Mask secret-looking values, then keep at most OUTPUT_LIMIT bytes: the first HEAD_LIMIT and the end.

    Masking runs before any cut, over windows far larger than what is kept, so a secret split by a cut
    is already '[REDACTED]' (or lies outside the window, far from the kept bytes)."""
    window = 4 * OUTPUT_LIMIT
    if len(value) <= 2 * window:
        head = tail = _mask(value).encode('utf-8', 'replace')
        if len(head) <= OUTPUT_LIMIT:
            return head.decode('utf-8', 'ignore')
    else:
        head = _mask(value[:window]).encode('utf-8', 'replace')
        tail = _mask(value[-window:]).encode('utf-8', 'replace')
    head = head[:HEAD_LIMIT]
    tail = tail[-(OUTPUT_LIMIT - len(head) - len(_CUT_MARK)):]
    return head.decode('utf-8', 'ignore') + _CUT_MARK.decode('ascii') + tail.decode('utf-8', 'ignore')


def _objects(store, conn, what, **match):
    return [e['data'] for e in store.catalog(conn).values()
            if e['kind'] == what and all(e['data'].get(k) == v for k, v in match.items())]


def _attempt(store, conn, attempt_id):
    try:
        attempt = store.get(attempt_id, conn)
    except ContractError:
        raise ContractError('attempt not found') from None
    if 'executor' not in attempt or 'number' not in attempt:
        raise ContractError('not an attempt')
    if attempt['state'] not in ACTIVE_STATES:
        raise ContractError('attempt must be active or reported')
    return attempt


def current_deliverable(store, attempt_id, conn=None):
    """Most recent deliverable of the attempt (created_at, then id)."""
    if conn is None:
        with store.transaction() as own:
            return current_deliverable(store, attempt_id, own)
    items = _objects(store, conn, 'Artifact', attempt_id=attempt_id, kind='deliverable')
    if not items:
        raise ContractError('attempt has no deliverable snapshot')
    return max(items, key=lambda a: (a['created_at'], a['id']))


def _artifact(attempt, kind, ident, location, digest, author_id, size, **extra):
    return dict(schema_version=1, id=ident, project_id=attempt['project_id'], created_at=_now(),
                task_id=attempt['task_id'], attempt_id=attempt['id'], kind=kind, location=location,
                digest=digest, author_id=author_id, size_bytes=size, **extra)


def _put_text(conn, artifact_id, value):
    conn.execute('CREATE TABLE IF NOT EXISTS contract_check_output(artifact_id TEXT PRIMARY KEY, text TEXT NOT NULL)')
    conn.execute('INSERT OR IGNORE INTO contract_check_output VALUES(?,?)', (artifact_id, value))


def get_output_text(store, artifact_id, conn=None):
    if conn is None:
        with store.transaction() as own:
            return get_output_text(store, artifact_id, own)
    conn.execute('CREATE TABLE IF NOT EXISTS contract_check_output(artifact_id TEXT PRIMARY KEY, text TEXT NOT NULL)')
    row = conn.execute('SELECT text FROM contract_check_output WHERE artifact_id=?', (artifact_id,)).fetchone()
    if row is None:
        raise ContractError('output text not found')
    return row[0]


def _git_bytes(path, *args):
    done = subprocess.run(worktrees.git_argv(*args), cwd=str(path), capture_output=True, timeout=120)
    if done.returncode != 0:
        raise ContractError('git ' + args[0] + ' failed: ' + done.stderr.decode('utf-8', 'replace').strip()[:300])
    return done.stdout


@atomic_operation
def _store_snapshot(store, attempt_id, artifact_fn, conn=None):
    attempt = _attempt(store, conn, attempt_id)
    artifact = artifact_fn(attempt)
    if artifact['id'] in store.catalog(conn):
        return store.get(artifact['id'], conn)
    return store.insert('Artifact', artifact, conn)


def snapshot_worktree(store, attempt_id, worktree_path, base_commit, *, author_id, conn=None):
    """Record a committed worktree as the attempt's 'deliverable'. Same content => same artifact."""
    if type(author_id) is not str or not author_id.strip():
        raise ContractError('author_id required')
    if not Path(worktree_path).is_dir():
        raise ContractError('worktree path must be an existing directory')
    if worktrees.dirty(worktree_path):
        raise ContractError('worktree has uncommitted changes; commit before snapshot')
    base = worktrees._git(worktree_path, 'rev-parse', '--verify', worktrees._ref(base_commit) + '^{commit}').stdout.strip()
    tip = worktrees.head(worktree_path)
    diff = _git_bytes(worktree_path, 'diff', '--binary', base, tip)
    digest = _digest(diff)

    def build(attempt):
        ident = str(uuid5(UUID(attempt_id), digest['value']))
        return _artifact(attempt, 'deliverable', ident, 'deliverable/%s/%s' % (attempt_id, tip[:12]),
                         digest, author_id, len(diff), commit=tip, base_commit=base,
                         worktree_ref=str(worktree_path))
    if conn is None:
        with store.transaction() as own:
            return _store_snapshot(store, attempt_id, build, own)
    return _store_snapshot(store, attempt_id, build, conn)


_INLINE = {'python': re.compile(r'^-[A-Za-z]*c$'), 'python3': re.compile(r'^-[A-Za-z]*c$'),
           'node': re.compile(r'^(?:-e|-p|--eval|--print)$'), 'git': re.compile(r'^(?:-c|config)$')}


def _clean_argv(argv, allow_inline=False):
    if type(argv) not in (list, tuple) or not argv:
        raise ContractError('argv must be a nonempty list')
    for arg in argv:
        if type(arg) is not str or not arg or '\0' in arg:
            raise ContractError('argv items must be nonempty strings without NUL')
    name = argv[0]
    if '/' in name or '\\' in name:
        if os.path.abspath(name) != os.path.abspath(sys.executable):
            raise ContractError('executable must be a bare allowlisted name')
        exe = os.path.abspath(name)
        base = 'python'
    else:
        base = name.lower()
        base = base[:-4] if base.endswith('.exe') else base
        exe = None
    if base not in ALLOWLIST:
        raise ContractError('executable not in allowlist')
    pattern = _INLINE.get(base)
    if pattern and not allow_inline and any(pattern.match(a) for a in argv[1:]):
        # `python -c pass` would mint a green check that tested nothing.
        raise ContractError('inline code is not a check; run a test file or module')
    exe = exe or shutil.which(name)
    if not exe:
        raise ContractError('executable not found')
    return list(argv), [exe, *argv[1:]]


def _env():
    """Minimal environment. HOME/USERPROFILE point at TEMP so user config and tokens are not read.

    This reduces accidents; it is not a sandbox. Checks run code from the deliverable itself.
    """
    env = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
    scratch = os.environ.get('TEMP') or os.environ.get('TMP') or '.'
    return env | {'PYTHONIOENCODING': 'utf-8', 'HOME': scratch, 'USERPROFILE': scratch}


def _tracked_changes(cwd):
    return bool(worktrees._git(cwd, 'status', '--porcelain', '--untracked-files=no').stdout.strip())


def _bound(cwd, deliverable):
    """A check only proves something about the deliverable if it ran on exactly that commit."""
    commit = deliverable.get('commit')
    if not commit:
        raise ContractError('deliverable has no commit; checks cannot be bound to it')
    try:
        clean = not worktrees.dirty(cwd) and worktrees.head(cwd) == commit
    except ContractError:
        clean = False
    if not clean:
        raise ContractError('cwd is not the clean worktree at the deliverable commit')
    # Ignored files (.env, build/, secret*) stay out of the commit but would still run in the check.
    ignored = worktrees._git(cwd, 'status', '--porcelain', '--ignored=matching', '--untracked-files=all').stdout
    if any(line.startswith('!! ') for line in ignored.splitlines()):
        raise ContractError('worktree holds ignored files; remove them (git clean -fdX) so the check '
                            'runs only on the committed deliverable')


def _execute(real, cwd, timeout, extra_env=None):
    start = time.monotonic()
    notes = ''
    try:
        done = subprocess.run(real, cwd=cwd, env=_env() | dict(extra_env or {}), shell=False, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        code, out = done.returncode, done.stdout
    except subprocess.TimeoutExpired as exc:
        code, out, notes = -1, exc.stdout or b'', 'timeout'
    except OSError as exc:
        code, out, notes = -1, b'', 'spawn failed: %s' % exc.__class__.__name__
    text = out.decode('utf-8', 'replace')
    if notes:
        text += ('\n' if text else '') + '[' + notes + ']'
    return code, redact(text), int((time.monotonic() - start) * 1000)


# ---------------------------------------------------------------- runner do dono (unittest)
# A saida de texto e do codigo testado: um modulo pode imprimir "Ran 3 tests ... OK" e chamar
# os._exit(0) na importacao. Um perfil unittest (e o arquivo de teste do criterio 'artifact') roda pelo
# runner do motor, que mora FORA do worktree e grava o resultado contado pelo TestResult, com um nonce
# novo por rodada, num arquivo temporario fora do worktree. Sem o marcador valido o resultado e 'fail'.
# Limite: o teste roda no mesmo processo do runner e em tese ainda pode forjar o arquivo; a revisao
# independente continua obrigatoria (o revisor procura os._exit/sys.exit/atexit nos testes).
# Perfis pytest e scripts comuns continuam valendo so pelo codigo de saida (limite documentado).
RUNNER = Path(__file__).resolve().parent / 'runner_testes_dono.py'  # fora do padrao test*.py: o discover nunca o importa
NONCE_ENV, OUT_ENV = 'ORQ_DONO_NONCE', 'ORQ_DONO_OUT'  # as do runner_testes_dono
MAX_JOBS = 32  # o mesmo limite do --jobs do runner_testes_dono
_UNITTEST_FLAGS = frozenset({'-v', '--verbose', '-q', '--quiet', '-f', '--failfast', '-b', '--buffer',
                             '-c', '--catch', '--locals', '--durations'})
_DISCOVER_OPTS = {'-s': 'start', '--start-directory': 'start', '-p': 'pattern', '--pattern': 'pattern',
                  '-t': 'top', '--top-level-directory': 'top'}


def unittest_spec(argv):
    """{'start','pattern','top','names'} se o argv roda `python ... -m unittest ...`; None se nao roda.
    Opcao do unittest que o runner do dono nao reproduz (-k, por exemplo) e recusada."""
    argv = list(argv or [])
    if not argv or '-m' not in argv[1:]:
        return None
    base = Path(argv[0]).name.lower()
    base = base[:-4] if base.endswith('.exe') else base
    at = argv.index('-m', 1)
    if base not in ('python', 'python3') or argv[at + 1:at + 2] != ['unittest']:
        return None
    rest = argv[at + 2:]
    spec = {'start': '.', 'pattern': 'test*.py', 'top': None, 'names': []}
    if not rest or rest[0] == 'discover':
        rest, positional, i = rest[1:], [], 0
        while i < len(rest):
            arg = rest[i]
            if arg in _DISCOVER_OPTS and i + 1 < len(rest):
                spec[_DISCOVER_OPTS[arg]] = rest[i + 1]
                i += 2
                continue
            if arg in _UNITTEST_FLAGS:
                i += 1
                continue
            if arg.startswith('-'):
                raise ContractError('unittest option not supported by the owner runner: ' + arg[:40])
            positional.append(arg)
            i += 1
        if len(positional) > 3:
            raise ContractError('too many unittest discover arguments')
        for key, value in zip(('start', 'pattern', 'top'), positional):
            spec[key] = value
        return spec
    for arg in rest:
        if arg in _UNITTEST_FLAGS:
            continue
        if arg.startswith('-'):
            raise ContractError('unittest option not supported by the owner runner: ' + arg[:40])
        spec['names'].append(arg)
    return spec


def _runner_args(spec, jobs=1, timeout=None):
    args = ['--start', spec['start'], '--pattern', spec['pattern']]
    if spec.get('top'):
        args += ['--top', spec['top']]
    for name in spec.get('names') or ():
        args += ['--name', name]
    if jobs > 1 and not spec.get('names'):  # so o discover reparte; nomes explicitos rodam num processo
        args += ['--jobs', str(jobs)]
        if timeout:  # o motor so mata o pai no timeout; o pai mata os filhos um pouco antes
            args += ['--deadline', str(max(1, int(timeout) - 10))]
    return args


MARKER_KEYS = ('ran', 'failures', 'errors', 'skipped', 'expected_failures', 'unexpected_successes')
MARKER_ABSENT = 'marcador do runner ausente (processo saiu antes do fim: os._exit/sys.exit/sinal?)'


def _read_marker(path, nonce):
    """Resultado do runner do dono, ou (None, motivo) se o arquivo faltar, nao bater o nonce ou vier torto."""
    try:
        with open(path, 'rb') as f:
            raw = f.read(1 << 16)  # o marcador traz a lista limitada de problemas
    except FileNotFoundError:
        return None, MARKER_ABSENT
    except OSError:
        return None, 'marcador do runner ilegivel'
    return _parse_marker(raw, nonce)


def _parse_marker(raw, nonce):
    """Contagens do marcador (bytes ou texto) conferido contra o nonce da rodada; (None, motivo) se nao.
    O check remoto (check_queue) usa esta mesma conferencia no motor, com o nonce do job."""
    if raw is None:
        return None, MARKER_ABSENT
    try:
        data = json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
    except (ValueError, UnicodeDecodeError, TypeError):
        return None, 'marcador do runner ilegivel'
    keys = MARKER_KEYS
    if type(data) is not dict or type(data.get('nonce')) is not str \
            or not hmac.compare_digest(data['nonce'], nonce):
        return None, 'marcador do runner com nonce errado'
    if not all(type(data.get(k)) is int and data[k] >= 0 for k in keys):
        return None, 'marcador do runner incompleto'
    counts = {k: data[k] for k in keys}
    flaky = data.get('intermittent', 0)  # --jobs: testes que falharam e passaram na repeticao do lote
    counts['intermittent'] = flaky if type(flaky) is int and flaky >= 0 else 0
    return counts, ''


def remote():
    """ORQUESTRAGEM_CHECK_RUNNER=remote: a suite roda na conta orq-teste (scripts/check_runner.py) pela
    fila de check_queue. Desligada (padrao), tudo roda aqui como sempre."""
    return os.environ.get('ORQUESTRAGEM_CHECK_RUNNER') == 'remote'


def _run_plain(store, attempt_id, command, real, cwd, timeout):
    """Comando comum do perfil: (codigo, texto, ms). Remoto: o job leva o argv do perfil (o runner
    resolve o executavel na propria conta); a redacao continua aqui."""
    if remote():
        code, text, duration = check_queue.run_plain(store, attempt_id, command, cwd, timeout)
        return code, redact(text), duration
    return _execute(real, str(cwd), timeout)


def run_owned_tests(python, spec, cwd, timeout, jobs=1, *, store=None, attempt_id=None, argv=None):
    """Roda unittest pelo runner do dono. (codigo, texto, ms, contagem ou None, motivo).

    Remoto: enfileira o job (argv do perfil, cwd, timeout, jobs, nonce) e espera o resultado; o
    marcador devolvido e conferido aqui contra o nonce do job."""
    if remote():
        if store is None or attempt_id is None:
            raise ContractError('remote check runner needs the store and the attempt')
        code, text, duration, counts, why = check_queue.run_owned(
            store, attempt_id, list(argv or [python]), spec, cwd, timeout, jobs)
        return code, redact(text), duration, counts, why
    scratch = Path(tempfile.mkdtemp(prefix='orq-dono-'))
    try:
        try:
            Path(scratch).resolve().relative_to(Path(cwd).resolve())
            raise ContractError('runner scratch dir must be outside the worktree')
        except ValueError:
            pass
        out, nonce = scratch / ('r-%s.json' % secrets.token_hex(8)), secrets.token_hex(32)
        real = [python, '-I', '-B', str(RUNNER), *_runner_args(spec, jobs, timeout)]
        code, text, duration = _execute(real, str(cwd), timeout, {NONCE_ENV: nonce, OUT_ENV: str(out)})
        counts, why = _read_marker(out, nonce)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return code, text, duration, counts, why


def owned_verdict(code, counts, why, need_tests=True):
    """(ok, linha de resumo). Passa so com codigo 0, marcador valido, falhas = erros = 0 e, se exigido,
    ao menos 1 teste executado."""
    if counts is None:
        return False, '[runner do dono] FALHA: %s; codigo %s' % (why, code)
    ok = (code == 0 and counts['failures'] == 0 and counts['errors'] == 0
          and counts['unexpected_successes'] == 0 and (counts['ran'] >= 1 or not need_tests))
    flaky = counts.get('intermittent', 0)
    return ok, ('[runner do dono] %s: ran=%d failures=%d errors=%d skipped=%d; codigo %s%s'
                % ('OK' if ok else 'FALHA', counts['ran'], counts['failures'], counts['errors'],
                   counts['skipped'], code,
                   '; intermitente: %d teste(s) (passou na repeticao)' % flaky if flaky else ''))


def _evidence_base(attempt, deliverable, aux, kind, criterion_ids, result, ident):
    return dict(schema_version=1, id=ident, project_id=attempt['project_id'], created_at=_now(),
                task_id=attempt['task_id'], attempt_id=attempt['id'], criterion_ids=list(criterion_ids),
                kind=kind, result=result, checked_at=_now(), output_ref=aux['id'],
                artifact_refs=[{'id': deliverable['id'], 'digest': deliverable['digest']},
                               {'id': aux['id'], 'digest': aux['digest']}])


@atomic_operation
def _write(store, attempt_id, expected_deliverable, make_aux, make_evidence, text, conn=None):
    attempt = _attempt(store, conn, attempt_id)
    deliverable = current_deliverable(store, attempt_id, conn)
    if deliverable['id'] != expected_deliverable['id']:
        raise ContractError('deliverable changed while the check was running')
    aux = make_aux(attempt, deliverable)
    evidence = make_evidence(attempt, deliverable, aux)
    catalog = store.catalog(conn)
    if evidence['id'] in catalog:
        return store.get(evidence['id'], conn)  # replay: same attempt/command/deliverable/result
    if aux['id'] not in catalog:
        store.insert('Artifact', aux, conn)
    _put_text(conn, aux['id'], text)
    return store.insert('Evidence', gate_signing.attach(evidence), conn)


def run_check(store, attempt_id, argv, cwd, *, kind, criterion_ids, timeout=300, allow_inline=False,
              conn=None, jobs=1):
    """Run one allowlisted command (no shell, minimal env) and record Evidence for the deliverable.

    Idempotency: the Evidence id is uuid5(attempt, argv, deliverable digest, kind, result, output
    digest). Re-running with an identical outcome returns the stored Evidence; a different outcome
    (e.g. a flaky check flipping) records new Evidence, so history is never overwritten.
    """
    if kind not in CHECK_KINDS:
        raise ContractError('check kind must be test, build or security')
    if type(timeout) not in (int, float) or isinstance(timeout, bool) or timeout <= 0:
        raise ContractError('timeout must be positive')
    if type(jobs) is not int or not 1 <= jobs <= MAX_JOBS:
        raise ContractError('jobs must be an integer from 1 to %d' % MAX_JOBS)
    command, real = _clean_argv(argv, allow_inline)
    spec = unittest_spec(command)  # unittest: resultado pelo runner do dono, nunca pelo texto
    if conn is not None and remote():  # a espera do job remoto nao pode segurar a transacao do chamador
        raise ContractError('remote check runner cannot run inside a caller transaction')
    if not isinstance(cwd, (str, Path)) or not Path(cwd).is_dir():
        raise ContractError('cwd must be an existing directory')
    with (nullcontext(conn) if conn is not None else store.transaction()) as read:
        _attempt(store, read, attempt_id)
        deliverable = current_deliverable(store, attempt_id, read)
    _bound(cwd, deliverable)
    if spec is None:
        code, text, duration = _run_plain(store, attempt_id, command, real, cwd, timeout)
        ok = code == 0
    else:
        code, text, duration, counts, why = run_owned_tests(real[0], spec, cwd, timeout, jobs, store=store,
                                                            attempt_id=attempt_id, argv=command)
        ok, line = owned_verdict(code, counts, why)
        text = redact(text + ('\n' if text else '') + line)
    if worktrees.head(cwd) != deliverable['commit'] or _tracked_changes(cwd):
        raise ContractError('worktree changed during the check; result discarded')
    out_digest = _digest(text.encode('utf-8'))
    result = 'pass' if ok else 'fail'

    def make_aux(attempt, deliv):
        ident = str(uuid5(UUID(attempt_id), 'check_output:%s:%s' % (deliv['digest']['value'], out_digest['value'])))
        return _artifact(attempt, 'check_output', ident, 'check_output/%s/%s' % (attempt_id, ident),
                         out_digest, CHECK_VALIDATOR['id'], len(text.encode('utf-8')))

    def make_evidence(attempt, deliv, aux):
        key = json.dumps([command, deliv['digest']['value'], kind, result, out_digest['value']])
        ev = _evidence_base(attempt, deliv, aux, kind, criterion_ids, result, str(uuid5(UUID(attempt_id), key)))
        ev.update(validator=dict(CHECK_VALIDATOR), command=command, exit_code=code, duration_ms=duration)
        return ev
    return _write(store, attempt_id, deliverable, make_aux, make_evidence, text, conn=conn) if conn is not None \
        else _write_own(store, attempt_id, deliverable, make_aux, make_evidence, text)


def _write_own(store, attempt_id, deliverable, make_aux, make_evidence, text):
    with store.transaction() as own:
        return _write(store, attempt_id, deliverable, make_aux, make_evidence, text, conn=own)


ARTIFACT_VALIDATOR = {'id': 'gate_checks.check_artifacts', 'version': '1'}
ARTIFACT_PATHS_KEY = 'fabrica:artifact_paths'  # assinado (gate_signing.SIGNED_EXTENSIONS)
MAX_ARTIFACT_PATHS = 16
_REL = re.compile(r'[\w.+-]+(?:/[\w.+-]+)*\Z')
_RAN = re.compile(r'^Ran (\d+) tests? in ', re.M)
_PYTEST_PASSED = re.compile(r'\b(\d+) passed\b')


def artifact_paths(paths):
    """Caminhos relativos do criterio 'artifact' (sem .., .git, absoluto, barra invertida nem segmento
    comecando com '-', que viraria opcao do git ou do runner)."""
    if type(paths) not in (list, tuple) or not paths or len(paths) > MAX_ARTIFACT_PATHS:
        raise ContractError('artifact paths must be a nonempty list (max %d)' % MAX_ARTIFACT_PATHS)
    out = []
    for raw in paths:
        if type(raw) is not str or not _REL.match(raw) or any(
                p in ('.', '..') or p.startswith('-') or p.casefold().startswith('.git')
                for p in raw.split('/')):
            raise ContractError('invalid artifact path: %r' % str(raw)[:80])
        if raw not in out:
            out.append(raw)
    return sorted(out)


def is_test_file(rel):
    name = rel.rsplit('/', 1)[-1]
    return name.endswith('.py') and (name.startswith('test_') or name.endswith('_test.py'))


def artifact_test_argv(profile_argv, rel):
    """Comando que roda SO aquele arquivo de teste, derivado do perfil do dono: pytest recebe o
    caminho; qualquer outro perfil vira unittest discover no diretorio do arquivo, com -p nome."""
    argv = list(profile_argv or [])
    head = argv[0] if argv else 'python'
    base = Path(head).name.lower()
    base = base[:-4] if base.endswith('.exe') else base
    if base == 'pytest' or ('-m' in argv and argv[argv.index('-m') + 1:argv.index('-m') + 2] == ['pytest']):
        return argv + [rel]
    python = head if base in ('python', 'python3') else 'python'
    folder, _, name = rel.rpartition('/')
    # a pasta do teste e a raiz da descoberta (tests/ nao precisa ser pacote), como no perfil 'tests'
    return [python, '-I', '-B', '-m', 'unittest', 'discover', '-s', folder or '.', '-p', name]


def tests_ran(text):
    """Testes executados segundo a saida (unittest 'Ran N tests' ou pytest 'N passed'); None se nao der."""
    found = _RAN.findall(text)
    if found:
        return int(found[-1])
    if re.search(r'no tests ran|collected 0 items', text):
        return 0
    passed = _PYTEST_PASSED.findall(text)
    return int(passed[-1]) if passed else None


def check_artifacts(store, attempt_id, cwd, paths, *, criterion_ids, profile_argv=None, timeout=300):
    """Criterio 'artifact': cada caminho precisa existir (blob) no commit entregue, e cada arquivo de
    teste Python e rodado sozinho (falha se faltar, se o comando falhar ou se 0 testes rodarem).

    Uma unica Evidence kind='artifact' com os caminhos numa extensao assinada; o gate so a aceita para
    um criterio se ela cobrir todos os caminhos dele."""
    paths = artifact_paths(paths)
    if not isinstance(cwd, (str, Path)) or not Path(cwd).is_dir():
        raise ContractError('cwd must be an existing directory')
    with store.transaction() as read:
        _attempt(store, read, attempt_id)
        deliverable = current_deliverable(store, attempt_id, read)
    _bound(cwd, deliverable)
    commit, base = deliverable['commit'], deliverable.get('base_commit')
    lines, ok, start = [], True, time.monotonic()
    present = []
    for rel in paths:
        kind = subprocess.run(worktrees.git_argv('cat-file', '-t', '%s:%s' % (commit, rel)), cwd=str(cwd),
                              capture_output=True, text=True, timeout=120)
        if kind.returncode != 0 or kind.stdout.strip() != 'blob':
            ok = False
            lines.append('FALTA: %s nao existe no commit entregue %s' % (rel, commit[:12]))
            continue
        new = base and subprocess.run(worktrees.git_argv('cat-file', '-e', '%s:%s' % (base, rel)), cwd=str(cwd),
                                      capture_output=True, timeout=120).returncode != 0
        lines.append('OK: %s presente no commit entregue (%s)' % (rel, 'novo' if new else 'ja existia na base'))
        present.append(rel)
    for rel in present:
        if not is_test_file(rel):
            continue
        command, real = _clean_argv(artifact_test_argv(profile_argv, rel))
        spec = unittest_spec(command)
        if spec is None:
            # pytest: a contagem ainda vem do texto (limite documentado; o revisor confere o teste)
            code, text, _ = _run_plain(store, attempt_id, command, real, cwd, timeout)
            ran = tests_ran(text)
            good, line = code == 0 and bool(ran), '[pytest: contagem pelo texto da saida]'
        else:
            code, text, _, counts, why = run_owned_tests(real[0], spec, cwd, timeout, store=store,
                                                         attempt_id=attempt_id, argv=command)
            good, line = owned_verdict(code, counts, why)
            ran = counts['ran'] if counts else None
        ok = ok and good
        lines.append('%s: %s rodado sozinho, codigo %s, testes executados: %s%s'
                     % ('OK' if good else 'FALHA', rel, code, 'desconhecido' if ran is None else ran,
                        '' if good else (' (0 testes rodaram)' if ran == 0 else '')))
        lines.append(text[-2000:])
        lines.append(line)
    if worktrees.head(cwd) != commit or _tracked_changes(cwd):
        raise ContractError('worktree changed during the artifact check; result discarded')
    text = redact('\n'.join(lines))
    out_digest = _digest(text.encode('utf-8'))
    result = 'pass' if ok else 'fail'
    duration = int((time.monotonic() - start) * 1000)

    def make_aux(attempt, deliv):
        ident = str(uuid5(UUID(attempt_id), 'artifact_output:%s:%s' % (deliv['digest']['value'], out_digest['value'])))
        return _artifact(attempt, 'check_output', ident, 'check_output/%s/%s' % (attempt_id, ident),
                         out_digest, ARTIFACT_VALIDATOR['id'], len(text.encode('utf-8')))

    def make_evidence(attempt, deliv, aux):
        key = json.dumps(['artifact', paths, deliv['digest']['value'], result, out_digest['value'],
                          sorted(criterion_ids)])
        ev = _evidence_base(attempt, deliv, aux, 'artifact', criterion_ids, result,
                            str(uuid5(UUID(attempt_id), key)))
        ev.update(validator=dict(ARTIFACT_VALIDATOR), command=['artifact-check', *paths],
                  exit_code=0 if ok else 1, duration_ms=duration, extensions={ARTIFACT_PATHS_KEY: paths})
        return ev
    return _write_own(store, attempt_id, deliverable, make_aux, make_evidence, text)


REVIEW_DIFF_LIMIT = 200 * 1024  # bytes do diff entregue ao revisor externo (scripts/revisar_codex.py)
_PACKET_SKIP = ('review', 'report', 'acceptance')  # atestados de outros revisores nao entram no pacote


def review_packet(store, attempt_id, worktree_path):
    """Somente leitura: o que um revisor independente precisa para julgar o entregavel atual.

    Requisitos e criterios da tarefa, executor declarado, diff base..commit do deliverable (mascarado e
    cortado em REVIEW_DIFF_LIMIT) e as Evidence de check do deliverable atual com a saida (ja mascarada).
    Nada e gravado; o caminho do worktree vem do motor, nunca do chamador."""
    with store.transaction() as conn:
        attempt = _attempt(store, conn, attempt_id)
        deliverable = current_deliverable(store, attempt_id, conn)
        task = store.get(attempt['task_id'], conn)
        evidence = []
        for ev in _objects(store, conn, 'Evidence', attempt_id=attempt_id):
            if ev['kind'] in _PACKET_SKIP or not any(r['id'] == deliverable['id'] for r in ev['artifact_refs']):
                continue
            try:
                output = get_output_text(store, ev.get('output_ref') or '', conn)
            except ContractError:
                output = ''
            evidence.append({'id': ev['id'], 'kind': ev['kind'], 'result': ev['result'],
                             'criterion_ids': ev['criterion_ids'], 'exit_code': ev.get('exit_code'),
                             'command': ev.get('command'), 'output': output})
    commit, base = deliverable.get('commit'), deliverable.get('base_commit')
    if not commit or not base:
        raise ContractError('deliverable has no commit range')
    raw = _git_bytes(worktree_path, 'diff', '--no-ext-diff', '--no-textconv', '--no-color', base, commit)
    truncated = len(raw) > REVIEW_DIFF_LIMIT
    diff = _mask(raw[:REVIEW_DIFF_LIMIT].decode('utf-8', 'replace'))
    return {'attempt_id': attempt_id, 'task_id': task['id'], 'role': roles.role_of(task),
            'requirements': task.get('requirements', []), 'acceptance_criteria': task.get('acceptance_criteria', []),
            'executor': attempt['executor'], 'deliverable': {'id': deliverable['id'], 'commit': commit,
                                                             'base_commit': base, 'digest': deliverable['digest']},
            'diff': diff, 'diff_truncated': truncated, 'evidence': sorted(evidence, key=lambda e: e['id'])}


def record_review(store, attempt_id, reviewer_id, result, criterion_ids, notes, *, kind='review',
                  reviewer_family=None, conn=None):
    """Record an independent attestation (review, report or acceptance) of the current deliverable.

    reviewer_family must come from the agent registry (set by the owner), never from the caller's
    name; it is stored in a signed extension so the gate can apply the role's family rule.
    """
    if kind not in ('review', 'report', 'acceptance'):
        raise ContractError('attestation kind must be review, report or acceptance')
    if result not in ('pass', 'fail'):
        raise ContractError('review result must be pass or fail')
    if type(reviewer_id) is not str or not reviewer_id.strip():
        raise ContractError('reviewer_id required')
    if type(notes) is not str:
        raise ContractError('notes must be text')
    text = redact(notes)
    if conn is None:
        with store.transaction() as own:
            return record_review(store, attempt_id, reviewer_id, result, criterion_ids, notes, kind=kind,
                                 reviewer_family=reviewer_family, conn=own)
    attempt = _attempt(store, conn, attempt_id)
    deliverable = current_deliverable(store, attempt_id, conn)
    if same_actor(reviewer_id, deliverable['author_id']):
        raise ContractError('self review forbidden: reviewer authored the deliverable')
    if same_actor(reviewer_id, attempt['executor']['agent']):
        raise ContractError('self review forbidden: reviewer is the executing agent')
    task = store.get(attempt['task_id'], conn)
    roles.check_family(reviewer_family)
    ok, why = roles.review_allowed(roles.role_of(task), roles.executor_family(attempt), reviewer_family,
                                   registered=reviewer_family is not None)
    if not ok:
        raise ContractError(why)
    notes_digest = _digest(text.encode('utf-8'))

    def make_aux(att, deliv):
        ident = str(uuid5(UUID(attempt_id), 'review_notes:%s:%s:%s' % (reviewer_id, deliv['digest']['value'], notes_digest['value'])))
        return _artifact(att, 'review_notes', ident, 'review_notes/%s/%s' % (attempt_id, ident),
                         notes_digest, REVIEW_VALIDATOR['id'], len(text.encode('utf-8')))

    def make_evidence(att, deliv, aux):
        parts = [kind, reviewer_id, deliv['digest']['value'], result, sorted(criterion_ids), notes_digest['value']]
        if reviewer_family is not None:
            parts.append(reviewer_family)
        key = json.dumps(parts)
        ev = _evidence_base(att, deliv, aux, kind, criterion_ids, result, str(uuid5(UUID(attempt_id), 'review:' + key)))
        ev.update(validator=dict(REVIEW_VALIDATOR), reviewer_id=reviewer_id)
        if reviewer_family is not None:
            ev['extensions'] = {roles.REVIEWER_FAMILY_KEY: reviewer_family}
        return ev
    return _write(store, attempt_id, deliverable, make_aux, make_evidence, text, conn=conn)
