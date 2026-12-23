"""Approved rollback of an integration: compare-and-swap of the branch back to its previous SHA.

Needs an authenticated 'approver'. Before moving the branch, the current tip is preserved in
refs/orquestragem/rollback/<integration_id>. Never pushes, never resets, never touches a worktree.
The trail is recorded as Artifacts ('integration_rollback' / 'integration_rollback_refusal').
"""
import subprocess

try:
    from .contracts import ContractError
    from . import agent_registry, integration
except ImportError:
    from contracts import ContractError
    import agent_registry
    import integration

ROLE = 'approver'
BACKUP = 'refs/orquestragem/rollback/'


def _git(repo, *args):
    return subprocess.run(['git', *args], cwd=str(repo), capture_output=True, text=True, timeout=120)


def _ref_sha(repo, ref):
    done = _git(repo, 'rev-parse', '--verify', '-q', ref + '^{commit}')
    return done.stdout.strip() if done.returncode == 0 else None


def _view(art, replay):
    rec = art['extensions']['integration:record']
    return dict(rec, status='rolled_back' if art['kind'] == 'integration_rollback' else 'refused',
                artifact_id=art['id'], restored_commit=art.get('commit'), replay=replay)


def rollback_integration(store, project_id, folder, integration_id, approver_id, token):
    key = agent_registry.authenticate(store, approver_id, token, ROLE)
    if type(integration_id) is not str:
        raise ContractError('integration not found in project')
    catalog = store.catalog()
    entry = catalog.get(integration_id)
    if (not entry or entry['kind'] != 'Artifact' or entry['data']['kind'] != 'integration'
            or entry['data']['project_id'] != project_id):
        raise ContractError('integration not found in project')
    art = entry['data']
    rec = art['extensions']['integration:record']
    branch = integration._branch(rec['target_branch'], False)  # protected branches are refused
    integrated, old = art.get('commit'), art.get('base_commit')
    if not integrated or not old or integrated == old or rec.get('already_contained'):
        raise ContractError('integration changed nothing; nothing to roll back')
    repo = folder
    attempt = dict(id=art['attempt_id'], task_id=art['task_id'], project_id=art['project_id'])
    deliverable = dict(id=rec['deliverable_id'], digest={'value': rec['deliverable_digest']},
                       commit=rec['deliverable_commit'], base_commit=rec['deliverable_base'])
    backup = BACKUP + integration_id

    def record(kind, key_, info, result=None):
        return integration._record(store, attempt, deliverable, kind, branch, key_, result, old,
                                   dict(info, integration_id=integration_id, approver=key,
                                        integrated_commit=integrated, backup_ref=backup))

    done = integration._find(catalog, 'integration_rollback', deliverable, branch)
    if done and done['extensions']['integration:record'].get('integration_id') == integration_id:
        return _view(done, True)
    tip = integration._tip(repo, branch)
    saved = _ref_sha(repo, backup)
    if tip == old and saved == integrated:  # branch restored but the record was lost: complete it
        return _view(record('integration_rollback', 'rollback|' + integration_id, {'reconciled': True}, old), False)
    if tip != integrated:
        return _view(record('integration_rollback_refusal', 'advanced|' + tip,
                            {'reason': 'branch_advanced', 'current': tip}), False)
    if integration._checked_out(repo, branch):
        return _view(record('integration_rollback_refusal', 'checked_out|' + tip,
                            {'reason': 'branch_checked_out'}), False)
    if saved is None:
        made = _git(repo, 'update-ref', backup, tip, '0' * 40)  # create-only
        if made.returncode != 0 and _ref_sha(repo, backup) == tip:
            made = None  # a concurrent rollback created the same backup
        if made is not None and (made.returncode != 0 or _ref_sha(repo, backup) != tip):
            raise ContractError('could not create rollback backup ref')
    elif saved != tip:
        raise ContractError('rollback backup ref already points elsewhere')
    moved = _git(repo, 'update-ref', 'refs/heads/' + branch, old, tip)
    if moved.returncode != 0 and integration._tip(repo, branch) == old and _ref_sha(repo, backup) == integrated:
        return _view(record('integration_rollback', 'rollback|' + integration_id, {'reconciled': True}, old), False)
    if moved.returncode != 0:
        return _view(record('integration_rollback_refusal', 'update_ref_failed|' + tip,
                            {'reason': 'update_ref_failed', 'detail': moved.stderr.strip()[:300]}), False)
    return _view(record('integration_rollback', 'rollback|' + integration_id, {'reconciled': False}, old), False)
