"""Atomic scheduler reservations with durable idempotent receipts; no dispatch."""
import json
import uuid

try:
    from .contracts import ContractError
    from . import task_scheduler
except ImportError:
    from contracts import ContractError
    import task_scheduler


def _uuid(value):
    try:
        if type(value) is not str or str(uuid.UUID(value)) != value:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ContractError('canonical UUID required') from None


def admit(store, project_id, task_id, *, expected_revision, request_id, max_parallel=1):
    """Reserve ready->running and receipt in one serialized database transaction.

    A replay returns the original admission receipt, not a fresh execution claim.
    The caller must never use a replay to repeat a provider effect.
    """
    for value in (project_id, task_id, request_id):
        _uuid(value)
    if type(expected_revision) is not int or expected_revision < 1:
        raise ContractError('positive expected revision required')
    if type(max_parallel) is not int or not 1 <= max_parallel <= 32:
        raise ContractError('max_parallel must be an integer from 1 to 32')
    request = json.dumps(dict(project_id=project_id, task_id=task_id,
                              expected_revision=expected_revision, max_parallel=max_parallel),
                         sort_keys=True, separators=(',', ':'))
    with store.transaction() as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS contract_admissions('
                     'request_id TEXT PRIMARY KEY, request TEXT NOT NULL, result TEXT NOT NULL)')
        previous = conn.execute('SELECT request,result FROM contract_admissions WHERE request_id=?',
                                (request_id,)).fetchone()
        if previous:
            if previous[0] != request:
                raise ContractError('admission request identity conflict')
            return json.loads(previous[1])
        preview = task_scheduler.plan(store, project_id, max_parallel=max_parallel, conn=conn)
        if task_id not in preview['ready']:
            raise ContractError('task not admissible under current dependencies/capacity')
        task = store.get(task_id, conn)
        if task['project_id'] != project_id or task['revision'] != expected_revision:
            raise ContractError('admission project or revision conflict')
        updated = store.transition('Task', task_id, 'running', expected_revision=expected_revision,
                                   conn=conn)
        result = dict(task_id=task_id, state=updated['state'], revision=updated['revision'],
                      request_id=request_id)
        conn.execute('INSERT INTO contract_admissions VALUES(?,?,?)',
                     (request_id, request, json.dumps(result, sort_keys=True, separators=(',', ':'))))
        return result
