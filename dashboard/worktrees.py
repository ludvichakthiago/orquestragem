"""Per-attempt Git worktrees: isolated edits and non-destructive conflict checks.

Worktrees live outside the repository. Removal never discards uncommitted work
and never deletes the attempt branch, so both sides of a conflict stay intact.
"""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import uuid

try:
    from .contracts import ContractError
except ImportError:
    from contracts import ContractError


# Todo git do motor: sem hooks do repositorio nem fsmonitor (um executor poderia plantar .git/hooks ou
# core.fsmonitor num worktree e o motor rodaria esse codigo na conta do dono).
GIT_SAFE = ('-c', 'core.hooksPath=NUL', '-c', 'core.fsmonitor=false')


def git_argv(*args):
    return ['git', *GIT_SAFE, *args]


def _git(cwd, *args, ok=(0,)):
    done = subprocess.run(git_argv(*args), cwd=str(cwd), capture_output=True, text=True,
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


class DependencyConflict(ContractError):
    """The deliveries of the dependencies do not merge cleanly onto the owner's HEAD."""

    def __init__(self, message, paths, commit):
        super().__init__(message)
        self.paths, self.commit = paths, commit


BASE_REFS = 'refs/fabrica/base/'


def _sha(repo, ref):
    return _git(repo, 'rev-parse', '--verify', _ref(ref) + '^{commit}').stdout.strip()


def _is_ancestor(repo, a, b):
    return _git(repo, 'merge-base', '--is-ancestor', a, b, ok=(0, 1)).returncode == 0


def dependency_base(repo, commits, *, label):
    """Base commit for an attempt whose dependencies delivered commits. Read-only for the checkout.

    Commits already contained in the owner's HEAD are skipped. One remaining commit that descends
    from HEAD is the base itself; otherwise each one is merged (no fast-forward, no hooks) onto
    HEAD with merge-tree/commit-tree, and the result is kept in refs/fabrica/base/<label>-<digest>.
    Neither the index, the working tree nor any branch of the owner moves. A conflict raises
    DependencyConflict with the conflicting paths and nothing is written.
    """
    if type(label) is not str or not re.fullmatch(r'[0-9a-f]{8}', label):
        raise ContractError('unsafe base label')
    head = _sha(repo, 'HEAD')
    pending = []
    for commit in commits:
        sha = _sha(repo, commit)
        if sha not in pending and not _is_ancestor(repo, sha, head):
            pending.append(sha)
    if not pending:
        return {'base_commit': head, 'head': head, 'ref': None, 'merged': []}
    if len(pending) == 1 and _is_ancestor(repo, head, pending[0]):
        return {'base_commit': pending[0], 'head': head, 'ref': None, 'merged': []}
    current, merged = head, []
    for sha in pending:
        if _is_ancestor(repo, sha, current):
            continue
        done = _git(repo, 'merge-tree', '--write-tree', '--name-only', '--no-messages',
                    current, sha, ok=(0, 1))
        lines = done.stdout.splitlines()
        if done.returncode == 1:
            paths = sorted({line for line in lines[1:] if line.strip()})
            raise DependencyConflict('dependency deliveries conflict: ' + ', '.join(paths)[:300], paths, sha)
        stamp = max(int(_git(repo, 'show', '-s', '--format=%ct', c).stdout.strip()) for c in (current, sha))
        env = dict(os.environ, GIT_AUTHOR_NAME='fabrica', GIT_AUTHOR_EMAIL='fabrica@fabrica.local',
                   GIT_COMMITTER_NAME='fabrica', GIT_COMMITTER_EMAIL='fabrica@fabrica.local',
                   GIT_AUTHOR_DATE='%d +0000' % stamp, GIT_COMMITTER_DATE='%d +0000' % stamp)
        made = subprocess.run(git_argv('commit-tree', lines[0].strip(), '-p', current, '-p', sha,
                               '-m', 'fabrica: integra entrega de dependencia %s' % sha[:12]),
                              cwd=str(repo), capture_output=True, text=True, encoding='utf-8',
                              errors='replace', timeout=120, env=env)
        if made.returncode != 0:
            raise ContractError('git commit-tree failed: ' + made.stderr.strip()[:300])
        current = made.stdout.strip()
        merged.append(sha)
    digest = hashlib.sha256(' '.join([head] + pending).encode()).hexdigest()[:12]
    ref = BASE_REFS + label + '-' + digest
    _git(repo, 'update-ref', ref, current)
    return {'base_commit': current, 'head': head, 'ref': ref, 'merged': merged}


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
