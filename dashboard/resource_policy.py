"""Global resource policy: VRAM/RAM/token reservations per Attempt.

Reservations are recorded transactionally before a provider effect. Local
heavy models run alone; models with VRAM never overlap a heavy one.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import json

try:
    from .contracts import ContractError
except ImportError:
    from contracts import ContractError

LIMITS = {'vram_mb': 24576, 'ram_mb': 32768, 'vram_reserve_mb': 2048,
          'ram_reserve_mb': 4096, 'tokens_per_task': 200000}
# model: (vram_mb, ram_mb, heavy)
MODEL_PROFILES = {
    'qwen3.8:27b': (21000, 4000, True),
    'qwen2.5-coder:14b': (10500, 3000, False),
    'gemma4:12b': (9500, 3000, False),
    'qwen3.5:9b': (7800, 2500, False),
    'qwen3.5:4b': (4200, 2000, False),
    # MoE 30B com ~3B ativos por token: 18 GB no `ollama list`; ocupa a GPU quase toda, roda sozinho
    'qwen3:30b-a3b': (18500, 4000, True),
}
EXTERNAL_PROFILE = (0, 500, False)
# O vram_mb de MODEL_PROFILES vale para o num_ctx PROFILE_NUM_CTX (o piso do coder, dispatcher.CODER_NUM_CTX).
# Um num_ctx maior cresce o KV cache em f16: 2 (K e V) x camadas x cabecas KV x dim da cabeca x 2 bytes por
# token. qwen2.5-coder:14b: 48 x 8 x 128 => 192 KiB/token, 192 MB a cada 1024 tokens (+1536 em 16384,
# +4608 em 32768). qwen3:30b-a3b: 48 x 4 x 128 => 96 MB a cada 1024. Modelo fora da tabela: perfil fixo.
PROFILE_NUM_CTX = 8192
KV_MB_PER_1K_CTX = {'qwen2.5-coder:14b': 192, 'qwen3:30b-a3b': 96}

# Coder local (dev mecanico): o padrao e a allowlist dos modelos locais instalados que podem ser o
# executor. `dispatch --mechanical --model X` escolhe outro da lista; qualquer nome fora dela e recusado.
# O perfil de VRAM/RAM de cada um vem de MODEL_PROFILES (todo coder precisa ter perfil medido).
CODER_DEFAULT = 'qwen2.5-coder:14b'
CODER_MODELS = {
    'qwen2.5-coder:14b': 'denso 14B, ~9 GB no disco; cabe junto de um modelo pequeno',
    'qwen3:30b-a3b': 'MoE 30B (3B ativos), ~18 GB no disco; pesado, exige a GPU so para ele',
}


def coder_model(name=None):
    """Nome do coder local: o padrao, ou `name` se estiver na allowlist. Fora dela => ValueError."""
    if name is None:
        return CODER_DEFAULT
    if type(name) is not str or name not in CODER_MODELS or name not in MODEL_PROFILES:
        raise ValueError('modelo coder local fora da allowlist (%s): %r'
                         % (', '.join(sorted(CODER_MODELS)), name))
    return name


def coder_profiles():
    """Allowlist com o perfil de recursos de cada coder (para o CLI, o painel e a doc)."""
    return {name: {'vram_mb': MODEL_PROFILES[name][0], 'ram_mb': MODEL_PROFILES[name][1],
                   'heavy': MODEL_PROFILES[name][2], 'note': note, 'default': name == CODER_DEFAULT}
            for name, note in CODER_MODELS.items()}
WARN_RATIO = 0.8


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _scope(store, conn):
    return store.transaction() if conn is None else nullcontext(conn)


def _limits(limits):
    merged = dict(LIMITS)
    if limits:
        merged.update(limits)
    return merged


def usable(limits=None):
    lim = _limits(limits)
    return (lim['vram_mb'] - lim['vram_reserve_mb'], lim['ram_mb'] - lim['ram_reserve_mb'])


def _check_ctx(num_ctx):
    if num_ctx is not None and (type(num_ctx) is not int or num_ctx <= 0):
        raise ContractError('num_ctx must be a positive integer')


def profile(model, num_ctx=None):
    """(vram_mb, ram_mb, heavy) do modelo; com num_ctx acima de PROFILE_NUM_CTX soma o KV cache extra.
    num_ctx None ou <= PROFILE_NUM_CTX devolve o perfil medido sem mudanca (nunca reserva menos)."""
    vram, ram, heavy = MODEL_PROFILES.get(model, EXTERNAL_PROFILE)
    per_1k = KV_MB_PER_1K_CTX.get(model)
    if per_1k and num_ctx is not None and num_ctx > PROFILE_NUM_CTX:
        vram += -(-(num_ctx - PROFILE_NUM_CTX) * per_1k // 1024)
    return vram, ram, heavy


def _big_ctx(model, num_ctx):
    """num_ctx que muda o perfil (entra no request da reserva); None quando o perfil fixo vale."""
    return num_ctx if profile(model, num_ctx) != profile(model) else None


def _ensure(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS contract_resources('
                 'request_id TEXT PRIMARY KEY, project_id TEXT, attempt_id TEXT NOT NULL, '
                 'model TEXT NOT NULL, vram_mb INTEGER NOT NULL, ram_mb INTEGER NOT NULL, '
                 'tokens INTEGER NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0, '
                 "status TEXT NOT NULL CHECK(status IN ('active','released')), "
                 'request TEXT NOT NULL, created_at TEXT NOT NULL)')


def _receipt(row, replay=False):
    return {'request_id': row[0], 'project_id': row[1], 'attempt_id': row[2], 'model': row[3],
            'vram_mb': row[4], 'ram_mb': row[5], 'tokens': row[6], 'tokens_used': row[7],
            'status': row[8], 'created_at': row[9], 'replay': replay}


COLS = ('request_id, project_id, attempt_id, model, vram_mb, ram_mb, tokens, tokens_used, '
        'status, created_at')


def _text(value, label):
    if type(value) is not str or not value:
        raise ContractError(label + ' must be a non-empty string')


def reserve(store, project_id, attempt_id, request_id, *, model, tokens, limits=None, conn=None,
            num_ctx=None):
    """num_ctx: contexto da chamada local; acima de PROFILE_NUM_CTX reserva tambem o KV cache extra."""
    for value, label in ((project_id, 'project_id'), (attempt_id, 'attempt_id'),
                         (request_id, 'request_id'), (model, 'model')):
        _text(value, label)
    if type(tokens) is not int or tokens <= 0:
        raise ContractError('tokens must be a positive integer')
    _check_ctx(num_ctx)
    lim = _limits(limits)
    body = {'project_id': project_id, 'attempt_id': attempt_id, 'model': model, 'tokens': tokens}
    if _big_ctx(model, num_ctx) is not None:  # sem num_ctx grande o request fica igual ao de antes
        body['num_ctx'] = num_ctx
    request = json.dumps(body, sort_keys=True)
    vram, ram, heavy = profile(model, num_ctx)
    with _scope(store, conn) as db:
        _ensure(db)
        prior = db.execute('SELECT request, ' + COLS + ' FROM contract_resources '
                           'WHERE request_id=?', (request_id,)).fetchone()
        if prior:
            if prior[0] != request:
                raise ContractError('request_id already used with different arguments')
            return _receipt(prior[1:], replay=True)
        _admissible(db, model, tokens, lim, attempt_id, num_ctx)
        created = _now()
        db.execute('INSERT INTO contract_resources(request_id, project_id, attempt_id, model, '
                   "vram_mb, ram_mb, tokens, tokens_used, status, request, created_at) "
                   "VALUES(?,?,?,?,?,?,?,0,'active',?,?)",
                   (request_id, project_id, attempt_id, model, vram, ram, tokens, request, created))
        row = db.execute('SELECT ' + COLS + ' FROM contract_resources WHERE request_id=?',
                         (request_id,)).fetchone()
        return _receipt(row)


def _admissible(db, model, tokens, lim, attempt_id=None, num_ctx=None):
    """The checks reserve() enforces, without writing anything."""
    vram, ram, heavy = profile(model, num_ctx)
    if tokens > lim['tokens_per_task']:
        raise ContractError('tokens exceed per-task limit of %d' % lim['tokens_per_task'])
    active = db.execute("SELECT attempt_id, model, vram_mb, ram_mb FROM contract_resources "
                        "WHERE status='active'").fetchall()
    if attempt_id is not None and any(row[0] == attempt_id for row in active):
        raise ContractError('attempt already holds an active reservation')
    local = [r for r in active if r[2] > 0]
    if heavy and local:
        raise ContractError('heavy model needs exclusive GPU; another local model is reserved')
    if vram > 0 and any(profile(r[1])[2] for r in local):
        raise ContractError('a heavy model is reserved; local models must wait')
    max_vram, max_ram = usable(lim)
    if sum(r[2] for r in active) + vram > max_vram:
        raise ContractError('VRAM limit exceeded: %d MB usable' % max_vram)
    if sum(r[3] for r in active) + ram > max_ram:
        raise ContractError('RAM limit exceeded: %d MB usable' % max_ram)


def preflight(store, model, tokens, *, limits=None, conn=None, num_ctx=None):
    """Would reserve() accept this now? Raises the same ContractError; writes nothing. Lets a caller
    answer 'wait' before opening an Attempt (an opened Attempt always consumes the retry budget)."""
    _text(model, 'model')
    if type(tokens) is not int or tokens <= 0:
        raise ContractError('tokens must be a positive integer')
    _check_ctx(num_ctx)
    with _scope(store, conn) as db:
        _ensure(db)
        _admissible(db, model, tokens, _limits(limits), num_ctx=num_ctx)


def grow(store, attempt_id, num_ctx, *, limits=None, conn=None):
    """Aumenta a VRAM da reserva ativa do Attempt para o perfil em num_ctx (o prompt real pediu mais
    contexto que o previsto no reserve). Nunca diminui. Nao cabe ao lado das outras reservas ativas =>
    ContractError, sem gravar nada. Devolve o recibo atualizado."""
    _text(attempt_id, 'attempt_id')
    _check_ctx(num_ctx)
    with _scope(store, conn) as db:
        _ensure(db)
        row = db.execute('SELECT ' + COLS + " FROM contract_resources WHERE attempt_id=? AND status='active'",
                         (attempt_id,)).fetchone()
        if not row:
            raise ContractError('no active reservation for attempt')
        vram = profile(row[3], num_ctx)[0]
        if vram > row[4]:
            others = db.execute("SELECT COALESCE(SUM(vram_mb), 0) FROM contract_resources "
                                "WHERE status='active' AND request_id<>?", (row[0],)).fetchone()[0]
            max_vram = usable(limits)[0]
            if others + vram > max_vram:
                raise ContractError('VRAM limit exceeded for num_ctx %d: %d MB usable' % (num_ctx, max_vram))
            db.execute('UPDATE contract_resources SET vram_mb=? WHERE request_id=?', (vram, row[0]))
            row = db.execute('SELECT ' + COLS + ' FROM contract_resources WHERE request_id=?',
                             (row[0],)).fetchone()
        return _receipt(row)


def release(store, attempt_id, *, conn=None):
    """Mark the attempt's active reservation released. Idempotent; returns rows changed."""
    _text(attempt_id, 'attempt_id')
    with _scope(store, conn) as db:
        _ensure(db)
        return db.execute("UPDATE contract_resources SET status='released' "
                          "WHERE attempt_id=? AND status='active'", (attempt_id,)).rowcount


