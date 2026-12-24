"""Detalhes e decisoes do dono sobre a fabrica, pelo painel local.

Leitura (detalhe de tarefa) usa a guarda local do painel. Escrita exige o dono NA FRENTE DO PC:
0. Ao abrir o painel (navegacao de documento) o servidor emite um cookie de sessao aleatorio, HttpOnly,
   SameSite=Strict, Path=/api/fabrica/acao e com validade. Sem ele, /pedir e /confirmar sao recusados.
1. POST /api/fabrica/acao/pedir {project, task, action}: o servidor fixa projeto, tarefa, acao e revisao,
   prende o nonce a sessao e devolve o nonce e um codigo curto (4 caracteres) que a pagina mostra.
2. POST /api/fabrica/acao/confirmar {nonce}: o servidor abre o Windows Hello (PIN ou biometria) com a
   acao, o id COMPLETO da tarefa e o mesmo codigo curto; o dono confere que o prompt e o da sua pagina.
   So executa com 'Verified'. O resultado vem apenas do stdout do processo filho (script embutido via
   -EncodedCommand, powershell.exe do diretorio de sistema), com timeout; nada passa por arquivo.

Filas, taxas e recusas sao por sessao: uma sessao nao ocupa a fila nem bloqueia a de outra.
O pedido nunca traz relogio, revisao, ator nem id completo: tudo vem do servidor. A aprovacao do dono
e um Approval assinado (gate_signing), nunca Evidence; o quality gate continua sendo o unico que conclui
tarefas. Limite conhecido: processos do mesmo usuario Windows leem o banco e a chave de assinatura; o
isolamento real exige os agentes em outra conta Windows (roadmap).
"""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
import re
import secrets
import subprocess
import threading
from time import monotonic
import uuid

try:
    from . import (controle, contract_runtime, quality_gate, gate_checks, roles, attempt_dispatch,
                   resource_policy, gate_signing, worktrees, auto_dispatch)
    from .contracts import ContractError, same_actor
except ImportError:
    import controle
    import contract_runtime
    import quality_gate
    import gate_checks
    import roles
    import attempt_dispatch
    import resource_policy
    import gate_signing
    import worktrees
    import auto_dispatch
    from contracts import ContractError, same_actor

OWNER = 'dono-painel'          # actor_id of every owner Approval; reserved in contracts/agent_registry
ACTIONS = ('aprovar', 'reabrir', 'cancelar')
COOKIE = 'painel_dono'
SESSION_TTL = 12 * 3600        # seconds; monotonic server clock
MAX_SESSIONS = 64              # full: evict only idle sessions, never-used ones first
SESSION_RECENT = 600           # a session used in the last 10 min (or holding a nonce) is never evicted
MINT_RATE = (6, 60)            # new sessions per minute (a navigation with a valid cookie mints nothing)
TTL = 180                      # seconds a nonce lives
MAX_TRIES = 2                  # Hello prompts per nonce
MAX_PENDING = 3                # pending nonces per session
ASK_RATE = (6, 60)             # /pedir per session per minute
PROMPT_RATE = (4, 60)          # Hello prompts per session per minute; one prompt at a time overall
GLOBAL_PROMPTS = (6, 60)       # all sessions together; the last slot is kept for the latest navigation
REFUSALS = (3, 600, 300)       # per session: 3 refusals in 10 min pause that session for 5 min
AVAILABILITY_CACHE = 60
HELLO_TIMEOUT = 60
APPROVAL_TTL = timedelta(days=1)
SHORT = 8
MAX_EVIDENCE = 50
CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
RESULTS = ('Verified', 'Available', 'DeviceNotPresent', 'NotConfiguredForUser', 'DisabledByPolicy',
           'DeviceBusy', 'RetriesExhausted', 'Canceled', 'Unavailable', 'Timeout')
UNAVAILABLE = ('DeviceNotPresent', 'NotConfiguredForUser', 'DisabledByPolicy', 'Unavailable')
MESSAGES = {
    'unavailable': 'Windows Hello indisponível ou não configurado neste PC: as decisões do dono ficam '
                   'desativadas. Configure um PIN ou biometria do Windows.',
    'DeviceBusy': 'Windows Hello ocupado. Tente de novo.',
    'Timeout': 'Confirmação do Windows Hello expirou.',
    'refused': 'Confirmação do Windows Hello recusada ou cancelada.',
    'session': 'Sessão do painel ausente ou expirada: recarregue a página no PC.',
    'duplicate': 'Sessão do painel duplicada: feche abas antigas do painel e recarregue a página.',
}


