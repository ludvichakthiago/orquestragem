"""Fila de check em outra conta (etapa C6 do isolamento; desligada por padrao).

Com ORQUESTRAGEM_CHECK_RUNNER=remote, gate_checks.run_check/run_owned_tests nao rodam a suite no
processo do painel: gravam um job em contract_check_jobs (argv do perfil, cwd, timeout, jobs, nonce) e
esperam o resultado com prazo. scripts/check_runner.py, na conta orq-teste, reivindica o job pela API
de agente do painel (operacoes check_claim/check_result do papel checker, autenticadas como em C3),
roda o comando e devolve codigo, saida e o marcador do runner do dono.

Falha fechada: job que ninguem reivindica dentro de ORQUESTRAGEM_CHECK_CLAIM_WAIT segundos (runner
ausente), prazo estourado depois do claim, resultado atrasado, ou job pendente de um processo anterior
do painel (reinicio) viram 'fail'. O marcador e conferido aqui contra o nonce do job; a redacao de
segredos e a checagem de arquivos ignorados continuam no motor (gate_checks).
"""
import hmac
import json
import os
import secrets
import time
import uuid

try:
    from .contracts import ContractError
except ImportError:
    from contracts import ContractError

BOOT = str(uuid.uuid4())  # um por processo do painel: job de outro boot ficou orfao no reinicio
CLAIM_WAIT = 60.0  # padrao de ORQUESTRAGEM_CHECK_CLAIM_WAIT
GRACE = 30.0  # alem do timeout do perfil, para o runner devolver o resultado
POLL = 0.25  # segundos entre leituras do job enquanto o motor espera
MAX_OUTPUT = 64 * 1024  # caracteres aceitos de saida (o runner manda bem menos: corpo < 18000 bytes)
MAX_MARKER = 8 * 1024
KINDS = ('owned', 'plain')
FAIL_PREFIX = '[check remoto] FALHA: '


def _table(db):
    db.execute('CREATE TABLE IF NOT EXISTS contract_check_jobs(id TEXT PRIMARY KEY, boot TEXT NOT NULL, '
               'attempt_id TEXT NOT NULL, kind TEXT NOT NULL, argv TEXT NOT NULL, spec TEXT, cwd TEXT NOT NULL, '
               'timeout REAL NOT NULL, jobs INTEGER NOT NULL, nonce TEXT NOT NULL, state TEXT NOT NULL, '
               'created_at REAL NOT NULL, claim_by REAL NOT NULL, deadline REAL, claimed_by TEXT, '
               'claim_token TEXT, result TEXT, reason TEXT)')


def claim_wait():
    raw = os.environ.get('ORQUESTRAGEM_CHECK_CLAIM_WAIT')
    try:
        value = float(raw) if raw else CLAIM_WAIT
    except ValueError:
        value = CLAIM_WAIT
    return value if value > 0 else CLAIM_WAIT


def _fail(db, job_id, reason):
    db.execute("UPDATE contract_check_jobs SET state='failed', reason=? WHERE id=? AND state IN "
               "('pending','claimed')", (reason, job_id))


def _expire(db, now):
    """Orfaos de outro boot, sem runner no prazo de claim e com prazo estourado viram 'failed'."""
    db.execute("UPDATE contract_check_jobs SET state='failed', reason='painel reiniciado com o job pendente' "
               "WHERE boot<>? AND state IN ('pending','claimed')", (BOOT,))
    db.execute("UPDATE contract_check_jobs SET state='failed', reason='runner ausente: ninguem reivindicou o job' "
               "WHERE state='pending' AND claim_by<?", (now,))
    db.execute("UPDATE contract_check_jobs SET state='failed', reason='prazo estourado' "
               "WHERE state='claimed' AND deadline<?", (now,))


def recover(store):
    """Expira orfaos e prazos (o mesmo que cada enqueue/claim/wait faz): nada pendente sobrevive a um reinicio."""
    with store.transaction() as db:
        _table(db)
        _expire(db, time.time())
        return db.execute("SELECT COUNT(*) FROM contract_check_jobs WHERE state='failed'").fetchone()[0]


def enqueue(store, attempt_id, kind, argv, cwd, timeout, *, spec=None, jobs=1):
    if kind not in KINDS:
        raise ContractError('check job kind must be owned or plain')
    if type(argv) not in (list, tuple) or not argv or not all(type(a) is str for a in argv):
        raise ContractError('check job argv must be a list of strings')
    if type(timeout) not in (int, float) or isinstance(timeout, bool) or timeout <= 0:
        raise ContractError('timeout must be positive')
    job_id, now = str(uuid.uuid4()), time.time()
    with store.transaction() as db:
        _table(db)
        _expire(db, now)
        db.execute('INSERT INTO contract_check_jobs(id,boot,attempt_id,kind,argv,spec,cwd,timeout,jobs,nonce,state,'
                   "created_at,claim_by) VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
                   (job_id, BOOT, attempt_id, kind, json.dumps(list(argv)), json.dumps(spec), str(cwd),
                    float(timeout), int(jobs), secrets.token_hex(32), now, now + claim_wait()))
    return job_id


