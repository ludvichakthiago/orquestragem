# Uso do motor Orquestragem (fabrica)

O motor guarda o estado, as permissoes e a validacao. O Hermes decide e delega pelo CLI `scripts/fabrica.py`; o dono administra pelo `scripts/fabrica_admin.py`. Uma tarefa so e concluida pelo quality gate, nunca por relato do executor.

## Preparo (dono, uma vez)

1. `python -I -B scripts/fabrica_admin.py init` cria a chave de assinatura e os perfis de comando.
2. `python -I -B scripts/fabrica_admin.py agent-add NOME --roles reviewer --family claude` registra um revisor e a familia do modelo dele. O token vai para um arquivo do dono e nunca e impresso. `agent-family NOME FAMILIA` corrige a familia de um agente antigo. Tarefas de security so aceitam executor e revisor com familia registrada nao local.
3. Assinatura de preco fixo (opcional): `python -I -B scripts/fabrica_admin.py subscription-allow claude` autoriza de forma permanente o agente de assinatura em todos os projetos (`--project ID` limita a um projeto; `--all` e o padrao). So `claude` e `codex` sao aceitos; API paga por token continua exigindo concessao `budget_grant` com expiracao. `subscription-revoke claude [--project ID]` revoga e `subscriptions [--active]` lista. O painel so le essa autorizacao (`route`, `budget_status`); nao ha operacao do painel que a crie ou revogue.
4. Reinicie o painel local para carregar as operacoes do motor.

## Fluxo de uma tarefa

Cada comando imprime um unico JSON; erro vem como `{"error": ...}`.

| Comando | O que faz |
|---|---|
| `plan` | lista tarefas prontas, em espera e a capacidade |
| `usage` | mostra VRAM, RAM e tokens reservados |
| `create` | cria uma tarefa pronta com requisitos e criterios (cada criterio exige tipos de evidencia); `--role` define o papel (padrao `dev`) |
| `route` | consulta qual modelo ou agente executa um papel (somente leitura) |
| `admit` | reserva a vaga de uma tarefa pronta |
| `gpu-release` | o gestor descarrega o proprio modelo (`keep_alive=0`) para liberar a GPU ao coder local; recusa qualquer outro modelo |
| `dispatch` | o motor entrega a tarefa admitida ao executor do papel: local (Ollama, diff conferido, commit, report, snapshot e check) ou externo (brief ao lado do worktree e evento no outbox); `--once` e `--pending` |
| `open` | abre o Attempt da tarefa admitida |
| `worktree` | cria o worktree isolado do Attempt |
| `confirm` | confirma o despacho com as referencias do provedor |
| `report` | marca o Attempt como reportado; nao conclui nada |
| `snapshot` | registra o entregavel commitado do worktree |
| `check` | roda um perfil de teste definido pelo dono |
| `review` | revisao independente, feita por outro agente registrado |
| `gate-eval` | veredito do gate, somente leitura |
| `gate-apply` | aplica o veredito: conclui, repara ou escala |
| `handoff` | troca o executor se houver sinal de cota ou lease expirada |

Ordem do gestor: create, plan, admit, dispatch; depois review (outro agente) e gate-apply. O executor externo segue o brief: trabalho e commit no worktree, report, snapshot, check. A ordem manual (open, worktree, confirm, report, snapshot, check) continua para depuracao.

## Decisoes do gate

- `accept`: tarefa concluida.
- `repair`: volta para `ready`; abra um novo Attempt corrigindo so os criterios que falharam.
- `escalate`: orcamento de tentativas esgotado; decisao do dono.
- `wait`: falta evidencia (veja `missing`).
- `not_ready`: ainda nao ha Attempt reportado com entregavel.

## Regras

- Ninguem revisa o proprio trabalho: o revisor e outro agente registrado.
- Papeis (`dashboard/roles.py`): gestor no `qwen3.8:27b` local; dev no `qwen2.5-coder:14b` local so se mecanico (`route --mechanical`), senao claude; ux e security so claude; revisor de outra familia que o autor. Tarefa de security recusa autor local e revisao por modelo local.
- O chamador escolhe so o nome do perfil de teste, nunca o comando.
- Tokens ficam em arquivo; nao os coloque em chat nem em argumentos.
