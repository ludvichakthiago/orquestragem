"""Local dashboard capabilities. Only registered folders, local models and Hermes."""
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid

import metricas
import reconciliation
import contract_runtime
import attempt_leases
import task_scheduler
import task_admission
import attempt_dispatch
import worktrees
import resource_policy
import handoff_policy
import quality_gate
import gate_checks
import gate_profiles
import agent_registry
import project_context
import integration
import release_package
import router
import roles
import task_metrics
import budget as budget_policy
import incidents
import rollback
import learning
import medicao
import capacity
import regression
import check_queue  # C6: fila do check em outra conta (ORQUESTRAGEM_CHECK_RUNNER=remote)
import auto_dispatch  # dependente liberada pela aprovacao do dono vai sozinha
import dispatcher  # roadmap 1: o motor despacha tarefas admitidas (dashboard/dispatcher.py)
from contracts import ContractError, actor_key

ENGINE_OPS = ('capacity_check','rule_regression','incident_report','incident_list','rollback','rule_propose','rule_approve','rule_export','route','metrics_record','metrics_summary','budget_grant','budget_status','budget_call','context_save','context_briefing','integrate','package_build','package_approve','task_create','attempt_report','gate_snapshot','gate_check','gate_review','review_packet','gate_evaluate','gate_apply','attempt_open','attempt_confirm','attempt_replace','worktree_create','worktree_base',
              'resource_reserve','resource_release','resource_charge','resource_usage','handoff_check')

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "hermes/state"
ORCA = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca") or str(STATE.parents[1] / "Programs/orca/resources/bin/orca.exe")
GIT = shutil.which("git")
HEAVY_MODELS = {"qwen3.8:27b"}  # ~21 GB de VRAM: roda sozinho, sob demanda.
MODELS = {"qwen3.5:9b-hermes-fast", "gemma4:12b-worker-local", "qwen3.5:4b-worker-local", "qwen2.5-coder:14b"} | HEAVY_MODELS
SECRET = re.compile(r"(?i)(?:github_pat_|gh[pousr]_|sk-|AKIA|xox[baprs]-)[\w-]{12,}|-----BEGIN [^-]*PRIVATE KEY|://[^/\s]+@|(?:password|passwd|senha|api_key|api-key|authorization|access_token|client_secret|token|secret)\s*['\"]?\s*[:=]\s*['\"]?\S{5,}|bearer\s+\S{6,}|[A-Za-z0-9_+/=-]{64,}|AIza[0-9A-Za-z_-]{30,}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{4,}|(?:npm_|hf_)[A-Za-z0-9]{30,}|glpat-[\w-]{20,}|(?<![A-Za-z0-9/+=])(?=[A-Za-z0-9/+=]{0,39}[G-Zg-z/+])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])")
LOCK = threading.RLock()
LOCAL = {}
PENDING = set()

BOOK = STATE / "painel-tarefas.sqlite"
PEM = re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)", re.I | re.S)


def handoff_status():
    """Verifica estado de checkpoints de handoff automático."""
    CHECKPOINT_DIR = STATE / "orquestragem/checkpoints"
    import json
    
    result = {
        'automatic_handoff_enabled': True,
        'continuation_model': 'qwen3.5:9b-hermes-fast',
        'checkpoint_dir_exists': CHECKPOINT_DIR.exists(),
        'active_checkpoints': [],
        'codex_quota_status': 'indisponível'
    }
    
    if CHECKPOINT_DIR.exists():
        checkpoints = sorted(CHECKPOINT_DIR.glob("checkpoint_*.json"), 
                           key=lambda p: p.stat().st_mtime, reverse=True)[:10]
        for cp in checkpoints:
            try:
                with open(cp) as f:
                    data = json.load(f)
                item = {
                    'name': cp.name,
                    'task_preview': (data.get('task', '') or '')[:80],
                    'model_previous': data.get('model'),
                    'created_at': datetime.fromtimestamp(data.get('created_at')).strftime('%d/%m %H:%M'),
                    'status': data.get('status')
                }
                result['active_checkpoints'].append(item)
            except Exception:
                continue
    
    try:
        metrics = metricas.collect()
        codex_usage = metrics.get('codex', {}).get('session_quota', 0)
        result['codex_quota_status'] = f"{codex_usage:.1f}% usado" if codex_usage is not None else 'indisponível'
    except Exception:
        pass
    
    return result



def clean(value):
    # Redact whole blocks and complete lines *before* clipping a response for the browser.
    value = PEM.sub('[linha protegida]', str(value))
    return '\n'.join('[linha protegida]' if SECRET.search(s) else s for s in value.splitlines())


def projects():
    paths = {ROOT.name: ROOT}
    for p in ROOT.parent.iterdir():
        try:
            git_dir = p / '.git'
            if (p.is_dir() and not p.is_symlink() and p.resolve() == p and
                    re.fullmatch(r'[\w -]{1,70}', p.name) and git_dir.is_dir()
                    and not git_dir.is_symlink() and git_dir.resolve() == git_dir):
                paths[p.name] = p
        except (OSError, RuntimeError):
            continue
    return paths


