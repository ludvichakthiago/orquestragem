"""Transactional, immutable recovery context. Never dispatches or approves work."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import uuid

try:
    from .contracts import ContractError
except ImportError:
    from contracts import ContractError


@contextmanager
def _transaction(store, conn):
    if conn is None:
        with store.transaction() as own:
            yield own
        return
    if not conn.in_transaction:
        raise ContractError('checkpoint requires active transaction')
    name = 'checkpoint_' + uuid.uuid4().hex
    conn.execute('SAVEPOINT ' + name)
    try:
        yield conn
    except BaseException:
        conn.execute('ROLLBACK TO ' + name)
        raise
    finally:
        conn.execute('RELEASE ' + name)


def _attempt(catalog, ident):
    entry = catalog.get(ident)
    if not entry or entry['kind'] != 'Attempt':
        raise ContractError('checkpoint attempt missing')
    return entry['data']


def _encode(context, attempt, catalog):
    fields = {'objective', 'completed', 'pending', 'constraints', 'artifact_ids'}
    if type(context) is not dict or set(context) != fields:
        raise ContractError('invalid checkpoint context fields')
    if type(context['objective']) is not str or not context['objective'].strip():
        raise ContractError('checkpoint objective required')
    for key in fields - {'objective'}:
        values = context[key]
        if type(values) is not list or any(type(x) is not str or not x.strip() for x in values):
            raise ContractError('checkpoint lists require nonempty strings')
    for ident in context['artifact_ids']:
        try:
            if str(uuid.UUID(ident)) != ident:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ContractError('checkpoint artifact id invalid') from None
        entry = catalog.get(ident)
        if (not entry or entry['kind'] != 'Artifact'
                or entry['data']['task_id'] != attempt['task_id']
                or entry['data']['project_id'] != attempt['project_id']):
            raise ContractError('checkpoint artifact scope mismatch')
    try:
        raw = json.dumps({'schema_version': 1, 'context': context}, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':'), allow_nan=False)
        if len(raw.encode('utf-8')) > 65536:
            raise ContractError('checkpoint context exceeds 64 KiB')
    except (ValueError, UnicodeError) as exc:
        raise ContractError('invalid checkpoint encoding') from exc
    return raw


def save(store, attempt_id, context, *, expected_revision, conn=None):
    with _transaction(store, conn) as db:
        catalog = store.catalog(db)
        attempt = _attempt(catalog, attempt_id)
        if (type(expected_revision) is not int or attempt['revision'] != expected_revision
                or attempt['state'] not in {'prepared', 'dispatched', 'running', 'unknown'}):
            raise ContractError('checkpoint state or revision conflict')
        raw = _encode(context, attempt, catalog)
        digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()
        ident = str(uuid.uuid5(uuid.UUID(attempt_id), digest))
        db.execute('CREATE TABLE IF NOT EXISTS contract_checkpoints(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        existing = db.execute('SELECT data FROM contract_checkpoints WHERE id=?', (ident,)).fetchone()
        if existing and existing[0] != raw:
            raise ContractError('checkpoint content conflict')
        if ident in catalog:
            artifact = catalog[ident]['data']
            if (catalog[ident]['kind'] != 'Artifact' or artifact.get('kind') != 'checkpoint'
                    or artifact.get('digest') != {'algorithm': 'sha256', 'value': digest}
                    or artifact.get('attempt_id') != attempt_id):
                raise ContractError('checkpoint identity conflict')
        else:
            artifact = dict(schema_version=1, id=ident, project_id=attempt['project_id'],
                            created_at=datetime.now(timezone.utc).isoformat(),
                            task_id=attempt['task_id'], attempt_id=attempt_id,
                            kind='checkpoint', location='checkpoint/' + ident,
                            digest={'algorithm': 'sha256', 'value': digest}, author_id='engine')
            store.insert('Artifact', artifact, conn=db)
        db.execute('INSERT OR IGNORE INTO contract_checkpoints VALUES(?,?)', (ident, raw))
        if attempt.get('checkpoint_ref') != ident:
            attempt.update(checkpoint_ref=ident, revision=expected_revision + 1)
            store.update('Attempt', attempt, expected_revision=expected_revision, conn=db)
        return artifact


def load(store, attempt_id, *, conn=None):
    with _transaction(store, conn) as db:
        catalog = store.catalog(db)
        attempt = _attempt(catalog, attempt_id)
        ident = attempt.get('checkpoint_ref')
        entry = catalog.get(ident)
        if not entry or entry['kind'] != 'Artifact':
            raise ContractError('checkpoint missing')
        artifact = entry['data']
        if (artifact.get('kind') != 'checkpoint' or artifact.get('task_id') != attempt['task_id']
                or artifact.get('project_id') != attempt['project_id']
                or artifact.get('attempt_id') != attempt_id
                or artifact.get('location') != 'checkpoint/' + ident):
            raise ContractError('checkpoint scope mismatch')
        try:
            row = db.execute('SELECT data FROM contract_checkpoints WHERE id=?', (ident,)).fetchone()
            if not row:
                raise ContractError('checkpoint payload missing')
            if len(row[0].encode('utf-8')) > 65536:
                raise ContractError('checkpoint payload oversized')
            payload = json.loads(row[0])
            if (type(payload) is not dict or set(payload) != {'schema_version', 'context'}
                    or type(payload['schema_version']) is not int or payload['schema_version'] != 1):
                raise ContractError('unsupported checkpoint schema')
            context = payload['context']
        except (ValueError, UnicodeError) as exc:
            raise ContractError('checkpoint payload invalid') from exc
        raw = _encode(context, attempt, catalog)
        digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()
        if (artifact['digest'] != {'algorithm': 'sha256', 'value': digest}
                or str(uuid.uuid5(uuid.UUID(attempt_id), digest)) != ident):
            raise ContractError('checkpoint integrity mismatch')
        return context
