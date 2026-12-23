"""Global resource policy: VRAM/RAM/token reservations per Attempt.

Reservations are recorded transactionally before a provider effect. Local
heavy models run alone; models with VRAM never overlap a heavy one.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import json

try:
    from .contracts import ContractError
except ImportError:
    from contracts import ContractError

LIMITS = {'vram_mb': 24576, 'ram_mb': 32768, 'vram_reserve_mb': 2048,
          'ram_reserve_mb': 4096, 'tokens_per_task': 200000}
# model: (vram_mb, ram_mb, heavy)
MODEL_PROFILES = {
    'qwen3.8:27b': (21000, 4000, True),
    'qwen2.5-coder:14b': (10500, 3000, False),
    'gemma4:12b': (9500, 3000, False),
    'qwen3.5:9b': (7800, 2500, False),
    'qwen3.5:4b': (4200, 2000, False),
}
EXTERNAL_PROFILE = (0, 500, False)
WARN_RATIO = 0.8


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _scope(store, conn):
    return store.transaction() if conn is None else nullcontext(conn)


def _limits(limits):
    merged = dict(LIMITS)
    if limits:
        merged.update(limits)
    return merged


def usable(limits=None):
    lim = _limits(limits)
    return (lim['vram_mb'] - lim['vram_reserve_mb'], lim['ram_mb'] - lim['ram_reserve_mb'])


def profile(model):
    return MODEL_PROFILES.get(model, EXTERNAL_PROFILE)


def _ensure(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS contract_resources('
                 'request_id TEXT PRIMARY KEY, project_id TEXT, attempt_id TEXT NOT NULL, '
                 'model TEXT NOT NULL, vram_mb INTEGER NOT NULL, ram_mb INTEGER NOT NULL, '
                 'tokens INTEGER NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0, '
                 "status TEXT NOT NULL CHECK(status IN ('active','released')), "
                 'request TEXT NOT NULL, created_at TEXT NOT NULL)')


def _receipt(row, replay=False):
    return {'request_id': row[0], 'project_id': row[1], 'attempt_id': row[2], 'model': row[3],
            'vram_mb': row[4], 'ram_mb': row[5], 'tokens': row[6], 'tokens_used': row[7],
            'status': row[8], 'created_at': row[9], 'replay': replay}


COLS = ('request_id, project_id, attempt_id, model, vram_mb, ram_mb, tokens, tokens_used, '
        'status, created_at')


def _text(value, label):
    if type(value) is not str or not value:
        raise ContractError(label + ' must be a non-empty string')


def reserve(store, project_id, attempt_id, request_id, *, model, tokens, limits=None, conn=None):
    for value, label in ((project_id, 'project_id'), (attempt_id, 'attempt_id'),
                         (request_id, 'request_id'), (model, 'model')):
        _text(value, label)
    if type(tokens) is not int or tokens <= 0:
        raise ContractError('tokens must be a positive integer')
    lim = _limits(limits)
    request = json.dumps({'project_id': project_id, 'attempt_id': attempt_id,
                          'model': model, 'tokens': tokens}, sort_keys=True)
    vram, ram, heavy = profile(model)
    with _scope(store, conn) as db:
        _ensure(db)
        prior = db.execute('SELECT request, ' + COLS + ' FROM contract_resources '
                           'WHERE request_id=?', (request_id,)).fetchone()
        if prior:
            if prior[0] != request:
                raise ContractError('request_id already used with different arguments')
            return _receipt(prior[1:], replay=True)
        if tokens > lim['tokens_per_task']:
            raise ContractError('tokens exceed per-task limit of %d' % lim['tokens_per_task'])
        active = db.execute("SELECT attempt_id, model, vram_mb, ram_mb FROM contract_resources "
                            "WHERE status='active'").fetchall()
        if any(row[0] == attempt_id for row in active):
            raise ContractError('attempt already holds an active reservation')
        local = [r for r in active if r[2] > 0]
        if heavy and local:
            raise ContractError('heavy model needs exclusive GPU; another local model is reserved')
        if vram > 0 and any(profile(r[1])[2] for r in local):
            raise ContractError('a heavy model is reserved; local models must wait')
        max_vram, max_ram = usable(lim)
        if sum(r[2] for r in active) + vram > max_vram:
            raise ContractError('VRAM limit exceeded: %d MB usable' % max_vram)
        if sum(r[3] for r in active) + ram > max_ram:
            raise ContractError('RAM limit exceeded: %d MB usable' % max_ram)
        created = _now()
        db.execute('INSERT INTO contract_resources(request_id, project_id, attempt_id, model, '
                   "vram_mb, ram_mb, tokens, tokens_used, status, request, created_at) "
                   "VALUES(?,?,?,?,?,?,?,0,'active',?,?)",
                   (request_id, project_id, attempt_id, model, vram, ram, tokens, request, created))
        row = db.execute('SELECT ' + COLS + ' FROM contract_resources WHERE request_id=?',
                         (request_id,)).fetchone()
        return _receipt(row)


def release(store, attempt_id, *, conn=None):
    """Mark the attempt's active reservation released. Idempotent; returns rows changed."""
    _text(attempt_id, 'attempt_id')
    with _scope(store, conn) as db:
        _ensure(db)
        return db.execute("UPDATE contract_resources SET status='released' "
                          "WHERE attempt_id=? AND status='active'", (attempt_id,)).rowcount


def usage(store, *, limits=None, conn=None):
    max_vram, max_ram = usable(limits)
    with _scope(store, conn) as db:
        _ensure(db)
        rows = db.execute('SELECT ' + COLS + " FROM contract_resources WHERE status='active' "
                          'ORDER BY created_at, request_id').fetchall()
    active = [_receipt(r) for r in rows]
    vram_used = sum(r['vram_mb'] for r in active)
    ram_used = sum(r['ram_mb'] for r in active)
    return {'vram_used_mb': vram_used, 'ram_used_mb': ram_used,
            'vram_free_mb': max_vram - vram_used, 'ram_free_mb': max_ram - ram_used,
            'active': active, 'tokens_reserved': sum(r['tokens'] for r in active)}


def charge_tokens(store, attempt_id, tokens, *, conn=None):
    """Add spent tokens to the active reservation; warn at >=80% of the reserved amount."""
    _text(attempt_id, 'attempt_id')
    if type(tokens) is not int or tokens < 0:
        raise ContractError('tokens must be a non-negative integer')
    with _scope(store, conn) as db:
        _ensure(db)
        row = db.execute("SELECT request_id, tokens, tokens_used FROM contract_resources "
                         "WHERE attempt_id=? AND status='active'", (attempt_id,)).fetchone()
        if not row:
            raise ContractError('no active reservation for attempt')
        used = row[2] + tokens
        if used > row[1]:
            raise ContractError('token budget exceeded: %d of %d' % (used, row[1]))
        db.execute('UPDATE contract_resources SET tokens_used=? WHERE request_id=?',
                   (used, row[0]))
        return {'attempt_id': attempt_id, 'tokens': row[1], 'tokens_used': used,
                'remaining': row[1] - used, 'warn': used >= WARN_RATIO * row[1]}
