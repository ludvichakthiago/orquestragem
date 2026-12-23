"""Rule bridge to Hermes: a learned rule reaches Hermes only after evidence, regression and approval.

Lifecycle: proposed -> (regression recorded) -> approved -> revoked.  export_rules() writes only
'approved' rules.  Every action (including denials) is appended to contract_learning_audit.

record_regression() TRUSTED-CALLER CONTRACT: `passed` and `suite_digest` must come from the
regression engine (the test runner harness), never from a free caller or an agent's own claim.
This module cannot verify that; it only binds the result to the exact rule text digest and
requires a sha256 suite digest so the result is traceable. Approval uses the latest result.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import UUID, uuid5

try:
    from .contracts import ContractError, same_actor
    from . import agent_registry, release_package
except ImportError:
    from contracts import ContractError, same_actor
    import agent_registry
    import release_package

MAX_TEXT = 500
ROLE = 'approver'
_NS = UUID('3b7e1c52-8d4a-4f0e-b6a9-5c21d7e8f301')
_SECRET = re.compile(
    r'(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}'
    r'|xox[abprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}'
    r'|-----BEGIN [A-Z ]*PRIVATE KEY|bearer\s+[A-Za-z0-9._~+/=-]{16,}'
    r'|(token|secret|passw(or)?d|pass|api[_-]?key|senha)\s*(is|=|:|e)?\s*[:=]?\s*\S{4,}'
    r'|basic\s+[A-Za-z0-9+/=]{8,}|[A-Fa-f0-9]{32,}|[A-Za-z0-9+/_-]{40,}={0,2})', re.I)
_MARKUP = re.compile(r'<|>|`|^\s*#|\|', re.M)
_SHA = re.compile(r'[0-9a-f]{64}')


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _ensure(c):
    c.execute('CREATE TABLE IF NOT EXISTS contract_learning_rules('
              'id TEXT PRIMARY KEY, project_id TEXT NOT NULL, request_id TEXT NOT NULL, '
              'text TEXT NOT NULL, text_digest TEXT NOT NULL, sources TEXT NOT NULL, '
              'status TEXT NOT NULL, regression_passed INTEGER, suite_digest TEXT, '
              'approved_by TEXT, created_at TEXT NOT NULL, UNIQUE(project_id, request_id))')
    c.execute('CREATE TABLE IF NOT EXISTS contract_learning_audit('
              'seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, rule_id TEXT, '
              'action TEXT NOT NULL, actor TEXT, outcome TEXT NOT NULL, detail TEXT)')


def _audit(c, rule_id, action, actor, outcome, detail=''):
    c.execute('INSERT INTO contract_learning_audit(at,rule_id,action,actor,outcome,detail) VALUES(?,?,?,?,?,?)',
              (_now(), rule_id, action, actor, outcome, detail))


def _deny(store, rule_id, action, actor, reason):
    with store.transaction() as c:  # committed on its own before raising
        _ensure(c)
        _audit(c, rule_id, action, actor, 'denied', reason)
    raise ContractError(reason)


def _clean(text):
    if type(text) is not str or not text.strip():
        raise ContractError('rule text must be a non-empty string')
    text = ' '.join(text.split())
    if len(text) > MAX_TEXT:
        raise ContractError('rule text exceeds %d characters' % MAX_TEXT)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text) or _SECRET.search(text):
        raise ContractError('rule text looks like it contains a token or secret')
    if _MARKUP.search(text):
        raise ContractError('rule text must be plain text (no markup characters)')
    return text


def _row(c, rule_id):
    row = c.execute('SELECT id,project_id,request_id,text,text_digest,sources,status,regression_passed,'
                    'suite_digest,approved_by,created_at FROM contract_learning_rules WHERE id=?',
                    (rule_id,)).fetchone()
    if row is None:
        raise ContractError('unknown rule')
    keys = ('id', 'project_id', 'request_id', 'text', 'text_digest', 'sources', 'status',
            'regression_passed', 'suite_digest', 'approved_by', 'created_at')
    rule = dict(zip(keys, row))
    rule['sources'] = json.loads(rule['sources'])
    return rule


def propose_rule(store, project_id, text, source_task_ids, request_id):
    """Create a proposed rule; idempotent per (project_id, request_id)."""
    if type(request_id) is not str or not request_id.strip() or len(request_id) > 128:
        raise ContractError('request_id required')
    if type(project_id) is not str or not project_id:
        raise ContractError('project_id required')
    clean = _clean(text)
    if (type(source_task_ids) not in (list, tuple) or not source_task_ids
            or any(type(t) is not str for t in source_task_ids)):
        raise ContractError('source_task_ids must be a non-empty list of task ids')
    sources = sorted(set(source_task_ids))
    rule_id = str(uuid5(_NS, project_id + '\0' + request_id))
    with store.transaction() as c:
        _ensure(c)
        old = c.execute('SELECT id FROM contract_learning_rules WHERE project_id=? AND request_id=?',
                        (project_id, request_id)).fetchone()
        if old:
            rule = _row(c, old[0])
            if rule['text_digest'] != _digest(clean) or rule['sources'] != sources:
                raise ContractError('request_id already used with different content')
            return rule
        catalog = store.catalog(c)
        for task_id in sources:
            entry = catalog.get(task_id)
            if (not entry or entry['kind'] != 'Task' or entry['data']['project_id'] != project_id
                    or entry['data']['state'] != 'completed'):
                raise ContractError('source task missing, outside project or not completed: ' + task_id)
        c.execute('INSERT INTO contract_learning_rules VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,?)',
                  (rule_id, project_id, request_id, clean, _digest(clean), json.dumps(sources),
                   'proposed', _now()))
        _audit(c, rule_id, 'propose', None, 'ok', ','.join(sources))
        return _row(c, rule_id)


def record_regression(store, rule_id, passed, suite_digest):
    """Record the regression engine's verdict (see module docstring: engine-only caller)."""
    if type(passed) is not bool:
        raise ContractError('passed must be a bool')
    if type(suite_digest) is not str or not _SHA.fullmatch(suite_digest):
        raise ContractError('suite_digest must be a lowercase sha256 hex digest')
    with store.transaction() as c:
        _ensure(c)
        rule = _row(c, rule_id)
        if rule['status'] != 'proposed':
            raise ContractError('regression can only be recorded for a proposed rule')
        c.execute('UPDATE contract_learning_rules SET regression_passed=?, suite_digest=? WHERE id=?',
                  (int(passed), suite_digest, rule_id))
        _audit(c, rule_id, 'regression', None, 'ok', 'passed=%s suite=%s' % (passed, suite_digest))
        return _row(c, rule_id)


