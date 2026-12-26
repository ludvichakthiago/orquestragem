"""Quality gate P1.1: decides acceptance from current, independent evidence.

evaluate() is read-only. apply() is the only writer and the only caller of Store.accept.
Subject = newest 'deliverable' Artifact of the newest reported Attempt. Evidence is current
only if its artifact_refs carry the subject id AND digest; anything else is stale.
"""
from contextlib import nullcontext

try:
    from .contracts import ContractError, same_actor, actor_key
    from . import gate_signing, roles, agent_registry
except ImportError:
    from contracts import ContractError, same_actor, actor_key
    import gate_signing
    import roles
    import agent_registry

GATE_VERSION = 1


def _scope(store, conn):
    return store.transaction() if conn is None else nullcontext(conn)


def _task(catalog, project_id, task_id):
    entry = catalog.get(task_id)
    if not entry or entry['kind'] != 'Task' or entry['data']['project_id'] != project_id:
        raise ContractError('task missing or outside project')
    return entry['data']


def _reported_attempt(catalog, task_id):
    found = [e['data'] for e in catalog.values() if e['kind'] == 'Attempt'
             and e['data']['task_id'] == task_id and e['data']['state'] == 'reported']
    return max(found, key=lambda a: (a['number'], a['created_at'], a['id'])) if found else None


def subject(catalog, task_id):
    """Newest deliverable of the newest reported Attempt of the task, or None."""
    attempt = _reported_attempt(catalog, task_id)
    if attempt is None:
        return None
    found = [e['data'] for e in catalog.values() if e['kind'] == 'Artifact'
             and e['data']['task_id'] == task_id and e['data']['attempt_id'] == attempt['id']
             and e['data']['kind'] == 'deliverable']
    return max(found, key=lambda a: (a['created_at'], a['id'])) if found else None


CHECK_KINDS = ('test', 'build', 'security')
ATTESTATIONS = ('review', 'report', 'acceptance')  # independent human/agent statements
CHECK_VALIDATOR, REVIEW_VALIDATOR = 'gate_checks.run_check', 'gate_checks.record_review'
ARTIFACT_KIND, ARTIFACT_VALIDATOR = 'artifact', 'gate_checks.check_artifacts'
ARTIFACT_PATHS_KEY = 'fabrica:artifact_paths'


def artifact_paths_of(ev):
    paths = (ev.get('extensions') or {}).get(ARTIFACT_PATHS_KEY)
    return set(paths) if isinstance(paths, list) and all(type(p) is str for p in paths) else set()


def _trusted(catalog, ev, attempt):
    """Only evidence made by the engine's own producers counts; free-form Evidence is ignored.

    Checks must carry the recorded command, a zero exit for 'pass' and a real check_output of the
    same attempt; attestations must name an independent reviewer. Evidence must carry a valid HMAC
    (gate_signing) made with a key kept outside the database.
    """
    if not gate_signing.verify(ev):
        return False
    validator = ev.get('validator', {}).get('id')
    if ev['kind'] == ARTIFACT_KIND:  # existencia no commit entregue + teste novo rodado sozinho
        out = catalog.get(ev.get('output_ref'), {})
        return (validator == ARTIFACT_VALIDATOR and bool(ev.get('command')) and 'exit_code' in ev
                and (ev['result'] != 'pass' or ev['exit_code'] == 0) and bool(artifact_paths_of(ev))
                and out.get('kind') == 'Artifact' and out['data']['kind'] == 'check_output'
                and out['data']['attempt_id'] == attempt['id'])
    if ev['kind'] in CHECK_KINDS:
        out = catalog.get(ev.get('output_ref'), {})
        return (validator == CHECK_VALIDATOR and bool(ev.get('command')) and 'exit_code' in ev
                and (ev['result'] != 'pass' or ev['exit_code'] == 0)
                and out.get('kind') == 'Artifact' and out['data']['kind'] == 'check_output'
                and out['data']['attempt_id'] == attempt['id'])
    return ev['kind'] in ATTESTATIONS and validator == REVIEW_VALIDATOR and bool(ev.get('reviewer_id'))


