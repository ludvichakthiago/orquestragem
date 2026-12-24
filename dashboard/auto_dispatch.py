"""Despacho automatico da dependente liberada pela aprovacao do dono.

Decisao do dono (24/12): quando a aprovacao de uma entrega libera uma tarefa dependente, ela vai sozinha,
sem esperar o Hermes abrir sessao. Nada novo roda por fora: o motor reusa a admissao
(task_admission.admit, capacidade max_parallel=1), o dispatch nao bloqueante do painel (dispatcher, mesma
_lock da tarefa, mesmo bastao da GPU, mesma idempotencia) e os parametros que o GESTOR gravou no create
(`create --auto-dispatch ...`). Sem esses parametros o motor nao inventa nada: registra
"liberada, aguardando gestor".

- Gatilho principal: painel_acoes.execute, logo depois do owner_decision 'aprovar' com sucesso.
- Varredor de seguranca: thread do proprio painel (painel_local) a cada SWEEP_INTERVAL s, para o gatilho
  perdido (painel reiniciado, capacidade cheia, modo jogo, espera do motor).
- Nunca despacha: em modo jogo (modo-jogo.json do guardiao), com suite de check rodando, com o bastao da
  GPU ocupado (rota local), sem vaga de admissao, nem tarefa que ja teve Attempt ou dispatch em curso.

O evento de cada tarefa (um por tarefa, o mais recente) fica na tabela auto_dispatch_events e aparece em
status --task, plan, no cartao e no drawer do painel.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
import uuid

try:
    from .contracts import ContractError
    from . import contract_runtime, dispatcher, resource_policy, task_admission, task_scheduler
except ImportError:
    from contracts import ContractError
    import contract_runtime
    import dispatcher
    import resource_policy
    import task_admission
    import task_scheduler

PARAM_KEYS = ('mechanical', 'complexity', 'profile', 'criteria', 'context_files', 'model', 'require_paths',
              'executor')
NO_AUTO_ROLES = ('security',)  # exige token do executor, que o motor nunca guarda
SWEEP_INTERVAL = 180  # segundos entre passadas do varredor
SWEEP_FIRST = 60      # primeira passada depois de o painel subir
_GUARD = threading.Lock()  # gatilho e varredor nunca avaliam ao mesmo tempo
LIVE = ('prepared', 'dispatched', 'running')

MESSAGES = {
    'dispatched': 'despachada automaticamente apos sua aprovacao de %s',
    'dispatched_sweep': 'despachada automaticamente pelo varredor (dependencias liberadas pela sua aprovacao)',
    'awaiting_gestor': ('liberada, aguardando gestor: a tarefa nao tem parametros de dispatch gravados no '
                        'create (--auto-dispatch); o gestor admite e despacha'),
    'awaiting_gestor_role': 'liberada, aguardando gestor: papel %s exige o token do executor no dispatch',
    'modo_jogo': 'liberada, aguardando o fim do modo jogo (nada carrega a GPU); o varredor despacha depois',
    'capacity': 'liberada, aguardando vaga de execucao (capacidade cheia); o varredor despacha depois',
    'check_busy': 'liberada, aguardando a suite de check em andamento terminar; o varredor despacha depois',
    'gpu_busy': 'liberada, aguardando o bastao da GPU (outro Attempt local); o varredor despacha depois',
}


def _now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


# ---------------------------------------------------------------- parametros gravados pelo gestor

def validate_params(raw, role):
    """Parametros de dispatch do create (--auto-dispatch). None = sem despacho automatico. Mesma
    validacao do dispatch (dispatcher._options); token nunca e aceito nem gravado."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - set(PARAM_KEYS):
        raise ValueError('Campo inválido: auto_dispatch')
    if role in NO_AUTO_ROLES:
        raise ValueError('Campo inválido: auto_dispatch (papel %s exige token do executor no dispatch)' % role)
    params = {k: raw[k] for k in PARAM_KEYS if raw.get(k) is not None}
    dispatcher._options(params)
    files = params.get('context_files')
    if files is not None:
        if not (isinstance(files, list) and len(files) <= dispatcher.MAX_CONTEXT_FILES
                and all(type(f) is str for f in files)):
            raise ValueError('Campo inválido: auto_dispatch.context_files')
        params['context_files'] = [dispatcher.safe_relpath(f) for f in files]
    if 'require_paths' in params:
        params['require_paths'] = dispatcher.require_paths(params)
    return params


def _params_table(db):
    db.execute('CREATE TABLE IF NOT EXISTS auto_dispatch_params(task_id TEXT PRIMARY KEY, params TEXT NOT NULL, '
               'created_at TEXT NOT NULL)')