def usage(store, *, limits=None, conn=None, exclude_attempt=None):
    """exclude_attempt: deixa de fora a reserva desse Attempt (reavaliar a carga dele com outro num_ctx)."""
    max_vram, max_ram = usable(limits)
    with _scope(store, conn) as db:
        _ensure(db)
        rows = db.execute('SELECT ' + COLS + " FROM contract_resources WHERE status='active' "
                          'ORDER BY created_at, request_id').fetchall()
    active = [_receipt(r) for r in rows if exclude_attempt is None or r[2] != exclude_attempt]
    vram_used = sum(r['vram_mb'] for r in active)
    ram_used = sum(r['ram_mb'] for r in active)
    return {'vram_used_mb': vram_used, 'ram_used_mb': ram_used,
            'vram_free_mb': max_vram - vram_used, 'ram_free_mb': max_ram - ram_used,
            'active': active, 'tokens_reserved': sum(r['tokens'] for r in active)}


def charge_tokens(store, attempt_id, tokens, *, conn=None):
    """Add spent tokens to the active reservation; warn at >=80% of the reserved amount."""
    _text(attempt_id, 'attempt_id')
    if type(tokens) is not int or tokens < 0:
        raise ContractError('tokens must be a non-negative integer')
    with _scope(store, conn) as db:
        _ensure(db)
        row = db.execute("SELECT request_id, tokens, tokens_used FROM contract_resources "
                         "WHERE attempt_id=? AND status='active'", (attempt_id,)).fetchone()
        if not row:
            raise ContractError('no active reservation for attempt')
        used = row[2] + tokens
        if used > row[1]:
            raise ContractError('token budget exceeded: %d of %d' % (used, row[1]))
        db.execute('UPDATE contract_resources SET tokens_used=? WHERE request_id=?',
                   (used, row[0]))
        return {'attempt_id': attempt_id, 'tokens': row[1], 'tokens_used': used,
                'remaining': row[1] - used, 'warn': used >= WARN_RATIO * row[1]}


