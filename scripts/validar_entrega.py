"""Run explicitly from a trusted checkout. --check reads evidence only."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path.cwd().resolve()
HERE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "hermes/state/validacoes"
BOOK = STATE / (hashlib.sha256(str(ROOT).encode()).hexdigest()+".json")

def digest():
    h = hashlib.sha256()
    files = [ROOT/'dashboard.html', HERE/'validar_painel.cjs', Path(__file__)]
    for folder in ('dashboard', 'tests', 'scripts'):
        files.extend(sorted(p for p in (ROOT/folder).glob('*') if p.suffix in ('.py','.cjs','.js','.ps1')))
    for index,p in enumerate(files):
        if p.is_symlink() or not p.is_file():
            raise ValueError('arquivo ausente ou link')
        label = 'validator/'+p.name if index in (1,2) else str(p)
        h.update(label.encode()+b'\0'+hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()

def valid(required=(), filtro=False):
    try:
        r = json.loads(BOOK.read_text())
        return (r['ok'] and 0 <= time.time()-r['at'] < 900 and r['digest']==digest()
                and (not filtro or r['filtro']) and set(required)<=set(r['isolated']))
    except (OSError,KeyError,ValueError,TypeError):
        return False

def check_assertions(path):
    tree = ast.parse(path.read_bytes(), filename=path.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert) and isinstance(node.test,ast.Constant):
            raise ValueError(f'{path.name}:{node.lineno} assert constante')
        if not isinstance(node,ast.Call) or not isinstance(node.func,ast.Attribute):
            continue
        n = {'assertTrue':1,'assertFalse':1,'assertIsNone':1,'assertIsNotNone':1,
             'assertEqual':2,'assertNotEqual':2,'assertIs':2,'assertIsNot':2}.get(node.func.attr)
        if n and len(node.args)>=n and all(isinstance(a,ast.Constant) for a in node.args[:n]):
            raise ValueError(f'{path.name}:{node.lineno} teste constante, exercite o codigo real')

def verify_filter_tests():
    """The new tests must notice a real regression in filtering."""
    import unittest
    from unittest.mock import patch
    sys.path.insert(0, str(ROOT/'dashboard'))
    import controle
    suite = unittest.defaultTestLoader.discover('tests',pattern='test_filtro.py')
    original = controle.history
    def broken(*args, **kwargs):
        rows = original(*args, **kwargs)
        return [row for row in rows if row.get('status') != 'done']
    with patch.object(controle,'history',broken):
        result = unittest.TestResult()
        suite.run(result)
    if result.errors or not result.failures:
        raise AssertionError('test_filtro.py deve detectar perda de registros done. Use dados simulados e confira IDs.')
    print('regressao detectada')

def filter_contract():
    from unittest.mock import patch
    sys.path.insert(0, str(ROOT/'dashboard'))
    import controle as panel
    with tempfile.TemporaryDirectory() as tmp, patch.multiple(
        panel, STATE=Path(tmp), BOOK=Path(tmp)/'test.db', PENDING=set(),
        LOCAL={(str(ROOT),'xyz'):'ok'}
    ):
        with panel.db() as db:
            for i in range(33):
                state = 'running' if i==31 else 'failed' if i%2 else 'done'
                db.execute("INSERT INTO log VALUES(?,?,?,NULL,?,'[]','')",
                           (str(i), ROOT.name if i!=32 else 'other', i, state))
        def poll(**kw):
            return panel.control(dict(action='poll',task='xyz',**kw))
        base=poll()['history']
        assert [row['id'] for row in base]==list(map(str,range(31,1,-1))), 'scope/order'
        for key,n in dict(all=30, failed=14, done=15, running=0, unknown=1).items():
            result=poll(status=key)
            assert result['reply']=='ok', 'reply'
            assert len(result['history'])==n, key
            assert result['history']==[i for i in base if key=='all' or i['status']==key], key
        panel.PENDING.add(str(ROOT))
        assert len(poll(status='running')['history'])==1, 'running'
        for v in ['fake',[],False,None,'']:
            try:
                poll(status=v)
            except ValueError:
                continue
            raise AssertionError('invalid status accepted')
    print('poll OK')

def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser()
    parser.add_argument('--filtro',action='store_true')
    parser.add_argument('--check',action='store_true')
    parser.add_argument('--contract',action='store_true')
    parser.add_argument('--mutation',action='store_true')
    args = parser.parse_args()
    if args.check:
        return valid(filtro=args.filtro)
    if args.contract:
        filter_contract()
        return True
    if args.mutation:
        verify_filter_tests()
        return True
    before = digest()
    tests = sorted(p.name for p in (ROOT/'tests').glob('test_*.py'))
    if args.filtro and 'test_filtro.py' not in tests:
        print('FALHA tests/test_filtro.py ausente')
        return False
    failed = []
    def run(label, cmd, unit=False):
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env = dict(os.environ, PYTHONUTF8='1')
                if cmd[0] == sys.executable:
                    env.update(LOCALAPPDATA=tmp,TMP=tmp,TEMP=tmp)
                r = subprocess.run(cmd, capture_output=True, timeout=75, env=env)
            raw = r.stdout+r.stderr
            try:
                out = raw.decode('utf8')
            except UnicodeDecodeError:
                out = raw.decode('cp1252','replace')
            count = re.search(r'Ran ([1-9]\d*) tests? in ',out)
            if r.returncode or (unit and (not count or 'skipped=' in out)):
                failed.append(label)
                print('FALHA',label,out[-650:])
            elif not unit or label=='suite':
                print(label,count.group(1) if unit else out.strip())
        except (OSError,subprocess.TimeoutExpired):
            failed.append(label)
            print('FALHA',label,'tempo ou executavel')
    unit = [sys.executable,'-I','-B','-m','unittest','discover','-s','tests']
    for name in tests:
        try:
            check_assertions(ROOT/'tests'/name)
        except (SyntaxError,ValueError) as exc:
            print('FALHA',str(exc))
            failed.append(name)
        run(name,unit+['-p',name],True)
    run('suite',unit,True)
    if args.filtro:
        run('poll',[sys.executable,'-I','-B',str(Path(__file__).resolve()),'--contract'])
        if 'test_filtro.py' not in failed:
            run('regressao',[sys.executable,'-I','-B',str(Path(__file__).resolve()),'--mutation'])
    run('Edge',['node',str(HERE/'validar_painel.cjs')]+(['--filtro'] if args.filtro else []))
    if not tests or digest()!=before:
        failed.append('sem testes ou arquivos alterados durante a verificacao')
    result = dict(ok=not failed,isolated=tests,digest=before,at=time.time(),filtro=args.filtro,id=uuid.uuid4().hex)
    STATE.mkdir(parents=True,exist_ok=True)
    tmp=BOOK.with_suffix('.'+result['id']+'.tmp')
    tmp.write_text(json.dumps(result))
    tmp.replace(BOOK)
    print('REPROVADO '+str(failed) if failed else 'APROVADO '+result['id'])
    return not failed

if __name__=='__main__':
    sys.exit(0 if main() else 1)
