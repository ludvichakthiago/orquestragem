"""P1.2 frente C: reproducible package of the accepted deliverable + approval bound to the exact artifact.

build_package() writes a deterministic .tar (sorted entries, fixed mtime, uid/gid 0, normalized modes,
no gzip) of the deliverable commit accepted by the quality gate and records Artifact kind 'package'.
approve() needs an authenticated agent holding role 'approver' who neither authored the deliverable
nor executed the Attempt. is_approved() is true only while the package still matches the digest approved.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
from uuid import UUID, uuid5

try:
    from .contracts import ContractError, same_actor
    from . import agent_registry
except ImportError:
    from contracts import ContractError, same_actor
    import agent_registry

ROLE = 'approver'
PACKAGER = 'packaging'
FIXED_MTIME = 0
DECISIONS = ('approved', 'rejected')
_NS = UUID('6f1c2f0e-5a7b-4c1d-9e3a-2b8d4f6a7c10')


def _now():
    return datetime.now(timezone.utc)


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _git(repo, *args):
    try:
        done = subprocess.run(['git', *args], cwd=str(repo), capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        raise ContractError('git unavailable') from None
    if done.returncode != 0:
        raise ContractError('git ' + args[0] + ' failed: ' + done.stderr.decode('utf-8', 'replace').strip()[:200])
    return done.stdout


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def _safe_name(name):
    parts = name.split('/')
    if (not name or name.startswith('/') or '\\' in name or ':' in name or any(p in ('', '.', '..') for p in parts)):
        raise ContractError('unsafe path in deliverable tree: %r' % name)
    return name


def _tar_bytes(repo, commit):
    """Deterministic ustar/pax stream of the tree of `commit` (blobs and symlinks only)."""
    listing = _git(repo, 'ls-tree', '-r', '-z', '--full-tree', commit)
    entries = []
    for raw in listing.split(b'\0'):
        if not raw:
            continue
        meta, name = raw.split(b'\t', 1)
        mode, kind, sha = meta.decode('ascii').split()
        if kind != 'blob':
            raise ContractError('unsupported tree entry (submodule) in deliverable')
        entries.append((_safe_name(name.decode('utf-8', 'surrogateescape')), mode, sha))
    entries.sort(key=lambda e: e[0].encode('utf-8', 'surrogateescape'))
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w', format=tarfile.PAX_FORMAT) as tar:
        for name, mode, sha in entries:
            data = _git(repo, 'cat-file', 'blob', sha)
            info = tarfile.TarInfo(name)
            info.mtime, info.uid, info.gid, info.uname, info.gname = FIXED_MTIME, 0, 0, '', ''
            if mode == '120000':
                target = data.decode('utf-8', 'surrogateescape')
                if target.startswith('/') or '\\' in target or ':' in target or '..' in target.split('/'):
                    raise ContractError('unsafe symlink target in deliverable tree: %r' % name)
                info.type, info.mode, info.linkname = tarfile.SYMTYPE, 0o777, target
                tar.addfile(info)
            else:
                info.type, info.mode, info.size = tarfile.REGTYPE, (0o755 if mode == '100755' else 0o644), len(data)
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _ensure(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS contract_package_files('
                 'artifact_id TEXT PRIMARY KEY, path TEXT NOT NULL)')


def _artifact(catalog, artifact_id, kind=None):
    entry = catalog.get(artifact_id)
    if not entry or entry['kind'] != 'Artifact':
        raise ContractError('artifact not found')
    if kind and entry['data']['kind'] != kind:
        raise ContractError('artifact is not a ' + kind)
    return entry['data']


def _accepted_deliverable(store, catalog, project_id, task_id, conn):
    entry = catalog.get(task_id)
    if not entry or entry['kind'] != 'Task' or entry['data']['project_id'] != project_id:
        raise ContractError('task missing or outside project')
    if entry['data']['state'] != 'completed':
        raise ContractError('task is not completed by the quality gate')
    accepted = store.acceptances(task_id, conn)
    if not accepted:
        raise ContractError('task has no gate acceptance')
    subject = catalog.get(accepted[-1]['basis'].get('subject_id'))
    if (not subject or subject['kind'] != 'Artifact' or subject['data']['kind'] != 'deliverable'
            or subject['data']['task_id'] != task_id or not subject['data'].get('commit')):
        raise ContractError('accepted deliverable with commit not found')
    return subject['data']


def build_package(store, project_id, repo_path, task_id, *, out_dir=None):
    """Build (or rebuild identically) the package of the accepted deliverable; returns the Artifact."""
    repo = Path(repo_path)
    if not repo.is_dir():
        raise ContractError('repo path must be an existing directory')
    with store.transaction() as conn:
        catalog = store.catalog(conn)
        deliverable = _accepted_deliverable(store, catalog, project_id, task_id, conn)
    commit = deliverable['commit']
    resolved = _git(repo, 'rev-parse', '--verify', commit + '^{commit}').decode().strip()
    if resolved != commit:
        raise ContractError('deliverable commit mismatch')
    data = _tar_bytes(repo, commit)
    value = hashlib.sha256(data).hexdigest()
    folder = Path(out_dir) if out_dir is not None else Path(store.path).parent / 'packages'
    target = folder / task_id / (commit[:12] + '.tar')
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + '.tmp')
    tmp.write_bytes(data)
    os.replace(tmp, target)
    artifact = dict(schema_version=1, id=str(uuid5(_NS, 'package:%s:%s' % (deliverable['id'], value))),
                    project_id=project_id, created_at=_iso(_now()), task_id=task_id,
                    attempt_id=deliverable['attempt_id'], kind='package',
                    location='package/%s/%s.tar' % (task_id, commit[:12]),
                    digest={'algorithm': 'sha256', 'value': value}, author_id=PACKAGER,
                    size_bytes=len(data), commit=commit, base_commit=deliverable.get('base_commit', commit))
    with store.transaction() as conn:
        _ensure(conn)
        existing = store.catalog(conn).get(artifact['id'])
        stored = existing['data'] if existing else store.insert('Artifact', artifact, conn)
        conn.execute('INSERT OR REPLACE INTO contract_package_files VALUES(?,?)', (stored['id'], str(target.resolve())))
    return stored


def _recorded_path(store, artifact_id):
    with store.transaction() as conn:
        _ensure(conn)
        row = conn.execute('SELECT path FROM contract_package_files WHERE artifact_id=?', (artifact_id,)).fetchone()
    return row[0] if row else None


def verify_package(store, artifact_id, path=None):
    """Recompute the file digest; raise ContractError if it differs from the recorded Artifact digest."""
    artifact = _artifact(store.catalog(), artifact_id, 'package')
    where = path if path is not None else _recorded_path(store, artifact_id)
    if where is None or not Path(where).is_file():
        raise ContractError('package file not found')
    if _sha256_file(where) != artifact['digest']['value']:
        raise ContractError('package digest mismatch')
    return True


def _forbidden_actors(catalog, artifact):
    """Authors of the deliverables and executors of the Attempt behind the package."""
    names = []
    for entry in catalog.values():
        data = entry['data']
        if entry['kind'] == 'Artifact' and data.get('kind') == 'deliverable' and data['task_id'] == artifact['task_id']:
            names.append(data['author_id'])
        if entry['kind'] == 'Attempt' and data['task_id'] == artifact['task_id']:
            names.append(data['executor']['agent'])
        if entry['kind'] == 'Evidence' and data.get('task_id') == artifact['task_id'] and data.get('reviewer_id'):
            names.append(data['reviewer_id'])
    return names


def approve(store, project_id, artifact_id, approver_id, token, decision, *, destination='release',
            ttl_days=7):
    """Create an Approval bound to the package artifact id and its exact digest."""
    if decision not in DECISIONS:
        raise ContractError('invalid decision')
    if type(ttl_days) is not int or not 1 <= ttl_days <= 30:
        raise ContractError('ttl_days must be an integer from 1 to 30')
    key = agent_registry.authenticate(store, approver_id, token, ROLE)  # generic error on any failure
    moment = _now()
    with store.transaction() as conn:
        catalog = store.catalog(conn)
        artifact = _artifact(catalog, artifact_id, 'package')
        if artifact['project_id'] != project_id:
            raise ContractError('artifact outside project')
        if any(same_actor(key, n) or same_actor(approver_id, n) for n in _forbidden_actors(catalog, artifact)):
            raise ContractError('approver must be independent of the deliverable author, attempt executor and reviewers')
        mine = sorted((e['data'] for e in catalog.values() if e['kind'] == 'Approval'
                       and e['data']['subject_ref'] == artifact_id and e['data']['actor_id'] == key
                       and e['data']['subject_digest'] == artifact['digest']),
                      key=lambda a: (a['created_at'], a['id']))
        if (mine and mine[-1]['decision'] == decision and 'revoked_at' not in mine[-1]
                and mine[-1]['operation'].get('destination') == destination
                and datetime.fromisoformat(mine[-1]['expires_at'].replace('Z', '+00:00')) > moment):
            return mine[-1]
        ident = str(uuid5(_NS, 'approval:%s:%s:%s:%s:%d' % (artifact_id, artifact['digest']['value'], key, decision, len(mine))))
        approval = dict(schema_version=1, id=ident, project_id=project_id, created_at=_iso(moment),
                        task_id=artifact['task_id'], subject_ref=artifact_id,
                        subject_digest=dict(artifact['digest']),
                        operation={'name': 'approve_package', 'destination': destination,
                                   'scope': 'task:' + artifact['task_id']},
                        actor_id=key, decision=decision, policy_revision=1,
                        expires_at=_iso(moment + timedelta(days=ttl_days)))
        return store.insert('Approval', approval, conn)


def is_approved(store, artifact_id, *, destination='release'):
    """True only if the newest decision is 'approved', unexpired, unrevoked and still matches the
    artifact's current digest and the package file on disk. Fails closed."""
    try:
        catalog = store.catalog()
        artifact = _artifact(catalog, artifact_id, 'package')
        verify_package(store, artifact_id)
    except ContractError:
        return False
    votes = [e['data'] for e in catalog.values() if e['kind'] == 'Approval'
             and e['data']['subject_ref'] == artifact_id]
    if not votes:
        return False
    latest = max(votes, key=lambda a: (a['created_at'], a['id']))
    moment = _now()
    return (latest['decision'] == 'approved' and 'revoked_at' not in latest
            and latest['operation'].get('destination') == destination
            and latest['subject_digest'] == artifact['digest']
            and datetime.fromisoformat(latest['expires_at'].replace('Z', '+00:00')) > moment)
