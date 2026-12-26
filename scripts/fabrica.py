"""CLI do motor Orquestragem para o Hermes e outros agentes.

Fala somente com o painel local (127.0.0.1:8765). O stdout e sempre um unico JSON; erros vao
no JSON como {"error": ...} com codigo de saida 1. Tokens de agente vem de arquivo, nunca de
argumento, e nunca sao impressos.

Fluxo do gestor: create -> plan -> admit -> dispatch. O dispatch roteia pelo papel, abre o Attempt e
o worktree e entrega ao executor (local: Ollama + diff + commit + confirm/report/snapshot/check;
externo: brief + outbox, o executor faz report/snapshot/check, ou, com entrega por bundle, devolve o bundle
e chama deliver; --executor claude|codex: claude -p ou codex exec headless no
worktree e o motor commita e faz report/snapshot/check). O dispatch volta em ate --wait s (padrao 240) com
decision=running e o motor segue sozinho; status --task ID diz fase, entrega, gate e tentativas usadas/max.
Depois: review (outro agente) ->
gate-apply. Os comandos open/worktree/confirm/... continuam para o executor externo e para depuracao.
Use --help em cada comando.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request
import uuid

URL = 'http://127.0.0.1:8765/api/control'
ROLES = ('gestor', 'dev', 'security', 'ux', 'revisor')  # mesmo conjunto de dashboard/roles.py


def agent_headers(environ=None):
    """Identidade de agente para o painel com ORQUESTRAGEM_PEER_CHECK=1: ORQ_AGENTE_TOKEN_FILE aponta o
    arquivo de token (fabrica_admin agent-add); o nome vem de ORQ_AGENTE ou do nome do arquivo
    (<agente>.token). Sem a variavel, nenhum cabecalho (chamada do dono como hoje). O token nunca e
    impresso nem vai para o corpo."""
    environ = os.environ if environ is None else environ
    path = environ.get('ORQ_AGENTE_TOKEN_FILE')
    if not path:
        return {}
    token = read_text(path).strip()
    agent = (environ.get('ORQ_AGENTE') or Path(path).stem).strip()
    if not token or not agent:
        raise ValueError('ORQ_AGENTE_TOKEN_FILE vazio ou sem nome de agente')
    return {'X-Orq-Agente': agent, 'Authorization': 'Bearer ' + token}


def call(body, url=URL, timeout=900):
    headers = {'Content-Type': 'application/json', 'X-Painel': '1', 'Origin': 'http://127.0.0.1:8765'}
    try:
        headers.update(agent_headers())
    except (OSError, ValueError, UnicodeError) as exc:
        return {'error': 'token de agente ilegivel: %s' % exc.__class__.__name__}
    request = urllib.request.Request(url, json.dumps(body).encode('utf-8'), headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read()).get('error')
        except (ValueError, OSError):
            detail = None
        return {'error': detail or 'http %d' % exc.code, 'http_status': exc.code}
    except (urllib.error.URLError, OSError) as exc:
        return {'error': 'painel indisponivel: %s' % exc.__class__.__name__}


def read_text(path):
    with open(path, encoding='utf-8') as handle:
        return handle.read()


def digest_of(text):
    return {'algorithm': 'sha256', 'value': hashlib.sha256(text.encode('utf-8')).hexdigest()}


def csv_list(value):
    return [item.strip() for item in (value or '').split(',') if item.strip()]


DEPENDENCY_CONDITIONS = ('completed', 'approved')  # mesmo conjunto do contrato Task


def dependency(raw):
    """--depends-on ID[:condition] -> {task_id, condition}; condition padrao completed. O motor confere
    se o id existe no projeto e se nao fecha ciclo."""
    ident, _, condition = raw.strip().partition(':')
    ident, condition = ident.strip(), condition.strip() or 'completed'
    if not ident or condition not in DEPENDENCY_CONDITIONS:
        raise SystemExit('--depends-on deve ser TASK_ID[:completed|approved]: ' + raw)
    return {'task_id': ident, 'condition': condition}


DISPATCH_WAIT = 240  # padrao: bem abaixo dos 600 s em que a ferramenta de terminal do Hermes desiste
DISPATCH_WAIT_MAX = 540  # o motor tambem corta em 540


def dispatch_wait(args):
    """Segundos que o dispatch espera antes de devolver 'running'; None = bloqueante (--block, depuracao)."""
    if getattr(args, 'block', False):
        return None
    if getattr(args, 'detach', False):
        return 0
    wait = getattr(args, 'wait', None)
    wait = DISPATCH_WAIT if wait is None else wait
    if not 0 <= wait <= DISPATCH_WAIT_MAX:
        raise SystemExit('--wait deve ficar entre 0 e %d segundos' % DISPATCH_WAIT_MAX)
    return wait


AUTO_FLAGS = (('mechanical', 'mechanical'), ('model', 'model'), ('context', 'context_files'),
              ('require_path', 'require_paths'), ('executor', 'executor'), ('profile', 'profile'))


def auto_dispatch_params(args):
    """create --auto-dispatch [--mechanical --model --context --require-path --executor --profile]: os mesmos
    parametros do dispatch, gravados na tarefa para o motor despacha-la sozinho quando a aprovacao do dono
    liberar as dependencias. Sem --auto-dispatch esses flags sao recusados (nada implicito)."""
    given = {key: getattr(args, flag, None) for flag, key in AUTO_FLAGS}
    given = {k: v for k, v in given.items() if v not in (None, False, [])}
    if not getattr(args, 'auto_dispatch', False):
        if given:
            raise SystemExit('--mechanical/--model/--context/--require-path/--executor/--profile no create '
                             'exigem --auto-dispatch')
        return None
    return given


def build(args):
    """Translate CLI arguments to one panel action. Pure, so it is testable without a server."""
    base = {'project': args.project}
    cmd = args.cmd
    if cmd == 'plan':
        return dict(base, action='task_plan')
    if cmd == 'usage':
        return dict(base, action='resource_usage')
    if cmd == 'create':
        requirements = [{'id': 'r%d' % n, 'text': text} for n, text in enumerate(args.requirement, 1)]
        criteria = []
        for raw in args.criterion:
            parts = raw.split('|')
            if len(parts) not in (3, 4) or not all(part.strip() for part in parts):
                raise SystemExit('--criterion deve ser ID|descricao|tipos[|arquivos] (nenhum campo vazio): ' + raw)
            item = {'id': parts[0].strip(), 'description': parts[1].strip(),
                    'required_evidence_kinds': csv_list(parts[2])}
            if len(parts) == 4:  # tipo artifact: arquivos que o commit entregue precisa conter
                item['paths'] = csv_list(parts[3])
            criteria.append(item)
        for raw in args.artifact or ():
            parts = raw.split('|')
            if len(parts) != 3 or not all(part.strip() for part in parts):
                raise SystemExit('--artifact deve ser ID|descricao|arquivo1,arquivo2 (3 campos): ' + raw)
            criteria.append({'id': parts[0].strip(), 'description': parts[1].strip(),
                             'required_evidence_kinds': ['artifact'], 'paths': csv_list(parts[2])})
        body = dict(base, action='task_create', kind=args.kind, role=args.role, requirements=requirements,
                    acceptance_criteria=criteria, max_attempts=args.max_attempts,
                    request_id=args.request or str(uuid.uuid4()))
        if args.depends_on:
            body['dependencies'] = [dependency(raw) for raw in args.depends_on]
        auto = auto_dispatch_params(args)
        if auto is not None:
            body['auto_dispatch'] = auto
        return body
    if cmd == 'route':
        requirements = {'complexity': args.complexity, 'mechanical': args.mechanical}
        body = dict(base, action='route', task_kind=args.kind, requirements=requirements)
        for key, value in (('role', args.role), ('task_id', args.task), ('attempt_id', args.attempt)):
            if value:
                body[key] = value
        return body
    if cmd == 'admit':
        return dict(base, action='task_admit', task_id=args.task, expected_revision=args.revision,
                    request_id=args.request or str(uuid.uuid4()))
    if cmd == 'open':
        prompt = read_text(args.prompt_file) if args.prompt_file else args.prompt
        body = dict(base, action='attempt_open', task_id=args.task, expected_revision=args.revision,
                    request_id=args.request or str(uuid.uuid4()),
                    executor={'agent': args.agent, 'model': args.model}, input_digest=digest_of(prompt))
        if args.token_file:  # executor authentication; required for security tasks
            body['token'] = read_text(args.token_file).strip()
        return body
    if cmd == 'worktree':
        return dict(base, action='worktree_create', task_id=args.task, number=args.number)
    if cmd == 'confirm':
        refs = dict(item.split('=', 1) for item in args.ref)
        return dict(base, action='attempt_confirm', attempt_id=args.attempt,
                    expected_revision=args.revision, provider_refs=refs)
    if cmd == 'report':
        return dict(base, action='attempt_report', attempt_id=args.attempt)
    if cmd == 'snapshot':
        return dict(base, action='gate_snapshot', attempt_id=args.attempt)
    if cmd == 'deliver':
        return dict(base, action='attempt_deliver', attempt_id=args.attempt)
    if cmd == 'check':
        body = dict(base, action='gate_check', attempt_id=args.attempt, profile=args.profile,
                    criterion_ids=csv_list(args.criteria))
        if args.require_path:
            body['require_paths'] = args.require_path
        return body
    if cmd == 'review':
        notes = read_text(args.notes_file) if args.notes_file else args.notes
        return dict(base, action='gate_review', agent_id=args.agent, token=read_text(args.token_file).strip(),
                    attempt_id=args.attempt, result=args.result, kind=args.kind,
                    criterion_ids=csv_list(args.criteria), notes=notes)
    if cmd == 'review-packet':
        return dict(base, action='review_packet', agent_id=args.agent, token=read_text(args.token_file).strip(),
                    attempt_id=args.attempt)
    if cmd == 'gate-eval':
        return dict(base, action='gate_evaluate', task_id=args.task)
    if cmd == 'gate-apply':
        return dict(base, action='gate_apply', task_id=args.task)
    if cmd == 'gpu-release':
        return dict(base, action='gpu_release', model=args.model)
    if cmd == 'dispatch':
        if args.pending:
            return dict(base, action='dispatch_pending')
        body = dict(base, action='dispatch_once' if args.once else 'dispatch',
                    mechanical=args.mechanical, complexity=args.complexity, profile=args.profile)
        if args.task:
            body['task_id'] = args.task
        if args.criteria:
            body['criteria'] = csv_list(args.criteria)
        if args.context:
            body['context_files'] = args.context
        if args.model:
            body['model'] = args.model
        if args.require_path:
            body['require_paths'] = args.require_path
        if args.executor:
            body['executor'] = args.executor
        if args.token_file:  # executor externo autenticado; obrigatorio em tarefa security
            body['token'] = read_text(args.token_file).strip()
        wait = dispatch_wait(args)
        if wait is not None:  # o motor segue sozinho; o JSON volta em no maximo 'wait' segundos
            body['wait'] = wait
        return body
    if cmd == 'status':
        return dict(base, action='dispatch_status', task_id=args.task)
    if cmd == 'handoff':
        prompt = read_text(args.prompt_file) if args.prompt_file else args.prompt
        chain = [dict(zip(('agent', 'model'), item.split(':', 1))) for item in args.chain]
        body = dict(base, action='handoff_check', task_id=args.task, chain=chain,
                    request_id=args.request or str(uuid.uuid4()), input_digest=digest_of(prompt))
        if args.signal_file:
            body['signal_text'] = read_text(args.signal_file)
        if args.context_file:
            body['fallback_context'] = json.loads(read_text(args.context_file))
        return body
    raise SystemExit('comando desconhecido: ' + str(cmd))


def parser():
    p = argparse.ArgumentParser(prog='fabrica', description=__doc__.split('\n')[0])
    p.add_argument('--project', default='orquestragem', help='pasta do projeto registrado no painel')
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('plan', help='tarefas prontas, esperando e capacidade')
    sub.add_parser('usage', help='VRAM, RAM e tokens reservados')
    n = sub.add_parser('create', help='cria uma tarefa pronta no motor')
    n.add_argument('--kind', choices=['analysis', 'implementation', 'maintenance'], default='implementation')
    n.add_argument('--role', choices=ROLES, default='dev',
                   help='papel: gestor, dev, security (so agente nao local), ux ou revisor')
    n.add_argument('--requirement', action='append', required=True, help='texto do requisito (repita)')
    n.add_argument('--criterion', action='append', required=True,
                   help='ID|descricao|tipos de evidencia separados por virgula, ex.: c1|Testes passam|test; '
                        'com o tipo artifact, 4o campo com os arquivos: c2|Teste novo|artifact|tests/test_x.py')
    n.add_argument('--artifact', action='append', metavar='ID|DESCRICAO|ARQUIVOS',
                   help='criterio artifact: arquivos que o commit entregue precisa conter; arquivo de teste e '
                        'rodado sozinho (falha se faltar ou se 0 testes rodarem). Repita.')
    n.add_argument('--depends-on', action='append', metavar='TASK_ID[:CONDICAO]',
                   help='so admite esta tarefa depois que TASK_ID (do mesmo projeto) passar no gate; condicao '
                        'completed (padrao) ou approved (concluida e com entrega aprovada). Repita.')
    n.add_argument('--max-attempts', type=int, default=2)
    n.add_argument('--auto-dispatch', action='store_true',
                   help='grava os parametros do dispatch: quando a aprovacao do dono liberar as dependencias, '
                        'o motor admite e despacha esta tarefa sozinho (nao vale para security)')
    n.add_argument('--mechanical', action='store_true', help='com --auto-dispatch: dev mecanico no coder local')
    n.add_argument('--model', help='com --auto-dispatch: modelo do dispatch (como em dispatch --model)')
    n.add_argument('--context', action='append', metavar='CAMINHO',
                   help='com --auto-dispatch: arquivo enviado ao executor local (repita, ate 8)')
    n.add_argument('--require-path', action='append', metavar='CAMINHO',
                   help='com --auto-dispatch: arquivo extra que o check exige no commit')
    n.add_argument('--executor', choices=['brief', 'claude', 'codex'], help='com --auto-dispatch: rota externa')
    n.add_argument('--profile', help='com --auto-dispatch: perfil de check do dono (padrao tests)')
    n.add_argument('--request', help='id da requisicao; repetir com o mesmo id nao duplica a tarefa')
    rt = sub.add_parser('route', help='qual modelo/agente executa o papel (somente consulta)')
    rt.add_argument('--kind', choices=['analysis', 'implementation', 'maintenance'], default='implementation')
    rt.add_argument('--complexity', choices=['low', 'medium', 'high'], default='medium')
    rt.add_argument('--mechanical', action='store_true', help='tarefa mecanica: dev pode ficar no local')
    rt.add_argument('--role', choices=ROLES, help='papel; sem ele usa o da --task ou o roteamento antigo')
    rt.add_argument('--task', help='usa o papel gravado na tarefa')
    rt.add_argument('--attempt', help='para revisor: familia do autor vem deste Attempt')
    a = sub.add_parser('admit', help='reserva a vaga de uma tarefa pronta')
    a.add_argument('--task', required=True); a.add_argument('--revision', type=int, required=True)
    a.add_argument('--request')
    o = sub.add_parser('open', help='abre o Attempt da tarefa admitida')
    o.add_argument('--task', required=True); o.add_argument('--revision', type=int, required=True)
    o.add_argument('--agent', required=True); o.add_argument('--model', required=True)
    o.add_argument('--token-file', help='token do executor registrado (obrigatorio em tarefa security)')
    o.add_argument('--request'); g = o.add_mutually_exclusive_group(required=True)
    g.add_argument('--prompt'); g.add_argument('--prompt-file')
    w = sub.add_parser('worktree', help='cria o worktree isolado do Attempt')
    w.add_argument('--task', required=True); w.add_argument('--number', type=int, required=True)
    c = sub.add_parser('confirm', help='confirma o despacho com referencias do provedor')
    c.add_argument('--attempt', required=True); c.add_argument('--revision', type=int, default=1)
    c.add_argument('--ref', action='append', required=True, metavar='CHAVE=VALOR')
    rp = sub.add_parser('report', help='marca o Attempt como reportado (nao conclui a tarefa)')
    rp.add_argument('--attempt', required=True)
    s = sub.add_parser('snapshot', help='registra o entregavel commitado do worktree')
    s.add_argument('--attempt', required=True)
    dv = sub.add_parser('deliver', help='entrega por bundle (ORQUESTRAGEM_DELIVERY=bundle): o motor importa '
                                        '<saida>/<attempt>.bundle, confere e faz report/snapshot/check')
    dv.add_argument('--attempt', required=True)
    k = sub.add_parser('check', help='roda um perfil de teste/build configurado pelo dono')
    k.add_argument('--attempt', required=True); k.add_argument('--profile', required=True)
    k.add_argument('--criteria', default='')
    k.add_argument('--require-path', action='append', metavar='CAMINHO',
                   help='arquivo que precisa existir no commit entregue (teste e rodado sozinho); repita')
    r = sub.add_parser('review', help='revisao independente (agente diferente do executor)')
    r.add_argument('--agent', required=True); r.add_argument('--token-file', required=True)
    r.add_argument('--attempt', required=True); r.add_argument('--result', choices=('pass', 'fail'), required=True)
    r.add_argument('--kind', choices=('review', 'report', 'acceptance'), default='review')
    r.add_argument('--criteria', default=''); rn = r.add_mutually_exclusive_group(required=True)
    rn.add_argument('--notes'); rn.add_argument('--notes-file')
    rk = sub.add_parser('review-packet', help='somente leitura (revisor registrado): requisitos, criterios, '
                                              'diff do entregavel e evidencias do check do Attempt')
    rk.add_argument('--agent', required=True); rk.add_argument('--token-file', required=True)
    rk.add_argument('--attempt', required=True)
    e = sub.add_parser('gate-eval', help='veredito do gate (somente leitura)')
    e.add_argument('--task', required=True)
    f = sub.add_parser('gate-apply', help='aplica o veredito: conclui, repara ou escala')
    f.add_argument('--task', required=True)
    d = sub.add_parser('dispatch', help='motor despacha a tarefa admitida ao executor do papel')
    dg = d.add_mutually_exclusive_group(required=True)
    dg.add_argument('--task', help='tarefa admitida (running)')
    dg.add_argument('--once', action='store_true', help='primeira tarefa admitida sem Attempt aberto')
    dg.add_argument('--pending', action='store_true', help='lista Attempts aguardando executor externo')
    d.add_argument('--mechanical', action='store_true', help='dev mecanico: executa no modelo local')
    d.add_argument('--complexity', choices=['low', 'medium', 'high'], default='medium')
    d.add_argument('--profile', default='tests', help='perfil de check do dono')
    d.add_argument('--criteria', default='', help='criterios do check (padrao: todos)')
    d.add_argument('--context', action='append', metavar='CAMINHO',
                   help='arquivo do repositorio enviado ao executor local (repita, ate 8)')
    d.add_argument('--model', help='modelo do executor externo (ex.: claude-opus-5-5) ou, com --mechanical, '
                   'o coder local da allowlist (qwen2.5-coder:14b padrao, qwen3:30b-a3b)')
    d.add_argument('--executor', choices=['brief', 'claude', 'codex'],
                   help='rota externa: brief (padrao, so escreve o brief e o outbox), claude (roda claude -p '
                        'headless na assinatura dentro do worktree; o motor commita e roda o check) ou codex '
                        '(codex exec headless, sandbox workspace-write sem rede; so dev/ux, assinatura codex). '
                        'claude/codex exigem arquivos aprovados: --context, --require-path ou nomeados na tarefa')
    d.add_argument('--token-file', help='token do executor externo registrado (security)')
    d.add_argument('--require-path', action='append', metavar='CAMINHO',
                   help='arquivo que o check exige no commit entregue (alem dos criterios artifact); repita')
    dw = d.add_mutually_exclusive_group()
    dw.add_argument('--wait', type=int, metavar='SEGUNDOS',
                    help='espera no maximo SEGUNDOS (padrao %d, max %d) e devolve decision=running com o '
                         'status; o motor segue sozinho' % (DISPATCH_WAIT, DISPATCH_WAIT_MAX))
    dw.add_argument('--detach', action='store_true', help='volta na hora (igual a --wait 0)')
    dw.add_argument('--block', action='store_true',
                    help='depuracao: espera o fim (pode passar de 600 s); o gestor nunca usa')
    st = sub.add_parser('status', help='estado do dispatch e da tarefa: rodando (fase, desde), entregue, '
                                       'gate, espera e tentativas usadas/max do motor')
    st.add_argument('--task', required=True, help='task_id completo ou prefixo unico de 8+ caracteres')
    gr =sub.add_parser('gpu-release', help='gestor descarrega o PROPRIO modelo (keep_alive=0) e solta a GPU')
    gr.add_argument('--model', required=True, help='somente o modelo do gestor (qwen3.8:27b)')
    h = sub.add_parser('handoff', help='troca o executor se houver sinal de cota ou lease expirada')
    h.add_argument('--task', required=True); h.add_argument('--request')
    h.add_argument('--chain', nargs='+', required=True, metavar='AGENTE:MODELO')
    hp = h.add_mutually_exclusive_group(required=True)
    hp.add_argument('--prompt'); hp.add_argument('--prompt-file')
    h.add_argument('--signal-file'); h.add_argument('--context-file')
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        body = build(args)
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({'error': 'argumento invalido: %s' % exc.__class__.__name__}))
        return 1
    # dispatch com 'wait' volta em no maximo wait s (o motor segue sozinho); --block espera o fim
    if args.cmd == 'dispatch':
        result = call(body, timeout=2400 if 'wait' not in body else body['wait'] + 60)
    elif args.cmd == 'deliver':  # importa o bundle e roda o check do dono: pode levar a suite inteira
        result = call(body, timeout=2400)
    else:
        result = call(body)
    print(json.dumps(result, ensure_ascii=False))
    return 1 if isinstance(result, dict) and 'error' in result else 0


if __name__ == '__main__':
    # -I ignora PYTHONIOENCODING: sem isto o JSON (com o resumo do claude) sairia em cp1252 no Windows
    sys.stdout.reconfigure(encoding='utf-8')
    sys.exit(main())
