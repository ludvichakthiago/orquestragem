"""Owner-defined external-provider budget per project (tokens and micro-USD).

grant_external() needs an authenticated agent holding role 'approver' (same pattern as
release_package.approve). authorize_call() debits idempotently by request_id and refuses without a
live, in-scope grant. Every call, allowed or denied, lands in the audit table. No network access.

Standing subscription authorization (allow_subscription/revoke_subscription): owner-only, written only
by scripts/fabrica_admin.py (direct DB access, never a panel op). Accepted only for
roles.SUBSCRIPTION_FAMILIES (fixed price); it authorizes routing to that family without a grant and
without expiry until revoked. Paid API providers stay grant-only. It never debits nor authorizes
authorize_call().
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

try:
    from .contracts import ContractError
    from . import agent_registry
    from .roles import SUBSCRIPTION_FAMILIES
except ImportError:
    from contracts import ContractError
    import agent_registry
    from roles import SUBSCRIPTION_FAMILIES

ROLE = 'approver'
ALL_PROJECTS = '*'
MAX_HOURS = 72
MAX_VALUE = 10 ** 15


def _now(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if type(now) is not datetime or now.tzinfo is None:
        raise ContractError('now must be a timezone-aware datetime')
    return now


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _parse(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _int(value, name, minimum):
    if type(value) is not int or not minimum <= value <= MAX_VALUE:
        raise ContractError('%s must be an integer >= %d (not bool)' % (name, minimum))
    return value


def _text(value, name):
    if type(value) is not str or not value.strip() or len(value) > 128:
        raise ContractError('%s must be a non-empty string' % name)
    return value.strip()


def _ensure(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS budget_grants(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, '
                 'provider TEXT NOT NULL, max_tokens INTEGER NOT NULL, max_cost INTEGER NOT NULL, '
                 'used_tokens INTEGER NOT NULL DEFAULT 0, used_cost INTEGER NOT NULL DEFAULT 0, '
                 'approver_id TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, '
                 'superseded INTEGER NOT NULL DEFAULT 0)')
    conn.execute('CREATE TABLE IF NOT EXISTS budget_audit(seq INTEGER PRIMARY KEY AUTOINCREMENT, '
                 'at TEXT NOT NULL, project_id TEXT NOT NULL, provider TEXT, request_id TEXT, '
                 'event TEXT NOT NULL, tokens INTEGER, cost INTEGER, grant_id TEXT, reason TEXT)')
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS budget_audit_once ON budget_audit(project_id, request_id) "
                 "WHERE event='allowed'")
    conn.execute('CREATE TABLE IF NOT EXISTS subscription_auth(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, '
                 'provider TEXT NOT NULL, created_at TEXT NOT NULL, revoked_at TEXT)')


def _audit(conn, moment, project_id, provider, request_id, event, tokens, cost, grant_id, reason=None):
    conn.execute('INSERT INTO budget_audit(at,project_id,provider,request_id,event,tokens,cost,grant_id,reason) '
                 'VALUES(?,?,?,?,?,?,?,?,?)',
                 (_iso(moment), project_id, provider, request_id, event, tokens, cost, grant_id, reason))


def grant_external(store, project_id, provider, max_tokens, max_cost_micro_usd, expires_in_h,
                   approver_id, token, *, now=None):
    """Owner approves a scoped, expiring budget. A new grant supersedes the previous one for the same scope."""
    project_id, provider = _text(project_id, 'project_id'), _text(provider, 'provider')
    _int(max_tokens, 'max_tokens', 1)
    _int(max_cost_micro_usd, 'max_cost_micro_usd', 0)
    if type(expires_in_h) is not int or not 1 <= expires_in_h <= MAX_HOURS:
        raise ContractError('expires_in_h must be an integer from 1 to %d' % MAX_HOURS)
    moment = _now(now)
    key = agent_registry.authenticate(store, approver_id, token, ROLE, now=moment)
    ident = str(uuid4())
    with store.transaction() as conn:
        _ensure(conn)
        conn.execute('UPDATE budget_grants SET superseded=1 WHERE project_id=? AND provider=?',
                     (project_id, provider))
        expires = moment + timedelta(hours=expires_in_h)
        conn.execute('INSERT INTO budget_grants(id,project_id,provider,max_tokens,max_cost,approver_id,'
                     'created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)',
                     (ident, project_id, provider, max_tokens, max_cost_micro_usd, key, _iso(moment), _iso(expires)))
        _audit(conn, moment, project_id, provider, None, 'granted', max_tokens, max_cost_micro_usd, ident)
    return {'grant_id': ident, 'project_id': project_id, 'provider': provider, 'max_tokens': max_tokens,
            'max_cost_micro_usd': max_cost_micro_usd, 'approver_id': key, 'expires_at': _iso(expires)}


def _live(conn, project_id, moment):
    rows = conn.execute('SELECT id,provider,max_tokens,max_cost,used_tokens,used_cost,expires_at FROM budget_grants '
                        'WHERE project_id=? AND superseded=0', (project_id,)).fetchall()
    return [r for r in rows if _parse(r[6]) > moment]


def authorize_call(store, project_id, provider, tokens, request_id, *, cost_micro_usd=0, now=None):
    """Debit the grant once per request_id; raise ContractError (and audit) when refused."""
    project_id, provider, request_id = (_text(project_id, 'project_id'), _text(provider, 'provider'),
                                        _text(request_id, 'request_id'))
    _int(tokens, 'tokens', 1)
    _int(cost_micro_usd, 'cost_micro_usd', 0)
    moment = _now(now)
    refusal = None
    with store.transaction() as conn:
        _ensure(conn)
        done = conn.execute("SELECT provider,tokens,cost,grant_id FROM budget_audit WHERE project_id=? AND "
                            "request_id=? AND event='allowed'", (project_id, request_id)).fetchone()
        if done:
            if (done[0], done[1], done[2]) != (provider, tokens, cost_micro_usd):
                refusal = 'request_id already used with different parameters'
                _audit(conn, moment, project_id, provider, request_id, 'denied', tokens, cost_micro_usd, None, refusal)
            else:
                return {'allowed': True, 'replayed': True, 'grant_id': done[3], 'tokens': tokens,
                        'cost_micro_usd': cost_micro_usd}
        else:
            live = _live(conn, project_id, moment)
            scoped = [r for r in live if r[1] == provider]
            if not live:
                refusal = 'no live external budget grant'
            elif not scoped:
                refusal = 'grant does not cover this provider'
            else:
                g = scoped[0]
                if g[4] + tokens > g[2] or g[5] + cost_micro_usd > g[3]:
                    refusal = 'budget exceeded'
            if refusal:
                _audit(conn, moment, project_id, provider, request_id, 'denied', tokens, cost_micro_usd, None, refusal)
            else:
                conn.execute('UPDATE budget_grants SET used_tokens=used_tokens+?, used_cost=used_cost+? WHERE id=?',
                             (tokens, cost_micro_usd, g[0]))
                _audit(conn, moment, project_id, provider, request_id, 'allowed', tokens, cost_micro_usd, g[0])
                return {'allowed': True, 'replayed': False, 'grant_id': g[0], 'tokens': tokens,
                        'cost_micro_usd': cost_micro_usd}
    raise ContractError(refusal)


def _subscription(provider):
    if type(provider) is not str or provider.strip() not in SUBSCRIPTION_FAMILIES:
        raise ContractError('provider must be a subscription family: %s' % ', '.join(sorted(SUBSCRIPTION_FAMILIES)))
    return provider.strip()


def _scope(project_id):
    return ALL_PROJECTS if project_id is None else _text(project_id, 'project_id')


def _sub_rows(conn, where='', args=()):
    rows = conn.execute('SELECT id,project_id,provider,created_at,revoked_at FROM subscription_auth %s '
                        'ORDER BY created_at, id' % where, args).fetchall()
    return [dict(zip(('id', 'project_id', 'provider', 'created_at', 'revoked_at'), r),
                 active=r[4] is None) for r in rows]


def allow_subscription(store, provider, project_id=None, *, now=None):
    """Owner-only (CLI). Standing authorization for a subscription family; project_id None = all projects."""
    provider, scope, moment = _subscription(provider), _scope(project_id), _now(now)
    with store.transaction() as conn:
        _ensure(conn)
        known = _sub_rows(conn, 'WHERE project_id=? AND provider=? AND revoked_at IS NULL', (scope, provider))
        if known:
            return dict(known[0], created=False)
        ident = str(uuid4())
        conn.execute('INSERT INTO subscription_auth(id,project_id,provider,created_at) VALUES(?,?,?,?)',
                     (ident, scope, provider, _iso(moment)))
        _audit(conn, moment, scope, provider, None, 'subscription_allowed', None, None, None)
        return dict(_sub_rows(conn, 'WHERE id=?', (ident,))[0], created=True)


def revoke_subscription(store, provider, project_id=None, *, now=None):
    """Owner-only (CLI). Revoke active standing authorizations of provider: every scope (None) or one."""
    provider, moment = _subscription(provider), _now(now)
    with store.transaction() as conn:
        _ensure(conn)
        if project_id is None:
            where, args = 'WHERE provider=? AND revoked_at IS NULL', (provider,)
        else:
            where, args = 'WHERE provider=? AND project_id=? AND revoked_at IS NULL', (provider, _scope(project_id))
        hit = _sub_rows(conn, where, args)
        for row in hit:
            conn.execute('UPDATE subscription_auth SET revoked_at=? WHERE id=?', (_iso(moment), row['id']))
            _audit(conn, moment, row['project_id'], provider, None, 'subscription_revoked', None, None, None)
    return {'provider': provider, 'revoked': [r['id'] for r in hit]}


def list_subscriptions(store, *, active_only=False):
    with store.transaction() as conn:
        _ensure(conn)
        rows = _sub_rows(conn, 'WHERE revoked_at IS NULL' if active_only else '')
    return rows


def subscription_providers(store, project_id):
    """Providers with an active standing authorization for this project or for all projects."""
    project_id = _text(project_id, 'project_id')
    with store.transaction() as conn:
        _ensure(conn)
        rows = conn.execute('SELECT DISTINCT provider FROM subscription_auth WHERE revoked_at IS NULL AND '
                            'project_id IN (?,?)', (project_id, ALL_PROJECTS)).fetchall()
    return frozenset(r[0] for r in rows if r[0] in SUBSCRIPTION_FAMILIES)


def status(store, project_id, *, now=None):
    project_id = _text(project_id, 'project_id')
    moment = _now(now)
    with store.transaction() as conn:
        _ensure(conn)
        grants = []
        for r in conn.execute('SELECT id,provider,max_tokens,max_cost,used_tokens,used_cost,expires_at,approver_id '
                              'FROM budget_grants WHERE project_id=? AND superseded=0 ORDER BY created_at', (project_id,)):
            active = _parse(r[6]) > moment
            grants.append({'grant_id': r[0], 'provider': r[1], 'max_tokens': r[2], 'max_cost_micro_usd': r[3],
                           'used_tokens': r[4], 'used_cost_micro_usd': r[5], 'remaining_tokens': r[2] - r[4],
                           'remaining_cost_micro_usd': r[3] - r[5], 'expires_at': r[6], 'approver_id': r[7],
                           'active': active})
        audit = [dict(zip(('seq', 'at', 'provider', 'request_id', 'event', 'tokens', 'cost_micro_usd', 'grant_id',
                           'reason'), r)) for r in conn.execute(
            'SELECT seq,at,provider,request_id,event,tokens,cost,grant_id,reason FROM budget_audit '
            'WHERE project_id=? ORDER BY seq', (project_id,))]
        subscriptions = _sub_rows(conn, 'WHERE revoked_at IS NULL AND project_id IN (?,?)',
                                  (project_id, ALL_PROJECTS))
    return {'project_id': project_id, 'grants': grants, 'audit': audit, 'subscriptions': subscriptions}
