"""Reproducible integration of an accepted deliverable into a target branch.

Never pushes, never touches the user's working tree: the merge happens in a throwaway
detached worktree and the branch advances by an atomic update-ref with old-value check.
Results and refusals are recorded as Artifacts (kinds 'integration' / 'integration_refusal')
linked to the exact deliverable through extensions; the Event schema has no integration type.
"""
from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import UUID, uuid5

try:
    from .contracts import ContractError
    from . import worktrees, gate_checks
except ImportError:
    from contracts import ContractError
    import worktrees
    import gate_checks

PROTECTED = frozenset({'main', 'master', 'trunk', 'develop', 'production', 'prod'})
PROTECTED_PREFIXES = ('release/',)
_SHA40 = re.compile(r'^[0-9a-f]{40}$')
AUTHOR = 'integration.engine'
_IDENT = ('-c', 'user.name=Fabrica Integracao', '-c', 'user.email=fabrica@localhost',
          '-c', 'commit.gpgsign=false')


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _branch(name, allow_protected):
    if type(name) is not str:
        raise ContractError('target_branch must be text')
    short = name[len('refs/heads/'):] if name.startswith('refs/heads/') else name
    worktrees._ref(short)
    low = short.lower()
    if (low in PROTECTED or low.startswith(PROTECTED_PREFIXES)) and allow_protected is not True:
        raise ContractError('protected target branch; allow_protected=True required')
    return short


