# Entrega P2 e P3 (23/12/2026)

## P2 Eficiencia
- `dashboard/router.py`: modelo por capacidade/custo; externo so com autorizacao, saldo e tokens que caibam.
- `dashboard/task_metrics.py`: latencia, falhas, tokens e custo por tarefa (idempotente).
- `dashboard/budget.py`: orcamento externo concedido so pelo approver, com expiracao e trilha.
- `dashboard/capacity.py`: admissao dentro do que foi medido (VRAM/RAM fora da fabrica) mais as reservas; falta um coletor de VRAM em MB em `metricas.collect`.

## P3 Operacao continua
- `dashboard/incidents.py`: incidente vira tarefa de manutencao, deduplicada por fingerprint.
- `dashboard/rollback.py`: devolve o branch ao SHA anterior com compare-and-swap, backup em `refs/orquestragem/rollback/<id>` e aprovacao do dono.
- `dashboard/learning.py`: regras propostas, com regressao e aprovacao do dono, exportadas para o Hermes so se aprovadas.
- `tests/test_isolamento_projetos.py`: dois projetos isolados em todas as operacoes. Achou e corrigiu 3 vazamentos (`worktree_create`, `request_id` global em `resource_reserve`, `resource_usage`).

## Operacoes do painel
`route`, `metrics_record`, `metrics_summary`, `budget_grant`, `budget_status`, `budget_call`, `incident_report`, `incident_list`, `rollback`, `rule_propose`, `rule_approve`, `rule_export`. `record_regression` e `revoke_rule` nao sao expostas: so o motor/dono as chama.

## Limites conhecidos
- Hermes local no WSL: a VM cai quando o 27b carrega com contexto de 64k; ver `docs/orca-ciclo-de-vida.md` e o diagnostico de memoria virtual abaixo.
- Windows registrou "memoria virtual insuficiente" (vmmemWSL ate 40 GB de commit = teto de RAM + VRAM mapeada). Opcoes: aumentar o arquivo de paginacao (exige reinicio) ou manter o teto de RAM do WSL baixo.
