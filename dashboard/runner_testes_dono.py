"""Runner de testes do DONO: conta os testes pelo TestResult, nunca pelo texto da saida.

O motor (gate_checks) executa ESTE arquivo, que mora no checkout do motor e nao no worktree da
tentativa, com cwd = worktree alvo:

    python -I -B runner_testes_dono.py [--start D] [--pattern P] [--top T] [--name N ...] [--jobs J [--deadline S]]

O nonce aleatorio da rodada e o caminho do arquivo de resultado (num diretorio temporario fora do
worktree) chegam pelas variaveis ORQ_DONO_NONCE e ORQ_DONO_OUT, que sao removidas do ambiente ANTES de
importar qualquer modulo de teste. So no fim, depois do resultado pronto, o runner grava o JSON
{nonce, ran, failures, errors, skipped, expected_failures, unexpected_successes} com O_EXCL e sai
com os._exit, para que nenhum handler de atexit registrado por um teste rode depois da gravacao.

O que isso fecha: um modulo que escreve "Ran 3 tests ... OK" e chama os._exit(0) na importacao nao
deixa marcador (o motor reprova); sys.exit na importacao ou num teste vira erro do unittest; um
SystemExit em setUpClass escapa do run() e tambem nao deixa marcador.

--jobs J > 1 (so no modo discover): este processo descobre os testes, parte-os em lotes por classe
(classe grande vira varios lotes) e roda cada lote num processo filho que e ESTE mesmo runner com
--name, com nonce e arquivo de resultado novos por filho, num diretorio temporario proprio fora do
worktree. Cada filho tem exatamente as garantias acima; o pai soma as contagens e reprova se algum
filho nao deixar marcador valido (cada lote sem marcador conta como erro).
Repeticao (so no modo --jobs): um lote que termina com falha/erro, ou sem marcador valido, roda de novo
UMA vez, sozinho, depois dos demais, com nonce e arquivo novos. Se passar, vale a repeticao e o resumo
registra "intermitente: <ids> (passou na repeticao)"; se falhar de novo, a falha conta. O modo serial
(sem --jobs) nunca repete. Lote morto pelo --deadline nao repete.
Resumo: no fim (dentro da cauda que o motor guarda) o runner imprime os ids dos testes que falharam ou
erraram e as primeiras linhas de cada traceback, com limite de tamanho.
Testes que dependem de rodar no mesmo processo que outra classe nao devem usar --jobs. Com --deadline S
o pai mata o filho que passar de S segundos desde o inicio (o lote conta como erro) e nao abre outros:
assim o timeout do motor, que so mata o pai, nao deixa filhos rodando no worktree.

Limite honesto: o codigo de teste roda NESTE processo. Em tese ele ainda pode ler o nonce e o caminho
da memoria do runner (frames, gc) e forjar o arquivo, ou trocar metodos do unittest. Por isso a
revisao independente continua obrigatoria: o revisor procura os._exit, sys.exit, atexit e mexidas no
unittest nos modulos de teste da entrega.
"""
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

NONCE_ENV, OUT_ENV = 'ORQ_DONO_NONCE', 'ORQ_DONO_OUT'
_OPTS = {'--start': 'start', '--pattern': 'pattern', '--top': 'top', '--name': 'names', '--jobs': 'jobs',
         '--deadline': 'deadline'}
KEYS = ('ran', 'failures', 'errors', 'skipped', 'expected_failures', 'unexpected_successes')
MAX_JOBS = 32
CHUNK = 8  # testes por lote: classe maior vira varios lotes (setUpClass roda em cada um)
MARKER_BYTES = 1 << 16  # o marcador leva a lista (limitada) de problemas, alem das contagens
MAX_PROBLEMS = 20  # testes com falha/erro descritos no marcador e no resumo
TRACE_LINES = 6  # linhas de cada traceback no resumo (as primeiras e a ultima, que traz a excecao)
LINE_CHARS = 200
SUMMARY_CHARS = 3000  # o resumo cabe com folga na cauda de ~6 KiB que o motor guarda


