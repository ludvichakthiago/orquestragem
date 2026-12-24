"""Pure v1 contract validation. Catalog entries are {id: {'kind': kind, 'data': data}}.

Without a catalog only structure is checked; no external effect is performed.
Policy/provider identities are opaque nonempty strings, object references UUIDs.
"""
from copy import deepcopy
from datetime import datetime
import unicodedata
import re
from uuid import UUID


TASK_ROLES = ('gestor', 'dev', 'security', 'ux', 'revisor')  # mirrors roles.ROLES
# Actor of the owner's panel Approvals: never an agent, executor, artifact author or reviewer.
RESERVED_ACTORS = frozenset({'dono-painel'})


class ContractError(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise ContractError(message)


def actor_key(value):
    """Canonical form for comparing agent/reviewer identities (case and spacing do not make a new actor)."""
    if type(value) is not str:
        return None
    value = unicodedata.normalize('NFKC', value)
    value = ''.join(c for c in value if unicodedata.category(c) not in ('Cf', 'Cc') or c.isspace())
    return ' '.join(value.split()).casefold()


def same_actor(a, b):
    return actor_key(a) is not None and actor_key(a) == actor_key(b)


def text(v):
    require(type(v) is str and bool(v.strip()), 'expected nonempty string')


def integer(v, minimum=0):
    require(type(v) is int and v >= minimum, 'invalid integer')


def uid(v):
    text(v)
    try:
        require(str(UUID(v)) == v, 'UUID must be canonical')
    except (ValueError, AttributeError):
        raise ContractError('invalid UUID') from None


def timestamp(v):
    text(v)
    require(bool(re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)', v)), 'expected UTC RFC3339')
    try:
        datetime.fromisoformat(v.replace('Z', '+00:00'))
    except ValueError:
        raise ContractError('invalid timestamp') from None


def obj(v, required, optional=()):
    require(type(v) is dict, 'expected object')
    require(set(required) <= v.keys(), 'missing fields: ' + str(set(required)-v.keys()))
    require(v.keys() <= set(required) | set(optional), 'unknown fields')


def strings(v):
    require(type(v) is list, 'expected list')
    for item in v:
        text(item)
    require(len(v) == len(set(v)), 'duplicate list item')


def digest(v):
    obj(v, ('algorithm', 'value'))
    require(v['algorithm'] == 'sha256', 'unsupported digest algorithm')
    require(type(v['value']) is str and bool(re.fullmatch('[0-9a-f]{64}', v['value'])), 'invalid digest')


FIELDS = {
 'Task': ('kind requirements acceptance_criteria dependencies state delivery_decision policy_ref retry_budget revision', 'blocked_reason delivery_approval_ref parent_task_id role'),
 'Attempt': ('task_id number executor state fencing_token idempotency_key input_digest provider_refs revision', 'lease_expires_at heartbeat_at checkpoint_ref result_ref failure'),
 'Artifact': ('task_id attempt_id kind location digest author_id', 'commit base_commit worktree_ref size_bytes'),
 'Evidence': ('task_id attempt_id artifact_refs criterion_ids kind validator result checked_at output_ref', 'command exit_code duration_ms reviewer_id'),
 'Approval': ('task_id subject_ref subject_digest operation actor_id decision policy_revision expires_at', 'revoked_at reason'),
 'Event': ('type sequence correlation_id causation_id occurred_at recorded_at payload producer_id', 'task_id attempt_id'),
}


def validate(kind, data, catalog=None):
    """Return an isolated copy; raise ContractError on malformed contracts/relations."""
    require(type(kind) is str and kind in FIELDS, 'unknown contract kind')
    required, optional = (s.split() for s in FIELDS[kind])
    obj(data, ['schema_version', 'id', 'project_id', 'created_at'] + required, optional + ['extensions'])
    d = deepcopy(data)
    integer(d['schema_version'], 1)
    require(d['schema_version'] == 1, 'unsupported version')
    uid(d['id']); uid(d['project_id']); timestamp(d['created_at'])
    if 'revision' in d:
        integer(d['revision'], 1)
    if 'extensions' in d:
        require(type(d['extensions']) is dict, 'invalid extensions')
        for key in d['extensions']:
            require(type(key) is str and bool(re.fullmatch(r'[a-z][\w-]*[.:][\w.-]+', key)), 'extension namespace required')
    refs = []
    for field in ('task_id', 'attempt_id', 'parent_task_id', 'delivery_approval_ref', 'checkpoint_ref', 'result_ref', 'output_ref', 'subject_ref'):
        if field in d:
            uid(d[field]); refs.append((field, d[field]))
    for field in ('created_at', 'checked_at', 'expires_at', 'revoked_at', 'heartbeat_at', 'lease_expires_at', 'occurred_at', 'recorded_at'):
        if field in d:
            timestamp(d[field])
    for field in ('digest', 'input_digest', 'subject_digest'):
        if field in d:
            digest(d[field])
    if kind == 'Task':
        require(d['kind'] in ('analysis', 'implementation', 'maintenance'), 'invalid task kind')
        if 'role' in d:  # optional: tasks stored before roles existed read as 'dev'
            require(d['role'] in TASK_ROLES, 'invalid task role')
        require(d['state'] in ('draft','ready','running','validating','completed','blocked','failed','cancelled'), 'invalid task state')
        choices = ('not_applicable',) if d['kind'] == 'analysis' else ('pending','approved','rejected')
        require(d['delivery_decision'] in choices, 'invalid delivery decision')
        if d['state'] in ('blocked','failed','cancelled'):
            require('blocked_reason' in d, 'state requires reason')
        text(d['policy_ref'])
        obj(d['retry_budget'], ('max_attempts','used_attempts'))
        for value in d['retry_budget'].values(): integer(value)
        require(d['retry_budget']['used_attempts'] <= d['retry_budget']['max_attempts'], 'budget exceeded')
        for field, keys in [('requirements', ('id','text')), ('acceptance_criteria', ('id','description','required_evidence_kinds')), ('dependencies', ('task_id','condition'))]:
            require(type(d[field]) is list, 'expected list')
            seen = set()
            for item in d[field]:
                # criterio 'artifact': paths = arquivos que o commit entregue precisa conter
                obj(item, keys, ('paths',) if field == 'acceptance_criteria' else ())
                ident = item[keys[0]]; text(ident)
                require(ident not in seen, 'duplicate item id'); seen.add(ident)
                if field == 'dependencies':
                    uid(ident); require(ident != d['id'], 'self dependency')
                    require(item['condition'] in ('completed','approved'), 'invalid dependency condition')
                    refs.append(('dependency',ident))
                else:
                    text(item[keys[1]])
                    if field == 'acceptance_criteria':
                        strings(item['required_evidence_kinds'])
                        if 'paths' in item:
                            strings(item['paths']); require(bool(item['paths']), 'artifact paths required')
                        require(('artifact' in item['required_evidence_kinds']) == bool(item.get('paths')),
                                'artifact criterion needs paths (and only it has paths)')
    elif kind == 'Attempt':
        integer(d['number'],1); integer(d['fencing_token'])
        obj(d['executor'], ('agent','model'))
        for v in d['executor'].values(): text(v)
        require(actor_key(d['executor']['agent']) not in RESERVED_ACTORS, 'executor name is reserved for the owner')
        text(d['idempotency_key'])
        require(type(d['provider_refs']) is dict, 'invalid provider refs')
        for key,value in d['provider_refs'].items(): text(key); text(value)
        require(d['state'] in ('prepared','dispatched','running','reported','validated','failed','cancelled','unknown'), 'invalid attempt state')
        if 'failure' in d:
            obj(d['failure'], ('code','message','retryable'))
            text(d['failure']['code']); text(d['failure']['message'])
            require(type(d['failure']['retryable']) is bool, 'invalid retryable')
        if 'heartbeat_at' in d or 'lease_expires_at' in d:
            require(d['fencing_token'] > 0 and d['state'] != 'prepared', 'lease requires claim')
        if 'heartbeat_at' in d and 'lease_expires_at' in d:
            require(datetime.fromisoformat(d['heartbeat_at'].replace('Z','+00:00')) <= datetime.fromisoformat(d['lease_expires_at'].replace('Z','+00:00')), 'heartbeat after lease')
    elif kind == 'Artifact':
        for f in ('kind','location','author_id'): text(d[f])
        require(actor_key(d['author_id']) not in RESERVED_ACTORS, 'author name is reserved for the owner')
        require(':' not in d['location'] and '\0' not in d['location'] and not d['location'].startswith(('/', '\\')) and '..' not in d['location'].replace('\\','/').split('/'), 'location must be internal')
        if 'size_bytes' in d: integer(d['size_bytes'])
    elif kind == 'Evidence':
        strings(d['criterion_ids']); text(d['kind'])
        obj(d['validator'], ('id','version'))
        for v in d['validator'].values(): text(v)
        require(d['result'] in ('pass','fail','inconclusive'), 'invalid evidence result')
        require(type(d['artifact_refs']) is list, 'invalid artifact refs')
        seen = set()
        for ref in d['artifact_refs']:
            obj(ref, ('id','digest')); uid(ref['id']); digest(ref['digest'])
            require(ref['id'] not in seen, 'duplicate artifact'); seen.add(ref['id']); refs.append(('artifact',ref['id']))
        if 'command' in d:
            require(type(d['command']) is list and bool(d['command']), 'invalid command')
            for arg in d['command']: text(arg)
        if 'exit_code' in d: require(type(d['exit_code']) is int, 'invalid exit code')
        if d['result'] == 'pass' and 'exit_code' in d:
            require(d['exit_code'] == 0, 'passing execution requires zero exit')
        if 'duration_ms' in d: integer(d['duration_ms'])
        if d['kind'] == 'review': require('reviewer_id' in d, 'reviewer required')
        if 'reviewer_id' in d:
            require(actor_key(d['reviewer_id']) not in RESERVED_ACTORS, 'reviewer name is reserved for the owner')
    elif kind == 'Approval':
        require(d['decision'] in ('approved','rejected'), 'invalid approval decision')
        obj(d['operation'], ('name','destination','scope'))
        for value in d['operation'].values(): text(value)
        text(d['actor_id']); integer(d['policy_revision'],1)
    else:
        integer(d['sequence'],1); uid(d['correlation_id']); uid(d['causation_id'])
        text(d['type']); text(d['producer_id'])
        require(type(d['payload']) is dict, 'invalid event payload')
        event_shapes = {'task.state_changed': ('task_id','from_state','to_state'),
                        'attempt.state_changed': ('attempt_id','from_state','to_state'),
                        'approval.revoked': ('approval_id','reason')}
        require(d['type'] in event_shapes, 'unsupported event type')
        obj(d['payload'], event_shapes[d['type']])
        for key, value in d['payload'].items():
            if key.endswith('_id'):
                uid(value); refs.append((key, value))
                if key in d: require(d[key] == value, 'event reference mismatch')
            else: text(value)
        if d['type'].endswith('state_changed'):
            states = ('draft','ready','running','validating','completed','blocked','failed','cancelled') if d['type'].startswith('task.') else ('prepared','dispatched','running','reported','validated','failed','cancelled','unknown')
            for key in ('from_state','to_state'):
                require(d['payload'][key] in states, 'invalid event state')
    for field in ('blocked_reason','reviewer_id','reason','commit','base_commit','worktree_ref'):
        if field in d: text(d[field])
    if catalog is not None:
        require(type(catalog) is dict, 'invalid catalog')
        if d['id'] in catalog:
            require(catalog[d['id']] == {'kind':kind, 'data':d}, 'duplicate object id')
        for field, ident in refs:
            require(ident in catalog, 'missing reference: '+field)
            entry = catalog[ident]
            obj(entry, ('kind','data'))
            require(type(entry['kind']) is str and entry['kind'] in FIELDS, 'invalid catalog kind')
            target = entry['data']
            require(type(target) is dict, 'invalid catalog data')
            require(target.get('id') == ident and target.get('project_id') == d['project_id'], 'reference project/id mismatch')
            expected = {'task_id':'Task','parent_task_id':'Task','dependency':'Task','attempt_id':'Attempt','artifact':'Artifact','delivery_approval_ref':'Approval','approval_id':'Approval'}.get(field)
            if expected: require(entry['kind'] == expected, 'reference kind mismatch')
            if field == 'task_id' and kind == 'Evidence':
                criteria = target.get('acceptance_criteria')
                require(type(criteria) is list and all(type(c) is dict and type(c.get('id')) is str for c in criteria), 'invalid task criteria')
                require(set(d['criterion_ids']) <= {c['id'] for c in criteria}, 'unknown criterion')
            if field == 'delivery_approval_ref': require(target.get('task_id') == d['id'], 'approval task mismatch')
            if field == 'attempt_id' and 'task_id' in d: require(target.get('task_id') == d['task_id'], 'attempt task mismatch')
            if field == 'subject_ref':
                require(target.get('digest') == d['subject_digest'], 'subject digest mismatch')
                require(target.get('task_id') == d['task_id'], 'subject task mismatch')
            if field == 'artifact':
                ref = next(r for r in d['artifact_refs'] if r['id'] == ident)
                require(ref['digest'] == target.get('digest'), 'artifact digest mismatch')
                require(target.get('task_id') == d['task_id'], 'artifact task mismatch')
                require(target.get('attempt_id') == d['attempt_id'], 'artifact attempt mismatch')
                require(not same_actor(d.get('reviewer_id'), target.get('author_id')), 'self review forbidden')
    return d