def save_params(db, task_id, params):
    """Grava na mesma transacao do create; replay nao sobrescreve."""
    _params_table(db)
    db.execute('INSERT OR IGNORE INTO auto_dispatch_params VALUES(?,?,?)',
               (task_id, json.dumps(params, sort_keys=True), _now()))


def all_params(store):
    with store.transaction() as db:
        _params_table(db)
        return {t: json.loads(p) for t, p in db.execute('SELECT task_id, params FROM auto_dispatch_params')}


# ---------------------------------------------------------------- eventos (um por tarefa, o mais recente)

def _events_table(db):
    db.execute('CREATE TABLE IF NOT EXISTS auto_dispatch_events(task_id TEXT PRIMARY KEY, code TEXT NOT NULL, '
               'message TEXT NOT NULL, source TEXT NOT NULL, trigger_task TEXT, attempt_id TEXT, '
               'updated_at TEXT NOT NULL)')


def record(store, task_id, code, message, source, trigger=None, attempt_id=None):
    """Upsert do evento; o mesmo codigo e mensagem nao reescrevem (o varredor nao gera ruido)."""
    with store.transaction() as db:
        _events_table(db)
        prior = db.execute('SELECT code, message FROM auto_dispatch_events WHERE task_id=?', (task_id,)).fetchone()
        if prior == (code, message):
            return
        db.execute('INSERT INTO auto_dispatch_events VALUES(?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET '
                   'code=excluded.code, message=excluded.message, source=excluded.source, '
                   'trigger_task=excluded.trigger_task, attempt_id=excluded.attempt_id, '
                   'updated_at=excluded.updated_at',
                   (task_id, code, str(message)[:400], source, trigger, attempt_id, _now()))


def events(store):
    with store.transaction() as db:
        _events_table(db)
        rows = db.execute('SELECT task_id, code, message, source, trigger_task, attempt_id, updated_at '
                          'FROM auto_dispatch_events').fetchall()
    return {r[0]: {'code': r[1], 'message': r[2], 'source': r[3], 'trigger': r[4], 'attempt_id': r[5],
                   'at': r[6]} for r in rows}


def view(store, task_id, params=None, evts=None):
    """Bloco legivel para status/plan/painel: parametros gravados (sim/nao) e o ultimo evento."""
    params = all_params(store) if params is None else params
    evts = events(store) if evts is None else evts
    out = {'enabled': task_id in params}
    if task_id in evts:
        out.update(evts[task_id])
    return out


# ---------------------------------------------------------------- liberacao

def modo_jogo(state):
    """Marca do guardiao (orca_ciclo.ps1 -ModoJogo). Ilegivel conta como ligada (nada carrega a GPU)."""
    path = Path(state) / 'orquestragem' / 'modo-jogo.json'
    if not path.is_file():
        return False
    try:
        return bool(json.loads(path.read_text(encoding='utf-8-sig')).get('ativo', True))
    except (OSError, ValueError, AttributeError):
        return True


def _gpu_busy(store):
    holder = resource_policy.gpu_owner(store)['holder']
    entry = store.catalog().get(holder) if holder else None
    return bool(entry and entry['kind'] == 'Attempt' and entry['data']['state'] in LIVE)


def _controle():
    try:
        from . import controle
    except ImportError:
        import controle
    return controle


