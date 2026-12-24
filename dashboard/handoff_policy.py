"""Automatic handoff trigger: continue a task on another agent when quota runs out or the owner dies.

Policy only. evaluate() is read-only except for recording an executor cooldown;
handoff_if_needed() delegates the actual replacement to attempt_dispatch.replace_executor.
Uncertain effects ('reconcile') and exhausted budgets or executors ('escalate') never
touch Attempts: they are decisions for the engine or a human.
"""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import re

try:
    from .contracts import ContractError
    from . import attempt_dispatch as dispatch
    from . import attempt_leases as leases
    from . import roles
except ImportError:
    from contracts import ContractError
    import attempt_dispatch as dispatch
    import attempt_leases as leases
    import roles

DEFAULT_COOLDOWN = timedelta(hours=1)

# Heuristic: only phrases that describe a provider refusing work because of usage
# limits. A bare word such as "quota" or "limit" (code, docs, variable names) is not
# enough; a signal needs an explicit limit/exhaustion phrase, an HTTP 429 status
# context, or a "retry in N <unit>" hint next to a limit word.
_SIGNALS = [re.compile(p, re.I) for p in (
    r'\brate[\s_-]?limit(?:ed|s)?\b.{0,60}\b(?:exceed|reach|hit|error|retry|try again|wait)',
    r'\b(?:exceeded|reached|hit)\b.{0,30}\b(?:rate[\s_-]?limit|usage limit|quota|token limit)',
    r'\b(?:quota|usage limit|credits?)\b.{0,30}\b(?:exceeded|exhausted|reached|depleted|used up)',
    r'\b(?:out of|insufficient|no (?:more )?remaining)\s+(?:credits?|quota|tokens)\b',
    r'\binsufficient[_\s](?:credits?|quota|funds)\b',
    r'\b(?:http|status|error|code)\s*:?\s*429\b|\b429\b.{0,20}too many requests|too many requests.{0,20}\b429\b',
    r'\bresource[_\s]exhausted\b',
    r'\blimite de (?:uso|taxa|requisi[cç][oõ]es)\b.{0,40}(?:atingido|excedido|esgotado)',
    r'\b(?:atingiu|excedeu|esgotou)\b.{0,30}\b(?:limite|cota|quota)\b',
    r'\b(?:cota|quota|cr[eé]ditos?)\b.{0,20}\b(?:esgotad[ao]s?|excedid[ao]s?|insuficientes?)\b',
    r'\b(?:limit|limite|quota|cota)\b.{0,80}\b(?:try again in|resets? in|tente novamente em|renova em)\b\s*\d',
    r'\b(?:try again in|tente novamente em)\s*\d+\s*(?:s|sec|seconds?|m|min|minutes?|h|hours?|segundos?|minutos?|horas?)\b.{0,60}\b(?:limit|quota|cota|limite)',
)]


def looks_like_quota(text):
    """True when provider output reads like quota/rate-limit exhaustion (EN and PT-BR)."""
    if type(text) is not str or not text.strip():
        return False
    flat = ' '.join(text.split())[:20000]
    return any(p.search(flat) for p in _SIGNALS)


def _clock(now):
    now = datetime.now(timezone.utc) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ContractError('policy clock must be timezone aware')
    return now.astimezone(timezone.utc)


def _date(value):
    try:
        return _clock(datetime.fromisoformat(str(value).replace('Z', '+00:00')))
    except ValueError:
        raise ContractError('invalid timestamp') from None


def _stamp(moment):
    return moment.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _executor(executor):
    if (type(executor) is not dict or type(executor.get('agent')) is not str
            or type(executor.get('model')) is not str or not executor['agent'] or not executor['model']):
        raise ContractError('executor needs agent and model')
    return executor['agent'], executor['model']


def _scope(store, conn):
    return store.transaction() if conn is None else nullcontext(conn)


def _table(db):
    db.execute('CREATE TABLE IF NOT EXISTS contract_executor_cooldown(agent TEXT NOT NULL, '
               'model TEXT NOT NULL, until TEXT NOT NULL, reason TEXT NOT NULL, '
               'PRIMARY KEY(agent, model))')


def mark_exhausted(store, executor, until, reason, *, conn=None):
    """Make an executor unavailable until `until` (RFC3339 UTC). Never shortens a cooldown."""
    agent, model = _executor(executor)
    if type(reason) is not str or not reason.strip():
        raise ContractError('cooldown requires a reason')
    until = _stamp(_date(until))
    with _scope(store, conn) as db:
        _table(db)
        row = db.execute('SELECT until FROM contract_executor_cooldown WHERE agent=? AND model=?',
                         (agent, model)).fetchone()
        if row and _date(row[0]) >= _date(until):
            return {'agent': agent, 'model': model, 'until': row[0]}
        db.execute('INSERT OR REPLACE INTO contract_executor_cooldown VALUES(?,?,?,?)',
                   (agent, model, until, reason))
        return {'agent': agent, 'model': model, 'until': until}


