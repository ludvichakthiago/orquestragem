"""Diagnóstico de Agentes do Orquestragem.

Verifica o status de todos os agentes disponíveis usando diagnóstico real
do Python stdlib, importando módulo painel_local e metricas.
Uso: python -I -B scripts/check_agents.py
"""

import sys
import json
from pathlib import Path


def generate_report():
    """Gera relatório completo do status dos agentes."""

    # Carrega módulos locais
    dashboard_path = Path(__file__).resolve().parents[1] / "dashboard"
    sys.path.insert(0, str(dashboard_path))

    import painel_local
    from metricas import collect

    # JSON com dados reais dos agentes
    report = {
        "ollama": painel_local.ollama(),
        "orca": painel_local.orca(),
        "hermes": painel_local.hermes(),
        "metrics": collect()
    }

    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    generate_report()
