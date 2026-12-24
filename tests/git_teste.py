"""git dos testes (repos temporarios), resistente a falha passageira sob carga.

Fora do padrao test*.py: o discover nao o importa como teste. Com o runner do dono em --jobs 12, varios
processos criam repos ao mesmo tempo; sob pressao de memoria/CPU um `git add` ou `git commit` falhou
sem motivo ligado ao teste. Aqui cada chamada:
- desliga o gc automatico (nada de processo destacado mexendo no repo temporario depois do comando);
- repete UMA vez, apos uma pausa curta, se o git sair com erro;
- se falhar de novo, levanta o erro com o comando e o stderr das duas tentativas (o CalledProcessError
  padrao nao mostra o stderr, e o motivo se perdia).
A configuracao do sistema (autocrlf etc.) continua a mesma do codigo de producao testado.
"""
import subprocess
import time

BASE = ['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'gc.auto=0']


def git(cwd, *args):
    argv = [*BASE, *args]
    errors = []
    for wait in (0.5, None):
        done = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True)
        if done.returncode == 0:
            return done.stdout
        errors.append('codigo %s: %s' % (done.returncode, (done.stderr or done.stdout).strip()[-600:]))
        if wait is not None:
            time.sleep(wait)
    raise AssertionError('git %s em %s falhou duas vezes:\n%s' % (' '.join(args), cwd, '\n'.join(errors)))
