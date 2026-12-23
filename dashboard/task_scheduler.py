"""Deterministic admission preview. Never claims tasks or dispatches workers."""
try:
    from .contracts import ContractError, validate
except ImportError:
    from contracts import ContractError, validate


def plan(store, project_id, *, max_parallel=1, conn=None):
    """Read one catalog snapshot and preview capacity/dependency admission.

    A caller must revalidate inside its admission transaction before execution.
    Expired or uncertain external work still occupies capacity until reconciled.
    """
    if type(max_parallel) is not int or not 1 <= max_parallel <= 32:
        raise ContractError('max_parallel must be an integer from 1 to 32')
    catalog = store.catalog() if conn is None else store.catalog(conn)
    tasks = {ident: entry['data'] for ident, entry in catalog.items()
             if entry['kind'] == 'Task' and entry['data']['project_id'] == project_id}
    for task in tasks.values():
        validate('Task', task)
        for dependency in task['dependencies']:
            dep = dependency['task_id']
            if dep not in tasks:
                raise ContractError('dependency missing or outside project')

    # Iterative DFS also handles deep graphs without Python recursion limits.
    colors = {}
    for root in sorted(tasks):
        if colors.get(root) == 2:
            continue
        stack = [(root, False)]
        while stack:
            ident, leaving = stack.pop()
            if leaving:
                colors[ident] = 2
                continue
            color = colors.get(ident, 0)
            if color == 1:
                raise ContractError('dependency cycle')
            if color == 2:
                continue
            colors[ident] = 1
            stack.append((ident, True))
            stack.extend((dep, False) for dep in reversed(sorted(d['task_id'] for d in tasks[ident]['dependencies'])))

    occupied = {ident for ident, task in tasks.items()
                if task['state'] in {'running', 'validating'}}
    for entry in catalog.values():
        if entry['kind'] != 'Attempt':
            continue
        attempt = entry['data']
        task = tasks.get(attempt['task_id'])
        if (attempt['project_id'] == project_id and task
                and task['state'] == 'blocked'
                and attempt['state'] in {'prepared', 'dispatched', 'running', 'unknown'}):
            occupied.add(attempt['task_id'])
    capacity = max(0, max_parallel - len(occupied))
    waiting, eligible = {}, []
    for ident, task in sorted(tasks.items()):
        if task['state'] != 'ready':
            continue
        unresolved = sorted(d['task_id'] for d in task['dependencies']
                            if tasks[d['task_id']]['state'] != 'completed'
                            or tasks[d['task_id']]['delivery_decision'] not in {'approved', 'not_applicable'}
                            or (d['condition'] == 'approved' and
                                tasks[d['task_id']]['delivery_decision'] != 'approved'))
        if unresolved:
            waiting[ident] = unresolved
        else:
            eligible.append(ident)
    return {'ready': eligible[:capacity], 'waiting': waiting, 'capacity': capacity,
            'deferred': eligible[capacity:]}