def approve_rule(store, rule_id, approver_id, token, project_id=None):
    """Approve only with approved evidence (sources completed + gate-accepted) and a passing regression."""
    key = agent_registry.authenticate(store, approver_id, token, ROLE)
    with store.transaction() as c:
        _ensure(c)
        rule = _row(c, rule_id)
    if project_id is not None and rule['project_id'] != project_id:
        _deny(store, rule_id, 'approve', key, 'rule belongs to another project')
    if rule['status'] == 'approved':
        return rule
    if rule['status'] != 'proposed':
        _deny(store, rule_id, 'approve', key, 'rule is not in proposed state')
    if rule['regression_passed'] != 1:
        _deny(store, rule_id, 'approve', key, 'regression has not passed')
    with store.transaction() as c:
        catalog = store.catalog(c)
        for task_id in rule['sources']:
            entry = catalog.get(task_id)
            if not entry or entry['data']['state'] != 'completed' or not store.acceptances(task_id, c):
                break
        else:
            entry = None
            names = [n for t in rule['sources'] for n in release_package._forbidden_actors(catalog, {'task_id': t})]
            if any(same_actor(key, n) or same_actor(approver_id, n) for n in names):
                entry = 'independence'
            else:
                _ensure(c)
                done = c.execute("UPDATE contract_learning_rules SET status='approved', approved_by=? "
                                 "WHERE id=? AND status='proposed' AND regression_passed=1", (key, rule_id))
                if done.rowcount != 1:
                    raise ContractError('rule changed during approval; retry')
                _audit(c, rule_id, 'approve', key, 'ok')
                return _row(c, rule_id)
    _deny(store, rule_id, 'approve', key,
          'approver must be independent of source authors, executors and reviewers'
          if entry == 'independence' else 'source evidence is not approved by the quality gate')


def revoke_rule(store, rule_id, actor_id, reason='revoked'):
    with store.transaction() as c:
        _ensure(c)
        rule = _row(c, rule_id)
        if rule['status'] == 'revoked':
            return rule
        c.execute("UPDATE contract_learning_rules SET status='revoked' WHERE id=?", (rule_id,))
        _audit(c, rule_id, 'revoke', str(actor_id)[:64], 'ok', str(reason)[:200])
        return _row(c, rule_id)


def audit_trail(store, rule_id=None):
    with store.transaction() as c:
        _ensure(c)
        sql = 'SELECT seq,at,rule_id,action,actor,outcome,detail FROM contract_learning_audit'
        rows = c.execute(sql + (' WHERE rule_id=?' if rule_id else '') + ' ORDER BY seq',
                         (rule_id,) if rule_id else ()).fetchall()
    return [dict(zip(('seq', 'at', 'rule_id', 'action', 'actor', 'outcome', 'detail'), r)) for r in rows]


def export_rules(store, project_id, out_path):
    """Atomically write approved rules (only) as UTF-8 markdown without BOM; returns count."""
    with store.transaction() as c:
        _ensure(c)
        rows = c.execute("SELECT id,text FROM contract_learning_rules WHERE project_id=? AND status='approved' "
                         "ORDER BY created_at,id", (project_id,)).fetchall()
        _audit(c, None, 'export', None, 'ok', '%d rules' % len(rows))
    body = '# Regras aprovadas\n\n' + ''.join('- %s <!-- %s -->\n' % (t, i) for i, t in rows)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=out.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(body.encode('utf-8'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, out)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return len(rows)
