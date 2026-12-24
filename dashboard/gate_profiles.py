"""Fixed gate command profiles configured by the owner outside project repositories.

Callers pick a profile NAME only; argv, kind and timeout always come from the owner's file.
"""
import json
import os
from pathlib import Path
import re

try:
    from .contracts import ContractError
    from . import gate_checks
except ImportError:
    from contracts import ContractError
    import gate_checks

MAX_BYTES = 64 * 1024
_NAME = re.compile(r'[a-z][a-z0-9_-]{0,31}\Z')
_FIELDS = {'argv', 'kind', 'timeout', 'jobs'}


def default_path():
    env = os.environ.get('ORQUESTRAGEM_GATE_PROFILES')
    if env:
        return Path(env)
    base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
    return Path(base) / 'hermes' / 'state' / 'orquestragem' / 'gate-profiles.json'


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ContractError('duplicate key in gate profiles')
        out[key] = value
    return out


def _profile(raw):
    if type(raw) is not dict or set(raw) - _FIELDS or not {'argv', 'kind'} <= set(raw):
        raise ContractError('profile must have argv, kind and optional timeout and jobs only')
    if raw['kind'] not in gate_checks.CHECK_KINDS:
        raise ContractError('invalid profile kind')
    timeout = raw.get('timeout', 300)
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ContractError('timeout must be an integer from 1 to 3600')
    jobs = raw.get('jobs', 1)  # >1: unittest discover pelo runner do dono em processos paralelos
    if type(jobs) is not int or not 1 <= jobs <= gate_checks.MAX_JOBS:
        raise ContractError('jobs must be an integer from 1 to %d' % gate_checks.MAX_JOBS)
    argv, _ = gate_checks._clean_argv(raw['argv'])
    return {'argv': list(argv), 'kind': raw['kind'], 'timeout': timeout, 'jobs': jobs}


def load(path=None):
    path = Path(path) if path else default_path()
    try:
        with open(path, 'rb') as f:
            data = f.read(MAX_BYTES + 1)
    except OSError as exc:
        raise ContractError('gate profiles unreadable') from exc
    if len(data) > MAX_BYTES:
        raise ContractError('gate profiles file too large')
    try:
        doc = json.loads(data.decode('utf-8'), object_pairs_hook=_pairs)
    except (ValueError, UnicodeDecodeError) as exc:
        if isinstance(exc, ContractError):
            raise
        raise ContractError('gate profiles are not valid JSON') from exc
    if type(doc) is not dict or set(doc) != {'version', 'projects'} or doc['version'] != 1 \
            or type(doc['version']) is not int or type(doc['projects']) is not dict:
        raise ContractError('gate profiles must be {"version":1,"projects":{...}}')
    out = {}
    for project, profiles in doc['projects'].items():
        if not project or type(profiles) is not dict:
            raise ContractError('invalid project entry')
        out[project] = {}
        for name, raw in profiles.items():
            if not _NAME.match(name):
                raise ContractError('invalid profile name')
            out[project][name] = _profile(raw)
    return out


def get(project, profile, path=None):
    found = load(path).get(project, {}).get(profile) if type(project) is str and type(profile) is str else None
    if not found:
        raise ContractError('unknown profile')
    return {'argv': list(found['argv']), 'kind': found['kind'], 'timeout': found['timeout'], 'jobs': found['jobs']}


def write_default(path=None):
    path = Path(path) if path else default_path()
    doc = {'version': 1, 'projects': {'orquestragem': {
        'tests': {'argv': ['python', '-I', '-B', '-m', 'unittest', 'discover', '-s', 'tests'],
                  'kind': 'test', 'timeout': 600},
        'vram': {'argv': ['node', 'tests/vram.cjs'], 'kind': 'test', 'timeout': 120}}}}
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, 'x', encoding='utf-8') as f:
            json.dump(doc, f, indent=2)
            f.write('\n')
    except FileExistsError:
        return False
    return True


def run_profile(store, attempt_id, project, profile, worktree_path, criterion_ids, *, path=None):
    chosen = get(project, profile, path)
    return gate_checks.run_check(store, attempt_id, chosen['argv'], worktree_path, kind=chosen['kind'],
                                 criterion_ids=criterion_ids, timeout=chosen['timeout'], allow_inline=False,
                                 jobs=chosen['jobs'])


def run_artifacts(store, attempt_id, project, profile, worktree_path, criterion_ids, paths, *, path=None):
    """Criterio 'artifact' (ou check --require-path): existencia no commit entregue e cada arquivo de
    teste rodado sozinho com o interpretador do perfil do dono."""
    chosen = get(project, profile, path)
    return gate_checks.check_artifacts(store, attempt_id, worktree_path, paths, criterion_ids=criterion_ids,
                                       profile_argv=chosen['argv'], timeout=chosen['timeout'])