def _tip(repo, branch):
    done = subprocess.run(['git', 'rev-parse', '--verify', '-q', 'refs/heads/%s^{commit}' % branch],
                          cwd=str(repo), capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise ContractError('target branch does not exist')
    return done.stdout.strip()


def _resolve(store, project_id, task_id):
    catalog = store.catalog()
    task = catalog.get(task_id)
    if not task or task['kind'] != 'Task' or task['data']['project_id'] != project_id:
        raise ContractError('task missing or outside project')
    if task['data']['state'] != 'completed':
        raise ContractError('task is not completed by the quality gate')
    accepted = store.acceptances(task_id)
    if not accepted:
        raise ContractError('task has no gate acceptance')
    subject = catalog.get(accepted[-1]['basis'].get('subject_id'))
    if (not subject or subject['kind'] != 'Artifact' or subject['data']['kind'] != 'deliverable'
            or subject['data']['task_id'] != task_id or not subject['data'].get('commit')):
        raise ContractError('accepted deliverable with commit not found')
    deliverable = subject['data']
    attempt = catalog.get(deliverable['attempt_id'])
    if not attempt or attempt['kind'] != 'Attempt' or attempt['data']['state'] != 'validated':
        raise ContractError('no validated attempt')
    return attempt['data'], deliverable, catalog


def _sha(repo, ref):
    done = subprocess.run(['git', 'rev-parse', '--verify', '--end-of-options',
                           worktrees._ref(ref) + '^{commit}'], cwd=str(repo),
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise ContractError('deliverable commit not found in repository')
    return done.stdout.strip()


def _verify(repo, deliverable):
    """Returns a copy of the deliverable whose commit/base_commit are resolved full SHAs."""
    commit, base = deliverable.get('commit'), deliverable.get('base_commit')
    if not commit or not base:
        raise ContractError('deliverable lacks commit/base_commit')
    sha, base_sha = _sha(repo, commit), _sha(repo, base)
    if _SHA40.match(commit) and sha != commit:
        raise ContractError('deliverable commit mismatch')
    try:
        diff = gate_checks._git_bytes(repo, 'diff', '--binary', base_sha, sha)
    except ContractError:
        raise ContractError('deliverable commit not found in repository') from None
    if hashlib.sha256(diff).hexdigest() != deliverable['digest']['value']:
        raise ContractError('deliverable tampered: commit does not match recorded digest')
    return dict(deliverable, commit=sha, base_commit=base_sha)


def _checked_out(repo, branch):
    done = subprocess.run(['git', 'worktree', 'list', '--porcelain'], cwd=str(repo),
                          capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120)
    if done.returncode != 0:
        raise ContractError('git worktree list failed')
    return ('branch refs/heads/' + branch) in done.stdout.splitlines()


def preview(repo_path, target_branch, commit):
    """Read-only: files that would conflict merging commit into target_branch ([] if clean)."""
    branch = _branch(target_branch, True)
    done = subprocess.run(['git', 'merge-tree', '--write-tree', '--name-only', '--no-messages',
                          'refs/heads/' + branch, worktrees._ref(commit)],
                          cwd=str(repo_path), capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=120)
    if done.returncode == 0:
        return []
    if done.returncode != 1:
        raise ContractError('git merge-tree failed: ' + done.stderr.strip()[:300])
    return sorted({l for l in done.stdout.splitlines()[1:] if l.strip()})


def _record(store, attempt, deliverable, kind, branch, key, result_commit, target_base, info):
    ident = str(uuid5(UUID(deliverable['id']), '%s|%s|%s' % (kind, branch, key)))
    body = json.dumps(info, sort_keys=True, separators=(',', ':'))
    data = dict(schema_version=1, id=ident, project_id=attempt['project_id'], created_at=_now(),
                task_id=attempt['task_id'], attempt_id=attempt['id'], kind=kind,
                location='%s/%s/%s' % (kind, attempt['id'], ident[:12]),
                digest={'algorithm': 'sha256', 'value': hashlib.sha256(body.encode()).hexdigest()},
                author_id=AUTHOR, size_bytes=len(body), base_commit=target_base,
                extensions={'integration:record': dict(info, deliverable_id=deliverable['id'],
                            deliverable_digest=deliverable['digest']['value'],
                            deliverable_commit=deliverable['commit'],
                            deliverable_base=deliverable['base_commit'], target_branch=branch)})
    if result_commit:
        data['commit'] = result_commit
    with store.transaction() as conn:
        existing = store.catalog(conn).get(ident)
        if existing:  # same refusal/intent repeated: keep the original record
            return existing['data']
        return store.insert('Artifact', data, conn)


def _view(art, replay):
    rec = art['extensions']['integration:record']
    return dict(rec, status='integrated' if art['kind'] == 'integration' else 'refused',
                artifact_id=art['id'], result_commit=art.get('commit'), target_base=art['base_commit'],
                replay=replay)


def _find(catalog, kind, deliverable, branch):
    found = [e['data'] for e in catalog.values() if e['kind'] == 'Artifact' and e['data']['kind'] == kind
             and e['data'].get('extensions', {}).get('integration:record', {}).get('deliverable_id') == deliverable['id']
             and e['data']['extensions']['integration:record'].get('target_branch') == branch]
    return max(found, key=lambda d: (d['created_at'], d['id'])) if found else None


def _is_ancestor(repo, a, b):
    return subprocess.run(['git', 'merge-base', '--is-ancestor', a, b], cwd=str(repo),
                          capture_output=True, timeout=120).returncode == 0


def integrate(store, project_id, repo_path, task_id, target_branch, *, allow_protected=False,
              _before_update=None):
    """Integrate the accepted deliverable. Returns dict with status 'integrated' or 'refused'."""
    branch = _branch(target_branch, allow_protected)
    attempt, deliverable, catalog = _resolve(store, project_id, task_id)
    repo = Path(repo_path)
    deliverable = _verify(repo, deliverable)
    done_art = _find(catalog, 'integration', deliverable, branch)
    if done_art:  # idempotent replay
        return _view(done_art, True)
    tip = _tip(repo, branch)
    intent = _find(catalog, 'integration_intent', deliverable, branch)
    if intent and intent.get('commit') and (tip == intent['commit'] or _is_ancestor(repo, intent['commit'], tip)):
        # the ref was advanced but the final record was lost: complete it, never call it already_contained
        art = _record(store, attempt, deliverable, 'integration', branch, 'ok', intent['commit'],
                      intent['base_commit'], {'already_contained': False, 'reconciled': True})
        return _view(art, False)
    if _checked_out(repo, branch):
        art = _record(store, attempt, deliverable, 'integration_refusal', branch, 'checked_out|' + tip, None, tip,
                      {'reason': 'branch_checked_out'})
        return _view(art, False)
    commit = deliverable['commit']
    conflicts = preview(repo, branch, commit)
    if conflicts:
        art = _record(store, attempt, deliverable, 'integration_refusal', branch, 'conflict|' + tip, None, tip,
                      {'reason': 'conflict', 'conflicts': conflicts})
        return _view(art, False)
    tmp = tempfile.mkdtemp(prefix='fabrica-int-')
    work = str(Path(tmp) / 'wt')
    hooks = Path(tmp) / 'nohooks'
    hooks.mkdir()
    nohooks = ('-c', 'core.hooksPath=' + str(hooks))
    late_conflicts = None
    result = None
    try:
        worktrees._git(repo, *nohooks, 'worktree', 'add', '--detach', work, tip)
        try:
            worktrees._git(work, *_IDENT, *nohooks, 'merge', '--no-ff', '--no-verify', '-m',
                           'Integra tarefa %s em %s' % (task_id[:8], branch), commit)
            result = worktrees.head(work)
        except ContractError:
            names = subprocess.run(['git', 'diff', '--name-only', '--diff-filter=U'], cwd=work,
                                   capture_output=True, text=True, encoding='utf-8', errors='replace',
                                   timeout=120).stdout
            late_conflicts = sorted({l for l in names.splitlines() if l.strip()})
    finally:
        subprocess.run(['git', 'worktree', 'remove', '--force', work], cwd=str(repo),
                       capture_output=True, timeout=120)
        shutil.rmtree(tmp, ignore_errors=True)
        subprocess.run(['git', 'worktree', 'prune'], cwd=str(repo), capture_output=True, timeout=120)
    if late_conflicts is not None:
        art = _record(store, attempt, deliverable, 'integration_refusal', branch, 'conflict|' + tip, None, tip,
                      {'reason': 'conflict', 'conflicts': late_conflicts})
        return _view(art, False)
    if _before_update:
        _before_update()
    if result != tip:
        # intent before effect: a lost final record can be reconciled from this one
        _record(store, attempt, deliverable, 'integration_intent', branch, 'intent|%s|%s' % (tip, result),
                result, tip, {'expected': tip})
        done = subprocess.run(['git', 'update-ref', 'refs/heads/' + branch, result, tip],
                              cwd=str(repo), capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            try:
                current = _tip(repo, branch)
            except ContractError:
                current = None
            if current != tip:
                info = {'reason': 'target_moved', 'expected': tip}
            else:
                info = {'reason': 'update_ref_failed', 'expected': tip, 'detail': done.stderr.strip()[:300]}
            art = _record(store, attempt, deliverable, 'integration_refusal', branch,
                          '%s|%s' % (info['reason'], tip), None, tip, info)
            return _view(art, False)
    art = _record(store, attempt, deliverable, 'integration', branch, 'ok', result, tip,
                  {'already_contained': result == tip})
    return _view(art, False)
