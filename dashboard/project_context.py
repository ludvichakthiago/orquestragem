"""Versioned, append-only project context so a new agent can resume without the old chat.

Additive table contract_project_context; each save appends a version chained by sha256.
briefing() derives a deterministic summary from engine state (never prompt content).
Never dispatches, approves or mutates contracts.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import re
import unicodedata

try:
    from .contracts import ContractError
    from .contract_store import encode
except ImportError:
    from contracts import ContractError
    from contract_store import encode

MAX_BYTES = 16 * 1024
MAX_DEPTH = 6
OPEN_ATTEMPT_STATES = ('prepared', 'dispatched', 'running', 'unknown')
_SECRET_WORDS = frozenset((
    'password', 'passwd', 'pwd', 'passphrase', 'secret', 'secrets', 'auth', 'authorization', 'bearer',
    'cookie', 'cookies', 'session', 'credential', 'credentials', 'apikey', 'privatekey', 'accesskey',
    'sshkey', 'clientsecret', 'secretkey'))
_SECRET_COMPACT = ('password', 'passwd', 'secret', 'apikey', 'privatekey', 'accesskey', 'sshkey', 'credential',
                   'authorization', 'cookie', 'accesstoken', 'apitoken', 'authtoken', 'bearertoken',
                   'refreshtoken', 'idtoken')
_KEY_PREFIXES = frozenset(('api', 'private', 'access', 'ssh', 'secret', 'signing', 'encryption'))
_TOKEN_OK_NEXT = frozenset(('count', 'counts', 'used', 'usage', 'limit', 'limits', 'budget', 'total'))
_SECRET_VALUE = re.compile(
    r'(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}'
    r'|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bBearer\s+[A-Za-z0-9._~+/=-]{16,}'
    r'|eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}|xox[abposr]-[A-Za-z0-9-]{8,}|AIza[0-9A-Za-z_-]{20,}'
    r'|[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@|postgres(?:ql)?://\S+'
    r'|(?<![a-z])(?:password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret)'
    r'\s*[=:]\s*\S+)', re.I)


def _strip(text):
    out = []
    for c in unicodedata.normalize('NFKC', text):
        cat = unicodedata.category(c)
        if cat in ('Cf', 'Mn', 'Me'):
            continue
        if cat in ('Cc', 'Zl', 'Zp'):
            out.append(' ' if c.isspace() else '')
        else:
            out.append(c)
    return ''.join(out)


def _secret_key(key):
    s = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', _strip(key)).casefold()
    words = [w for w in re.split(r'[^a-z0-9]+', s) if w]
    compact = ''.join(words)
    if any(c in compact for c in _SECRET_COMPACT):
        return True
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else None
        if w in _SECRET_WORDS:
            return True
        if w == 'token' and nxt not in _TOKEN_OK_NEXT:
            return True
        if w == 'key' and i and words[i - 1] in _KEY_PREFIXES:
            return True
    return False


def _secret_text(text):
    return bool(_SECRET_VALUE.search(_strip(text).casefold()))


def _scope(store, conn):
    return store.transaction() if conn is None else nullcontext(conn)


def _ensure(conn):
    """DDL: only called from save()."""
    conn.execute('CREATE TABLE IF NOT EXISTS contract_project_context('
                 'project_id TEXT NOT NULL, version INTEGER NOT NULL, digest TEXT NOT NULL, '
                 'prev_digest TEXT, body TEXT NOT NULL, author TEXT NOT NULL, created_at TEXT NOT NULL, '
                 'PRIMARY KEY(project_id, version))')
    conn.execute('CREATE TABLE IF NOT EXISTS contract_project_context_head('
                 'project_id TEXT PRIMARY KEY, version INTEGER NOT NULL, digest TEXT NOT NULL)')
    conn.execute("CREATE TRIGGER IF NOT EXISTS contract_project_context_no_update BEFORE UPDATE ON "
                 "contract_project_context BEGIN SELECT RAISE(ABORT, 'project context is append-only'); END")
    conn.execute("CREATE TRIGGER IF NOT EXISTS contract_project_context_no_delete BEFORE DELETE ON "
                 "contract_project_context BEGIN SELECT RAISE(ABORT, 'project context is append-only'); END")
    conn.execute("CREATE TRIGGER IF NOT EXISTS contract_project_context_no_replace BEFORE INSERT ON "
                 "contract_project_context WHEN EXISTS(SELECT 1 FROM contract_project_context WHERE "
                 "project_id=NEW.project_id AND version=NEW.version) "
                 "BEGIN SELECT RAISE(ABORT, 'project context is append-only'); END")


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _entry_digest(project_id, version, prev_digest, body_text, author, created_at):
    return _sha(encode({'project_id': project_id, 'version': version, 'prev_digest': prev_digest,
                        'body': json.loads(body_text), 'author': author, 'created_at': created_at}))


def _check_project(project_id):
    if type(project_id) is not str or not re.fullmatch(r'[A-Za-z0-9._-]{1,128}', project_id):
        raise ContractError('invalid project_id')


def _text_ok(text):
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        raise ContractError('notes contain invalid unicode') from None
    if _secret_text(text):
        raise ContractError('notes must not contain secrets (value looks like a credential)')


def _walk(value, depth=0):
    if depth > MAX_DEPTH:
        raise ContractError('notes nested too deeply')
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str or not key:
                raise ContractError('notes keys must be non-empty strings')
            try:
                key.encode('utf-8')
            except UnicodeEncodeError:
                raise ContractError('notes contain invalid unicode') from None
            if _secret_key(key):
                raise ContractError('notes must not contain secrets (key %r)' % key)
            _walk(item, depth + 1)
    elif isinstance(value, list):
        run = []
        for item in value + [None]:
            if type(item) is str:
                run.append(item)
                continue
            if len(run) > 1:
                _text_ok(''.join(run))
                _text_ok(' '.join(run))
            run = []
        for item in value:
            _walk(item, depth + 1)
    elif type(value) is str:
        _text_ok(value)
    elif value is not None and type(value) not in (bool, int, float):
        raise ContractError('notes must be JSON values')
    elif type(value) is float and (value != value or value in (float('inf'), float('-inf'))):
        raise ContractError('notes must be finite numbers')


def _validate(notes, author):
    if type(notes) is not dict or not notes:
        raise ContractError('notes must be a non-empty dict')
    if type(author) is not str or not author.strip() or len(author) > 64:
        raise ContractError('author must be 1-64 chars')
    _walk(notes)
    try:
        text = encode(notes)
        text.encode('utf-8')
    except (UnicodeError, ValueError, TypeError):
        raise ContractError('notes are not encodable') from None
    if len(text.encode('utf-8')) > MAX_BYTES:
        raise ContractError('notes exceed %d bytes' % MAX_BYTES)
    return text


def _verify(db, project_id):
    if not _has_table(db, 'contract_project_context'):
        rows = []
    else:
        rows = db.execute('SELECT %s FROM contract_project_context WHERE project_id=? ORDER BY version'
                          % _COLS, (project_id,)).fetchall()
    head = None
    if _has_table(db, 'contract_project_context_head'):
        head = db.execute('SELECT version,digest FROM contract_project_context_head WHERE project_id=?',
                          (project_id,)).fetchone()
    prev = None
    for index, (pid, version, digest, prev_digest, body, author, created) in enumerate(rows, 1):
        if version != index:
            return {'ok': False, 'versions': len(rows), 'error': 'version gap at %d' % index}
        if prev_digest != prev:
            return {'ok': False, 'versions': len(rows), 'error': 'broken link at version %d' % version}
        try:
            expected = _entry_digest(pid, version, prev_digest, body, author, created)
        except (ValueError, TypeError):
            return {'ok': False, 'versions': len(rows), 'error': 'corrupt body at version %d' % version}
        if expected != digest:
            return {'ok': False, 'versions': len(rows), 'error': 'digest mismatch at version %d' % version}
        prev = digest
    if rows or head is not None:
        if head is None:
            return {'ok': False, 'versions': len(rows), 'error': 'missing head anchor'}
        if not rows or head[0] != len(rows) or head[1] != prev:
            return {'ok': False, 'versions': len(rows), 'error': 'head anchor mismatch (tail altered or removed)'}
    return {'ok': True, 'versions': len(rows), 'error': None}


def _require_intact(db, project_id):
    if not _verify(db, project_id)['ok']:
        raise ContractError('context chain corrupted')


def save(store, project_id, notes, author, *, conn=None):
    """Append a new context version. Returns {'version', 'digest'}."""
    _check_project(project_id)
    body = _validate(notes, author)
    with _scope(store, conn) as db:
        if conn is not None and not db.in_transaction:
            raise ContractError('project context requires active transaction')
        _ensure(db)
        _require_intact(db, project_id)
        row = db.execute('SELECT version, digest FROM contract_project_context WHERE project_id=? '
                         'ORDER BY version DESC LIMIT 1', (project_id,)).fetchone()
        version, prev = (row[0] + 1, row[1]) if row else (1, None)
        created = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        digest = _entry_digest(project_id, version, prev, body, author.strip(), created)
        db.execute('INSERT INTO contract_project_context VALUES(?,?,?,?,?,?,?)',
                   (project_id, version, digest, prev, body, author.strip(), created))
        db.execute('INSERT OR REPLACE INTO contract_project_context_head VALUES(?,?,?)',
                   (project_id, version, digest))
    return {'version': version, 'digest': digest}


def _row(r):
    return {'project_id': r[0], 'version': r[1], 'digest': r[2], 'prev_digest': r[3],
            'notes': json.loads(r[4]), 'author': r[5], 'created_at': r[6]}


_COLS = 'project_id,version,digest,prev_digest,body,author,created_at'


def latest(store, project_id, *, conn=None):
    """Most recent version or None (chain verified; no DDL)."""
    _check_project(project_id)
    with _scope(store, conn) as db:
        _require_intact(db, project_id)
        if not _has_table(db, 'contract_project_context'):
            return None
        r = db.execute('SELECT %s FROM contract_project_context WHERE project_id=? '
                       'ORDER BY version DESC LIMIT 1' % _COLS, (project_id,)).fetchone()
    return _row(r) if r else None


def get(store, project_id, version, *, conn=None):
    _check_project(project_id)
    if type(version) is not int:
        raise ContractError('version must be int')
    with _scope(store, conn) as db:
        _require_intact(db, project_id)
        r = None
        if _has_table(db, 'contract_project_context'):
            r = db.execute('SELECT %s FROM contract_project_context WHERE project_id=? AND version=?' % _COLS,
                           (project_id, version)).fetchone()
    if r is None:
        raise ContractError('context version not found')
    return _row(r)


def history(store, project_id, *, conn=None):
    """All versions ascending (version, digest, prev_digest, author, created_at; no notes)."""
    _check_project(project_id)
    with _scope(store, conn) as db:
        if not _has_table(db, 'contract_project_context'):
            return []
        rows = db.execute('SELECT version,digest,prev_digest,author,created_at FROM contract_project_context '
                          'WHERE project_id=? ORDER BY version', (project_id,)).fetchall()
    return [dict(version=r[0], digest=r[1], prev_digest=r[2], author=r[3], created_at=r[4]) for r in rows]


def verify_chain(store, project_id, *, conn=None):
    """Recompute every digest and link and compare with the head anchor. Returns {'ok','versions','error'}."""
    _check_project(project_id)
    with _scope(store, conn) as db:
        return _verify(db, project_id)


def briefing(store, project_id, *, recent=5, conn=None):
    """Deterministic engine-derived resume summary plus latest context; carries its own digest."""
    _check_project(project_id)
    if type(recent) is not int or not 0 <= recent <= 100:
        raise ContractError('recent must be int between 0 and 100')
    with _scope(store, conn) as db:
        _require_intact(db, project_id)
        catalog = store.catalog(db)
        acc_rows = []
        if _has_table(db, 'contract_acceptances'):
            acc_rows = db.execute('SELECT object_id,revision,basis,created_at FROM contract_acceptances '
                                  'ORDER BY created_at, object_id, revision').fetchall()
    mine = {i: e for i, e in catalog.items() if e['data'].get('project_id') == project_id}
    tasks, attempts, evidence, checkpoints = {}, [], {}, []
    for ident, e in sorted(mine.items()):
        d, kind = e['data'], e['kind']
        if kind == 'Task':
            tasks[d['state']] = tasks.get(d['state'], 0) + 1
        elif kind == 'Attempt' and d['state'] in OPEN_ATTEMPT_STATES:
            attempts.append({'id': ident, 'task_id': d['task_id'], 'number': d['number'],
                             'state': d['state'], 'checkpoint_ref': d.get('checkpoint_ref')})
        elif kind == 'Evidence':
            key = '%s:%s' % (d['kind'], d['result'])
            evidence[key] = evidence.get(key, 0) + 1
        elif kind == 'Artifact' and d['kind'] == 'checkpoint':
            checkpoints.append({'id': ident, 'attempt_id': d['attempt_id'], 'task_id': d['task_id'],
                                'created_at': d['created_at']})
    checkpoints.sort(key=lambda c: (c['created_at'], c['id']))
    decisions = []
    for oid, revision, basis, created in acc_rows:
        if oid in mine:
            try:
                b = json.loads(basis)
            except (TypeError, ValueError):
                raise ContractError('acceptance basis corrupted') from None
            ids = b.get('evidence_ids', []) if type(b) is dict else None
            if type(b) is not dict or type(ids) is not list or any(type(i) is not str for i in ids):
                raise ContractError('acceptance basis corrupted')
            decisions.append({'object_id': oid, 'kind': mine[oid]['kind'], 'revision': revision,
                              'decided_at': created, 'gate': b.get('gate'), 'evidence_ids': sorted(ids)})
    ctx = latest(store, project_id, conn=conn)
    body = {'project_id': project_id, 'tasks_by_state': dict(sorted(tasks.items())),
            'open_attempts': attempts, 'recent_decisions': (decisions[-recent:] if recent else []),
            'recent_checkpoints': (checkpoints[-recent:] if recent else []), 'evidence': dict(sorted(evidence.items())),
            'context': None if ctx is None else {'version': ctx['version'], 'digest': ctx['digest'],
                                                 'author': ctx['author'], 'notes': ctx['notes']}}
    return {'briefing': body, 'digest': _sha(encode(body))}