def registry(store, conn):
    """Current reviewer families: {agent_id: (family, disabled)} from the agent registry."""
    return {a['agent_id']: (a['family'], a['disabled']) for a in agent_registry.list_agents(store, conn=conn)}


def _reviewer_family(ev, agents, security=False):
    """Family recorded in the review, only while the registry still holds it (revocation-aware).

    Returns (family, revoked). Reviews recorded without a family keep the legacy meaning (None) in
    dev; in security they are revoked once the reviewer is disabled or removed.
    """
    recorded = (ev.get('extensions') or {}).get(roles.REVIEWER_FAMILY_KEY)
    current = (agents or {}).get(actor_key(ev.get('reviewer_id')))
    if recorded is None:
        if security and (current is None or current[1]):  # legacy review: still revocable in security
            return None, True
        return None, False
    if current is None or current[1] or current[0] != recorded:  # removed, disabled or demoted
        return None, True
    return recorded, False


def _evaluate(catalog, project_id, task_id, agents=None):
    """agents = registry(store, conn); without it every family-bearing review is treated as revoked."""
    task = _task(catalog, project_id, task_id)
    result = dict(decision='not_ready', missing=[], failed=[], stale=[], rejected_reviews=[],
                  untrusted=[], evidence_ids=[], subject_id=None)
    attempt = _reported_attempt(catalog, task_id)
    deliverable = subject(catalog, task_id)
    if task['state'] not in ('running', 'validating') or attempt is None or deliverable is None:
        return result
    result['subject_id'] = deliverable['id']
    current = []
    for entry in catalog.values():
        ev = entry['data']
        if entry['kind'] != 'Evidence' or ev['task_id'] != task_id:
            continue
        if not any(r['id'] == deliverable['id'] and r['digest'] == deliverable['digest']
                   for r in ev['artifact_refs']):
            result['stale'].append(ev['id'])
        elif ev['kind'] in ATTESTATIONS and (same_actor(ev.get('reviewer_id'), deliverable['author_id'])
                                             or same_actor(ev.get('reviewer_id'), attempt['executor']['agent'])):
            result['rejected_reviews'].append(ev['id'])
        elif ev['kind'] in ATTESTATIONS and (
                _reviewer_family(ev, agents, roles.role_of(task) == 'security')[1]
                or not roles.review_allowed(roles.role_of(task), roles.executor_family(attempt),
                                            _reviewer_family(ev, agents)[0], registered=True)[0]):
            # Family rule per role (security never reviewed by a local model; cross-family when on),
            # checked against the reviewer's CURRENT registry family.
            result['rejected_reviews'].append(ev['id'])
        elif not _trusted(catalog, ev, attempt):
            result['untrusted'].append(ev['id'])
        else:
            current.append(ev)
    latest = {}  # (criterion, kind) -> newest current evidence (server-side created_at, never checked_at)
    for ev in sorted(current, key=lambda e: (e['created_at'], e['id'])):
        for criterion in (ev['criterion_ids'] or [None]):
            latest[(criterion, ev['kind'])] = ev
    strict = task['kind'] in ('implementation', 'maintenance')
    used = []

    def need(criterion, kind, paths=None):
        ev = latest.get((criterion, kind))
        if kind == ARTIFACT_KIND and ev is not None and ev['result'] == 'pass' \
                and not set(paths or ()) <= artifact_paths_of(ev):
            ev = None  # o check de artefato precisa cobrir TODOS os caminhos do criterio
        if ev is not None and ev['result'] == 'pass':
            used.append(ev['id'])
        elif ev is not None and ev['result'] == 'fail':
            result['failed'].append({'criterion_id': criterion, 'kind': kind, 'evidence_id': ev['id']})
        else:
            result['missing'].append({'criterion_id': criterion, 'kind': kind})

    required = set()
    for criterion in task['acceptance_criteria']:
        for kind in criterion['required_evidence_kinds']:
            required.add((criterion['id'], kind))
            need(criterion['id'], kind, criterion.get('paths'))
    # Evidence 'artifact' fora dos criterios artifact (check --require-path): a mais nova reprovada de um
    # criterio reprova em qualquer tipo de tarefa; so outra Evidence artifact aprovada a substitui.
    for (criterion, kind), ev in latest.items():
        if (strict or kind == ARTIFACT_KIND) and kind != 'review' and (criterion, kind) not in required \
                and ev['result'] == 'fail':
            result['failed'].append({'criterion_id': criterion, 'kind': kind, 'evidence_id': ev['id']})
    # Nobody approves their own work: every task kind needs an independent review of the current
    # deliverable, and the newest review must cover every criterion (or be an explicit overall review).
    reviews = sorted((e for e in current if e['kind'] == 'review'), key=lambda e: (e['created_at'], e['id']))
    every = {c['id'] for c in task['acceptance_criteria']}
    last = reviews[-1] if reviews else None
    if last is None or (last['result'] == 'pass' and last['criterion_ids'] and not every <= set(last['criterion_ids'])):
        result['missing'].append({'criterion_id': None, 'kind': 'review'})
    elif last['result'] == 'pass':
        used.append(last['id'])
    elif last['result'] == 'fail':
        result['failed'].append({'criterion_id': None, 'kind': 'review', 'evidence_id': last['id']})
    else:
        result['missing'].append({'criterion_id': None, 'kind': 'review'})
    result['evidence_ids'] = sorted(set(used))
    if result['failed']:
        budget = task['retry_budget']
        result['decision'] = 'repair' if budget['used_attempts'] < budget['max_attempts'] else 'escalate'
    elif result['missing'] or not result['evidence_ids']:
        result['decision'] = 'wait'
    else:
        result['decision'] = 'accept'
    return result


