"""Additive transactional contract storage; no external dispatches or migrations."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from functools import wraps
from inspect import signature
from pathlib import Path
import sqlite3
from uuid import uuid4

try:
    from .contracts import validate, ContractError
    from .contract_transitions import validate_transition
except ImportError:
    from contracts import validate, ContractError
    from contract_transitions import validate_transition


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False)


def atomic_operation(method):
    """Keep an operation atomic even if its caller catches an exception."""
    spec = signature(method)

    @wraps(method)
    def wrapped(*args, **kwargs):
        bound = spec.bind(*args, **kwargs)
        conn = bound.arguments.get('conn')
        if conn is None:
            return method(*args, **kwargs)
        if not conn.in_transaction:
            raise ContractError('external connection requires active transaction')
        name = 'contract_' + uuid4().hex
        conn.execute('SAVEPOINT ' + name)
        try:
            result = method(*args, **kwargs)
        except BaseException:
            conn.execute('ROLLBACK TO ' + name)
            conn.execute('RELEASE ' + name)
            raise
        conn.execute('RELEASE ' + name)
        return result
    return wrapped


class Store:
    def __init__(self, path, conn=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if conn is not None:
            self.initialize(conn)
            return
        with self.transaction() as conn:
            self.initialize(conn)

    def initialize(self, conn):
        conn.execute('CREATE TABLE IF NOT EXISTS contract_schema(version INTEGER PRIMARY KEY)')
        versions = [row[0] for row in conn.execute('SELECT version FROM contract_schema')]
        if versions and versions != [1]:
            raise ContractError('unsupported storage version')
        conn.execute('INSERT OR IGNORE INTO contract_schema VALUES(1)')
        conn.execute('CREATE TABLE IF NOT EXISTS contract_objects(id TEXT PRIMARY KEY, kind TEXT NOT NULL, project TEXT NOT NULL, revision INTEGER, data TEXT NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS contract_sequences(project TEXT PRIMARY KEY, value INTEGER NOT NULL)')

    @contextmanager
    def transaction(self):
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA synchronous=FULL')
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def catalog(self, conn=None):
        if conn is None:
            with self.transaction() as own:
                return self.catalog(own)
        return {row[0]: {'kind': row[1], 'data': json.loads(row[2])}
                for row in conn.execute('SELECT id,kind,data FROM contract_objects')}

    def get(self, ident, conn=None):
        if conn is None:
            with self.transaction() as own:
                return self.get(ident, own)
        row = conn.execute('SELECT data FROM contract_objects WHERE id=?', (ident,)).fetchone()
        if row is None:
            raise ContractError('object not found')
        return json.loads(row[0])

    @atomic_operation
    def insert(self, kind, data, conn=None):
        if conn is None:
            with self.transaction() as own:
                return self.insert(kind, data, own)
        catalog = self.catalog(conn)
        value = validate(kind, data, catalog)
        if value['id'] in catalog:
            return value
        if kind == 'Task' and value['state'] != 'draft':
            raise ContractError('new task must be draft')
        if kind == 'Attempt' and value['state'] != 'prepared':
            raise ContractError('new attempt must be prepared')
        if kind == 'Attempt':
            for entry in catalog.values():
                previous = entry['data']
                if (entry['kind'] == 'Attempt' and previous['project_id'] == value['project_id']
                        and previous['idempotency_key'] == value['idempotency_key']):
                    raise ContractError('idempotency key already belongs to another attempt')
        if kind == 'Event':
            row = conn.execute('SELECT value FROM contract_sequences WHERE project=?', (value['project_id'],)).fetchone()
            expected = (row[0] if row else 0) + 1
            if value['sequence'] != expected:
                raise ContractError('event sequence conflict')
            conn.execute('INSERT INTO contract_sequences VALUES(?,?) ON CONFLICT(project) DO UPDATE SET value=excluded.value', (value['project_id'], expected))
        conn.execute('INSERT INTO contract_objects VALUES(?,?,?,?,?)',
                     (value['id'], kind, value['project_id'], value.get('revision'), encode(value)))
        return value

    @atomic_operation
    def update(self, kind, data, expected_revision, conn=None):
        """CAS metadata update; state changes require transition()."""
        if conn is None:
            with self.transaction() as own:
                return self.update(kind, data, expected_revision, own)
        if kind not in ('Task', 'Attempt') or type(expected_revision) is not int:
            raise ContractError('invalid mutable contract/revision')
        catalog = self.catalog(conn)
        old = self.get(data['id'], conn)
        if catalog[data['id']]['kind'] != kind or old['revision'] != expected_revision:
            raise ContractError('revision conflict')
        if data['state'] != old['state'] or data['revision'] != expected_revision + 1:
            raise ContractError('invalid metadata update')
        if any(data.get(k) != old.get(k) for k in ('id','project_id','created_at','task_id')):
            raise ContractError('identity is immutable')
        if kind == 'Task' and data['retry_budget']['used_attempts'] < old['retry_budget']['used_attempts']:
            raise ContractError('budget cannot decrease')
        if kind == 'Task' and old['state'] != 'draft' and any(
                data.get(k) != old.get(k) for k in ('kind', 'role', 'requirements', 'acceptance_criteria', 'dependencies')):
            raise ContractError('task definition is frozen once it leaves draft')
        if kind == 'Task' and (data['delivery_decision'] != old['delivery_decision'] or
                              data['retry_budget']['max_attempts'] != old['retry_budget']['max_attempts'] or
                              data.get('delivery_approval_ref') != old.get('delivery_approval_ref')):
            raise ContractError('approval and budget policy require dedicated authorization')
        if kind == 'Attempt' and any(data.get(k) != old.get(k) for k in
                ('number','fencing_token','idempotency_key','input_digest','executor','extensions')):
            raise ContractError('attempt execution identity is immutable')
        if kind == 'Attempt' and any(data.get('provider_refs', {}).get(k) != v
                                     for k, v in old['provider_refs'].items()):
            raise ContractError('confirmed provider references are immutable')
        catalog.pop(data['id'])
        value = validate(kind, data, catalog)
        count = conn.execute('UPDATE contract_objects SET revision=?,data=? WHERE id=? AND revision=?',
                             (value['revision'], encode(value), value['id'], expected_revision)).rowcount
        if count != 1:
            raise ContractError('revision conflict')
        return value

    @atomic_operation
    def claim_lease(self, attempt_id, expected_revision, heartbeat_at, lease_expires_at, conn=None):
        """Claim monitoring once, without authorizing executor replacement."""
        if conn is None:
            with self.transaction() as own:
                return self.claim_lease(attempt_id, expected_revision, heartbeat_at, lease_expires_at, own)
        catalog = self.catalog(conn)
        if catalog.get(attempt_id, {}).get('kind') != 'Attempt':
            raise ContractError('attempt missing')
        value = self.get(attempt_id, conn)
        if (value['revision'] != expected_revision or value['state'] not in {'dispatched', 'running'}
                or 'lease_expires_at' in value or 'heartbeat_at' in value):
            raise ContractError('lease already claimed or state/revision invalid')
        value.update(revision=expected_revision + 1, fencing_token=value['fencing_token'] + 1,
                     heartbeat_at=heartbeat_at, lease_expires_at=lease_expires_at)
        catalog.pop(attempt_id)
        value = validate('Attempt', value, catalog)
        changed = conn.execute('UPDATE contract_objects SET revision=?,data=? WHERE id=? AND revision=?',
                               (value['revision'], encode(value), attempt_id, expected_revision)).rowcount
        if changed != 1:
            raise ContractError('revision conflict')
        return value

    @atomic_operation
    def transition(self, kind, ident, target, expected_revision, reason=None,
                   reconciliation=None, conn=None):
        if conn is None:
            with self.transaction() as own:
                return self.transition(kind, ident, target, expected_revision, reason, reconciliation, own)
        if target in ('completed', 'validated'):
            raise ContractError('completion requires independent acceptance gate')
        return self._apply_transition(kind, ident, target, expected_revision, reason, reconciliation, conn)

    @atomic_operation
    def accept(self, kind, ident, target, expected_revision, *, basis, conn=None):
        """Privileged completion. Only quality_gate may call this, with its evidence as basis.

        Allowed edges: Task validating->completed and Attempt reported->validated. The basis is
        persisted next to the new revision so every acceptance can be audited.
        """
        if conn is None:
            with self.transaction() as own:
                return self.accept(kind, ident, target, expected_revision, basis=basis, conn=own)
        if (kind, target) not in {('Task', 'completed'), ('Attempt', 'validated')}:
            raise ContractError('accept only completes tasks or validates attempts')
        if (type(basis) is not dict or basis.get('gate') != 'quality_gate'
                or type(basis.get('evidence_ids')) is not list or not basis['evidence_ids']):
            raise ContractError('acceptance requires quality gate basis')
        self._verify_basis(kind, ident, basis, conn)
        value = self._apply_transition(kind, ident, target, expected_revision, None, None, conn)
        conn.execute('CREATE TABLE IF NOT EXISTS contract_acceptances(object_id TEXT NOT NULL, '
                     'revision INTEGER NOT NULL, basis TEXT NOT NULL, created_at TEXT NOT NULL, '
                     'PRIMARY KEY(object_id, revision))')
        conn.execute('INSERT INTO contract_acceptances VALUES(?,?,?,?)',
                     (ident, value['revision'], encode(basis),
                      datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')))
        return value

    def _verify_basis(self, kind, ident, basis, conn):
        """Never trust the caller's basis: re-derive the gate verdict from the stored catalog.

        Task completion needs the live verdict to be 'accept' with exactly the claimed subject and
        evidence. Attempt validation needs its Task already accepted on an identical basis, for a
        subject that belongs to this very Attempt.
        """
        try:
            from . import quality_gate
        except ImportError:
            import quality_gate
        catalog = self.catalog(conn)
        entry = catalog.get(ident)
        if not entry or entry['kind'] != kind:
            raise ContractError('acceptance target missing')
        if kind == 'Task':
            verdict = quality_gate.decide(catalog, entry['data']['project_id'], ident,
                                          quality_gate.registry(self, conn))
            if (verdict['decision'] != 'accept' or basis.get('subject_id') != verdict['subject_id']
                    or sorted(basis['evidence_ids']) != verdict['evidence_ids']):
                raise ContractError('acceptance basis does not match the quality gate verdict')
            return
        task_id = entry['data']['task_id']
        subject = catalog.get(basis.get('subject_id'), {})
        if (catalog[task_id]['data']['state'] != 'completed' or subject.get('kind') != 'Artifact'
                or subject['data'].get('attempt_id') != ident
                or not any(a['basis'] == basis for a in self.acceptances(task_id, conn))):
            raise ContractError('attempt validation requires its task accepted on the same basis')

    def acceptances(self, ident, conn=None):
        if conn is None:
            with self.transaction() as own:
                return self.acceptances(ident, own)
        conn.execute('CREATE TABLE IF NOT EXISTS contract_acceptances(object_id TEXT NOT NULL, '
                     'revision INTEGER NOT NULL, basis TEXT NOT NULL, created_at TEXT NOT NULL, '
                     'PRIMARY KEY(object_id, revision))')
        return [dict(revision=r[0], basis=json.loads(r[1]), created_at=r[2]) for r in conn.execute(
            'SELECT revision,basis,created_at FROM contract_acceptances WHERE object_id=? ORDER BY revision', (ident,))]

    def _apply_transition(self, kind, ident, target, expected_revision, reason, reconciliation, conn):
        old = self.get(ident, conn)
        validate_transition(kind, old, target, expected_revision=expected_revision,
                            reason=reason, reconciliation=reconciliation)
        value = dict(old, state=target, revision=old['revision'] + 1)
        if kind == 'Task' and target in ('failed','blocked','cancelled'):
            value['blocked_reason'] = reason
        catalog = self.catalog(conn)
        if catalog[ident]['kind'] != kind:
            raise ContractError('contract kind mismatch')
        catalog.pop(ident)
        validate(kind, value, catalog)
        count = conn.execute('UPDATE contract_objects SET revision=?,data=? WHERE id=? AND revision=?',
                             (value['revision'], encode(value), ident, expected_revision)).rowcount
        if count != 1:
            raise ContractError('revision conflict')
        project = value['project_id']
        row = conn.execute('SELECT value FROM contract_sequences WHERE project=?', (project,)).fetchone()
        sequence = (row[0] if row else 0) + 1
        now = datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
        event_id = str(uuid4())
        field = 'task_id' if kind == 'Task' else 'attempt_id'
        event = dict(schema_version=1,id=event_id,project_id=project,created_at=now,
                     type=kind.lower()+'.state_changed',sequence=sequence,
                     correlation_id=ident,causation_id=ident,occurred_at=now,recorded_at=now,
                     payload={field:ident,'from_state':old['state'],'to_state':target},producer_id='contract_store')
        self.insert('Event', event, conn)
        return value

    @atomic_operation
    def reconcile_verified(self, task_id, attempt_id, *, reason, conn=None):
        """Recover one interrupted Task only after its exact provider result was verified.

        Caller must create a matching inconclusive Evidence in this same transaction
        and move Attempt unknown->reported first. This is not an approval gate.
        """
        if conn is None:
            with self.transaction() as own:
                return self.reconcile_verified(task_id, attempt_id, reason=reason, conn=own)
        task = self.get(task_id, conn)
        attempt = self.get(attempt_id, conn)
        if task['state'] == 'validating' and attempt['state'] == 'reported':
            return task  # Idempotent replay after a previously committed reconciliation.
        if task['state'] not in {'blocked', 'running'} or attempt['state'] != 'reported':
            raise ContractError('reconciliation states do not match')
        catalog = self.catalog(conn)
        if (catalog.get(task_id, {}).get('kind') != 'Task' or
                catalog.get(attempt_id, {}).get('kind') != 'Attempt' or
                attempt['task_id'] != task_id or attempt['project_id'] != task['project_id']):
            raise ContractError('reconciliation task/attempt mismatch')
        evidence = [entry['data'] for entry in catalog.values()
                    if entry['kind'] == 'Evidence' and entry['data'].get('task_id') == task_id
                    and entry['data'].get('attempt_id') == attempt_id
                    and entry['data'].get('kind') == 'provider_report'
                    and entry['data'].get('result') == 'inconclusive']
        if not evidence:
            raise ContractError('verified provider report evidence required')
        return self.transition('Task', task_id, 'validating', task['revision'],
                               reason=reason, reconciliation=reason, conn=conn)

    OWNER_OPERATIONS = ('reopen_task', 'approve_delivery')
    OWNER_ACTOR = 'dono-painel'        # reserved in agent_registry: no agent can carry this name
    OWNER_DESTINATION = 'painel-local'
    MAX_ATTEMPTS_CAP = 8

    @atomic_operation
    def owner_decision(self, task_id, approval_id, expected_revision, *, conn=None):
        """The dedicated authorization that update() refuses: budget raise or delivery decision.

        Needs a single-use, unexpired, unrevoked Approval of this very Task. It never touches
        Evidence or the gate: reopening only grants one more attempt (blocked -> ready), and a
        delivery decision is only recorded on a Task the quality gate already completed, for the
        exact subject the gate accepted. The caller authenticates the owner first.
        """
        if conn is None:
            with self.transaction() as own:
                return self.owner_decision(task_id, approval_id, expected_revision, conn=own)
        catalog = self.catalog(conn)
        approval = catalog.get(approval_id, {})
        task = self.get(task_id, conn)
        if (approval.get('kind') != 'Approval' or catalog.get(task_id, {}).get('kind') != 'Task'
                or approval['data']['task_id'] != task_id
                or approval['data']['project_id'] != task['project_id']):
            raise ContractError('owner decision requires an Approval of this task')
        approval = approval['data']
        operation = approval['operation']
        try:
            from . import gate_signing
        except ImportError:
            import gate_signing
        if (operation.get('name') not in self.OWNER_OPERATIONS or operation.get('scope') != 'task:' + task_id
                or operation.get('destination') != self.OWNER_DESTINATION
                or approval.get('actor_id') != self.OWNER_ACTOR or 'revoked_at' in approval):
            raise ContractError('approval does not authorize this owner decision')
        if not gate_signing.verify_approval(approval):  # rows forged in SQLite carry no valid HMAC
            raise ContractError('owner approval signature invalid')
        if datetime.fromisoformat(approval['expires_at'].replace('Z', '+00:00')) <= datetime.now(timezone.utc):
            raise ContractError('approval expired')
        if task['revision'] != expected_revision:
            raise ContractError('revision conflict')
        conn.execute('CREATE TABLE IF NOT EXISTS contract_owner_decisions(approval_id TEXT PRIMARY KEY, '
                     'task_id TEXT NOT NULL, operation TEXT NOT NULL, created_at TEXT NOT NULL)')
        try:
            conn.execute('INSERT INTO contract_owner_decisions VALUES(?,?,?,?)',
                         (approval_id, task_id, operation['name'],
                          datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')))
        except sqlite3.IntegrityError:
            raise ContractError('approval already used') from None
        budget = task['retry_budget']
        if operation['name'] == 'reopen_task':
            if (approval['decision'] != 'approved' or task['state'] != 'blocked'
                    or budget['used_attempts'] < budget['max_attempts']
                    or budget['max_attempts'] >= self.MAX_ATTEMPTS_CAP):
                raise ContractError('reopen needs a blocked task with its retry budget spent')
            value = dict(task, revision=task['revision'] + 1,
                         retry_budget=dict(budget, max_attempts=budget['max_attempts'] + 1))
        else:
            basis = self.acceptances(task_id, conn)
            if (task['state'] != 'completed' or task['delivery_decision'] != 'pending' or not basis
                    or basis[-1]['basis'].get('subject_id') != approval['subject_ref']):
                raise ContractError('delivery decision needs a task completed by the quality gate')
            value = dict(task, revision=task['revision'] + 1, delivery_decision=approval['decision'],
                         delivery_approval_ref=approval_id)
        catalog.pop(task_id)
        value = validate('Task', value, catalog)
        count = conn.execute('UPDATE contract_objects SET revision=?,data=? WHERE id=? AND revision=?',
                             (value['revision'], encode(value), task_id, expected_revision)).rowcount
        if count != 1:
            raise ContractError('revision conflict')
        if operation['name'] == 'reopen_task':
            why = 'dono reabriu: aprovacao ' + approval_id[:8]
            # Like a gate repair: the escalated (reported) attempt fails so a new one can open.
            for entry in catalog.values():
                if (entry['kind'] == 'Attempt' and entry['data']['task_id'] == task_id
                        and entry['data']['state'] == 'reported'):
                    self.transition('Attempt', entry['data']['id'], 'failed', entry['data']['revision'],
                                    reason=why, conn=conn)
            value = self.transition('Task', task_id, 'ready', value['revision'], reason=why, conn=conn)
        return value
