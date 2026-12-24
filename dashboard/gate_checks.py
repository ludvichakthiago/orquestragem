"""Quality-gate evidence producers: deliverable snapshot, allowlisted checks, independent review.

Convention: Artifact 'deliverable' is the Attempt snapshot under validation; 'check_output' and
'review_notes' are auxiliary. Every Evidence references the current deliverable plus its own
auxiliary artifact. Decisions belong to quality_gate; this module only produces facts.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from uuid import UUID, uuid5

try:
    from .contracts import ContractError, same_actor
    from .contract_store import atomic_operation
    from . import worktrees, gate_signing, roles
except ImportError:
    import roles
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


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _digest(data):
    return {'algorithm': 'sha256', 'value': hashlib.sha256(data).hexdigest()}


def redact(value):
    """Mask secret-looking values, then keep only the final 8 KiB."""
    masked = _SECRET.sub('[REDACTED]', value[-4 * OUTPUT_LIMIT:])
    data = masked.encode('utf-8', 'replace')[-OUTPUT_LIMIT:]
    return data.decode('utf-8', 'ignore')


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
    done = subprocess.run(['git', *args], cwd=str(path), capture_output=True, timeout=120)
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


def _execute(real, cwd, timeout):
    start = time.monotonic()
    notes = ''
    try:
        done = subprocess.run(real, cwd=cwd, env=_env(), shell=False, stdin=subprocess.DEVNULL,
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
              conn=None):
    """Run one allowlisted command (no shell, minimal env) and record Evidence for the deliverable.

    Idempotency: the Evidence id is uuid5(attempt, argv, deliverable digest, kind, result, output
    digest). Re-running with an identical outcome returns the stored Evidence; a different outcome
    (e.g. a flaky check flipping) records new Evidence, so history is never overwritten.
    """
    if kind not in CHECK_KINDS:
        raise ContractError('check kind must be test, build or security')
    if type(timeout) not in (int, float) or isinstance(timeout, bool) or timeout <= 0:
        raise ContractError('timeout must be positive')
    command, real = _clean_argv(argv, allow_inline)
    if not isinstance(cwd, (str, Path)) or not Path(cwd).is_dir():
        raise ContractError('cwd must be an existing directory')
    with (nullcontext(conn) if conn is not None else store.transaction()) as read:
        _attempt(store, read, attempt_id)
        deliverable = current_deliverable(store, attempt_id, read)
    _bound(cwd, deliverable)
    code, text, duration = _execute(real, str(cwd), timeout)
    if worktrees.head(cwd) != deliverable['commit'] or _tracked_changes(cwd):
        raise ContractError('worktree changed during the check; result discarded')
    out_digest = _digest(text.encode('utf-8'))
    result = 'pass' if code == 0 else 'fail'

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
    ok, why = roles.review_allowed(roles.role_of(task), roles.executor_family(attempt), reviewer_family)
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
