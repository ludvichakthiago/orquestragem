"""Attempt lifecycle for admitted tasks: open, confirm dispatch, fence, outbox, handoff.

The engine records intent before any provider effect and confirmation after it.
Nothing here talks to a provider; callers perform effects between the calls.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import uuid

try:
    from .contracts import ContractError
    from . import checkpoints, roles
except ImportError:
    from contracts import ContractError
    import checkpoints
    import roles

OPEN_STATES = {'prepared', 'dispatched', 'running', 'unknown', 'reported'}
LIVE_STATES = {'dispatched', 'running'}


def _uuid(value, label):
    try:
        if type(value) is not str or str(uuid.UUID(value)) != value:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ContractError(label + ' must be a canonical UUID') from None


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _scope(store, conn):
    return store.transaction() if conn is None else nullcontext(conn)


def _task(catalog, project_id, task_id):
    entry = catalog.get(task_id)
    if not entry or entry['kind'] != 'Task' or entry['data']['project_id'] != project_id:
        raise ContractError('task missing or outside project')
    return entry['data']


def _attempts(catalog, task_id):
    return sorted((e['data'] for e in catalog.values()
                   if e['kind'] == 'Attempt' and e['data']['task_id'] == task_id),
                  key=lambda a: a['number'])


def _same_request(attempt, task_id, executor, input_digest):
    return (attempt['task_id'] == task_id and attempt['executor'] == executor
            and attempt['input_digest'] == input_digest)


def open_attempt(store, project_id, task_id, *, executor, request_id, input_digest,
                 expected_task_revision, verified_family=None, conn=None):
    """Create one prepared Attempt for a running task and consume one retry.

    verified_family is the registry family of an executor the caller AUTHENTICATED; it is kept in
    the Attempt and is mandatory for security tasks (a declared name is never enough there).

    Replay with the same request_id returns the original Attempt without
    consuming budget. A different request under the same key is refused.
    """
    for value, label in ((project_id, 'project_id'), (task_id, 'task_id'), (request_id, 'request_id')):
        _uuid(value, label)
    with _scope(store, conn) as db:
        catalog = store.catalog(db)
        task = _task(catalog, project_id, task_id)
        for entry in catalog.values():
            previous = entry['data']
            if (entry['kind'] == 'Attempt' and previous['project_id'] == project_id
                    and previous['idempotency_key'] == request_id):
                if not _same_request(previous, task_id, executor, input_digest):
                    raise ContractError('request_id already used with different arguments')
                return {'attempt': previous, 'task_revision': task['revision'], 'replay': True}
        if task['state'] != 'running':
            raise ContractError('attempts require an admitted running task')
        if not isinstance(executor, dict):
            raise ContractError('executor must be an object')
        roles.check_family(verified_family)
        declared = roles.family_of(executor.get('agent'), executor.get('model'))
        ok, why = roles.author_allowed(roles.role_of(task),
                                       verified_family if verified_family is not None else declared,
                                       verified=verified_family is not None)
        if ok and roles.role_of(task) == 'security' and not roles.security_model_matches(
                executor.get('model'), verified_family):
            ok, why = False, 'security model must classify exactly as the registered executor family'
        if ok and verified_family is not None and declared in roles.LOCAL_FAMILIES \
                and verified_family not in roles.LOCAL_FAMILIES:
            ok, why = False, 'declared model is local but the registered family is not'
        if not ok:
            raise ContractError(why)
        if task['revision'] != expected_task_revision:
            raise ContractError('task revision conflict')
        existing = _attempts(catalog, task_id)
        if any(a['state'] in OPEN_STATES for a in existing):
            raise ContractError('task already has an open attempt')
        budget = task['retry_budget']
        if budget['used_attempts'] >= budget['max_attempts']:
            raise ContractError('retry budget exhausted')
        number = (existing[-1]['number'] if existing else 0) + 1
        task = dict(task, revision=task['revision'] + 1,
                    retry_budget=dict(budget, used_attempts=budget['used_attempts'] + 1))
        task = store.update('Task', task, expected_revision=expected_task_revision, conn=db)
        attempt = store.insert('Attempt', dict(
            schema_version=1, id=str(uuid.uuid4()), project_id=project_id, created_at=_now(),
            task_id=task_id, number=number, executor=dict(executor), state='prepared',
            fencing_token=0, idempotency_key=request_id, input_digest=input_digest,
            provider_refs={}, revision=1,
            **({'extensions': {roles.EXECUTOR_FAMILY_KEY: verified_family}} if verified_family else {})),
            conn=db)
        return {'attempt': attempt, 'task_revision': task['revision'], 'replay': False}


def confirm_dispatch(store, attempt_id, *, expected_revision, provider_refs, conn=None):
    """Record provider references and move prepared->dispatched atomically.

    Call only after the provider acknowledged the work; a crash before this call
    leaves the Attempt prepared, never falsely dispatched.
    """
    if type(provider_refs) is not dict or not provider_refs:
        raise ContractError('provider references required')
    with _scope(store, conn) as db:
        attempt = store.get(attempt_id, db)
        if attempt['state'] != 'prepared' or attempt['revision'] != expected_revision:
            raise ContractError('dispatch requires prepared attempt at expected revision')
        updated = dict(attempt, revision=attempt['revision'] + 1,
                       provider_refs=dict(attempt['provider_refs'], **provider_refs))
        updated = store.update('Attempt', updated, expected_revision=expected_revision, conn=db)
        store.transition('Attempt', attempt_id, 'dispatched', updated['revision'], conn=db)
        return store.get(attempt_id, db)


def fence(store, attempt_id, token, *, conn=None):
    """Return the Attempt only if token is its current lease and it is still live.

    Results, effects and heartbeats from a replaced or finished executor fail here.
    """
    if type(token) is not int or token <= 0:
        raise ContractError('positive fencing token required')
    with _scope(store, conn) as db:
        attempt = store.get(attempt_id, db)
        if attempt['state'] not in LIVE_STATES or attempt['fencing_token'] != token:
            raise ContractError('stale or unauthorized attempt')
        return attempt


def report(store, attempt_id, token, *, conn=None):
    """Accept a worker report as 'reported'. This is never approval or completion."""
    with _scope(store, conn) as db:
        attempt = fence(store, attempt_id, token, conn=db)
        if attempt['state'] == 'dispatched':
            attempt = store.transition('Attempt', attempt_id, 'running', attempt['revision'], conn=db)
        return store.transition('Attempt', attempt_id, 'reported', attempt['revision'], conn=db)


def _outbox(db):
    db.execute('CREATE TABLE IF NOT EXISTS contract_outbox(effect_id TEXT PRIMARY KEY, '
               'attempt_id TEXT NOT NULL, fencing_token INTEGER NOT NULL, kind TEXT NOT NULL, '
               'request TEXT NOT NULL, status TEXT NOT NULL, detail TEXT)')


def begin_effect(store, attempt_id, token, effect_id, kind, request, *, conn=None):
    """Write intent before an external effect. A pending replay means: do not repeat."""
    _uuid(effect_id, 'effect_id')
    if type(kind) is not str or not kind.strip():
        raise ContractError('effect kind required')
    raw = json.dumps(request, sort_keys=True, separators=(',', ':'), allow_nan=False)
    with _scope(store, conn) as db:
        _outbox(db)
        row = db.execute('SELECT attempt_id,kind,request,status FROM contract_outbox WHERE effect_id=?',
                         (effect_id,)).fetchone()
        if row:
            if (row[0], row[1], row[2]) != (attempt_id, kind, raw):
                raise ContractError('effect identity conflict')
            return {'effect_id': effect_id, 'status': row[3], 'replay': True}
        fence(store, attempt_id, token, conn=db)
        db.execute('INSERT INTO contract_outbox VALUES(?,?,?,?,?,?,NULL)',
                   (effect_id, attempt_id, token, kind, raw, 'pending'))
        return {'effect_id': effect_id, 'status': 'pending', 'replay': False}


def finish_effect(store, attempt_id, token, effect_id, status, detail='', *, conn=None):
    """Record the outcome of an effect; only the fenced live executor may do so."""
    if status not in ('confirmed', 'failed'):
        raise ContractError('effect status must be confirmed or failed')
    with _scope(store, conn) as db:
        _outbox(db)
        fence(store, attempt_id, token, conn=db)
        count = db.execute("UPDATE contract_outbox SET status=?,detail=? WHERE effect_id=? "
                           "AND attempt_id=? AND fencing_token=? AND status='pending'",
                           (status, detail, effect_id, attempt_id, token)).rowcount
        if count != 1:
            raise ContractError('no pending effect for this attempt and token')
        return {'effect_id': effect_id, 'status': status}


def reconcile_effect(store, effect_id, status, evidence, *, conn=None):
    """Engine-only resolution of an uncertain effect, requiring verified evidence."""
    if status not in ('confirmed', 'failed') or type(evidence) is not str or not evidence.strip():
        raise ContractError('reconciliation requires status and evidence')
    with _scope(store, conn) as db:
        _outbox(db)
        count = db.execute("UPDATE contract_outbox SET status=?,detail=? WHERE effect_id=? "
                           "AND status='pending'", (status, 'reconciled: ' + evidence, effect_id)).rowcount
        if count != 1:
            raise ContractError('no pending effect to reconcile')
        return {'effect_id': effect_id, 'status': status}


def pending_effects(store, attempt_id, *, conn=None):
    with _scope(store, conn) as db:
        _outbox(db)
        return [r[0] for r in db.execute("SELECT effect_id FROM contract_outbox WHERE attempt_id=? "
                                         "AND status='pending' ORDER BY effect_id", (attempt_id,))]


def replace_executor(store, project_id, task_id, *, new_executor, request_id, reason,
                     input_digest, fallback_context=None, verified_family=None, conn=None):
    """Continue a task on another agent/model, e.g. after quota exhaustion.

    One transaction: cancel the open Attempt, open the next one and carry the
    checkpoint over, so the new executor resumes from persisted state. Refused
    while the old Attempt has uncertain external effects.
    """
    if type(reason) is not str or not reason.strip():
        raise ContractError('replacement requires a reason')
    for value, label in ((project_id, 'project_id'), (task_id, 'task_id'), (request_id, 'request_id')):
        _uuid(value, label)
    with _scope(store, conn) as db:
        catalog = store.catalog(db)
        task = _task(catalog, project_id, task_id)
        for entry in catalog.values():
            previous = entry['data']
            if (entry['kind'] == 'Attempt' and previous['project_id'] == project_id
                    and previous['idempotency_key'] == request_id):
                if not _same_request(previous, task_id, new_executor, input_digest):
                    raise ContractError('request_id already used with different arguments')
                return {'attempt': previous, 'task_revision': task['revision'], 'replay': True}
        old = [a for a in _attempts(catalog, task_id) if a['state'] in OPEN_STATES - {'reported'}]
        if task['state'] != 'running' or len(old) != 1:
            raise ContractError('replacement requires a running task with exactly one open attempt')
        old = old[0]
        if pending_effects(store, old['id'], conn=db):
            raise ContractError('pending external effects require reconciliation first')
        context = checkpoints.load(store, old['id'], conn=db) if old.get('checkpoint_ref') else fallback_context
        if context is None:
            raise ContractError('no checkpoint or fallback context to hand off')
        store.transition('Attempt', old['id'], 'cancelled', old['revision'], reason=reason,
                         reconciliation=reason, conn=db)
        opened = open_attempt(store, project_id, task_id, executor=new_executor, request_id=request_id,
                              input_digest=input_digest, expected_task_revision=task['revision'],
                              verified_family=verified_family, conn=db)
        checkpoints.save(store, opened['attempt']['id'], context,
                         expected_revision=opened['attempt']['revision'], conn=db)
        opened['attempt'] = store.get(opened['attempt']['id'], db)
        return opened
