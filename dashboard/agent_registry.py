"""Agent registry with token authentication for executor/reviewer identities.

Only a scrypt hash of each token is stored; the token is returned once by
register/rotate. Failed attempts persist (own committed transaction) and lock
the agent for a short time.
"""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import gc
import hashlib
import hmac
import json
import os
import re
import secrets

try:
    from .contracts import ContractError, actor_key, RESERVED_ACTORS
    from . import roles as roles_
except ImportError:
    from contracts import ContractError, actor_key, RESERVED_ACTORS
    import roles as roles_

# gestor and checker are used by the remote agent API (controle.agent_control); approver stays owner-side.
ROLES = frozenset({'executor', 'reviewer', 'approver', 'gestor', 'checker'})
MAX_FAILURES = 5
LOCK_SECONDS = 60
GENERIC = 'invalid agent credentials'
_ID = re.compile(r'[A-Za-z0-9._ -]{1,64}')


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _parse(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _now(now):
    if now is None:
        return datetime.now(timezone.utc)
    if type(now) is not datetime or now.tzinfo is None:
        raise ContractError('now must be a timezone-aware datetime')
    return now


def _scope(store, conn):
    return store.transaction() if conn is None else nullcontext(conn)


def _ensure(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS contract_agents('
                 'agent_id TEXT PRIMARY KEY, display TEXT NOT NULL, roles TEXT NOT NULL, '
                 'salt BLOB NOT NULL, token_hash BLOB NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, '
                 'failures INTEGER NOT NULL DEFAULT 0, locked_until TEXT, created_at TEXT NOT NULL)')
    # Additive migration: model family set by the owner (None = not declared; never trusted for security).
    if 'family' not in {row[1] for row in conn.execute('PRAGMA table_info(contract_agents)')}:
        conn.execute('ALTER TABLE contract_agents ADD COLUMN family TEXT')


def _hash(token, salt):
    data = token.encode('utf-8')
    try:
        return hashlib.scrypt(data, salt=salt, n=2 ** 14, r=8, p=1)
    except MemoryError:  # os 16 MiB do scrypt sob pressao de memoria: libera o que der e tenta uma vez
        gc.collect()
        return hashlib.scrypt(data, salt=salt, n=2 ** 14, r=8, p=1)


def _key(agent_id):
    if (type(agent_id) is not str or not _ID.fullmatch(agent_id) or not actor_key(agent_id)):
        raise ContractError('agent_id must be 1-64 chars of [A-Za-z0-9._ -]')
    return actor_key(agent_id)


def _roles(roles):
    if (type(roles) not in (list, tuple, set, frozenset) or not roles
            or any(type(r) is not str or r not in ROLES for r in roles)):
        raise ContractError('roles must be a non-empty subset of ' + '/'.join(sorted(ROLES)))
    return sorted(set(roles))


def _family(family):
    try:
        return roles_.check_family(family)
    except ValueError as exc:
        raise ContractError(str(exc)) from None


RESERVED = RESERVED_ACTORS  # actor of the owner's panel Approvals (painel_acoes)


def register(store, agent_id, roles, *, family=None, conn=None):
    key, role_list, family = _key(agent_id), _roles(roles), _family(family)
    if key in RESERVED:
        raise ContractError('agent_id is reserved for the owner')
    token, salt = secrets.token_urlsafe(32), os.urandom(16)
    with _scope(store, conn) as c:
        _ensure(c)
        if c.execute('SELECT 1 FROM contract_agents WHERE agent_id=?', (key,)).fetchone():
            raise ContractError('agent already registered')
        c.execute('INSERT INTO contract_agents(agent_id, display, roles, salt, token_hash, disabled, '
                  'failures, locked_until, created_at, family) VALUES(?,?,?,?,?,0,0,NULL,?,?)',
                  (key, ' '.join(agent_id.split()), json.dumps(role_list), salt,
                   _hash(token, salt), _iso(datetime.now(timezone.utc)), family))
    return {'agent_id': key, 'roles': role_list, 'family': family, 'token': token}


def family(store, agent_id, *, conn=None):
    """Family the owner registered for this agent, or None. Call after authenticate()."""
    key = _key(agent_id)
    with _scope(store, conn) as c:
        _ensure(c)
        row = c.execute('SELECT family FROM contract_agents WHERE agent_id=?', (key,)).fetchone()
    return row[0] if row else None


def set_family(store, agent_id, family_, *, conn=None):
    """Owner-only (admin CLI): declare the model family of an existing agent."""
    key, family_ = _key(agent_id), _family(family_)
    with _scope(store, conn) as c:
        _existing(c, key)
        c.execute('UPDATE contract_agents SET family=? WHERE agent_id=?', (family_, key))
    return {'agent_id': key, 'family': family_}


def _check(c, key, token, role, moment):
    """Return (ok, state_changed). role may be a str or a frozenset of acceptable roles."""
    row = c.execute('SELECT roles, salt, token_hash, disabled, failures, locked_until '
                    'FROM contract_agents WHERE agent_id=?', (key,)).fetchone()
    if row is None:
        _hash('x', b'\0' * 16)  # similar cost for unknown agents
        return False, False
    roles, salt, digest, disabled, failures, locked = row
    if locked and _parse(locked) > moment:
        return False, False
    if locked:  # lock expired: fresh budget
        failures = 0
    good = (type(token) is str and hmac.compare_digest(_hash(token, bytes(salt)), bytes(digest))
            and not disabled and _held(json.loads(roles), role))
    if good:
        c.execute('UPDATE contract_agents SET failures=0, locked_until=NULL WHERE agent_id=?', (key,))
        return True, True
    failures += 1
    until = _iso(moment + timedelta(seconds=LOCK_SECONDS)) if failures >= MAX_FAILURES else None
    if until:
        failures = 0
    c.execute('UPDATE contract_agents SET failures=?, locked_until=? WHERE agent_id=?',
              (failures, until, key))
    return False, True


def _held(held, wanted):
    return bool(set(held) & wanted) if isinstance(wanted, frozenset) else wanted in held


def authenticate(store, agent_id, token, role, *, now=None, conn=None):
    moment = _now(now)
    try:
        key = _key(agent_id)
    except ContractError:
        raise ContractError(GENERIC) from None
    if role not in ROLES:
        raise ContractError(GENERIC)
    # Own transaction commits the failure counter before the error is raised.
    # With a caller-supplied conn, persistence depends on the caller committing.
    with _scope(store, conn) as c:
        _ensure(c)
        ok, _ = _check(c, key, token, role, moment)
    if not ok:
        raise ContractError(GENERIC)
    return key


def authenticate_any(store, agent_id, token, roles, *, now=None, conn=None):
    """Authenticate once and return (agent_id, held) where held is the sorted subset of `roles`
    the agent holds. Same generic error, lockout and failure counter as authenticate()."""
    moment = _now(now)
    if (type(roles) not in (list, tuple, set, frozenset) or not roles
            or any(type(r) is not str or r not in ROLES for r in roles)):
        raise ContractError(GENERIC)
    wanted = frozenset(roles)
    try:
        key = _key(agent_id)
    except ContractError:
        raise ContractError(GENERIC) from None
    with _scope(store, conn) as c:
        _ensure(c)
        ok, _ = _check(c, key, token, wanted, moment)
        held = (sorted(wanted & set(json.loads(c.execute('SELECT roles FROM contract_agents WHERE agent_id=?',
                                                         (key,)).fetchone()[0]))) if ok else [])
    if not ok:
        raise ContractError(GENERIC)
    return key, held


def _existing(c, key):
    _ensure(c)
    if not c.execute('SELECT 1 FROM contract_agents WHERE agent_id=?', (key,)).fetchone():
        raise ContractError('unknown agent')


def rotate(store, agent_id, *, conn=None):
    key = _key(agent_id)
    token, salt = secrets.token_urlsafe(32), os.urandom(16)
    with _scope(store, conn) as c:
        _existing(c, key)
        c.execute('UPDATE contract_agents SET salt=?, token_hash=?, failures=0, locked_until=NULL '
                  'WHERE agent_id=?', (salt, _hash(token, salt), key))
    return token


def disable(store, agent_id, *, conn=None):
    key = _key(agent_id)
    with _scope(store, conn) as c:
        _existing(c, key)
        c.execute('UPDATE contract_agents SET disabled=1 WHERE agent_id=?', (key,))
    return key


def list_agents(store, *, conn=None):
    with _scope(store, conn) as c:
        _ensure(c)
        return [{'agent_id': r[0], 'display': r[1], 'roles': json.loads(r[2]),
                 'disabled': bool(r[3]), 'locked_until': r[4], 'created_at': r[5], 'family': r[6]}
                for r in c.execute('SELECT agent_id, display, roles, disabled, locked_until, created_at, family '
                                   'FROM contract_agents ORDER BY agent_id')]


def write_token_file(directory, agent_id, token, *, replace=False):
    """Write <directory>/<agent>.token; refuses to overwrite unless replace=True (rotate)."""
    key = _key(agent_id)
    if type(token) is not str or not token:
        raise ContractError('token must be a non-empty string')
    from pathlib import Path
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (key + '.token')
    try:
        with open(path, 'w' if replace else 'x', encoding='utf-8') as handle:
            handle.write(token)
    except FileExistsError:
        raise ContractError('token file already exists; rotate to replace it') from None
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path