# GPU baton: one row, fenced. Only the holder of the baton may load a local executor model; every
# acquisition increments the token, so a stale holder can never release (or act for) a newer one.
_LIVE_HOLDER = {'prepared', 'dispatched', 'running'}


def _gpu_table(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS gpu_owner(id INTEGER PRIMARY KEY CHECK(id=1), holder TEXT, '
                 'model TEXT, token INTEGER NOT NULL, acquired_at TEXT)')
    conn.execute('INSERT OR IGNORE INTO gpu_owner(id, holder, model, token, acquired_at) '
                 'VALUES(1, NULL, NULL, 0, NULL)')


def gpu_owner(store, *, conn=None):
    with _scope(store, conn) as db:
        _gpu_table(db)
        holder, model, token, at = db.execute('SELECT holder, model, token, acquired_at FROM gpu_owner').fetchone()
        return {'holder': holder, 'model': model, 'token': token, 'acquired_at': at}


def gpu_acquire(store, holder, model, *, conn=None):
    """Take the baton for an Attempt (holder = attempt id). A holder whose Attempt is no longer live
    (finished, failed, cancelled or missing) is stale and is taken over. Busy => ContractError."""
    _text(holder, 'holder')
    _text(model, 'model')
    with _scope(store, conn) as db:
        _gpu_table(db)
        current, token = db.execute('SELECT holder, token FROM gpu_owner').fetchone()
        if current == holder:
            return gpu_owner(store, conn=db)
        if current is not None:
            entry = store.catalog(db).get(current)
            if entry and entry['kind'] == 'Attempt' and entry['data']['state'] in _LIVE_HOLDER:
                raise ContractError('gpu baton held by attempt %s' % current)
        db.execute('UPDATE gpu_owner SET holder=?, model=?, token=?, acquired_at=? WHERE id=1',
                   (holder, model, token + 1, _now()))
        return gpu_owner(store, conn=db)


def gpu_release(store, holder, token, *, conn=None):
    """Release only with the current holder AND token; returns True if released."""
    with _scope(store, conn) as db:
        _gpu_table(db)
        return db.execute('UPDATE gpu_owner SET holder=NULL, model=NULL, acquired_at=NULL '
                          'WHERE id=1 AND holder=? AND token=?', (holder, token)).rowcount == 1