@contextmanager
def db():
    STATE.mkdir(parents=True, exist_ok=True)
    contract_runtime.store(BOOK)
    with closing(sqlite3.connect(BOOK, timeout=4)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE IF NOT EXISTS log(
            id TEXT PRIMARY KEY, project TEXT, started INTEGER, finished INTEGER,
            status TEXT, files TEXT, reason TEXT)""")
        conn.execute("CREATE TABLE IF NOT EXISTS reviews(project TEXT PRIMARY KEY, digest TEXT, at INTEGER)")
        conn.execute('BEGIN IMMEDIATE')
        yield conn


def run(args, cwd, timeout=8):
    if not args[0] or Path(args[0]).suffix.lower() in {'.cmd','.bat'}:
        raise ValueError("Executável indisponível.")
    p = subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=timeout, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                       env={**os.environ, "GIT_TERMINAL_PROMPT":"0","GIT_OPTIONAL_LOCKS":"0"})
    if p.returncode:
        raise ValueError("Comando local não concluído.")
    return p.stdout.decode('utf-8','replace')


def orca(folder, *args):
    return json.loads(run([ORCA,*args,'--environment','local','--json'],folder,20))['result']


def git(folder,*args):
    return run([GIT,'--no-pager','-c','core.fsmonitor=false','-c','core.quotePath=false',*args],folder)


def allowed(name):
    p=Path(name)
    return (not p.is_absolute() and all(not i.startswith('.') and i.lower() != 'node_modules' for i in p.parts)
            and not re.search(r'(?i)credential|token|secret|password|passwd|id_rsa|\.env|[\\\r\n:]|^node_modules/',name)
            and p.suffix.lower() in {'.py','.js','.cjs','.html','.md','.css','.ts','.jsx','.tsx','.ps1','.cmd','.bat','.rs','.go','.java','.vue','.sh'})


def changes(folder):
    names = git(folder,'diff','--no-ext-diff','--no-textconv','--name-only','-z','HEAD','--').split('\0')
    names += git(folder,'ls-files','-o','--exclude-standard','-z').split('\0')
    result={}
    for name in sorted(set(filter(allowed,names)))[:100]:
        p=folder/name
        try:
            if p.resolve()!=p or not p.is_relative_to(folder):
                continue
            if not p.exists():
                result[name]='removed'
            elif p.is_file() and p.stat().st_size<=524288 and p.stat().st_nlink==1:
                result[name]=hashlib.sha256(p.read_bytes()).hexdigest()
        except (OSError, RuntimeError):
            pass
    return result


def review(folder,name,digest=None):
    if not isinstance(name, str) or not allowed(name):
        raise ValueError("Arquivo indisponível ou fora do escopo.")
    items=changes(folder)
    if name not in items:
        raise ValueError("Arquivo indisponível ou fora do escopo.")
    diff=git(folder,'--literal-pathspecs','diff','--no-ext-diff','--no-textconv','--no-color','HEAD','--',name)
    if not diff and items[name]!='removed':
        diff='\n'.join('+'+s for s in (folder/name).read_text(encoding='utf8',errors='replace').splitlines())
    key=hashlib.sha256((name+'\0'+items[name]+'\0'+diff).encode()).hexdigest()
    protected=(bool(SECRET.search(diff)) or len(diff)>100000 or '\0' in diff or not diff
               or 'Binary files ' in diff or '\ufffd' in diff)
    with db() as conn:
        if digest is not None:
            if protected or digest!=key:
                raise ValueError("Conteúdo alterado, incompleto ou protegido. Revise no editor.")
            conn.execute("INSERT OR REPLACE INTO reviews VALUES(?,?,?)",(folder.name+'/'+name,key,int(time.time())))
        approved=bool(conn.execute("SELECT 1 FROM reviews WHERE project=? AND digest=?",(folder.name+'/'+name,key)).fetchone())
    return dict(diff=clean(diff)[:100000],digest=None if protected else key,approved=approved and not protected)


def ollama(api,body=None):
    conn=http.client.HTTPConnection('127.0.0.1',11434,timeout=140 if body else 3)
    try:
        conn.request('POST' if body else 'GET','/api/'+api,json.dumps(body) if body else None,
                     {'Content-Type':'application/json'})
        r=conn.getresponse()
        if r.status!=200:
            raise ValueError("Ollama não confirmou a operação.")
        return json.loads(r.read(1024*1024))
    finally:
        conn.close()


def inventory():
    return sorted(MODELS & {m['name'] for m in ollama('tags')['models']})


def model_action(name,load):
    if not isinstance(name, str) or name not in MODELS or name not in inventory():
        raise ValueError('Perfil não instalado.')
    if not load and name in ('qwen3.5:9b-hermes-fast','gemma4:12b-worker-local'):
        mode=metricas.collect().get('mode')
        if mode=='both' or mode=='manager' and name.startswith('qwen'):
            raise ValueError('Altere a pré-carga para Sob demanda antes de liberar este modelo.')
    if not load and (PENDING or IMAGE_LOCK.locked()):
        raise ValueError('Aguarde a tarefa do painel terminar.')
    if load and name in HEAVY_MODELS:
        loaded={m.get('name') for m in ollama('ps').get('models',[]) if isinstance(m,dict)}
        if loaded-{name}:
            raise ValueError('Libere os outros modelos antes de carregar o modelo pesado.')
    r=ollama('generate',dict(model=name,stream=False,keep_alive='10m' if load else 0))
    if not r.get('done'):
        raise ValueError("Aguarde a atualização do Ollama.")
    return {'ok':True}


def usage():
    ledger=STATE/'gestor.sqlite'
    totals={'local':0,'free':0,'paid':0}
    out=dict(counts=totals,input=0,output=0,recent=[],checks=[])
    if ledger.is_file():
        try:
            with closing(sqlite3.connect(ledger.as_uri()+'?mode=ro',uri=True,timeout=1)) as cx:
                for route,n,ti,to in cx.execute("SELECT route,count(*),sum(input_tokens),sum(output_tokens) FROM runs WHERE status='ok' GROUP BY route"):
                    if route in totals:
                        totals[route]=n
                        if route=='local':
                            out.update(input=ti or 0,output=to or 0)
                cx.row_factory=sqlite3.Row
                error="error" if any(col[1]=='error' for col in cx.execute("pragma table_info(runs)")) else "NULL AS error"
                rows=cx.execute("SELECT created,category,status,route,model,workers,elapsed_ms,input_tokens,output_tokens,"+error+" FROM runs ORDER BY created DESC LIMIT 20")
                out['recent']=[dict(r) for r in rows]
                if cx.execute("SELECT 1 FROM sqlite_master WHERE name='checks'").fetchone():
                    proj=hashlib.sha256(os.path.normcase(str(ROOT)).encode()).hexdigest()
                    out['checks']=[dict(r) for r in cx.execute(
                        "SELECT suite,checked,code,failures,recovered FROM checks WHERE project=? ORDER BY checked DESC",(proj,))]
        except sqlite3.Error:
            out['unavailable']=True
    return out


@lru_cache(maxsize=96)
def dispatch_provider(folder,key):
    show=orca(folder,'orchestration','worker-show','--full','--dispatch',key)
    return show['worker']['startOptions']['launch']['effective']['agent']


def workers(folder):
    rows=orca(folder,'orchestration','worker-list','--full','--limit','60').get('workers',[])
    out=[]
    for w in rows:
        p=w.get('projection') or {}
        ws=p.get('workspace') or {}
        if not isinstance(ws,dict) or str(ws.get('id','')).split('::')[-1].lower()!=str(folder).lower():
            continue
        provider=p.get('provider') or 'Orca'
        if isinstance(provider,dict):
            provider=provider.get('id','Orca')
        if provider=='Orca' and len(out)<6 and re.fullmatch('ctx_[a-f0-9]{8,64}', str(w.get('dispatchId',''))):
            try:
                provider=dispatch_provider(folder,w['dispatchId'])
            except (KeyError,ValueError,OSError,TypeError,subprocess.SubprocessError):
                pass
        if provider not in ['hermes','codex','copilot','opencode','opencode2','claude','antigravity']:
            provider='Orca'
        out.append(dict(run=str(w.get('runId',''))[:22],task=str(w.get('taskId',''))[:22],
                        state=w.get('workerState','unknown'),agent=provider,
                        tokens=(p.get('usage') or w.get('usage') or {}).get('totalTokens')))
    return out[:24]


def auto_review(folder,files):
    """Only review the canonical local HTML, only when its contents changed."""
    if folder != ROOT or 'dashboard.html' not in files or not (ROOT/'dashboard.html').is_file():
        return ''
    src=ROOT/'dashboard.html'
    # Reuse a recent completed check of the same bytes.
    digest=hashlib.sha256(src.read_bytes()).hexdigest()
    ledger=STATE/'ollama-direto.sqlite'
    if ledger.is_file():
        with closing(sqlite3.connect(ledger.as_uri()+'?mode=ro',uri=True,timeout=2)) as cx:
            row=cx.execute("SELECT id, metrics FROM receipts WHERE created>? AND json_extract(metrics,'$.html_sha256')=? ORDER BY created DESC LIMIT 1",
                           (int(time.time())-600,digest)).fetchone()
            if row:
                return ('Layout verificado' if json.loads(row[1]).get('layout_pass') else 'Falha de layout')+' · '+row[0][:8]
    with IMAGE_LOCK:
        check=subprocess.run([os.sys.executable,'-I','-B',str(ROOT/'scripts/gestor.py'),'--html',str(src)],
            capture_output=True,timeout=225,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        result=json.loads(check.stdout)
    if result.get('ok') and result['responses'][0].get('layout_pass'):
        return 'Layout verificado · '+result['responses'][0]['receipt'][:8]
    return 'Revise o layout no editor. Teste visual não aprovado.'


def delivery_checked(folder):
    # Check a local receipt only. Never run the selected project's tests from the server.
    validator=STATE.parent/'skills/devops/orca-gestor/scripts/validar_entrega.py'
    if not validator.is_file():
        return False
    args=[os.sys.executable,'-I','-B',str(validator),'--check']
    if (folder/'tests/test_filtro.py').is_file():
        args.append('--filtro')
    try:
        return subprocess.run(args,cwd=folder,capture_output=True,timeout=5,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)).returncode==0
    except (OSError,subprocess.TimeoutExpired):
        return False


def finish(task,folder,before,status,reason):
    try:
        after=changes(folder)
        files=[f for f in set(before)|set(after) if before.get(f)!=after.get(f)]
    except Exception:
        files=[]
    panel_change=any(f=='dashboard.html' or f.startswith(('dashboard/','tests/test_','scripts/'))
                     for f in files)
    if (status=='done' and panel_change and (folder/'dashboard/controle.py').is_file()
            and (folder/'dashboard.html').is_file() and not delivery_checked(folder)):
        status='failed'
        reason='Entrega sem validação aprovada. Peça ao Hermes para rodar validar_entrega.py e corrigir as falhas.'
        with LOCK:
            key=(str(folder),task)
            LOCAL[key]=reason+'\n\nRelato do agente sem confirmação\n'+LOCAL.get(key,'')
    elif status=='done' and 'dashboard.html' in files:
        try:
            reason=auto_review(folder,files)
            if reason and not reason.startswith('Layout verificado'):
                status='failed'
        except Exception:
            status='failed'
            reason='Revisão visual não concluída. Verifique a ponte.'
    with db() as conn:
        with LOCK:
            report=LOCAL.get((str(folder),task))
        contract_runtime.settle(contract_runtime.store(BOOK),conn,task,status,reply=report)
        objects=contract_runtime.store(BOOK).catalog(conn)
        aid=str(uuid.uuid5(uuid.UUID(contract_runtime.ident(task)),'attempt-1'))
        if aid in objects and objects[aid]['data']['state']=='unknown':
            status='unknown'
            reason='Resultado do envio incerto. Confira o Orca antes de reenviar.'
        conn.execute("UPDATE log SET finished=?,status=?,files=?,reason=? WHERE id=?",
                     (int(time.time()),status,json.dumps(sorted(files)),reason,task))


def monitor(task,folder,message,fresh):
    before={}
    status,reason='failed','Não foi possível iniciar o Hermes no Orca. Confira o projeto cadastrado.'
    try:
        before=changes(folder)
        with db() as conn:
            contract_runtime.capture_checkpoint(contract_runtime.store(BOOK),conn,task,'prepared')
            contract_runtime.advance(contract_runtime.store(BOOK),conn,task,'dispatched')
            attempt_id=str(uuid.uuid5(uuid.UUID(contract_runtime.ident(task)),'attempt-1'))
            lease=attempt_leases.claim(contract_runtime.store(BOOK),attempt_id,ttl=120,conn=conn)
            lease_token=lease['fencing_token']
        with LOCK:
            sid=None if fresh else LOCAL.get(str(folder))
        if not sid:
            result=orca(folder,'agent','launch','--agent','hermes','--surface','chat',
                        '--worktree','current','--prompt',message)
            sid=result['outcome']['sessionId']
            uuid.UUID(sid)
            with LOCK:
                LOCAL[str(folder)]=sid
        else:
            orca(folder,'agent','send',sid,'--text',message)
        reason='Confirme o resultado no Orca antes de tentar de novo.'
        with db() as conn:
            contract_runtime.receipt(contract_runtime.store(BOOK),conn,task,sid)
            contract_runtime.advance(contract_runtime.store(BOOK),conn,task,'running')
            contract_runtime.capture_checkpoint(contract_runtime.store(BOOK),conn,task,'provider_confirmed')
        seen_prompt=False
        for _ in range(300):
            time.sleep(3)
            attempt_leases.renew(contract_runtime.store(BOOK),attempt_id,lease_token,ttl=120)
            a=orca(folder,'agent','read',sid,'--limit','100')
            entries=a.get('entries',[])
            last=next((i for i,e in reversed(list(enumerate(entries))) if e.get('role')=='user'),None)
            if last is not None:
                seen_prompt=entries[last].get('text','').strip().splitlines()==message.strip().splitlines()
            # On a cold ACP start Orca exposes the opening message before any turn state.
            if not a.get('state') or a.get('state') in ('working','queued','starting'):
                continue
            if not seen_prompt:
                continue
            if last is None and not (a.get('limited') or len(entries)==100):
                continue
            recent=entries[last+1:] if last is not None else entries
            reply=next((e.get('text','') for e in reversed(recent) if e.get('role')=='assistant' and e.get('text')),'')
            if reply and a.get('state')=='done' and not any(e.get('kind')=='status' and e.get('tone')=='error' for e in recent):
                status,reason='done',''
                with LOCK:
                    LOCAL[(str(folder), task)]=clean(reply)[:12000]
            break
        else:
            status='unknown'
    except Exception:
        pass
    finally:
        try:
            finish(task,folder,before,status,reason)
        finally:
            with LOCK:
                PENDING.discard(str(folder))


def chat(folder,message,fresh):
    if not isinstance(message,str) or not 1<=len(message.strip())<=3000 or SECRET.search(message) or message.lstrip().startswith(('-', '/')) or '\0' in message:
        raise ValueError('Mensagem inválida ou com possível segredo. Envie texto sem credenciais.')
    task=uuid.uuid4().hex
    with LOCK:
        if str(folder) in PENDING:
            raise ValueError('Já há uma mensagem em execução neste projeto.')
        with db() as conn:
            contract_runtime.begin(contract_runtime.store(BOOK),conn,task,folder,message)
            contract_runtime.capture_checkpoint(contract_runtime.store(BOOK),conn,task,'prepared')
            conn.execute("INSERT INTO log VALUES(?,?,?,NULL,'running','[]','')",(task,folder.name,int(time.time())))
        PENDING.add(str(folder))
    try:
        threading.Thread(target=monitor,args=(task,folder,message.strip(),fresh),daemon=True).start()
    except Exception as exc:
        with LOCK:
            PENDING.discard(str(folder))
        with db() as conn:
            contract_runtime.settle(contract_runtime.store(BOOK),conn,task,'failed')
            conn.execute("UPDATE log SET status='failed',finished=?,reason=? WHERE id=?",
                         (int(time.time()),"O monitor não iniciou.",task))
        raise ValueError("Não foi possível iniciar o monitor local.") from exc
    return {'task':task}


def history(folder):
    expired_attempts=set(attempt_leases.expired(contract_runtime.store(BOOK)))
    with db() as conn:
        rows=conn.execute("SELECT * FROM log WHERE project=? ORDER BY started DESC LIMIT 30",(folder.name,)).fetchall()
        objects=contract_runtime.store(BOOK).catalog(conn)
    out=[]
    for row in rows:
        item=dict(row)
        item['files']=json.loads(row['files'])
        try:
            entry=objects.get(contract_runtime.ident(row['id']))
        except (ValueError,AttributeError,TypeError):
            entry=None  # Historical rows need not use the new UUID contract.
        if entry:
            item['contract_state']=entry['data']['state']
            item['delivery_decision']=entry['data']['delivery_decision']
            aid=str(uuid.uuid5(uuid.UUID(entry['data']['id']),'attempt-1'))
            item['monitor_lease_expired']=aid in expired_attempts
        if item['status']=='running' and str(folder) not in PENDING:
            item.update(status='unknown',reason='Monitoramento interrompido. Confira o Orca.')
        out.append(item)
    return out


def reconcile(folder, attempt_id=None):
    """Read persisted Orca sessions; optionally scope work to one exact Attempt ID."""
    store=contract_runtime.store(BOOK)
    pending=[]
    if attempt_id is not None:
        try:
            attempt_id=contract_runtime.ident(attempt_id)
        except (TypeError,ValueError):
            raise ValueError('Tentativa inválida.') from None
    for entry in store.catalog().values():
        if (entry['kind']!='Attempt' or (attempt_id is not None and entry['data']['id']!=attempt_id)
                or entry['data']['state'] not in ('unknown','dispatched','running')):
            continue
        attempt=entry['data']
        expected_project=str(uuid.uuid5(uuid.NAMESPACE_URL,str(folder.resolve()).casefold()))
        if attempt['project_id']!=expected_project:
            continue
        session=attempt.get('provider_refs',{}).get('orca_session_id')
        if not session:
            pending.append({'task':attempt['task_id'],'decision':'uncertain','reason':'provider session missing'})
            continue
        try:
            observed_raw=orca(folder,'agent','read',session,'--limit','100')
            if observed_raw.get('orcaSessionId')!=session:
                raise ValueError('provider session mismatch')
            entries=observed_raw.get('entries')
            complete=observed_raw.get('limited') is False and type(entries) is list and len(entries)<100
            matches=[]
            if type(entries) is list:
                for index,item in enumerate(entries):
                    if type(item) is dict and item.get('role')=='user' and type(item.get('text')) is str:
                        digest=hashlib.sha256(item['text'].encode('utf-8')).hexdigest()
                        if digest==attempt['input_digest']['value']:
                            matches.append(index)
            state=observed_raw.get('state')
            reply=''
            prompt_digest=None
            if complete and len(matches)==1:
                index=matches[0]
                prompt_digest=attempt['input_digest']['value']
                recent=entries[index+1:]
                if not any(e.get('kind')=='status' and e.get('tone')=='error' for e in recent if type(e) is dict):
                    reply=next((e.get('text','') for e in reversed(recent)
                                if type(e) is dict and e.get('role')=='assistant' and type(e.get('text')) is str),'')
            observed={'state':state if type(state) is str else 'unknown','session_id':session,
                      'prompt_digest':prompt_digest,'transcript_complete':complete and len(matches)==1}
            with store.transaction() as conn:
                result=reconciliation.reconcile_attempt(store,attempt['id'],observed,
                    reply_text=clean(reply)[:12000] if reply else None,conn=conn)
                if result.get('decision')=='reported_inconclusive':
                    conn.execute("UPDATE log SET status='done',finished=?,reason=? WHERE id=?",
                        (int(time.time()),'Resposta recuperada; entrega continua pendente.',attempt['task_id'].replace('-','')))
            pending.append({'task':attempt['task_id'],'decision':result['decision'],'reason':result['reason']})
        except Exception as exc:
            pending.append({'task':attempt['task_id'],'decision':'uncertain','reason':'orca_read_failed:'+type(exc).__name__})
    return {'checked':len(pending),'results':pending}


def artifact_criteria(folder,raw,criteria,requirements):
    """Criterios 'artifact' do task_create: 'paths' validados (so em criterio com o tipo 'artifact', que
    exige paths) e, quando o pedido nomeia arquivos NOVOS (verbo de criacao + caminho que ainda nao existe
    no repositorio) sem criterio que os cubra, um criterio 'artifact' derivado. (criterios, derivados)."""
    out=[]
    for given,c in zip(raw,criteria):
        paths=given.get('paths')
        if 'artifact' in c['required_evidence_kinds'] or paths is not None:
            if not (isinstance(paths,list) and paths and all(isinstance(p,str) for p in paths)):
                raise ValueError('Campo inválido: paths (criterio artifact exige a lista de arquivos)')
            if 'artifact' not in c['required_evidence_kinds']:
                raise ValueError('Campo inválido: paths so vale em criterio com o tipo artifact')
            c=dict(c,paths=gate_checks.artifact_paths([dispatcher.safe_relpath(p) for p in paths]))
        out.append(c)
    covered={p for c in out for p in c.get('paths') or ()}
    texts=[r['text'] for r in requirements if isinstance(r.get('text'),str)]+[
        c['description'] for c in out if isinstance(c.get('description'),str)]
    new=[p for p in dispatcher.creation_paths(texts,lambda rel:(Path(folder)/rel).exists()) if p not in covered]
    # caminho ignorado pelo .gitignore nunca entra no commit: derivar o criterio seria pedir o impossivel
    hidden=dispatcher.ignored_paths(folder,new)
    new=[p for p in new if p not in hidden]
    if not new:
        return out,[]
    ids={c['id'] for c in out}
    ident=next(i for i in ['artifact']+['artifact-%d'%n for n in range(2,99)] if i not in ids)
    auto={'id':ident,'description':'Arquivos novos presentes no commit entregue: '+', '.join(new[:16]),
          'required_evidence_kinds':['artifact'],'paths':gate_checks.artifact_paths(new[:16])}
    return out+[auto],[auto]


DEPENDENCY_LIMIT=16
DEPENDENCY_CONDITIONS=('completed','approved')


def task_dependencies(raw):
    """Formato do task_create: lista de {task_id, condition} (o mesmo do contrato Task). condition
    'completed' (padrao) = a dependencia concluida pelo gate; 'approved' = concluida E com a entrega
    aprovada. Ausente = sem dependencias. So o formato; ids, projeto e ciclo vem em dependency_check."""
    if raw is None:
        return []
    if not isinstance(raw,list) or len(raw)>DEPENDENCY_LIMIT:
        raise ValueError('Campo inválido: dependencies (lista de ate %d itens {task_id, condition})'%DEPENDENCY_LIMIT)
    out,seen=[],set()
    for item in raw:
        if not isinstance(item,dict) or not set(item)<={'task_id','condition'}:
            raise ValueError('Campo inválido: dependencies (cada item e {task_id, condition})')
        ident,condition=item.get('task_id'),item.get('condition','completed')
        try:
            canonical=isinstance(ident,str) and str(uuid.UUID(ident))==ident
        except ValueError:
            canonical=False
        if not canonical:
            raise ValueError('Campo inválido: dependencies.task_id (use o task_id completo devolvido pelo create)')
        if condition not in DEPENDENCY_CONDITIONS:
            raise ValueError('Campo inválido: dependencies.condition (use completed ou approved)')
        if ident in seen:
            raise ValueError('Campo inválido: dependencies (dependencia repetida: %s)'%ident)
        seen.add(ident)
        out.append({'task_id':ident,'condition':condition})
    return out


def dependency_check(catalog,project_id,tid,deps):
    """Cada dependencia e uma Task existente deste projeto, nao e a propria tarefa, nao esta cancelada
    ou falha (a dependente esperaria para sempre) e nao fecha ciclo no grafo do projeto."""
    tasks={i:e['data'] for i,e in catalog.items() if e['kind']=='Task' and e['data'].get('project_id')==project_id}
    for d in deps:
        ident=d['task_id']
        if ident==tid:
            raise ValueError('Campo inválido: dependencies (a tarefa nao pode depender de si mesma)')
        if ident not in tasks:
            raise ValueError('Campo inválido: dependencies (tarefa %s nao existe neste projeto)'%ident)
        target=tasks[ident]
        if target['state'] in ('cancelled','failed'):
            raise ValueError('Campo inválido: dependencies (tarefa %s esta %s e nunca libera a dependente)'
                             %(ident,target['state']))
        if d['condition']=='approved' and target.get('delivery_decision')=='not_applicable':
            raise ValueError('Campo inválido: dependencies (tarefa %s e analysis, sem entrega a aprovar; use completed)'
                             %ident)
    # ciclo: alguma dependencia alcanca a nova tarefa pelas dependencias ja gravadas
    stack,seen=[d['task_id'] for d in deps],set()
    while stack:
        ident=stack.pop()
        if ident==tid:
            raise ValueError('Campo inválido: dependencies (ciclo de dependencias)')
        if ident in seen or ident not in tasks:
            continue
        seen.add(ident)
        stack.extend(d.get('task_id') for d in tasks[ident].get('dependencies') or () if isinstance(d,dict))


# Checks de suite: uma trava por Attempt (um segundo check do mesmo Attempt nao roda outra suite) e um
# semaforo global (no maximo uma suite por vez no painel). Quem pede com queue=True (o check do proprio
# dispatch) espera a vaga ate CHECK_QUEUE_WAIT s; o check avulso do CLI recusa na hora, com mensagem.
CHECK_SLOTS=1
CHECK_QUEUE_WAIT=1800
CHECK_SLOT=threading.BoundedSemaphore(CHECK_SLOTS)
CHECKS_GUARD=threading.Lock()
CHECKS={}  # attempt_id -> {'since','profile','state','number','task_id'}


def _utc():
    return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')


def _check_hint(info):
    return 'python -I -B scripts/fabrica.py status --task %s'%info['task_id']


def check_claim(attempt,profile,queue):
    """Reserva a trava do Attempt e a vaga global. None = pode rodar; senao o dict que o chamador devolve
    (nenhuma suite iniciada). Nunca lanca: o gestor recebe um JSON legivel, nao um erro para repetir."""
    aid=attempt['id']
    with CHECKS_GUARD:
        mine=CHECKS.get(aid)
        if mine:
            return {'decision':'check_in_progress','attempt_id':aid,'since':mine['since'],
                    'profile':mine['profile'],'state':mine['state'],'suite_started':False,
                    'message':('check do attempt %d ja em andamento desde %s (perfil %s, %s); nenhuma outra '
                               'suite foi iniciada. Nao relance check nem unittest: consulte %s'
                               %(mine['number'],mine['since'],mine['profile'],mine['state'],_check_hint(mine)))}
        CHECKS[aid]={'since':_utc(),'profile':profile,'state':'waiting_slot','number':attempt['number'],
                     'task_id':attempt['task_id']}
    if CHECK_SLOT.acquire(timeout=CHECK_QUEUE_WAIT if queue else 0):
        with CHECKS_GUARD:
            CHECKS[aid]['state']='running'
        return None
    with CHECKS_GUARD:
        CHECKS.pop(aid,None)
        other=next((dict(v,attempt_id=k) for k,v in CHECKS.items() if v['state']=='running'),None)
    who=('attempt %d da tarefa %s, desde %s'%(other['number'],other['task_id'][:8],other['since'])
         if other else 'outro check')
    return {'decision':'check_busy','attempt_id':aid,'suite_started':False,'running':other and {
                'attempt_id':other['attempt_id'],'task_id':other['task_id'],'since':other['since']},
            'message':('outra suite do motor em andamento (%s); o motor roda no maximo %d suite por vez e '
                       'nao iniciou esta. Nao relance check nem unittest: o check do dispatch roda sozinho; '
                       'consulte status --task'%(who,CHECK_SLOTS))}


def check_release(attempt_id):
    with CHECKS_GUARD:
        info=CHECKS.pop(attempt_id,None)
    if info and info['state']=='running':
        CHECK_SLOT.release()


def checks_running():
    with CHECKS_GUARD:
        return {k:dict(v) for k,v in CHECKS.items()}


def run_check(store,folder,attempt,req,path,criteria,wanted,owners):
    if not wanted:
        return gate_profiles.run_profile(store,attempt['id'],folder.name,req.get('profile'),path,criteria)
    # criterio 'artifact' / --require-path: os arquivos no commit entregue e o teste novo rodado sozinho.
    # Fail-fast: roda ANTES da suite (<1 s contra minutos); reprovado, a suite nao roda, o criterio de
    # teste fica sem Evidence nova e o gate reprova pela Evidence 'artifact' (repair, nunca accept).
    art=gate_profiles.run_artifacts(store,attempt['id'],folder.name,req.get('profile'),path,owners,wanted)
    artifact={'id':art['id'],'result':art['result'],'paths':wanted,'criterion_ids':art['criterion_ids']}
    if art['result']!='pass':
        return {'id':art['id'],'result':'skipped','overall':'fail','artifact':artifact,
                'skipped':'suite nao rodou: o check de artefato reprovou'}
    result=gate_profiles.run_profile(store,attempt['id'],folder.name,req.get('profile'),path,criteria)
    result=dict(result,artifact=artifact)
    result['overall']='pass' if result['result']=='pass' else 'fail'
    return result


def engine(folder,op,req):
    """Thin, validated bridge to the durable engine. Dispatching to a provider stays with the caller."""
    store=contract_runtime.store(BOOK)
    project_id=str(uuid.uuid5(uuid.NAMESPACE_URL,str(folder.resolve()).casefold()))
    for key in ('executor','input_digest','provider_refs','fallback_context'):
        if key in req and not isinstance(req[key],dict):
            raise ValueError('Campo inválido: '+key)
    if 'chain' in req and not (isinstance(req['chain'],list) and all(isinstance(i,dict) for i in req['chain'])):
        raise ValueError('Campo inválido: chain')

    def owned(attempt_id):
        entry=store.catalog().get(attempt_id,{})
        if entry.get('kind')!='Attempt' or entry['data']['project_id']!=project_id:
            raise ValueError('Tentativa não pertence a este projeto.')

    def open_attempt_ids(task_id):
        return [e['data']['id'] for e in store.catalog().values()
                if e['kind']=='Attempt' and e['data']['task_id']==task_id
                and e['data']['project_id']==project_id and e['data']['state'] in attempt_dispatch.OPEN_STATES]

    def release_replaced(task_id,before):
        """Free resources of attempts that a successful handoff cancelled."""
        for attempt_id in before:
            if store.get(attempt_id)['state']=='cancelled':
                resource_policy.release(store,attempt_id)
    def executor_family():
        """Registry family of an AUTHENTICATED executor (token given), else None (declared only)."""
        if req.get('token') is None:
            return None
        executor=req.get('executor') or {}
        agent=agent_registry.authenticate(store,executor.get('agent'),req.get('token'),'executor')
        return agent_registry.family(store,agent)
    def worktree_of(attempt):
        """The caller never supplies a path: it is derived from the Attempt itself."""
        folder_wt=STATE/'orquestragem/worktrees'/attempt['task_id']
        return folder_wt/('a%d'%attempt['number']),folder_wt/('a%d.json'%attempt['number'])
    if op=='capacity_check':
        # The engine measures; neither the measurement nor the limits ever come from the caller.
        # num_ctx (opcional): o KV cache acima do perfil base entra na conta. attempt_id (opcional): reavalia
        # a carga desse Attempt sem contar a reserva que ele mesmo ja tem (o dispatcher, antes de crescer).
        num_ctx,own=req.get('num_ctx'),req.get('attempt_id')
        if num_ctx is not None and (type(num_ctx) is not int or num_ctx<=0):
            raise ValueError('Campo inválido: num_ctx')
        if own is not None and (not isinstance(own,str) or not own):
            raise ValueError('Campo inválido: attempt_id')
        usage=resource_policy.usage(store,exclude_attempt=own)
        measured=medicao.measure()
        outside=medicao.external_usage(measured,usage) if measured else None
        model=req.get('model')
        if not isinstance(model,str) or not model:
            raise ValueError('Campo inválido: model')
        local=resource_policy.profile(model)[0]>0
        # Idle Ollama models (not the gestor, not of an active Attempt) are evicted by Ollama itself
        # when the new model loads: they count as reclaimable, never as external load. None is unloaded.
        ps=dispatcher.loaded_details() if local and measured else None
        back=capacity.reclaimable(ps,usage,protected=(dispatcher.GESTOR_MODEL,),
                                 released=dispatcher.just_released()) if ps else None
        # Ollama inside WSL: the VM (vmmemWSL) is not external; the model's RAM is checked inside the VM.
        wsl=medicao.wsl_ollama() if local and measured else None
        decision=capacity.admit_load(outside,usage,model,reclaimable=back,wsl=wsl,num_ctx=num_ctx)
        return dict(decision,num_ctx=num_ctx,need_vram_mb=resource_policy.profile(model,num_ctx)[0],
                    measured=bool(measured),overlaps=capacity.overlap_report(usage),
                    reclaimable=back,wsl=wsl,loaded=[m.get('name') for m in ps or []])
    if op=='rule_regression':
        # The engine runs the owner's test profile; the caller never reports the result.
        return regression.run_regression(store,project_id,req.get('rule_id'),folder,req.get('profile'))
    if op=='incident_report':
        return incidents.report_incident(store,project_id,req.get('source'),req.get('severity'),
            req.get('summary'),req.get('evidence_digest'),req.get('request_id'))
    if op=='incident_list':
        return incidents.list_incidents(store,project_id)
    if op=='rollback':
        return rollback.rollback_integration(store,project_id,folder,req.get('integration_id'),
            req.get('approver_id'),req.get('token'))
    if op=='rule_propose':
        return learning.propose_rule(store,project_id,req.get('text'),req.get('source_task_ids'),req.get('request_id'))
    if op=='rule_approve':
        return learning.approve_rule(store,req.get('rule_id'),req.get('approver_id'),req.get('token'),project_id=project_id)
    if op=='rule_export':
        # The destination is fixed by the engine; the caller never supplies a path.
        return {'exported':learning.export_rules(store,project_id,STATE/'orquestragem/regras-hermes.md')}
    if op=='route':
        active=[g for g in budget_policy.status(store,project_id)['grants'] if g['active']]
        # Owner authorization: live grants, plus standing subscription authorizations (fabrica_admin.py
        # only; this project or all). Subscriptions skip the token limit; paid APIs stay grant-only.
        subscribed=budget_policy.subscription_providers(store,project_id)
        providers={g['provider'] for g in active}|subscribed
        authorized=bool(active) or bool(subscribed)
        grants=[g for g in active if g['remaining_tokens']>0]
        left=max([g['remaining_tokens'] for g in grants],default=0)
        role=req.get('role')
        for key in ('task_id','attempt_id','role'):
            if req.get(key) is not None and not isinstance(req[key],str):
                raise ValueError('Campo inválido: '+key)
        if req.get('task_id') is not None:  # the stored role wins; a different explicit role is refused
            entry=store.catalog().get(req['task_id'],{})
            if entry.get('kind')!='Task' or entry['data']['project_id']!=project_id:
                raise ValueError('Tarefa não pertence a este projeto.')
            stored=roles.role_of(entry['data'])
            if role is not None and role!=stored:
                raise ValueError('role difere do papel gravado na tarefa')
            role=stored
        author=None
        if req.get('attempt_id') is not None:  # revisor: family of the attempt's author, from the engine
            owned(req['attempt_id'])
            attempt=store.get(req['attempt_id'])
            if req.get('task_id') is not None and attempt['task_id']!=req['task_id']:
                raise ValueError('attempt_id não pertence a task_id')
            author=roles.executor_family(attempt)
        elif role=='revisor':
            raise ValueError('revisor exige attempt_id (familia do autor)')
        return router.route(req.get('task_kind'),req.get('requirements') or {},usage=resource_policy.usage(store),
            external_authorized=authorized,budget_left_tokens=left if grants else None,
            role=role,author_family=author,authorized_providers=providers)
    for key in ('attempt_id','task_id','request_id'):
        if key in req and op in ('metrics_record','metrics_summary','budget_call','resource_reserve') and not isinstance(req[key],str):
            raise ValueError('Campo inválido: '+key)
    if op in ('metrics_record','resource_reserve') and not isinstance(req.get('request_id'),str):
        raise ValueError('Campo inválido: request_id')
    if op=='metrics_record':
        if str(req.get('request_id')).startswith('engine:'):
            raise ValueError('request_id com prefixo reservado engine:')
        owned(req.get('attempt_id'))
        attempt=store.get(req['attempt_id'])
        return task_metrics.record(store,attempt['task_id'],req['attempt_id'],latency_ms=req.get('latency_ms'),
            outcome=req.get('outcome'),tokens=req.get('tokens'),model=req.get('model'),
            cost_micro_usd=req.get('cost_micro_usd',0),request_id=project_id+':'+str(req.get('request_id')))
    if op=='metrics_summary':
        mine={e['data']['id'] for e in store.catalog().values() if e['kind']=='Task' and e['data']['project_id']==project_id}
        if req.get('task_id') is not None:
            if req['task_id'] not in mine:
                raise ValueError('Tarefa não pertence a este projeto.')
            return task_metrics.summary(store,req['task_id'])
        return {k:v for k,v in task_metrics.summary(store).items() if k in mine}
    if op=='budget_grant':
        # No clock from the caller: expiry always uses the engine clock.
        return budget_policy.grant_external(store,project_id,req.get('provider'),req.get('max_tokens'),
            req.get('max_cost_micro_usd'),req.get('expires_in_h'),req.get('approver_id'),req.get('token'))
    if op=='budget_status':
        return budget_policy.status(store,project_id)
    if op=='budget_call':
        # Spending needs an Attempt of this project, so a bare caller cannot drain the owner's budget.
        owned(req.get('attempt_id'))
        return budget_policy.authorize_call(store,project_id,req.get('provider'),req.get('tokens'),req.get('request_id'),
            cost_micro_usd=req.get('cost_micro_usd',0))
    if op=='context_save':
        return project_context.save(store,project_id,req.get('notes'),req.get('author'))
    if op=='context_briefing':
        return project_context.briefing(store,project_id)
    if op=='integrate':
        # allow_protected is never accepted from the caller: protected branches stay owner-only.
        return integration.integrate(store,project_id,folder,req.get('task_id'),req.get('target_branch'))
    if op=='package_build':
        return release_package.build_package(store,project_id,folder,req.get('task_id'))
    if op=='package_approve':
        return release_package.approve(store,project_id,req.get('artifact_id'),req.get('approver_id'),
            req.get('token'),req.get('decision'))
    if op=='task_create':
        def items(name,keys):
            value=req.get(name)
            if not (isinstance(value,list) and value and all(isinstance(i,dict) for i in value)):
                raise ValueError('Campo inválido: '+name)
            return [{k:i.get(k) for k in keys} for i in value]
        criteria=items('acceptance_criteria',('id','description','required_evidence_kinds'))
        if any(not (isinstance(c['required_evidence_kinds'],list) and c['required_evidence_kinds']) for c in criteria):
            raise ValueError('Campo inválido: required_evidence_kinds (exija ao menos um tipo por critério)')
        criteria,auto_artifact=artifact_criteria(folder,req.get('acceptance_criteria'),criteria,
                                                 items('requirements',('id','text')))
        budget=req.get('max_attempts',2)
        if type(budget) is not int or not 1<=budget<=5:
            raise ValueError('Campo inválido: max_attempts')
        kind=req.get('kind','implementation')
        role=req.get('role',roles.DEFAULT_ROLE)
        if role not in roles.ROLES:
            raise ValueError('Campo inválido: role')
        request=req.get('request_id')
        if request is not None and not (isinstance(request,str) and 1<=len(request)<=100):
            raise ValueError('Campo inválido: request_id')
        tid=str(uuid.uuid5(uuid.UUID(project_id),'task:'+request)) if request else str(uuid.uuid4())
        deps=task_dependencies(req.get('dependencies'))
        # parametros do dispatch automatico (create --auto-dispatch): validados como no dispatch, sem token
        auto=auto_dispatch.validate_params(req.get('auto_dispatch'),role)
        value=dict(contract_runtime.envelope(project_id,tid),revision=1,kind=kind,
            requirements=items('requirements',('id','text')),acceptance_criteria=criteria,dependencies=deps,
            state='draft',delivery_decision='not_applicable' if kind=='analysis' else 'pending',
            policy_ref='fabrica-engine-v1',retry_budget={'max_attempts':budget,'used_attempts':0},role=role)
        with store.transaction() as conn:
            known=store.catalog(conn).get(tid)
            if known:
                # replay: o criterio 'artifact' derivado depende do repositorio (o arquivo pode ja existir)
                plain=[c for c in value['acceptance_criteria'] if c not in auto_artifact]
                same=(all(known['data'].get(k)==value[k] for k in ('kind','requirements','retry_budget','dependencies'))
                      and known['data'].get('acceptance_criteria') in (value['acceptance_criteria'],plain)
                      and roles.role_of(known['data'])==role)
                if not same:
                    raise ValueError('request_id ja usado por outra tarefa')
                return {'task_id':tid,'revision':known['data']['revision'],'role':role,'replay':True}
            dependency_check(store.catalog(conn),project_id,tid,deps)
            store.insert('Task',value,conn=conn)
            store.transition('Task',tid,'ready',expected_revision=1,conn=conn)
            if auto is not None:
                auto_dispatch.save_params(conn,tid,auto)
            out={'task_id':tid,'revision':store.get(tid,conn=conn)['revision'],'role':role,'dependencies':deps,
                 'auto_dispatch':auto}
            if auto_artifact:
                out['auto_artifact']=auto_artifact
            out['artifacts']=dispatcher.task_artifacts(value)
            return out
    if op=='review_packet':  # somente leitura, so para revisor registrado e autenticado
        owned(req.get('attempt_id'))
        agent_registry.authenticate(store,req.get('agent_id'),req.get('token'),'reviewer')
        return gate_checks.review_packet(store,req['attempt_id'],worktree_of(store.get(req['attempt_id']))[0])
    if op in ('gate_snapshot','gate_check','gate_review'):
        owned(req.get('attempt_id'))
        attempt=store.get(req['attempt_id'])
        criteria=req.get('criterion_ids',[])
        if not (isinstance(criteria,list) and all(isinstance(c,str) for c in criteria)):
            raise ValueError('Campo inválido: criterion_ids')
        path,meta=worktree_of(attempt)
        if op=='gate_review':
            reviewer=agent_registry.authenticate(store,req.get('agent_id'),req.get('token'),'reviewer')
            return gate_checks.record_review(store,attempt['id'],reviewer,req.get('result'),criteria,
                req.get('notes'),kind=req.get('kind','review'),
                reviewer_family=agent_registry.family(store,reviewer))
        if not path.is_dir() or not meta.is_file():
            raise ContractError('worktree missing for attempt; create it with worktree_create')
        if op=='gate_snapshot':
            base=json.loads(meta.read_text(encoding='utf8'))['base_commit']
            return gate_checks.snapshot_worktree(store,attempt['id'],path,base,
                author_id=attempt['executor']['agent'])
        extra=dispatcher.require_paths(req)
        task=store.get(attempt['task_id'])
        scoped=[c for c in dispatcher.artifact_criteria(task) if not criteria or c['id'] in criteria]
        wanted=sorted({p for c in scoped for p in c.get('paths') or ()}|set(extra))
        # --require-path sem criterio 'artifact': a Evidence vai para o criterio de teste da tarefa (os
        # pedidos no check ou, sem eles, todo criterio com 'test'); o gate conta toda Evidence 'artifact'
        # reprovada de um criterio (quality_gate), entao o caminho exigido nao some num check sem a flag.
        owners=[c['id'] for c in scoped] or criteria or [c['id'] for c in task['acceptance_criteria']
                                                         if 'test' in c['required_evidence_kinds']]
        if extra and not owners:
            raise ValueError('--require-path exige um criterio artifact ou de teste na tarefa')
        busy=check_claim(attempt,req.get('profile'),req.get('queue') is True)
        if busy:
            return busy
        try:
            return run_check(store,folder,attempt,req,path,criteria,wanted,owners)
        finally:
            check_release(attempt['id'])
    if op=='gate_evaluate':
        return quality_gate.evaluate(store,project_id,req.get('task_id'))
    if op=='gate_apply':
        return quality_gate.apply(store,project_id,req.get('task_id'))
    if op=='resource_usage':
        # Totals stay global (the GPU is shared); the per-attempt list shows only this project.
        usage=resource_policy.usage(store)
        usage['active']=[r for r in usage['active'] if r.get('project_id')==project_id]
        return usage
    if op in ('resource_reserve','resource_release','resource_charge'):
        owned(req.get('attempt_id'))
        if op=='resource_release':
            return {'released':resource_policy.release(store,req['attempt_id'])}
        if op=='resource_charge':
            return resource_policy.charge_tokens(store,req['attempt_id'],req.get('tokens'))
        return resource_policy.reserve(store,project_id,req['attempt_id'],project_id+':'+req['request_id'],
            model=req.get('model'),tokens=req.get('tokens'))
    if op=='handoff_check':
        before=open_attempt_ids(req.get('task_id'))
        result=handoff_policy.handoff_if_needed(store,project_id,req.get('task_id'),
            chain=req.get('chain'),request_id=req.get('request_id'),input_digest=req.get('input_digest'),
            signal_text=req.get('signal_text'),fallback_context=req.get('fallback_context'))
        if result['action']=='replace':
            release_replaced(req.get('task_id'),before)
        return result
    if op=='attempt_open':
        return attempt_dispatch.open_attempt(store,project_id,req.get('task_id'),
            executor=req.get('executor'),request_id=req.get('request_id'),
            input_digest=req.get('input_digest'),expected_task_revision=req.get('expected_revision'),
            verified_family=executor_family())
    if op=='attempt_report':
        owned(req.get('attempt_id'))
        current=store.get(req['attempt_id'])
        if 'lease_expires_at' not in current:  # first live call takes the monitor lease
            current=attempt_leases.claim(store,req['attempt_id'])
        already=current.get('state')=='reported'
        try:
            started=datetime.fromisoformat(str(current['created_at']).replace('Z','+00:00'))
            latency=max(0,int((datetime.now(timezone.utc)-started).total_seconds()*1000))
        except (KeyError,ValueError):
            latency=0
        model=(current.get('executor') or {}).get('model')
        with store.transaction() as db:  # report and metric commit together or not at all
            result=current if already else attempt_dispatch.report(store,req['attempt_id'],current['fencing_token'],conn=db)
            # reserved 'engine:' prefix: a manual metrics_record cannot occupy this id; replay is idempotent
            metric_id=project_id+':engine:report:'+req['attempt_id']
            task_metrics._ensure(db)
            if not db.execute('SELECT 1 FROM contract_task_metrics WHERE request_id=?',(metric_id,)).fetchone():
                task_metrics.record(store,current['task_id'],req['attempt_id'],latency_ms=latency,
                    outcome='success',tokens=0,model=model if isinstance(model,str) and model.strip() else 'unknown',
                    request_id=metric_id,conn=db)
        return result
    if op=='attempt_confirm':
        owned(req.get('attempt_id'))
        return attempt_dispatch.confirm_dispatch(store,req.get('attempt_id'),
            expected_revision=req.get('expected_revision'),provider_refs=req.get('provider_refs'))
    if op=='attempt_replace':
        before=open_attempt_ids(req.get('task_id'))
        result=attempt_dispatch.replace_executor(store,project_id,req.get('task_id'),
            new_executor=req.get('executor'),request_id=req.get('request_id'),
            reason=req.get('reason'),input_digest=req.get('input_digest'),
            fallback_context=req.get('fallback_context'),verified_family=executor_family())
        release_replaced(req.get('task_id'),before)
        return result
    entry=store.catalog().get(req.get('task_id') if isinstance(req.get('task_id'),str) else '',{})
    if entry.get('kind')!='Task' or entry['data']['project_id']!=project_id:
        raise ValueError('Tarefa não pertence a este projeto.')
    def attempt_base(task):
        """Base do Attempt: HEAD do dono ou, com dependencias entregues, o commit delas (ou a integracao)."""
        deps=dispatcher.dependency_deliveries(store,task)
        if not deps:
            return {'base_commit':None,'ref':None,'dependencies':[]}
        made=worktrees.dependency_base(folder,[d['commit'] for d in deps],label=task['id'][:8])
        return dict(made,dependencies=deps)
    task=entry['data']
    if op=='worktree_base':  # o dispatcher confere antes do open: conflito nao gasta tentativa
        try:
            return attempt_base(task)
        except worktrees.DependencyConflict as exc:
            return {'conflict':True,'paths':exc.paths,'commit':exc.commit,
                    'dependencies':dispatcher.dependency_deliveries(store,task)}
    base=STATE/'orquestragem/worktrees'
    if not isinstance(req.get('number'),int) or isinstance(req.get('number'),bool):
        raise ValueError('Campo inválido: number')
    meta=base/req['task_id']/('a%d.json'%req['number'])
    if meta.exists():  # replay: a base gravada vale, mesmo que o HEAD do dono tenha andado
        known=json.loads(meta.read_text(encoding='utf8'))
        chosen={'base_commit':known['base_commit'],'ref':known.get('base_ref'),
                'dependencies':known.get('dependencies') or []}
    else:
        chosen=attempt_base(task)  # conflito: ContractError com os arquivos, nada e criado
    made=worktrees.create(folder,base,req.get('task_id'),req.get('number'),
                          base_ref=chosen['base_commit'] or 'HEAD')
    if not meta.exists():  # remembers the base so the deliverable diff is reproducible
        meta.write_text(json.dumps({'base_commit':made['base_commit'],'branch':made['branch'],
                                    'base_ref':chosen['ref'],'dependencies':chosen['dependencies']}),encoding='utf8')
    if chosen['dependencies']:
        made=dict(made,base_ref=chosen['ref'],dependencies=chosen['dependencies'])
    return made


def control(req):
    if not isinstance(req,dict) or not isinstance(req.get('project') or ROOT.name,str):
        raise ValueError('Projeto inválido.')
    folder=projects().get(req.get('project') or ROOT.name)
    if not folder:
        raise ValueError('Projeto inválido.')
    op=req.get('action')
    if op=='task_plan':
        project_id=str(uuid.uuid5(uuid.NAMESPACE_URL,str(folder.resolve()).casefold()))
        store=contract_runtime.store(BOOK)
        result=task_scheduler.plan(store,project_id,max_parallel=1)
        listed=set(result['ready'])|set(result['deferred'])|set(result['waiting'])
        tasks={e['data']['id']:e['data'] for e in store.catalog().values()
               if e['kind']=='Task' and e['data']['id'] in listed}
        result['roles']={k:roles.role_of(v) for k,v in tasks.items()}
        # revisao atual de cada tarefa listada: admit --revision usa este numero, sem adivinhar
        result['task_revision']={k:v['revision'] for k,v in tasks.items()}
        # arquivos que cada tarefa precisa entregar (criterios 'artifact'), conferidos pelo check
        result['artifacts']={k:dispatcher.task_artifacts(v) for k,v in tasks.items() if dispatcher.task_artifacts(v)}
        # despacho automatico: parametros gravados no create e o ultimo evento (liberada, despachada...)
        params,evts=auto_dispatch.all_params(store),auto_dispatch.events(store)
        result['auto_dispatch']={k:auto_dispatch.view(store,k,params,evts) for k in tasks if k in params or k in evts}
        return result
    if op=='task_admit':
        project_id=str(uuid.uuid5(uuid.NAMESPACE_URL,str(folder.resolve()).casefold()))
        return task_admission.admit(contract_runtime.store(BOOK),project_id,
            req.get('task_id'),expected_revision=req.get('expected_revision'),
            request_id=req.get('request_id'),max_parallel=1)
    if op in dispatcher.OPS:  # mesmas acoes validadas do motor; o dispatcher nunca revisa
        return dispatcher.control(folder,op,req,engine=lambda o,r: engine(folder,o,r),
                                  store=contract_runtime.store(BOOK),state=STATE)
    if op in ENGINE_OPS:
        return engine(folder,op,req)
    if op=='send':
        return chat(folder,req.get('message'),req.get('fresh') is True)
    if op=='poll':
        task=req.get('task')
        with LOCK:
            reply=LOCAL.get((str(folder),task),'') if isinstance(task,str) else ''
        return dict(history=history(folder),reply=reply)
    if op=='reconcile':
        return reconcile(folder,req.get('attempt_id'))
    if op=='mode':
        if req.get('mode') not in ('manager','both','demand') or not metricas.set_mode(req['mode']):
            raise ValueError('Configuração do monitor indisponível.')
        return {'ok':True}
    if op in ('load','unload'):
        return model_action(req.get('model'),op=='load')
    if op=='diff':
        return review(folder,req.get('file'),req.get('digest'))
    if op=='project':
        return dict(files=list(changes(folder)),branch=git(folder,'branch','--show-current').strip(),
                    history=history(folder),commits=git(folder,'log','-8','--format=%h %cs').splitlines())
    if op=='workers':
        return dict(workers=workers(folder))
    raise ValueError('Operação indisponível.')


# Remote agent API (painel_local with ORQUESTRAGEM_PEER_CHECK=1, caller that is not the owner).
# Default deny: an operation outside AGENT_OPS is refused; OWNER_ONLY is refused even if listed by mistake.
AGENT_OPS={
    'gestor':frozenset({'task_create','task_plan','task_admit','route','dispatch','dispatch_once',
                        'dispatch_pending','dispatch_status','gpu_release','gate_evaluate','gate_apply',
                        'context_save','context_briefing','handoff_check','incident_report','incident_list',
                        'rule_propose','attempt_open','attempt_replace','worktree_create','worktree_base',
                        'capacity_check','metrics_summary','budget_status','resource_usage'}),
    'executor':frozenset({'attempt_confirm','attempt_report','gate_snapshot','gate_check','metrics_record',
                          'resource_reserve','resource_release','resource_charge','resource_usage',
                          'attempt_deliver'}),  # C5: entrega por bundle do proprio Attempt
    'reviewer':frozenset({'gate_review','review_packet'}),
    'checker':frozenset({'check_claim','check_result'}),  # C6: fila do check remoto (dashboard/check_queue.py)
}
# Only the remote agent API serves these, with the authenticated checker; control() never exposes them.
CHECKER_OPS=frozenset({'check_claim','check_result'})
# Executor operations bound to one Attempt: only the agent named as its executor may call them.
EXECUTOR_ATTEMPT_OPS=frozenset(AGENT_OPS['executor']-{'resource_usage'})
OWNER_ONLY=frozenset({'send','poll','mode','load','unload','diff','project','workers','reconcile','overview',
                      'budget_grant','budget_call','rule_approve','rule_export','rule_regression',
                      'package_build','package_approve','integrate','rollback'})
REMOTE_ROLES=('gestor','executor','reviewer','checker')  # approver is never accepted remotely
# Identity fields come from the authenticated headers only, never from the body.
AGENT_STRIPPED=('token','agent_id','author','approver_id')


class AgentRefused(PermissionError):
    """Refusal of the remote agent API; the panel answers 403 with this fixed text."""


def agent_control(req,agent_id,token):
    if not isinstance(req,dict):
        raise ValueError('Dados inválidos.')
    op=req.get('action')
    if not isinstance(op,str) or op in OWNER_ONLY or 'approver_id' in req:
        raise AgentRefused('Operação exclusiva do dono.')
    store=contract_runtime.store(BOOK)
    try:
        agent,held=agent_registry.authenticate_any(store,agent_id,token,REMOTE_ROLES)
    except ContractError:
        raise AgentRefused('Credencial de agente inválida.') from None
    if not any(op in AGENT_OPS[role] for role in held):
        raise AgentRefused('Operação não permitida para o papel do agente.')
    req={k:v for k,v in req.items() if k not in AGENT_STRIPPED}
    if op in CHECKER_OPS:
        if op=='check_claim':
            return {'job':check_queue.claim(store,agent)}
        return check_queue.result(store,agent,req.get('job_id'),req.get('claim_token'),req.get('exit_code'),
                                  req.get('output'),req.get('duration_ms'),req.get('marker'))
    if op in EXECUTOR_ATTEMPT_OPS:
        ident=req.get('attempt_id')
        entry=store.catalog().get(ident if isinstance(ident,str) else '',{})
        if (entry.get('kind')!='Attempt'
                or actor_key(str((entry['data'].get('executor') or {}).get('agent') or ''))!=agent):
            raise AgentRefused('Tentativa de outro executor.')
    if op in ('gate_review','review_packet'):
        req.update(agent_id=agent,token=token)
    if op=='context_save':
        req['author']=agent
    return control(req)


def overview():
    try:
        installed=inventory()
    except Exception:
        installed=[]
    
    # Adiciona status de handoff automatico
    handoff = handoff_status()
    
    return dict(metrics=metricas.collect(),usage=usage(),projects=list(projects()),installed=installed,handoff=handoff)


IMAGE_LOCK=threading.Lock()


def vision(payload):
    if not IMAGE_LOCK.acquire(blocking=False):
        raise ValueError("Outra imagem em análise.")
    try:
        result=subprocess.run([os.sys.executable,"-I","-B",str(ROOT/"scripts/ollama_direto.py"),
                               "--image","-"],input=payload,capture_output=True,timeout=175,
                               creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        info=json.loads(result.stdout)
        if not info.get("ok"):
            raise ValueError("Imagem recusada ou Gemma indisponível. Tente PNG ou JPG sem dados sensíveis.")
        receipt=info['receipt']
        if re.fullmatch('[a-f0-9]{32}',receipt['id']) and (STATE/'gestor.sqlite').is_file():
            now=int(time.time())
            try:
                with closing(sqlite3.connect(STATE/'gestor.sqlite',timeout=1)) as cx,cx:
                    cx.execute("INSERT OR IGNORE INTO runs(id,created,updated,status,category,route,model,workers,elapsed_ms,input_tokens,output_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                               (receipt['id'],now,now,'ok','visual','local',receipt['model'],1,
                                receipt.get('elapsed_ms'),receipt.get('prompt_eval_count'),receipt.get('eval_count')))
            except sqlite3.Error:
                pass
        return {"response":clean(info["response"])[:4000],"receipt":receipt["id"]}
    finally:
        IMAGE_LOCK.release()

