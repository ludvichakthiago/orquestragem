"""Runner de testes do DONO: conta os testes pelo TestResult, nunca pelo texto da saida.

O motor (gate_checks) executa ESTE arquivo, que mora no checkout do motor e nao no worktree da
tentativa, com cwd = worktree alvo:

    python -I -B runner_testes_dono.py [--start D] [--pattern P] [--top T] [--name N ...]

O nonce aleatorio da rodada e o caminho do arquivo de resultado (num diretorio temporario fora do
worktree) chegam pelas variaveis ORQ_DONO_NONCE e ORQ_DONO_OUT, que sao removidas do ambiente ANTES de
importar qualquer modulo de teste. So no fim, depois do resultado pronto, o runner grava o JSON
{nonce, ran, failures, errors, skipped, expected_failures, unexpected_successes} com O_EXCL e sai
com os._exit, para que nenhum handler de atexit registrado por um teste rode depois da gravacao.

O que isso fecha: um modulo que escreve "Ran 3 tests ... OK" e chama os._exit(0) na importacao nao
deixa marcador (o motor reprova); sys.exit na importacao ou num teste vira erro do unittest; um
SystemExit em setUpClass escapa do run() e tambem nao deixa marcador.

Limite honesto: o codigo de teste roda NESTE processo. Em tese ele ainda pode ler o nonce e o caminho
da memoria do runner (frames, gc) e forjar o arquivo, ou trocar metodos do unittest. Por isso a
revisao independente continua obrigatoria: o revisor procura os._exit, sys.exit, atexit e mexidas no
unittest nos modulos de teste da entrega.
"""
import json
import os
import sys
import unittest

NONCE_ENV, OUT_ENV = 'ORQ_DONO_NONCE', 'ORQ_DONO_OUT'
_OPTS = {'--start': 'start', '--pattern': 'pattern', '--top': 'top', '--name': 'names'}


def _args(argv):
    spec = {'start': '.', 'pattern': 'test*.py', 'top': None, 'names': []}
    if len(argv) % 2:
        raise SystemExit('argumentos em pares: --opcao valor')
    for key, value in zip(argv[::2], argv[1::2]):
        if key not in _OPTS:
            raise SystemExit('opcao desconhecida: %s' % key)
        if _OPTS[key] == 'names':
            spec['names'].append(value)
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


def main(argv):
    nonce, out = os.environ.pop(NONCE_ENV, ''), os.environ.pop(OUT_ENV, '')
    if not nonce or not out:
        print('runner do dono: nonce ou arquivo de resultado ausente', file=sys.stderr)
        _finish(2)
    spec = _args(argv)
    loader = unittest.TestLoader()
    try:
        if spec['names']:
            suite = loader.loadTestsFromNames(_names(spec['names']))
        else:
            suite = loader.discover(spec['start'], pattern=spec['pattern'], top_level_dir=spec['top'])
        result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(suite)
    except BaseException as exc:  # SystemExit/KeyboardInterrupt fora de um teste: sem marcador
        print('runner do dono: execucao interrompida (%s)' % exc.__class__.__name__, file=sys.stderr)
        _finish(1)
    data = {'nonce': nonce, 'ran': result.testsRun, 'failures': len(result.failures),
            'errors': len(result.errors), 'skipped': len(result.skipped),
            'expected_failures': len(result.expectedFailures),
            'unexpected_successes': len(result.unexpectedSuccesses)}
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f)
    except OSError as exc:  # arquivo ja existia (alguem chegou antes) ou destino invalido
        print('runner do dono: marcador nao gravado (%s)' % exc.__class__.__name__, file=sys.stderr)
        _finish(1)
    _finish(0 if result.wasSuccessful() else 1)


if __name__ == '__main__':
    main(sys.argv[1:])