def job(store, job_id):
    with store.transaction() as db:
        _table(db)
        row = db.execute('SELECT id,state,nonce,result,reason,attempt_id,claimed_by FROM contract_check_jobs '
                         'WHERE id=?', (job_id,)).fetchone()
    if row is None:
        return None
    return {'id': row[0], 'state': row[1], 'nonce': row[2], 'result': json.loads(row[3]) if row[3] else None,
            'reason': row[4], 'attempt_id': row[5], 'claimed_by': row[6]}


def wait(store, job_id):
    """Espera o job terminar (done/failed). Os prazos sao do motor, nunca do runner."""
    while True:
        with store.transaction() as db:
            _table(db)
            _expire(db, time.time())
        found = job(store, job_id)
        if found is None:
            raise ContractError('check job vanished')
        if found['state'] in ('done', 'failed'):
            return found
        time.sleep(POLL)


def _failed(found):
    return -1, FAIL_PREFIX + (found.get('reason') or 'sem resultado'), 0


def run_plain(store, attempt_id, argv, cwd, timeout):
    """(codigo, texto, ms) de um comando comum do perfil, rodado pelo runner remoto."""
    found = wait(store, enqueue(store, attempt_id, 'plain', argv, cwd, timeout))
    if found['state'] != 'done':
        return _failed(found)
    res = found['result']
    return res['exit_code'], res['output'], res['duration_ms']


def run_owned(store, attempt_id, argv, spec, cwd, timeout, jobs=1):
    """(codigo, texto, ms, contagem ou None, motivo): unittest pelo runner do dono na outra conta. O
    marcador devolvido e conferido aqui contra o nonce do job (nonce errado = None = fail)."""
    try:
        from . import gate_checks
    except ImportError:
        import gate_checks
    found = wait(store, enqueue(store, attempt_id, 'owned', argv, cwd, timeout, spec=spec, jobs=jobs))
    if found['state'] != 'done':
        code, text, duration = _failed(found)
        return code, text, duration, None, found.get('reason') or 'sem resultado'
    res = found['result']
    counts, why = gate_checks._parse_marker(res.get('marker'), found['nonce'])
    return res['exit_code'], res['output'], res['duration_ms'], counts, why


def claim(store, agent):
    """Job pendente mais antigo deste boot, agora reivindicado por `agent`; None se nao houver."""
    if type(agent) is not str or not agent:
        raise ContractError('checker agent required')
    now = time.time()
    with store.transaction() as db:
        _table(db)
        _expire(db, now)
        row = db.execute("SELECT id,kind,argv,spec,cwd,timeout,jobs,nonce FROM contract_check_jobs "
                         "WHERE state='pending' AND boot=? ORDER BY created_at, id LIMIT 1", (BOOT,)).fetchone()
        if row is None:
            return None
        token, deadline = secrets.token_hex(24), now + row[5] + GRACE
        db.execute("UPDATE contract_check_jobs SET state='claimed', claimed_by=?, claim_token=?, deadline=? "
                   "WHERE id=? AND state='pending'", (agent, token, deadline, row[0]))
    return {'id': row[0], 'kind': row[1], 'argv': json.loads(row[2]), 'spec': json.loads(row[3]) if row[3] else None,
            'cwd': row[4], 'timeout': row[5], 'jobs': row[6], 'nonce': row[7], 'claim_token': token,
            'deadline': deadline}


def result(store, agent, job_id, claim_token, exit_code, output, duration_ms, marker=None):
    """Grava o resultado do runner. Recusa outro agente, claim_token errado, job fora de 'claimed',
    tipos/tamanhos invalidos e resultado atrasado (que tambem falha o job)."""
    if type(job_id) is not str or type(claim_token) is not str:
        raise ContractError('job_id and claim_token required')
    if type(exit_code) is not int or isinstance(exit_code, bool):
        raise ContractError('exit_code must be an integer')
    if type(output) is not str or len(output) > MAX_OUTPUT:
        raise ContractError('output must be a string up to %d chars' % MAX_OUTPUT)
    if marker is not None and (type(marker) is not str or len(marker) > MAX_MARKER):
        raise ContractError('marker must be a string up to %d chars' % MAX_MARKER)
    if type(duration_ms) is not int or isinstance(duration_ms, bool) or duration_ms < 0:
        raise ContractError('duration_ms must be a non-negative integer')
    now = time.time()
    with store.transaction() as db:
        _table(db)
        row = db.execute('SELECT state,claimed_by,claim_token,deadline,boot FROM contract_check_jobs WHERE id=?',
                         (job_id,)).fetchone()
        if (row is None or row[0] != 'claimed' or row[1] != agent or row[4] != BOOT
                or not hmac.compare_digest(str(row[2] or ''), claim_token)):
            raise ContractError('check job not claimed by this checker')
        if now > row[3]:
            _fail(db, job_id, 'prazo estourado: resultado chegou atrasado')
            late = True
        else:
            late = False
            db.execute("UPDATE contract_check_jobs SET state='done', result=? WHERE id=? AND state='claimed'",
                       (json.dumps({'exit_code': exit_code, 'output': output, 'duration_ms': duration_ms,
                                    'marker': marker}), job_id))
    if late:
        raise ContractError('check job deadline passed; result refused')
    return {'id': job_id, 'state': 'done'}
