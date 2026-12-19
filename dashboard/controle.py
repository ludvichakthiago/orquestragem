"""Local dashboard capabilities. Only registered folders, local models and Hermes."""
from contextlib import closing, contextmanager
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

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "hermes/state"
ORCA = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca") or str(STATE.parents[1] / "Programs/orca/resources/bin/orca.exe")
GIT = shutil.which("git")
MODELS = {"qwen3.5:9b-hermes-fast", "gemma4:12b-worker-local", "qwen3.5:4b-worker-local"}
SECRET = re.compile(r"(?i)(?:github_pat_|gh[pousr]_|sk-|AKIA|xox[baprs]-)[\w-]{12,}|-----BEGIN [^-]*PRIVATE KEY|://[^/\s]+@|(?:password|passwd|senha|api_key|api-key|authorization|access_token|client_secret|token|secret)\s*['\"]?\s*[:=]\s*['\"]?\S{5,}|bearer\s+\S{6,}|[A-Za-z0-9_+/=-]{64,}")
LOCK = threading.RLock()
LOCAL = {}
PENDING = set()

BOOK = STATE / "painel-tarefas.sqlite"
PEM = re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)", re.I | re.S)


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
    with closing(sqlite3.connect(BOOK, timeout=4)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE IF NOT EXISTS log(
            id TEXT PRIMARY KEY, project TEXT, started INTEGER, finished INTEGER,
            status TEXT, files TEXT, reason TEXT)""")
        conn.execute("CREATE TABLE IF NOT EXISTS reviews(project TEXT PRIMARY KEY, digest TEXT, at INTEGER)")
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


def finish(task,folder,before,status,reason):
    try:
        after=changes(folder)
        files=[f for f in set(before)|set(after) if before.get(f)!=after.get(f)]
    except Exception:
        files=[]
    if status=='done' and 'dashboard.html' in files:
        try:
            reason=auto_review(folder,files)
        except Exception:
            reason='Revisão visual não concluída. Verifique a ponte.'
    with db() as conn:
        conn.execute("UPDATE log SET finished=?,status=?,files=?,reason=? WHERE id=?",
                     (int(time.time()),status,json.dumps(sorted(files)),reason,task))


def monitor(task,folder,message,fresh):
    before={}
    status,reason='failed','Não foi possível iniciar o Hermes no Orca. Confira o projeto cadastrado.'
    try:
        before=changes(folder)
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
        for _ in range(300):
            time.sleep(3)
            a=orca(folder,'agent','read',sid,'--limit','100')
            entries=a.get('entries',[])
            last=next((i for i,e in reversed(list(enumerate(entries))) if e.get('role')=='user'),None)
            # On a cold ACP start Orca exposes the opening message before any turn state.
            if not a.get('state') or a.get('state') in ('working','queued','starting'):
                continue
            if last is None or entries[last].get('text','').strip().splitlines()!=message.strip().splitlines():
                continue
            reply='\n'.join(e.get('text','') for e in entries[last+1:] if e.get('role')=='assistant')
            if reply and a.get('state')=='done' and not any(e.get('kind')=='status' and e.get('tone')=='error' for e in entries[last+1:]):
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
            conn.execute("INSERT INTO log VALUES(?,?,?,NULL,'running','[]','')",(task,folder.name,int(time.time())))
        PENDING.add(str(folder))
    try:
        threading.Thread(target=monitor,args=(task,folder,message.strip(),fresh),daemon=True).start()
    except Exception as exc:
        with LOCK:
            PENDING.discard(str(folder))
        with db() as conn:
            conn.execute("UPDATE log SET status='failed',finished=?,reason=? WHERE id=?",
                         (int(time.time()),"O monitor não iniciou.",task))
        raise ValueError("Não foi possível iniciar o monitor local.") from exc
    return {'task':task}


def history(folder):
    with db() as conn:
        rows=conn.execute("SELECT * FROM log WHERE project=? ORDER BY started DESC LIMIT 30",(folder.name,)).fetchall()
    out=[]
    for row in rows:
        item=dict(row)
        item['files']=json.loads(row['files'])
        if item['status']=='running' and str(folder) not in PENDING:
            item.update(status='unknown',reason='Monitoramento interrompido. Confira o Orca.')
        out.append(item)
    return out


def control(req):
    if not isinstance(req,dict) or not isinstance(req.get('project') or ROOT.name,str):
        raise ValueError('Projeto inválido.')
    folder=projects().get(req.get('project') or ROOT.name)
    if not folder:
        raise ValueError('Projeto inválido.')
    op=req.get('action')
    if op=='send':
        return chat(folder,req.get('message'),req.get('fresh') is True)
    if op=='poll':
        task=req.get('task')
        with LOCK:
            reply=LOCAL.get((str(folder),task),'') if isinstance(task,str) else ''
        return dict(history=history(folder),reply=reply)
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


def overview():
    try:
        installed=inventory()
    except Exception:
        installed=[]
    return dict(metrics=metricas.collect(),usage=usage(),projects=list(projects()),installed=installed)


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
