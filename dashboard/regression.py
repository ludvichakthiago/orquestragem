"""Regression engine: runs the owner's test profile and records the verdict for a proposed rule.

The caller supplies only (project, rule, folder, profile NAME).  argv/kind/timeout come from the
owner's gate profiles; `passed` and `suite_digest` are computed here, never accepted from callers.
"""
import hashlib
import json
from pathlib import Path

try:
    from .contracts import ContractError
    from . import gate_checks, gate_profiles, learning
except ImportError:
    from contracts import ContractError
    import gate_checks
    import gate_profiles
    import learning


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _deny(store, rule_id, reason):
    learning._deny(store, rule_id, 'regression_run', 'engine', reason)


def run_regression(store, project_id, rule_id, folder, profile, *, profiles_path=None):
    with store.transaction() as c:
        learning._ensure(c)
        rule = learning._row(c, rule_id)
    if type(project_id) is not str or rule['project_id'] != project_id:
        _deny(store, rule_id, 'rule belongs to another project')
    if rule['status'] != 'proposed':
        _deny(store, rule_id, 'regression can only run for a proposed rule')
    try:
        chosen = gate_profiles.get(project_id, profile, profiles_path)
        if chosen['kind'] != 'test':
            raise ContractError('regression requires a test profile')
        _, real = gate_checks._clean_argv(chosen['argv'])
        if not isinstance(folder, (str, Path)) or not Path(folder).is_dir():
            raise ContractError('folder must be an existing directory')
    except ContractError as exc:
        _deny(store, rule_id, 'regression refused: %s' % exc)
    try:
        code, text, _ = gate_checks._execute(real, str(folder), chosen['timeout'])
    except Exception as exc:  # execution failure is a recorded failure, never silent
        code, text = -1, '[engine error: %s]' % exc.__class__.__name__
    canon = json.dumps({'profile': profile, 'argv': chosen['argv'], 'exit_code': code,
                        'stdout': _sha(text.encode('utf-8')), 'stderr': _sha(b'')},
                       sort_keys=True, separators=(',', ':'))
    digest = _sha(canon.encode('utf-8'))
    passed = code == 0
    if rule['suite_digest'] == digest and rule['regression_passed'] == int(passed):
        with store.transaction() as c:
            learning._audit(c, rule_id, 'regression_run', 'engine', 'ok', 'idempotent suite=%s' % digest)
        return rule
    result = learning.record_regression(store, rule_id, passed, digest)
    with store.transaction() as c:
        learning._audit(c, rule_id, 'regression_run', 'engine', 'ok',
                        'profile=%s exit=%s passed=%s' % (profile, code, passed))
    return result