decide = _evaluate


def evaluate(store, project_id, task_id, *, conn=None):
    """Read-only decision: accept | repair | escalate | wait | not_ready."""
    with _scope(store, conn) as db:
        return _evaluate(store.catalog(db), project_id, task_id, registry(store, db))


def _label(items):
    return ', '.join('%s/%s' % (i['criterion_id'] or '-', i['kind']) for i in items)


def apply(store, project_id, task_id, *, conn=None):
    """Evaluate and perform the resulting transitions in one transaction."""
    with _scope(store, conn) as db:
        catalog = store.catalog(db)
        task = _task(catalog, project_id, task_id)
        if task['state'] == 'completed':
            return dict(decision='accept', task_state='completed', replay=True,
                        evidence_ids=[], subject_id=None)
        verdict = _evaluate(catalog, project_id, task_id, registry(store, db))
        out = dict(verdict, replay=False, task_state=task['state'])
        if verdict['decision'] == 'not_ready':
            return out
        attempt = _reported_attempt(catalog, task_id)
        if task['state'] == 'running':
            task = store.transition('Task', task_id, 'validating', task['revision'],
                                    reason='quality gate: attempt reported', conn=db)
        decision = verdict['decision']
        if decision == 'accept':
            basis = {'gate': 'quality_gate', 'version': GATE_VERSION,
                     'evidence_ids': verdict['evidence_ids'], 'subject_id': verdict['subject_id']}
            # Task first: Store.accept re-derives the verdict while the Attempt is still 'reported'.
            task = store.accept('Task', task_id, 'completed', task['revision'], basis=basis, conn=db)
            store.accept('Attempt', attempt['id'], 'validated', attempt['revision'], basis=basis, conn=db)
        elif decision == 'repair':
            why = 'quality gate: criterios falhos ' + _label(verdict['failed'])
            store.transition('Attempt', attempt['id'], 'failed', attempt['revision'], reason=why, conn=db)
            task = store.transition('Task', task_id, 'ready', task['revision'], reason=why, conn=db)
        elif decision == 'escalate':
            why = ('quality gate: criterios falhos ' + _label(verdict['failed'])
                   + '; orcamento esgotado, decisao humana')
            task = store.transition('Task', task_id, 'blocked', task['revision'], reason=why, conn=db)
        out['task_state'] = task['state']
        return out
