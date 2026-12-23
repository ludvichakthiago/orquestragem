"""Durable monitor ownership; expiration proves uncertainty, never provider death."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

try:
    from .contracts import ContractError
except ImportError:
    from contracts import ContractError


def _clock(now):
    now = datetime.now(timezone.utc) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ContractError('lease clock must be timezone aware')
    return now.astimezone(timezone.utc)


def _expiry(now, ttl):
    if type(ttl) not in (int, float) or not 0 < ttl <= 3600:
        raise ContractError('lease ttl must be positive and at most 3600 seconds')
    return (now + timedelta(seconds=ttl)).isoformat()


def _date(value):
    return _clock(datetime.fromisoformat(value.replace('Z', '+00:00')))


def _attempt(store, ident, conn):
    item = store.catalog(conn).get(ident)
    if not item or item['kind'] != 'Attempt':
        raise ContractError('lease attempt missing')
    attempt = item['data']
    if attempt['state'] not in {'dispatched', 'running'}:
        raise ContractError('lease requires active attempt')
    return attempt


def claim(store, attempt_id, *, now=None, ttl=30, conn=None):
    now = _clock(now)
    expiry = _expiry(now, ttl)
    context = store.transaction() if conn is None else nullcontext(conn)
    with context as db:
        attempt = _attempt(store, attempt_id, db)
        if 'lease_expires_at' in attempt or 'heartbeat_at' in attempt:
            raise ContractError('existing lease cannot be reclaimed automatically')
        return store.claim_lease(attempt_id, expected_revision=attempt['revision'],
                                 heartbeat_at=now.isoformat(), lease_expires_at=expiry,
                                 conn=db)


def renew(store, attempt_id, token, *, now=None, ttl=30, conn=None):
    now = _clock(now)
    expiry = _expiry(now, ttl)
    if type(token) is not int or token <= 0:
        raise ContractError('positive lease token required')
    context = store.transaction() if conn is None else nullcontext(conn)
    with context as db:
        attempt = _attempt(store, attempt_id, db)
        if attempt['fencing_token'] != token:
            raise ContractError('lease token mismatch')
        if 'lease_expires_at' not in attempt or 'heartbeat_at' not in attempt:
            raise ContractError('lease missing')
        if _date(attempt['lease_expires_at']) <= now:
            raise ContractError('expired lease requires reconciliation')
        if now < _date(attempt['heartbeat_at']):
            raise ContractError('heartbeat cannot move backwards')
        if _date(expiry) < _date(attempt['lease_expires_at']):
            raise ContractError('renewal cannot shorten lease')
        revision = attempt['revision']
        attempt.update(revision=revision + 1, heartbeat_at=now.isoformat(),
                       lease_expires_at=expiry)
        return store.update('Attempt', attempt, expected_revision=revision, conn=db)


def expired(store, *, now=None):
    now = _clock(now)
    return sorted(item['data']['id'] for item in store.catalog().values()
                  if item['kind'] == 'Attempt'
                  and item['data']['state'] in {'dispatched', 'running'}
                  and 'lease_expires_at' in item['data']
                  and _date(item['data']['lease_expires_at']) <= now)
