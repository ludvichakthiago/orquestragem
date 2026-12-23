"""Per-attempt Git worktrees: isolated edits and non-destructive conflict checks.

Worktrees live outside the repository. Removal never discards uncommitted work
and never deletes the attempt branch, so both sides of a conflict stay intact.
"""
from pathlib import Path
import re
import subprocess
import uuid

try:
    from .contracts import ContractError
except ImportError:
    from contracts import ContractError


def _git(cwd, *args, ok=(0,)):
    done = subprocess.run(['git', *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=120)
    if done.returncode not in ok:
        raise ContractError('git ' + args[0] + ' failed: ' + done.stderr.strip()[:300])
    return done


def _ref(value):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,120}', value) or '..' in value:
        raise ContractError('unsafe git ref')
    return value


def branch_name(task_id, number):
    try:
        if str(uuid.UUID(task_id)) != task_id:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ContractError('task_id must be a canonical UUID') from None
    if type(number) is not int or number < 1:
        raise ContractError('attempt number must be positive')
    return 'fabrica/%s-a%d' % (task_id[:8], number)


def create(repo, root, task_id, number, *, base_ref='HEAD'):
    """Create (or return the existing) isolated worktree for one attempt."""
    branch = branch_name(task_id, number)
    base = _git(repo, 'rev-parse', '--verify', _ref(base_ref) + '^{commit}').stdout.strip()
    path = Path(root).resolve() / task_id / ('a%d' % number)
    listed = _git(repo, 'worktree', 'list', '--porcelain').stdout
    if any(line == 'worktree ' + path.as_posix() for line in listed.splitlines()):
        return {'path': str(path), 'branch': branch,
                'base_commit': _git(path, 'merge-base', 'HEAD', base).stdout.strip(), 'replay': True}
    if path.exists():
        raise ContractError('worktree path exists but is not registered')
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, 'worktree', 'add', '-b', branch, str(path), base)
    return {'path': str(path), 'branch': branch, 'base_commit': base, 'replay': False}


def dirty(path):
    return bool(_git(path, 'status', '--porcelain').stdout.strip())


def head(path):
    return _git(path, 'rev-parse', 'HEAD').stdout.strip()


def remove(repo, path):
    """Remove a clean worktree; refuse if it holds uncommitted work. Branch is kept."""
    if dirty(path):
        raise ContractError('worktree has uncommitted work; commit or preserve it first')
    _git(repo, 'worktree', 'remove', str(path))
    return {'removed': str(path)}


def conflicts(repo, branch_a, branch_b):
    """Return conflicting paths a merge of two branches would produce; mutates nothing."""
    done = _git(repo, 'merge-tree', '--write-tree', '--name-only', '--no-messages',
                _ref(branch_a), _ref(branch_b), ok=(0, 1))
    if done.returncode == 0:
        return []
    lines = done.stdout.splitlines()[1:]
    return sorted({line for line in lines if line.strip()})
