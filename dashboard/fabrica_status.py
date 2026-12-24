"""Leitura somente consultiva da fabrica para o painel. Sem tokens, segredos, textos de tarefa ou ids de pedido."""
try:
    from . import (resource_policy, task_metrics, budget, incidents, quality_gate, roles, painel_acoes,
                   auto_dispatch)
    from .contracts import ContractError
except ImportError:
    import resource_policy, task_metrics, budget, incidents, quality_gate, roles, painel_acoes, auto_dispatch
    from contracts import ContractError

MAX_TASKS = 60
GROUPS = {'ready': ('draft', 'ready'), 'running': ('running', 'validating'),
          'completed': ('completed',), 'escalated': ('blocked', 'failed')}
RULE_STATES = ('proposed', 'approved', 'revoked', 'rejected')


def short(value):
    return str(value)[:8]


def _section(fn, default):
    """One broken section must not hide the others; report only that it is unavailable."""
    try:
        return fn()
    except Exception:
        return default


def _tasks(store, project_id):
    catalog = store.catalog()
    items = [e['data'] for e in catalog.values()
             if e['kind'] == 'Task' and e['data'].get('project_id') == project_id]
    items.sort(key=lambda t: t['id'])
    by_id = {t['id']: t for t in items}
    groups = {name: [] for name in GROUPS}
    counts = {name: 0 for name in GROUPS}
    try:
        auto = auto_dispatch.events(store)
    except Exception:  # sem eventos de despacho automatico, o quadro continua
        auto = {}
    for task in items:
        for name, states in GROUPS.items():
            if task['state'] in states:
                counts[name] += 1
                if len(groups[name]) < MAX_TASKS:
                    budget_ = task['retry_budget']
                    groups[name].append({'id': short(task['id']), 'full_id': task['id'], 'kind': task['kind'],
                                         'role': roles.role_of(task),
                                         'state': task['state'], 'attempts_used': budget_['used_attempts'],
                                         'attempts_max': budget_['max_attempts'],
                                         'delivery': task['delivery_decision'],
                                         'deps': [short(d['task_id']) for d in task.get('dependencies') or []
                                                  if isinstance(d, dict) and d.get('task_id')],
                                         'waiting_on': painel_acoes.waiting_on(task, by_id),
                                         'auto': ({'code': auto[task['id']]['code'],
                                                   'message': auto[task['id']]['message'],
                                                   'at': auto[task['id']]['at']} if task['id'] in auto else None),
                                         'parent': short(task['parent_task_id']) if task.get('parent_task_id')
                                         else None})
    return groups, counts, [t['id'] for t in items]


OWNER_DECISIONS = ('aprovar', 'reabrir')  # 'cancelar' alone is always possible on a ready task: not a wait


def _awaiting_owner(store, project_id):
    """Tasks where the factory waits on the owner: painel_acoes.allowed offers 'aprovar' or 'reabrir'.

    Read only; the server re-checks everything again at /pedir and at /confirmar."""
    out = []
    with store.transaction() as conn:
        catalog = store.catalog(conn)
        tasks = sorted((e['data'] for e in catalog.values()
                        if e['kind'] == 'Task' and e['data'].get('project_id') == project_id
                        and e['data']['state'] in ('blocked', 'completed')), key=lambda t: t['id'])
        for task in tasks:
            if task['state'] == 'completed' and task['delivery_decision'] != 'pending':
                continue
            verdict = (painel_acoes.verdict_of(store, catalog, project_id, task, conn)
                       if task['state'] == 'blocked' else {})
            actions = [a for a in painel_acoes.allowed(store, catalog, task, verdict, conn) if a in OWNER_DECISIONS]
            if not actions:
                continue
            if task['state'] == 'completed':
                why = 'entrega'      # accepted by the gate, delivery waits for the owner's approval
            elif 'aprovar' in actions:
                why = 'reavaliar'    # blocked, the gate would accept if re-evaluated now
            else:
                why = 'tentativas'   # blocked with the retry budget exhausted
            out.append({'id': short(task['id']), 'kind': task['kind'], 'role': roles.role_of(task),
                        'state': task['state'], 'actions': actions, 'why': why})
            if len(out) >= MAX_TASKS:
                break
    return out


def _capacity(store, project_id):
    use = resource_policy.usage(store)
    mine = [{'attempt': short(r['attempt_id']), 'model': r['model'], 'vram_mb': r['vram_mb'],
             'ram_mb': r['ram_mb'], 'tokens': r['tokens'], 'tokens_used': r['tokens_used']}
            for r in use['active'] if r['project_id'] == project_id]
    return {'reservations': mine,
            'project': {'vram_mb': sum(r['vram_mb'] for r in mine), 'ram_mb': sum(r['ram_mb'] for r in mine),
                        'tokens_reserved': sum(r['tokens'] for r in mine)},
            'global': {k: use[k] for k in ('vram_used_mb', 'ram_used_mb', 'vram_free_mb', 'ram_free_mb',
                                           'tokens_reserved')},
            'global_reservations': len(use['active'])}