def release(folder, project_id, *, source='approval', trigger=None):
    """Despacha (no maximo a capacidade) as dependentes admissiveis que ainda nao tiveram Attempt.

    source 'approval': so as que dependem de 'trigger' (a tarefa que o dono acabou de aprovar);
    source 'sweep': todas as liberadas do projeto. Devolve [{task, code, message}] do que avaliou."""
    controle = _controle()
    with _GUARD:
        store = contract_runtime.store(controle.BOOK)
        catalog = store.catalog()
        tasks = {e['data']['id']: e['data'] for e in catalog.values()
                 if e['kind'] == 'Task' and e['data']['project_id'] == project_id}
        tried = {e['data']['task_id'] for e in catalog.values() if e['kind'] == 'Attempt'}
        plan = task_scheduler.plan(store, project_id, max_parallel=1)
        free = set(plan['ready'])
        order = sorted(set(plan['ready']) | set(plan['deferred']), key=lambda t: (tasks[t]['created_at'], t))
        candidates = [t for t in order if tasks[t]['dependencies'] and t not in tried
                      and dispatcher.running(t) is None
                      and (trigger is None or any(d['task_id'] == trigger for d in tasks[t]['dependencies']))]
        if not candidates:
            return []
        params, marks = all_params(store), {m['task_id']: m for m in dispatcher.waits(store)}
        game, out = modo_jogo(controle.STATE), []

        def note(tid, code, message, attempt_id=None):
            record(store, tid, code, message, source, trigger, attempt_id)
            out.append({'task': tid[:8], 'code': code, 'message': message})

        for tid in candidates:
            task, wanted = tasks[tid], params.get(tid)
            if wanted is None:
                note(tid, 'awaiting_gestor', MESSAGES['awaiting_gestor'])
                continue
            if task.get('role') in NO_AUTO_ROLES:
                note(tid, 'awaiting_gestor', MESSAGES['awaiting_gestor_role'] % task['role'])
                continue
            if game:
                note(tid, 'modo_jogo', MESSAGES['modo_jogo'])
                continue
            if tid not in free:
                note(tid, 'capacity', MESSAGES['capacity'])
                continue
            mark = marks.get(tid)
            if mark and mark['next_retry_epoch'] > dispatcher._epoch():
                continue  # o motor pediu espera; status mostra waiting_retry; o varredor volta depois
            if controle.checks_running():
                note(tid, 'check_busy', MESSAGES['check_busy'])
                continue
            if wanted.get('mechanical') and _gpu_busy(store):
                note(tid, 'gpu_busy', MESSAGES['gpu_busy'])
                continue
            current = store.get(tid)
            try:  # a mesma admissao do gestor: capacidade, dependencias e revisao conferidas la
                task_admission.admit(store, project_id, tid, expected_revision=current['revision'], max_parallel=1,
                                     request_id=str(uuid.uuid5(uuid.UUID(tid), 'auto-dispatch:%d'
                                                               % current['revision'])))
            except (ContractError, ValueError) as exc:
                note(tid, 'capacity', '%s (%s)' % (MESSAGES['capacity'], str(exc)[:160]))
                continue
            free.clear()  # max_parallel=1: a vaga agora e desta tarefa
            body = dict(wanted, project=Path(folder).name, action='dispatch', task_id=tid, wait=0)
            try:
                result = controle.control(body)
            except (ContractError, ValueError) as exc:
                note(tid, 'refused', 'liberada, aguardando gestor: dispatch automatico recusado (%s)' % str(exc)[:200])
                continue
            decision = result.get('decision')
            attempt_id = result.get('attempt_id') or (result.get('current') or {}).get('attempt_id')
            if decision == 'wait':
                note(tid, 'wait', 'despachada automaticamente, o motor pediu espera: %s; nova tentativa '
                     'automatica a partir de %s' % (str(result.get('reason'))[:200], result.get('next_retry_at')))
            elif decision in ('refused', 'not_admitted', 'idle'):
                note(tid, 'refused', 'liberada, aguardando gestor: dispatch automatico recusado (%s)'
                     % str(result.get('reason') or decision)[:200])
            else:  # running, reported, awaiting_external, repair, escalate, already_dispatched
                base = trigger[:8] if trigger else None
                message = MESSAGES['dispatched'] % base if source == 'approval' else MESSAGES['dispatched_sweep']
                note(tid, 'dispatched', message, attempt_id)
        return out


def after_approval(folder, project_id, task_id):
    """Gatilho do painel. Nunca derruba a aprovacao do dono: erro vira {'error': ...}."""
    try:
        return release(folder, project_id, source='approval', trigger=task_id)
    except Exception as exc:  # a aprovacao ja foi gravada; o varredor tenta de novo
        return {'error': 'auto-dispatch: %s' % str(exc)[:200]}


def sweep_all():
    """Uma passada do varredor: so projetos com tarefa pronta que depende de outra e nunca teve Attempt."""
    controle = _controle()
    store = contract_runtime.store(controle.BOOK)
    catalog = store.catalog()
    tried = {e['data']['task_id'] for e in catalog.values() if e['kind'] == 'Attempt'}
    wanted = {e['data']['project_id'] for e in catalog.values() if e['kind'] == 'Task'
              and e['data']['state'] == 'ready' and e['data']['dependencies'] and e['data']['id'] not in tried}
    out = {}
    if not wanted:
        return out
    for name, folder in controle.projects().items():
        project_id = str(uuid.uuid5(uuid.NAMESPACE_URL, str(folder.resolve()).casefold()))
        if project_id in wanted:
            try:
                out[name] = release(folder, project_id, source='sweep')
            except Exception as exc:  # um projeto quebrado nao para os outros
                out[name] = {'error': str(exc)[:200]}
    return out


def start_sweeper(interval=SWEEP_INTERVAL, first=SWEEP_FIRST):
    """Thread daemon do painel; sem servico novo. Falhas sao engolidas e a proxima passada tenta de novo."""
    def loop():
        time.sleep(first)
        while True:
            try:
                sweep_all()
            except Exception:
                pass
            time.sleep(interval)
    thread = threading.Thread(target=loop, name='fabrica-auto-dispatch', daemon=True)
    thread.start()
    return thread