def is_available(store, executor, now, *, conn=None):
    agent, model = _executor(executor)
    now = _clock(now)
    with _scope(store, conn) as db:
        _table(db)
        row = db.execute('SELECT until FROM contract_executor_cooldown WHERE agent=? AND model=?',
                         (agent, model)).fetchone()
        return row is None or _date(row[0]) <= now


def next_executor(store, chain, now, *, conn=None):
    """First executor of the ordered chain that is not cooling down, else None."""
    if type(chain) not in (list, tuple):
        raise ContractError('chain must be an ordered list')
    with _scope(store, conn) as db:
        for item in chain:
            if is_available(store, item, now, conn=db):
                return dict(item)
        return None


def _state(store, project_id, task_id, now):
    catalog = store.catalog()
    entry = catalog.get(task_id)
    if not entry or entry['kind'] != 'Task' or entry['data']['project_id'] != project_id:
        raise ContractError('task missing or outside project')
    task = entry['data']
    attempts = [e['data'] for e in catalog.values()
                if e['kind'] == 'Attempt' and e['data']['task_id'] == task_id]
    open_ = [a for a in attempts if a['state'] in dispatch.OPEN_STATES - {'reported'}]
    return task, (open_[0] if len(open_) == 1 else None)


def evaluate(store, project_id, task_id, *, now=None, signal_text=None):
    """Decide none|replace|reconcile|escalate. Only side effect: executor cooldown on a quota signal."""
    now = _clock(now)
    task, attempt = _state(store, project_id, task_id, now)
    if task['state'] != 'running':
        return {'action': 'none', 'reason': 'task is not running'}
    budget = task['retry_budget']
    spent = budget['used_attempts'] >= budget['max_attempts']
    if attempt is None:
        if spent:
            return {'action': 'escalate', 'reason': 'retry budget exhausted and no open attempt'}
        return {'action': 'none', 'reason': 'no open attempt to hand off'}
    quota = signal_text is not None and looks_like_quota(signal_text)
    dead = attempt['id'] in leases.expired(store, now=now)
    if not quota and not dead:
        return {'action': 'none', 'reason': 'attempt healthy'}
    cause = 'quota signal from executor' if quota else 'lease expired'
    if quota:
        mark_exhausted(store, attempt['executor'], _stamp(now + DEFAULT_COOLDOWN), 'quota signal')
    if dispatch.pending_effects(store, attempt['id']):
        return {'action': 'reconcile', 'reason': cause + '; pending external effects need reconciliation'}
    if spent:
        return {'action': 'escalate', 'reason': cause + '; retry budget exhausted'}
    return {'action': 'replace', 'reason': cause}


def handoff_if_needed(store, project_id, task_id, *, chain, request_id, input_digest, now=None,
                      signal_text=None, fallback_context=None):
    """Apply evaluate() and, when it says replace, move the task to the next free executor.

    Replay with the same request_id returns the original replacement without spending budget.
    """
    now = _clock(now)
    for entry in store.catalog().values():
        data = entry['data']
        if (entry['kind'] == 'Attempt' and data['project_id'] == project_id
                and data['idempotency_key'] == request_id and data['task_id'] == task_id):
            return {'action': 'replace', 'attempt': data, 'reason': 'replay of earlier handoff'}
    verdict = evaluate(store, project_id, task_id, now=now, signal_text=signal_text)
    if verdict['action'] != 'replace':
        return {'action': verdict['action'], 'attempt': None, 'reason': verdict['reason']}
    task, current = _state(store, project_id, task_id, now)
    skip = (current['executor']['agent'], current['executor']['model'])
    role = roles.role_of(task)
    # Chain entries are only declared (no token): drop anyone the task's role forbids as author.
    # Security needs an authenticated executor, so its handoff always escalates to a human.
    candidates = [c for c in chain if _executor(c) != skip
                  and roles.author_allowed(role, roles.family_of(*_executor(c)))[0]]
    target = next_executor(store, candidates, now)
    if target is None:
        return {'action': 'escalate', 'attempt': None, 'reason': 'no available executor in chain'}
    moved = dispatch.replace_executor(store, project_id, task_id, new_executor=target,
                                      request_id=request_id, reason=verdict['reason'],
                                      input_digest=input_digest, fallback_context=fallback_context)
    return {'action': 'replace', 'attempt': moved['attempt'], 'reason': verdict['reason']}