def _args(argv):
    spec = {'start': '.', 'pattern': 'test*.py', 'top': None, 'names': [], 'jobs': 1, 'deadline': None}
    if len(argv) % 2:
        raise SystemExit('argumentos em pares: --opcao valor')
    for key, value in zip(argv[::2], argv[1::2]):
        if key not in _OPTS:
            raise SystemExit('opcao desconhecida: %s' % key)
        if _OPTS[key] == 'names':
            spec['names'].append(value)
        elif _OPTS[key] == 'jobs':
            if not value.isdigit() or not 1 <= int(value) <= MAX_JOBS:
                raise SystemExit('--jobs deve ser inteiro de 1 a %d' % MAX_JOBS)
            spec['jobs'] = int(value)
        elif _OPTS[key] == 'deadline':
            if not value.isdigit() or not 1 <= int(value) <= 86400:
                raise SystemExit('--deadline deve ser inteiro de 1 a 86400 segundos')
            spec['deadline'] = int(value)
        else:
            spec[_OPTS[key]] = value
    return spec


def _names(names):
    try:
        from unittest.main import _convert_name  # tests/test_x.py -> tests.test_x, como o unittest faz
    except ImportError:  # pragma: no cover
        return names
    return [_convert_name(n) for n in names]


def _finish(code):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)  # sem atexit e sem finalizadores do codigo de teste depois do marcador