def short(value):
    return str(value)[:SHORT]


def _clean(value, limit):
    return controle.clean(str(value))[:limit]


def system_directory():
    """System32 from the Windows API, not from the (caller-controlled) environment."""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        n = ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260)
        return Path(buf.value) if 0 < n < 260 else None
    except (AttributeError, OSError, ImportError):
        return None


_SYSTEM = system_directory()
POWERSHELL = _SYSTEM / 'WindowsPowerShell/v1.0/powershell.exe' if _SYSTEM else None

# Embedded helper: never read from disk. Writes one word to stdout, nothing to files.
HELLO_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$Mensagem = '__MENSAGEM__'
$Disponibilidade = __DISPONIBILIDADE__
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Security.Credentials.UI.UserConsentVerifier, Windows.Security.Credentials.UI, ContentType = WindowsRuntime]
    $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
    function Wait-Op($op, [Type]$type) {
        $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
        if (-not $task.Wait(55000)) { throw 'timeout' }
        return $task.Result
    }
    $availability = Wait-Op ([Windows.Security.Credentials.UI.UserConsentVerifier]::CheckAvailabilityAsync()) `
        ([Windows.Security.Credentials.UI.UserConsentVerifierAvailability])
    if ("$availability" -ne 'Available') { [Console]::Out.Write("$availability"); exit 0 }
    if ($Disponibilidade) { [Console]::Out.Write('Available'); exit 0 }
    $result = Wait-Op ([Windows.Security.Credentials.UI.UserConsentVerifier]::RequestVerificationAsync($Mensagem)) `
        ([Windows.Security.Credentials.UI.UserConsentVerificationResult])
    [Console]::Out.Write("$result")
    exit 0
} catch {
    [Console]::Out.Write('Unavailable')
    exit 1
}
'''


def encoded_command(message, check):
    """-EncodedCommand payload (UTF-16LE base64). The message keeps only safe characters."""
    safe = re.sub(r"[^0-9A-Za-zÀ-ÿ :\[\]().,-]", '', message)[:200]
    script = (HELLO_SCRIPT.replace('__MENSAGEM__', safe.replace("'", "''"))
              .replace('__DISPONIBILIDADE__', '$true' if check else '$false'))
    return base64.b64encode(script.encode('utf-16-le')).decode('ascii')


class Hello:
    """Windows Hello. The verdict is read ONLY from the child's stdout, with a timeout."""

    def _run(self, message, check):
        exe = POWERSHELL
        if exe is None or not Path(exe).is_file():
            return 'Unavailable'
        args = [str(exe), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                '-EncodedCommand', encoded_command(message, check)]
        try:
            done = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=30 if check else HELLO_TIMEOUT,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except subprocess.TimeoutExpired:  # run() kills the child
            return 'Timeout'
        except OSError:
            return 'Unavailable'
        word = done.stdout.decode('ascii', 'ignore').strip()
        return word if done.returncode == 0 and word in RESULTS else 'Unavailable'

    def available(self):
        return self._run('Orquestragem', True)

    def verify(self, message):
        return self._run(message, False)


def _recent(times, now, window):
    return [t for t in times if now - t < window]


class OwnerProof:
    """Page sessions (cookie) own their nonces, quotas and refusals; Windows Hello proves presence."""

    def __init__(self, verifier=None, clock=monotonic):
        self.lock = threading.Lock()
        self.verifier = verifier or Hello()
        self.clock = clock
        self.sessions = {}
        self.minted = []
        self.global_prompts = []
        self.availability = None   # (value, expires)
        self.busy = False

    # -- sessions
    def mint(self, current=None):
        """Page session for a document navigation. Returns (token, new).

        A navigation that already carries a valid cookie only refreshes its navigation time: no new
        session and no charge on the mint rate. (None, False) when minting is limited or full."""
        with self.lock:
            now = self.clock()
            known = self.sessions.get(current) if type(current) is str else None
            if known is not None and now < known['expires']:
                known['nav'] = now
                return current, False
            self.minted = _recent(self.minted, now, MINT_RATE[1])
            if len(self.minted) >= MINT_RATE[0]:
                return None, False
            self.sessions = {k: v for k, v in self.sessions.items() if now < v['expires']}
            if len(self.sessions) >= MAX_SESSIONS:
                victim = self._victim(now)
                if victim is None:
                    return None, False
                del self.sessions[victim]
            token = secrets.token_urlsafe(32)
            self.minted.append(now)
            self.sessions[token] = dict(expires=now + SESSION_TTL, nav=now, used=None, asks=[], prompts=[],
                                        refusals=[], paused_until=0.0, pending={})
            return token, True

    def _victim(self, now):
        """Idle session to drop: no live nonce and not used in SESSION_RECENT; never-used first."""
        idle = [k for k, v in self.sessions.items()
                if not any(now < c['expires'] for c in v['pending'].values())
                and (v['used'] is None or now - v['used'] >= SESSION_RECENT)]
        never = [k for k in idle if self.sessions[k]['used'] is None]
        pool = never or idle
        if not pool:
            return None
        return min(pool, key=lambda k: (self.sessions[k]['used'] or 0, self.sessions[k]['nav']))

    def _session(self, token, now):
        session = self.sessions.get(token) if type(token) is str else None
        if session is None or now >= session['expires']:
            self.sessions.pop(token, None) if type(token) is str else None
            raise ValueError(MESSAGES['session'])
        session['used'] = now
        session['pending'] = {n: c for n, c in session['pending'].items() if now < c['expires']}
        return session

    def _check(self, token):
        with self.lock:
            self._session(token, self.clock())

    def _available(self):
        with self.lock:
            cached = self.availability
            if cached and self.clock() < cached[1]:
                return cached[0]
        value = self.verifier.available()
        with self.lock:
            self.availability = (value, self.clock() + AVAILABILITY_CACHE)
        return value

    # -- challenges
    def issue(self, token, binding, describe):
        """Queue and rate are checked first; Hello availability only then (cached)."""
        with self.lock:
            now = self.clock()
            session = self._session(token, now)
            session['asks'] = _recent(session['asks'], now, ASK_RATE[1])
            if len(session['asks']) >= ASK_RATE[0]:
                raise ValueError('Aguarde antes de pedir outra decisão.')
            session['asks'].append(now)  # every request counts, refused or not
            if len(session['pending']) >= MAX_PENDING:
                raise ValueError('Muitos pedidos pendentes nesta página: confirme ou aguarde expirarem.')
        if self._available() not in ('Available', 'DeviceBusy'):
            raise ValueError(MESSAGES['unavailable'])
        with self.lock:
            now = self.clock()
            session = self._session(token, now)
            nonce = secrets.token_urlsafe(24)
            code = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(4))
            session['pending'][nonce] = dict(expires=now + TTL, tries=0, binding=dict(binding),
                                             prompt='Orquestragem [%s]: %s' % (code, describe))
            return nonce, code

    def redeem(self, token, nonce):
        """Return the binding once, only after Windows Hello answered 'Verified'."""
        with self.lock:
            now = self.clock()
            session = self._session(token, now)
            challenge = session['pending'].get(nonce) if type(nonce) is str else None
            if challenge is None:  # nonces of other sessions are invisible here
                raise ValueError('Confirmação inválida ou expirada.')
            if now < session['paused_until']:
                raise ValueError('Aguarde: confirmações pausadas após várias recusas no Windows Hello.')
            session['prompts'] = _recent(session['prompts'], now, PROMPT_RATE[1])
            if self.busy or len(session['prompts']) >= PROMPT_RATE[0]:
                raise ValueError('Aguarde: já há uma confirmação do Windows Hello em andamento.')
            self.global_prompts = _recent(self.global_prompts, now, GLOBAL_PROMPTS[1])
            leader = max(self.sessions.values(), key=lambda v: v['nav'])
            limit = GLOBAL_PROMPTS[0] if session is leader else GLOBAL_PROMPTS[0] - 1
            if len(self.global_prompts) >= limit:
                raise ValueError('Aguarde: limite de confirmações do Windows Hello neste minuto.')
            self.busy = True
            challenge['tries'] += 1
            session['prompts'].append(now)
            self.global_prompts.append(now)
        try:
            result = self.verifier.verify(challenge['prompt'])
        finally:
            with self.lock:
                self.busy = False
        with self.lock:
            now = self.clock()
            live = session['pending'].get(nonce) is challenge
            if result == 'Verified' and live and now < challenge['expires']:
                del session['pending'][nonce]  # single use
                return challenge['binding']
            if challenge['tries'] >= MAX_TRIES or result in ('Verified', 'Canceled', 'RetriesExhausted'):
                session['pending'].pop(nonce, None)
            if result in UNAVAILABLE:
                self.availability = None
            if result in ('Canceled', 'RetriesExhausted'):
                # Counted only on the session that asked: a foreign prompt never pauses the owner.
                session['refusals'] = _recent(session['refusals'], now, REFUSALS[1]) + [now]
                if len(session['refusals']) >= REFUSALS[0]:
                    session['paused_until'] = now + REFUSALS[2]
                    session['refusals'] = []
                raise ValueError(MESSAGES['refused'])
            if result in UNAVAILABLE:
                raise ValueError(MESSAGES['unavailable'])
            raise ValueError(MESSAGES.get(result, 'Confirmação inválida ou expirada.'))


DUPLICATE = object()  # two painel_dono cookies: refused, never guessed


def cookie_header(token):
    # Path=/ so a reload brings the cookie back and reuses the session instead of minting a new one.
    return '%s=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d' % (COOKIE, token, SESSION_TTL)


def legacy_cookie_clear():
    """Expire the cookie issued by earlier versions under Path=/api/fabrica/acao (avoids duplicates)."""
    return '%s=; HttpOnly; SameSite=Strict; Path=/api/fabrica/acao; Max-Age=0' % COOKIE


def session_token(headers):
    """Session token from the Cookie headers, None when absent, DUPLICATE when sent twice."""
    found = []
    for raw in headers or []:
        jar = SimpleCookie()
        for part in str(raw).split(';'):
            name, sep, value = part.strip().partition('=')
            if sep and name == COOKIE:
                try:
                    jar.load('%s=%s' % (name, value))
                except CookieError:
                    return None
                morsel = jar.get(COOKIE)
                found.append(morsel.value if morsel is not None else '')
    if len(found) > 1:
        return DUPLICATE
    return found[0] if found else None


PROOF = OwnerProof()


# ---------------------------------------------------------------- resolution and reading

def resolve(name):
    """Project from a known folder name only; id = uuid5 of the resolved folder (as controle.engine)."""
    if not isinstance(name, str):
        raise ValueError('Projeto inválido.')
    folder = controle.projects().get(name)
    if not folder:
        raise ValueError('Projeto inválido.')
    return folder, str(uuid.uuid5(uuid.NAMESPACE_URL, str(folder.resolve()).casefold()))


def store():
    return contract_runtime.store(controle.BOOK)


def find_task(catalog, project_id, ref):
    """Short (8 hex) or full id, matched ONLY among this project's tasks."""
    if not (isinstance(ref, str) and SHORT <= len(ref) <= 36 and all(c in '0123456789abcdef-' for c in ref)):
        raise ValueError('Tarefa inválida.')
    found = [e['data'] for e in catalog.values() if e['kind'] == 'Task'
             and e['data']['project_id'] == project_id and e['data']['id'].startswith(ref)]
    if len(found) != 1:
        raise ValueError('Tarefa inválida.')
    return found[0]


def _of_task(catalog, kind, task_id):
    return [e['data'] for e in catalog.values() if e['kind'] == kind and e['data'].get('task_id') == task_id]


def verdict_of(store_, catalog, project_id, task, conn):
    """Live verdict; for a blocked task, the verdict the gate WOULD give if re-evaluated now."""
    agents = quality_gate.registry(store_, conn)
    if task['state'] == 'blocked':
        preview = dict(catalog)
        preview[task['id']] = {'kind': 'Task', 'data': dict(task, state='validating')}
        return dict(quality_gate.decide(preview, project_id, task['id'], agents), preview=True)
    return dict(quality_gate.decide(catalog, project_id, task['id'], agents), preview=False)


def missing_of(dependency, dep_task):
    """What a dependency still lacks, with the same rule as task_scheduler.plan; None when resolved.

    'gate': not completed by the quality gate yet; 'dono': accepted, waiting for the owner's approval;
    'rejeitada': the owner rejected the delivery; 'encerrada': cancelled or failed, it never releases."""
    if dep_task is None:
        return 'gate'
    if dep_task['state'] in ('cancelled', 'failed'):
        return 'encerrada'
    if dep_task['state'] != 'completed':
        return 'gate'
    decision = dep_task['delivery_decision']
    if decision == 'rejected':
        return 'rejeitada'
    if decision not in ('approved', 'not_applicable') or (
            dependency.get('condition') == 'approved' and decision != 'approved'):
        return 'dono'
    return None


def waiting_on(task, tasks):
    """Unresolved dependencies of a ready task: [{'task': id8, 'missing': ...}]."""
    if task['state'] != 'ready':
        return []
    out = []
    for d in task.get('dependencies') or []:
        if isinstance(d, dict) and d.get('task_id'):
            missing = missing_of(d, tasks.get(d['task_id']))
            if missing:
                out.append({'task': short(d['task_id']), 'missing': missing})
    return out


def _live_attempts(catalog, task_id):
    """Attempts a provider may still be running; only the dispatcher can stop those."""
    return [a for a in _of_task(catalog, 'Attempt', task_id)
            if a['state'] in attempt_dispatch.OPEN_STATES - {'reported'}]


def allowed(store_, catalog, task, verdict, conn):
    """Owner actions the engine would accept now. The server re-checks at request and at execution."""
    out = []
    try:
        _independent(catalog, task['id'])
    except ContractError:
        return out
    budget = task['retry_budget']
    subject = quality_gate.subject(catalog, task['id'])
    if task['state'] == 'blocked' and verdict.get('decision') == 'accept':
        out.append('aprovar')
    elif (task['state'] == 'completed' and task['kind'] != 'analysis' and task['delivery_decision'] == 'pending'
          and store_.acceptances(task['id'], conn)):
        out.append('aprovar')
    if (task['state'] == 'blocked' and subject is not None and budget['used_attempts'] >= budget['max_attempts']
            and budget['max_attempts'] < store_.MAX_ATTEMPTS_CAP):
        out.append('reabrir')
    if task['state'] in ('blocked', 'ready') and not _live_attempts(catalog, task['id']):
        out.append('cancelar')
    return out


def _last_check(store_, catalog, evidence, conn):
    checks = sorted((e for e in evidence if e['kind'] in quality_gate.CHECK_KINDS),
                    key=lambda e: (e['created_at'], e['id']))
    if not checks:
        return None
    ev = checks[-1]
    try:
        text = gate_checks.get_output_text(store_, ev['output_ref'], conn)
    except ContractError:
        text = ''
    lines = controle.clean(text).splitlines()
    return {'evidence': short(ev['id']), 'kind': ev['kind'], 'result': ev['result'],
            'exit_code': ev.get('exit_code'), 'duration_ms': ev.get('duration_ms'),
            'command': _clean(' '.join(ev.get('command') or []), 200),
            'criterion_ids': ev['criterion_ids'], 'checked_at': ev['checked_at'],
            'lines': len(lines), 'tail': '\n'.join(lines[-20:])[-1500:]}


def detail(project_name, task_ref):
    """Read-only task detail: gate reasons, evidence, attempts, last check and allowed owner actions."""
    folder, project_id = resolve(project_name)
    s = store()
    with s.transaction() as conn:
        catalog = s.catalog(conn)
        task = find_task(catalog, project_id, task_ref)
        tid = task['id']
        verdict = verdict_of(s, catalog, project_id, task, conn)
        if task['state'] == 'completed':
            verdict['decision'] = 'completed'  # finished by the gate; a live evaluate reads 'not_ready'
        attempts = sorted(_of_task(catalog, 'Attempt', tid), key=lambda a: a['number'])
        number = {a['id']: a['number'] for a in attempts}
        evidence = _of_task(catalog, 'Evidence', tid)
        used, rejected = set(verdict['evidence_ids']), set(verdict['rejected_reviews'])
        stale, untrusted = set(verdict['stale']), set(verdict['untrusted'])
        failed = {f['evidence_id'] for f in verdict['failed']}

        def status(ev):
            for name, ids in (('usada', used), ('falhou', failed), ('rejeitada', rejected), ('desatualizada', stale),
                              ('nao_confiavel', untrusted)):
                if ev['id'] in ids:
                    return name
            return 'superada'
        base = controle.STATE / 'orquestragem/worktrees' / tid
        acceptances = s.acceptances(tid, conn)
        approvals = sorted((a for a in _of_task(catalog, 'Approval', tid)), key=lambda a: (a['created_at'], a['id']))
        result = {
            'project_id': short(project_id),
            'task': {'id': short(tid), 'kind': task['kind'], 'role': roles.role_of(task), 'state': task['state'],
                     'revision': task['revision'], 'attempts_used': task['retry_budget']['used_attempts'],
                     'attempts_max': task['retry_budget']['max_attempts'],
                     'delivery_decision': task['delivery_decision'],
                     'waiting_on': waiting_on(task, {e['data']['id']: e['data'] for e in catalog.values()
                                                     if e['kind'] == 'Task'
                                                     and e['data']['project_id'] == project_id}),
                     'reason': _clean(task.get('blocked_reason', ''), 300),
                     'criteria': [{'id': c['id'], 'kinds': c['required_evidence_kinds']}
                                  for c in task['acceptance_criteria']]},
            'gate': {'decision': verdict['decision'], 'preview': verdict['preview'],
                     'missing': verdict['missing'],
                     'failed': [dict(f, evidence_id=short(f['evidence_id'])) for f in verdict['failed']],
                     'rejected_reviews': [short(i) for i in verdict['rejected_reviews']],
                     'stale': [short(i) for i in verdict['stale']],
                     'untrusted': [short(i) for i in verdict['untrusted']],
                     'evidence_ids': [short(i) for i in verdict['evidence_ids']],
                     'subject_id': short(verdict['subject_id']) if verdict['subject_id'] else None,
                     'accepted': ({'subject_id': short(acceptances[-1]['basis'].get('subject_id')),
                                   'evidence_ids': [short(i) for i in acceptances[-1]['basis']['evidence_ids']],
                                   'at': acceptances[-1]['created_at']} if acceptances else None)},
            'evidence': [{'id': short(e['id']), 'kind': e['kind'], 'result': e['result'],
                          'criterion_ids': e['criterion_ids'], 'attempt': number.get(e['attempt_id']),
                          'validator': e['validator']['id'], 'reviewer': _clean(e.get('reviewer_id', ''), 64) or None,
                          'exit_code': e.get('exit_code'), 'checked_at': e['checked_at'], 'status': status(e)}
                         for e in sorted(evidence, key=lambda e: (e['created_at'], e['id']))[-MAX_EVIDENCE:]],
            'attempts': [{'id': short(a['id']), 'number': a['number'], 'state': a['state'],
                          'agent': _clean(a['executor']['agent'], 64), 'model': _clean(a['executor']['model'], 64),
                          'created_at': a['created_at'],
                          'failure': ({'code': _clean(a['failure']['code'], 60),
                                       'message': _clean(a['failure']['message'], 200)} if 'failure' in a else None),
                          'worktree': str(base / ('a%d' % a['number'])),
                          'worktree_exists': (base / ('a%d' % a['number'])).is_dir()} for a in attempts],
            'last_check': _last_check(s, catalog, evidence, conn),
            'approvals': [{'id': short(a['id']), 'operation': a['operation']['name'], 'decision': a['decision'],
                           'actor': a['actor_id'], 'at': a['created_at']} for a in approvals],
            'actions': allowed(s, catalog, task, verdict, conn),
        }
    result['auto_dispatch'] = auto_dispatch.view(s, tid)
    return result


# ---------------------------------------------------------------- owner actions

def _iso(moment):
    return moment.isoformat().replace('+00:00', 'Z')


def _independent(catalog, task_id):
    names = [a['executor']['agent'] for a in _of_task(catalog, 'Attempt', task_id)]
    names += [a['author_id'] for a in _of_task(catalog, 'Artifact', task_id)]
    names += [e['reviewer_id'] for e in _of_task(catalog, 'Evidence', task_id) if e.get('reviewer_id')]
    if any(same_actor(OWNER, n) for n in names):
        raise ContractError('owner approval must be independent of executors, authors and reviewers')


def _approval(s, conn, project_id, task, subject, operation, decision, nonce_digest):
    moment = datetime.now(timezone.utc)  # engine clock only
    ident = str(uuid.uuid5(uuid.UUID(project_id), 'owner:%s:%s:%s' % (task['id'], operation, nonce_digest)))
    value = dict(schema_version=1, id=ident, project_id=project_id, created_at=_iso(moment),
                 task_id=task['id'], subject_ref=subject['id'], subject_digest=dict(subject['digest']),
                 operation={'name': operation, 'destination': s.OWNER_DESTINATION, 'scope': 'task:' + task['id']},
                 actor_id=s.OWNER_ACTOR, decision=decision, policy_revision=1,
                 expires_at=_iso(moment + APPROVAL_TTL))
    return s.insert('Approval', gate_signing.attach_approval(value), conn)


def prepare(project_name, task_ref, action, token=None):
    """Bind the action to server-side facts; the page receives a nonce and the short prompt code."""
    if action not in ACTIONS:
        raise ValueError('Operação indisponível.')
    folder, project_id = resolve(project_name)
    s = store()
    with s.transaction() as conn:
        catalog = s.catalog(conn)
        task = find_task(catalog, project_id, task_ref)
        if action not in allowed(s, catalog, task, verdict_of(s, catalog, project_id, task, conn), conn):
            raise ValueError('Operação indisponível para o estado atual da tarefa.')
    binding = dict(project=folder.name, project_id=project_id, task_id=task['id'], action=action,
                   revision=task['revision'])
    nonce, code = PROOF.issue(token, binding, '%s a tarefa %s' % (action, task['id']))
    return {'nonce': nonce, 'code': code, 'expires_in': TTL, 'action': action, 'task': short(task['id']),
            'confirm': 'Windows Hello neste PC'}


def execute(binding, nonce):
    """Run a redeemed binding. Every rule is re-checked inside one transaction (CAS on revision)."""
    folder, project_id = resolve(binding['project'])
    if project_id != binding['project_id']:
        raise ValueError('Projeto inválido.')
    tag = hashlib.sha256(nonce.encode()).hexdigest()[:32]
    s = store()
    tid, action = binding['task_id'], binding['action']
    with s.transaction() as conn:
        catalog = s.catalog(conn)
        entry = catalog.get(tid, {})
        if entry.get('kind') != 'Task' or entry['data']['project_id'] != project_id:
            raise ValueError('Tarefa inválida.')
        task = entry['data']
        if task['revision'] != binding['revision']:
            raise ContractError('revision conflict: a tarefa mudou desde o pedido')
        _independent(catalog, tid)
        verdict = verdict_of(s, catalog, project_id, task, conn)
        if action not in allowed(s, catalog, task, verdict, conn):
            raise ValueError('Operação indisponível para o estado atual da tarefa.')
        result = {'action': action, 'task': short(tid)}
        released, cleanup = [], []
        if action == 'cancelar':
            reason = 'dono cancelou pelo painel (%s)' % tag[:8]
            if task['state'] == 'blocked':  # blocked has no direct edge to cancelled
                task = s.transition('Task', tid, 'ready', task['revision'], reason=reason, conn=conn)
            task = s.transition('Task', tid, 'cancelled', task['revision'], reason=reason, conn=conn)
            for attempt in _of_task(catalog, 'Attempt', tid):
                if attempt['state'] == 'reported':
                    s.transition('Attempt', attempt['id'], 'cancelled', attempt['revision'], reason=reason, conn=conn)
                released.append(attempt['id'])  # every attempt is terminal now
            cleanup = [a['number'] for a in _of_task(catalog, 'Attempt', tid)]
        elif action == 'reabrir':
            subject = quality_gate.subject(catalog, tid)
            approval = _approval(s, conn, project_id, task, subject, 'reopen_task', 'approved', tag)
            task = s.owner_decision(tid, approval['id'], task['revision'], conn=conn)
            result['approval'] = short(approval['id'])
            released += [a['id'] for a in _of_task(catalog, 'Attempt', tid) if a['state'] == 'reported']
        else:  # aprovar
            if task['state'] == 'blocked':
                # The owner only authorizes a re-evaluation; the gate decides and must accept by itself.
                task = s.transition('Task', tid, 'validating', task['revision'],
                                    reason='dono pediu reavaliacao (%s)' % tag[:8],
                                    reconciliation='dono pediu reavaliacao pelo painel (%s)' % tag[:8], conn=conn)
                applied = quality_gate.apply(s, project_id, tid, conn=conn)
                if applied['task_state'] != 'completed':
                    raise ContractError('quality gate did not accept: ' + applied['decision'])
                result['gate'] = applied['decision']
                task = s.get(tid, conn)
            if task['kind'] != 'analysis' and task['delivery_decision'] == 'pending':
                basis = s.acceptances(tid, conn)[-1]['basis']
                subject = s.get(basis['subject_id'], conn)
                approval = _approval(s, conn, project_id, task, subject,
                                     'approve_delivery', 'approved', tag)
                task = s.owner_decision(tid, approval['id'], task['revision'], conn=conn)
                result['approval'] = short(approval['id'])
        result.update(state=task['state'], revision=task['revision'],
                      attempts_max=task['retry_budget']['max_attempts'],
                      delivery_decision=task['delivery_decision'])
    for attempt_id in released:  # finished attempts keep no VRAM/RAM/token reservation
        resource_policy.release(s, attempt_id)
    if cleanup:
        result['cleanup_pending'] = remove_worktrees(s, folder, tid, cleanup)
    if action == 'aprovar' and task['state'] == 'completed' and task['delivery_decision'] in ('approved',
                                                                                             'not_applicable'):
        # decisao do dono 24/12: a dependente liberada por esta aprovacao vai sozinha (auto_dispatch)
        result['auto_dispatch'] = auto_dispatch.after_approval(folder, project_id, tid)
    return result


def remove_worktrees(s, folder, task_id, numbers):
    """Remove clean worktrees of a cancelled task; anything that fails is recorded as pending."""
    base = controle.STATE / 'orquestragem/worktrees' / task_id
    pending = []
    for number in sorted(set(numbers)):
        path, meta = base / ('a%d' % number), base / ('a%d.json' % number)
        if not path.exists():
            continue
        try:
            worktrees.remove(folder, path)
            meta.unlink(missing_ok=True)
        except Exception as exc:  # dirty worktree or a failed command: keep the work, register it
            pending.append({'attempt': number, 'path': str(path), 'reason': _clean(exc, 200)})
    if pending:
        with s.transaction() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS painel_limpeza_pendente(path TEXT PRIMARY KEY, '
                         'task_id TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL)')
            for item in pending:
                conn.execute('INSERT OR REPLACE INTO painel_limpeza_pendente VALUES(?,?,?,?)',
                             (item['path'], task_id, item['reason'], _iso(datetime.now(timezone.utc))))
    return pending


def confirm(nonce, token=None):
    binding = PROOF.redeem(token, nonce)
    return execute(binding, nonce)


# ---------------------------------------------------------------- HTTP glue (called by painel_local)

def _fields(req, names):
    if not isinstance(req, dict) or set(req) != set(names):
        # Unknown keys (clock, revision, actor, approver...) are refused, never ignored.
        raise ValueError('Dados inválidos.')
    if any(not isinstance(req[n], str) or not 0 < len(req[n]) <= 100 for n in names):
        raise ValueError('Dados inválidos.')
    return [req[n] for n in names]


def post(path, req, token):
    if token is DUPLICATE:
        raise ValueError(MESSAGES['duplicate'])
    if path == '/api/fabrica/acao/pedir':
        PROOF._check(token)
        return prepare(*_fields(req, ('project', 'task', 'action')), token=token)
    if path == '/api/fabrica/acao/confirmar':
        return confirm(*_fields(req, ('nonce',)), token=token)
    raise ValueError('Operação indisponível.')


POST_PATHS = ('/api/fabrica/acao/pedir', '/api/fabrica/acao/confirmar')
