"""HMAC signing of gate Evidence, so rows forged directly in SQLite are not trusted.

The key lives in a file outside the database. Nothing here logs or returns the key by itself.
"""
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import threading

ENV_KEY = 'ORQUESTRAGEM_GATE_KEY'
SIG_FIELD = 'gate:sig'
DOMAIN = b'orquestragem.gate.evidence.v1\n'
_cache = {}
_lock = threading.Lock()


def default_path():
    env = os.environ.get(ENV_KEY)
    if env:
        return Path(env)
    return Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'hermes/state/orquestragem/gate.key'


def load_key(path=None, create=True):
    path = Path(path) if path else default_path()
    for _ in range(2):
        try:
            key = path.read_bytes()
            if len(key) == 32:
                return key
            raise ValueError('gate key file is corrupt')
        except FileNotFoundError:
            if not create:
                raise
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(path, 'xb') as handle:
                handle.write(secrets.token_bytes(32))
        except FileExistsError:
            pass  # lost a race: read what the winner wrote
    return path.read_bytes()


def default_key():
    with _lock:
        if 'key' not in _cache:
            _cache['key'] = load_key()
        return _cache['key']


def reset_cache():
    with _lock:
        _cache.clear()


# Extensions covered by the signature (absent on old evidence, so old signatures still verify).
SIGNED_EXTENSIONS = ('fabrica:reviewer_family', 'fabrica:artifact_paths')


def sign(evidence, key=None, *, domain=DOMAIN):
    body = {k: v for k, v in evidence.items() if k != 'extensions'}
    covered = {k: v for k, v in (evidence.get('extensions') or {}).items() if k in SIGNED_EXTENSIONS}
    if covered:
        body['extensions'] = covered
    data = json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hmac.new(key or default_key(), domain + data, hashlib.sha256).hexdigest()


def attach(evidence, key=None):
    signed = dict(evidence)
    signed['extensions'] = dict(evidence.get('extensions') or {}) | {SIG_FIELD: sign(evidence, key)}
    return signed


def verify(evidence, key=None):
    sig = (evidence.get('extensions') or {}).get(SIG_FIELD)
    if type(sig) is not str:
        return False
    try:
        return hmac.compare_digest(sig, sign(evidence, key))
    except (OSError, ValueError):
        return False


# Owner Approvals use the same key under their own domain, so an Evidence signature never
# verifies as an Approval (and vice versa). Limit: any process of the SAME Windows user can read
# the key file; real isolation needs the agents under another Windows account (see roadmap).
APPROVAL_DOMAIN = b'orquestragem.owner.approval.v1\n'


def attach_approval(approval, key=None):
    signed = dict(approval)
    signed['extensions'] = dict(approval.get('extensions') or {}) | {
        SIG_FIELD: sign(approval, key, domain=APPROVAL_DOMAIN)}
    return signed


def verify_approval(approval, key=None):
    sig = (approval.get('extensions') or {}).get(SIG_FIELD)
    if type(sig) is not str:
        return False
    try:
        return hmac.compare_digest(sig, sign(approval, key, domain=APPROVAL_DOMAIN))
    except (OSError, ValueError):
        return False