def _utf8_streams():
    """-I ignora PYTHONIOENCODING: no Windows o pipe sairia em cp1252 (e um print com '✓' quebraria o
    teste). O motor decodifica a saida como UTF-8; aqui ela passa a sair assim."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
        except (AttributeError, ValueError):
            pass


def _flat(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flat(item)
        else:
            yield item


def batches(suite, size=CHUNK):
    """Lotes de ids 'modulo.Classe.metodo' na ordem da descoberta, ou None se algum item nao for um
    TestCase nomeavel (falha de importacao, suite customizada): ai o pai roda tudo sozinho."""
    groups = {}
    for test in _flat(suite):
        cls = type(test)
        if not isinstance(test, unittest.TestCase) or cls.__module__.startswith('unittest') \
                or getattr(test, '_testMethodName', None) is None:
            return None
        ident = '%s.%s.%s' % (cls.__module__, cls.__qualname__, test._testMethodName)
        if test.id() != ident or '<' in cls.__qualname__:
            return None
        groups.setdefault((cls.__module__, cls.__qualname__), []).append(ident)
    out = []
    for ids in groups.values():
        out.extend(ids[i:i + size] for i in range(0, len(ids), size))
    out.sort(key=len, reverse=True)  # lotes cheios primeiro: o fim da fila fica com os curtos
    return out


def _cut(text, size=LINE_CHARS):
    text = str(text).replace('\r', '')
    return text if len(text) <= size else text[:size - 3] + '...'


def _trace(text):
    """Primeiras linhas do traceback e a ultima (a excecao), cada uma cortada."""
    lines = [line for line in str(text).splitlines() if line.strip()]
    if len(lines) > TRACE_LINES:
        lines = lines[:TRACE_LINES - 2] + ['...', lines[-1]]
    return [_cut(line) for line in lines]


def problems(result):
    """[{'id','kind','lines'}] dos testes que falharam, erraram ou passaram sem dever (limitado)."""
    items = [('ERROR', t, tb) for t, tb in result.errors] + [('FAIL', t, tb) for t, tb in result.failures]
    items += [('UNEXPECTED_SUCCESS', t, '') for t in result.unexpectedSuccesses]
    return [{'id': _cut(t.id(), 300), 'kind': kind, 'lines': _trace(tb)} for kind, t, tb in items[:MAX_PROBLEMS]]


def _clean_problems(value):
    """A lista do marcador do filho, validada e cortada (o filho roda o codigo testado)."""
    out = []
    for item in value if type(value) is list else ():
        if type(item) is dict and type(item.get('id')) is str and type(item.get('kind')) is str \
                and type(item.get('lines')) is list:
            out.append({'id': _cut(item['id'], 300), 'kind': _cut(item['kind'], 20),
                        'lines': [_cut(x) for x in item['lines'][:TRACE_LINES] if type(x) is str]})
    return out[:MAX_PROBLEMS]


def _read(path, nonce):
    """(contagens, problemas) do marcador do filho, ou None se faltar, nao bater o nonce ou vier torto."""
    try:
        with open(path, 'rb') as f:
            data = json.loads(f.read(MARKER_BYTES).decode('utf-8'))
    except (OSError, ValueError):
        return None
    if type(data) is not dict or type(data.get('nonce')) is not str or not hmac.compare_digest(data['nonce'], nonce):
        return None
    if not all(type(data.get(k)) is int and data[k] >= 0 for k in KEYS):
        return None
    return {k: data[k] for k in KEYS}, _clean_problems(data.get('problems'))


def _clean(counts):
    return not counts['failures'] and not counts['errors'] and not counts['unexpected_successes']


def summary(found, flaky=()):
    """Resumo final (vazio se nada falhou nem foi repetido), com no maximo ~SUMMARY_CHARS."""
    flaky = list(flaky)
    flaky_line = ''
    if flaky:
        more = len(flaky) - MAX_PROBLEMS
        ids = ', '.join(flaky[:MAX_PROBLEMS]) + (' e mais %d' % more if more > 0 else '')
        flaky_line = _cut('runner do dono: intermitente: %s (passou na repeticao)' % ids, 1200)
    if not found:
        return flaky_line
    head = 'runner do dono: resumo, %d teste(s) com falha/erro:' % len(found)
    body, room = [], SUMMARY_CHARS - len(head) - len(flaky_line) - 80
    for at, item in enumerate(found):
        block = ['  %s %s' % (item['kind'], item['id'])] + ['      ' + line for line in item['lines']]
        size = sum(len(line) + 1 for line in block)
        if size > room:
            body.append('  ... (%d outro(s) omitido(s))' % (len(found) - at))
            break
        body += block
        room -= size
    return '\n'.join([head] + body + ([flaky_line] if flaky_line else []))


def _say(text):
    if text:
        print(text, file=sys.stderr)
        sys.stderr.flush()


def run_parallel(groups, jobs, top, scratch, deadline=None):
    """Roda os lotes em ate `jobs` filhos; lote com falha/erro ou sem marcador repete UMA vez, sozinho,
    depois dos demais. Devolve (contagens somadas, lotes sem marcador valido, problemas, intermitentes)."""
    total = dict.fromkeys(KEYS, 0)
    bad, found, flaky, again = [], [], [], []
    lock, queue = threading.Lock(), list(enumerate(groups))
    env = {k: v for k, v in os.environ.items() if k not in (NONCE_ENV, OUT_ENV)}
    me = os.path.abspath(__file__)
    end = None if deadline is None else time.monotonic() + deadline

    def run(index, ids, tag):
        """(contagens, problemas); None se o lote nao deixou marcador valido; 'deadline' se morreu."""
        out = os.path.join(scratch, '%s%d-%s.json' % (tag, index, secrets.token_hex(8)))
        nonce = secrets.token_hex(32)
        argv = [sys.executable, '-I', '-B', me, '--top', top]
        for ident in ids:
            argv += ['--name', ident]
        left = None if end is None else end - time.monotonic()
        killed = False
        try:
            if left is not None and left <= 0:
                raise subprocess.TimeoutExpired(argv, 0)
            done = subprocess.run(argv, env=env | {NONCE_ENV: nonce, OUT_ENV: out}, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=left)
            text, code = done.stdout, done.returncode
        except subprocess.TimeoutExpired as exc:  # subprocess.run ja matou o filho
            text, code, killed = (exc.stdout or b'') + b'\nrunner do dono: lote passou do --deadline\n', -1, True
        got = None if killed else _read(out, nonce)
        with lock:
            sys.stderr.write(text.decode('utf-8', 'replace'))
            sys.stderr.flush()
            if killed:
                del queue[:]  # sem tempo: nenhum lote novo
        if killed:
            return 'deadline'
        return got if got is not None and code in (0, 1) else None

    def work():
        while True:
            with lock:
                if not queue:
                    return
                index, ids = queue.pop(0)
            got = run(index, ids, 'w')
            with lock:
                if got == 'deadline':
                    bad.append(ids[0])
                elif got is None or not _clean(got[0]):
                    again.append((index, ids, got))
                else:
                    for key in KEYS:
                        total[key] += got[0][key]

    threads = [threading.Thread(target=work, daemon=True) for _ in range(min(jobs, len(groups)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for index, ids, first in sorted(again, key=lambda item: item[0]):  # em serie: cada lote roda sozinho
        if end is not None and end - time.monotonic() <= 0:
            second = 'deadline'  # sem tempo para repetir: vale a primeira rodada
        else:
            _say('runner do dono: repetindo sozinho o lote de %s (%d teste(s))' % (ids[0], len(ids)))
            second = run(index, ids, 'r')
        if second not in (None, 'deadline') and _clean(second[0]):
            for key in KEYS:
                total[key] += second[0][key]
            names = [item['id'] for item in first[1]] if first else []
            flaky.extend(names or ['%s (lote sem marcador)' % ids[0]])
            continue
        final = first if second == 'deadline' else second
        if final is None:
            bad.append(ids[0])
            continue
        for key in KEYS:
            total[key] += final[0][key]
        found.extend(final[1])
    return total, bad, found[:MAX_PROBLEMS], flaky


def _write(out, data):
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f)
    except OSError as exc:  # arquivo ja existia (alguem chegou antes) ou destino invalido
        print('runner do dono: marcador nao gravado (%s)' % exc.__class__.__name__, file=sys.stderr)
        _finish(1)


def main(argv):
    _utf8_streams()
    nonce, out = os.environ.pop(NONCE_ENV, ''), os.environ.pop(OUT_ENV, '')
    if not nonce or not out:
        print('runner do dono: nonce ou arquivo de resultado ausente', file=sys.stderr)
        _finish(2)
    spec = _args(argv)
    loader = unittest.TestLoader()
    try:
        if spec['names']:
            if spec['top']:  # filho do modo --jobs: o mesmo sys.path que o discover do pai montou
                sys.path.insert(0, os.path.abspath(spec['top']))
            suite = loader.loadTestsFromNames(_names(spec['names']))
            groups = None
        else:
            suite = loader.discover(spec['start'], pattern=spec['pattern'], top_level_dir=spec['top'])
            groups = batches(suite) if spec['jobs'] > 1 else None
        if groups:
            top = os.path.abspath(spec['top'] or spec['start'])
            scratch = tempfile.mkdtemp(prefix='orq-dono-jobs-')
            try:
                total, bad, found, flaky = run_parallel(groups, spec['jobs'], top, scratch, spec['deadline'])
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
            if bad:
                print('runner do dono: %d lote(s) sem marcador valido, primeiro: %s' % (len(bad), bad[0]),
                      file=sys.stderr)
                total['errors'] += len(bad)
            _say(summary(found, flaky))
            print('runner do dono: %d lotes em %d processos; ran=%d failures=%d errors=%d skipped=%d'
                  % (len(groups), spec['jobs'], total['ran'], total['failures'], total['errors'], total['skipped']),
                  file=sys.stderr)
            _write(out, dict(total, nonce=nonce, intermittent=len(flaky), problems=found))
            _finish(0 if _clean(total) else 1)
        result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(suite)
    except BaseException as exc:  # SystemExit/KeyboardInterrupt fora de um teste: sem marcador
        print('runner do dono: execucao interrompida (%s)' % exc.__class__.__name__, file=sys.stderr)
        _finish(1)
    data = {'nonce': nonce, 'ran': result.testsRun, 'failures': len(result.failures),
            'errors': len(result.errors), 'skipped': len(result.skipped),
            'expected_failures': len(result.expectedFailures),
            'unexpected_successes': len(result.unexpectedSuccesses), 'problems': problems(result)}
    _say(summary(data['problems']))
    _write(out, data)
    _finish(0 if result.wasSuccessful() else 1)


if __name__ == '__main__':
    main(sys.argv[1:])
