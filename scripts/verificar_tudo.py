"""Ponto unico de verificacao local: testes Python + teste de VRAM.

Uso: python -I -B scripts/verificar_tudo.py
Sai com 0 somente se todas as etapas passarem.
"""
import shutil
import subprocess
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]


def etapa(nome, cmd):
    print(f"== {nome}: {' '.join(cmd)}", flush=True)
    codigo = subprocess.run(cmd, cwd=RAIZ).returncode
    print(f"-- {nome}: {'OK' if codigo == 0 else 'FALHOU (' + str(codigo) + ')'}", flush=True)
    return codigo == 0


def main():
    resultados = [etapa("python", [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", "tests"])]
    node = shutil.which("node")
    if node:
        resultados.append(etapa("vram", [node, "tests/vram.cjs"]))
    else:
        print("-- vram: node nao encontrado", flush=True)
        resultados.append(False)
    return 0 if all(resultados) else 1


if __name__ == "__main__":
    sys.exit(main())