def _metrics(store, task_ids):
    summary = task_metrics.summary(store)
    return {short(t): {k: round(summary[t][k], 3) if isinstance(summary[t][k], float) else summary[t][k]
                       for k in ('attempts', 'failures', 'latency_avg_ms', 'latency_p95_ms', 'tokens',
                                 'cost_micro_usd', 'failure_rate')}
            for t in task_ids if t in summary}


def _budget(store, project_id):
    status = budget.status(store, project_id)
    grants = [{'provider': g['provider'], 'max_tokens': g['max_tokens'], 'used_tokens': g['used_tokens'],
               'remaining_tokens': g['remaining_tokens'], 'max_cost_micro_usd': g['max_cost_micro_usd'],
               'used_cost_micro_usd': g['used_cost_micro_usd'], 'expires_at': g['expires_at'],
               'active': g['active']} for g in status['grants']]
    # Autorizacoes de assinatura: so familia, escopo e data. Sem ids internos.
    subs = [{'provider': s['provider'], 'scope': 'all' if s['project_id'] == budget.ALL_PROJECTS else 'project',
             'since': s['created_at']} for s in status.get('subscriptions', []) if s.get('active', True)]
    return {'grants': grants, 'active_grants': sum(1 for g in grants if g['active']),
            'denied': sum(1 for a in status['audit'] if 'den' in str(a['event']).lower()),
            'subscriptions': subs}


def _incidents(store, project_id):
    rows = incidents.list_incidents(store, project_id)
    return [{'task': short(r['task_id']), 'source': r['source'], 'severity': r['severity'],
             'summary': r['summary'][:140], 'count': r['count'], 'updated_at': r['updated_at']}
            for r in rows if r['state'] not in ('completed', 'cancelled')]


def _rules(store, project_id):
    with store.transaction() as conn:
        try:
            rows = conn.execute('SELECT id,status,regression_passed FROM contract_learning_rules '
                                'WHERE project_id=? ORDER BY created_at', (project_id,)).fetchall()
        except Exception:
            rows = []
    counts = {s: 0 for s in RULE_STATES}
    for _, status, _ in rows:
        counts[status] = counts.get(status, 0) + 1
    return {'counts': counts, 'rules': [{'id': short(r[0]), 'status': r[1], 'regression_passed': r[2]}
                                        for r in rows[-20:]]}


def _verdicts(store, project_id, groups):
    out = {}
    for name in ('running', 'escalated', 'completed'):
        for task in groups[name]:
            if task['state'] == 'completed':
                # Only the gate completes tasks; a live evaluate() of a finished task reads 'not_ready'.
                out[task['id']] = {'decision': 'completed', 'failed': 0}
                continue
            try:
                v = quality_gate.evaluate(store, project_id, task['full_id'])
                out[task['id']] = {'decision': v['decision'], 'failed': len(v.get('failed') or [])}
            except ContractError:
                out[task['id']] = {'decision': 'unavailable', 'failed': 0}
    return out


def snapshot(store, project_id):
    """Fotografia somente de leitura da fabrica para um projeto."""
    unavailable = []

    def guarded(name, fn, default):
        try:
            return fn()
        except Exception:
            unavailable.append(name)
            return default

    empty = {name: [] for name in GROUPS}
    groups, counts, ids = guarded('tasks', lambda: _tasks(store, project_id), (empty, {n: 0 for n in GROUPS}, []))
    result = {
        'project_id': short(project_id),
        'tasks': {name: [{k: v for k, v in t.items() if k != 'full_id'} for t in items]
                  for name, items in groups.items()},
        'counts': counts,
        'capacity': guarded('capacity', lambda: _capacity(store, project_id), None),
        'metrics': guarded('metrics', lambda: _metrics(store, ids), {}),
        'budget': guarded('budget', lambda: _budget(store, project_id), None),
        'incidents': guarded('incidents', lambda: _incidents(store, project_id), []),
        'rules': guarded('rules', lambda: _rules(store, project_id), None),
        'verdicts': guarded('verdicts', lambda: _verdicts(store, project_id, groups), {}),
        'awaiting_owner': guarded('awaiting_owner', lambda: _awaiting_owner(store, project_id), []),
    }
    result['unavailable'] = unavailable
    return result
