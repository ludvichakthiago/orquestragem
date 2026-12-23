"""Per-task execution metrics: latency, outcome, tokens and cost per Attempt.

Records are idempotent by request_id and written in one transaction.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import math

try:
    from .contracts import ContractError
except ImportError:
    from contracts import ContractError

OUTCOMES = ('success', 'failed', 'timeout', 'refused')
FAILURES = ('failed', 'timeout', 'refused')


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _scope(store, conn):
    return store.transaction() if conn is None else nullcontext(conn)


def _ensure(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS contract_task_metrics('
                 'request_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, attempt_id TEXT NOT NULL, '
                 'latency_ms INTEGER NOT NULL, outcome TEXT NOT NULL, tokens INTEGER NOT NULL, '
                 'model TEXT NOT NULL, cost_micro_usd INTEGER NOT NULL, '
                 'request TEXT NOT NULL, created_at TEXT NOT NULL)')


def _text(value, label):
    if type(value) is not str or not value:
        raise ContractError(label + ' must be a non-empty string')


def _count(value, label):
    if type(value) is not int or not 0 <= value <= 10**15:
        raise ContractError(label + ' must be an integer between 0 and 10**15')


def record(store, task_id, attempt_id, *, latency_ms, outcome, tokens, model,
           cost_micro_usd=0, request_id, conn=None):
    for value, label in ((task_id, 'task_id'), (attempt_id, 'attempt_id'),
                         (model, 'model'), (request_id, 'request_id')):
        _text(value, label)
    _count(latency_ms, 'latency_ms')
    _count(tokens, 'tokens')
    _count(cost_micro_usd, 'cost_micro_usd')
    if type(outcome) is not str or outcome not in OUTCOMES:
        raise ContractError('outcome must be one of ' + ', '.join(OUTCOMES))
    request = json.dumps({'task_id': task_id, 'attempt_id': attempt_id, 'latency_ms': latency_ms,
                          'outcome': outcome, 'tokens': tokens, 'model': model,
                          'cost_micro_usd': cost_micro_usd}, sort_keys=True)
    with _scope(store, conn) as db:
        _ensure(db)
        prior = db.execute('SELECT request, created_at FROM contract_task_metrics '
                           'WHERE request_id=?', (request_id,)).fetchone()
        if prior:
            if prior[0] != request:
                raise ContractError('request_id already used with different arguments')
            return {'request_id': request_id, 'created_at': prior[1], 'replay': True}
        created = _now()
        db.execute('INSERT INTO contract_task_metrics VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (request_id, task_id, attempt_id, latency_ms, outcome, tokens, model,
                    cost_micro_usd, request, created))
        return {'request_id': request_id, 'created_at': created, 'replay': False}


def _p95(values):
    ordered = sorted(values)
    return ordered[max(math.ceil(0.95 * len(ordered)) - 1, 0)]


def summary(store, task_id=None, *, conn=None):
    """Return {task_id: stats}; a given task_id yields only that task (empty if unknown)."""
    if task_id is not None:
        _text(task_id, 'task_id')
    with _scope(store, conn) as db:
        _ensure(db)
        sql = 'SELECT task_id, latency_ms, outcome, tokens, cost_micro_usd FROM contract_task_metrics'
        args = ()
        if task_id is not None:
            sql += ' WHERE task_id=?'
            args = (task_id,)
        rows = db.execute(sql + ' ORDER BY task_id, created_at, request_id', args).fetchall()
    grouped = {}
    for tid, latency, outcome, tokens, cost in rows:
        grouped.setdefault(tid, []).append((latency, outcome, tokens, cost))
    result = {}
    for tid, items in grouped.items():
        lat = [i[0] for i in items]
        fails = sum(1 for i in items if i[1] in FAILURES)
        result[tid] = {'attempts': len(items), 'failures': fails,
                       'latency_total_ms': sum(lat), 'latency_avg_ms': sum(lat) / len(lat),
                       'latency_p95_ms': _p95(lat), 'tokens': sum(i[2] for i in items),
                       'cost_micro_usd': sum(i[3] for i in items),
                       'failure_rate': fails / len(items)}
    return result
