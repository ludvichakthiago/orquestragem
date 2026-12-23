"""Execução direta da suíte de testes."""
import subprocess
import sys
from pathlib import Path

python = sys.executable
cwd = str(Path(__file__).resolve().parent.parent)
test_path = cwd / "tests" / "test_saude.py"

# Usar descoberta completa para incluir todos os testes
cmd = [python, "-m", "unittest", "discover", "-s", cwd, "-v"]

result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

print("=" * 70)
print("RESULTADO DA SUÍTE DE TESTES")
print("=" * 70)
print(result.stdout)
if result.stderr:
    print(result.stderr)
print(f"Return code: {result.returncode}")
print("=" * 70)
