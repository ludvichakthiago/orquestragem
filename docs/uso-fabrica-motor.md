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
| `create` | cria uma tarefa pronta com requisitos e criterios (cada criterio exige tipos de evidencia); `--role` define o papel (padrao `dev`); `--artifact 'ID\|descricao\|arquivos'` cria um criterio `artifact` (arquivos que o commit entregue precisa conter; o motor tambem deriva um quando o pedido nomeia um arquivo novo) |
| `route` | consulta qual modelo ou agente executa um papel (somente leitura) |
| `admit` | reserva a vaga de uma tarefa pronta |
| `gpu-release` | o gestor descarrega o proprio modelo (`keep_alive=0`) para liberar a GPU ao coder local; recusa qualquer outro modelo |
| `dispatch` | o motor entrega a tarefa admitida ao executor do papel: local (Ollama devolve blocos SEARCH/REPLACE que o motor aplica e converte em diff conferido, commit, report, snapshot e check) ou externo (brief ao lado do worktree e evento no outbox); `--once` e `--pending` |
| `open` | abre o Attempt da tarefa admitida |
| `worktree` | cria o worktree isolado do Attempt |
| `confirm` | confirma o despacho com as referencias do provedor |
| `report` | marca o Attempt como reportado; nao conclui nada |
| `snapshot` | registra o entregavel commitado do worktree |
| `check` | roda um perfil de teste definido pelo dono; com criterio `artifact` ou `--require-path` confere os arquivos no commit e roda cada arquivo de teste sozinho (falha se faltar ou se 0 testes rodarem); perfis unittest rodam pelo runner do dono (`dashboard/runner_testes_dono.py`), que conta os testes pelo TestResult e grava um marcador com nonce fora do worktree; pytest ainda conta pelo texto |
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
- Papeis (`dashboard/roles.py`): gestor no `qwen3.8:27b` local; dev no coder local so se mecanico (`route --mechanical`), senao claude; ux e security so claude; revisor de outra familia que o autor. Tarefa de security recusa autor local e revisao por modelo local.

## Coder local (dev mecanico)

- O modelo e configuracao, nao constante: `resource_policy.CODER_DEFAULT` (hoje `qwen2.5-coder:14b`) e a allowlist `resource_policy.CODER_MODELS`, cada um com perfil de VRAM/RAM em `MODEL_PROFILES`:

| Modelo | VRAM | RAM | Observacao |
|---|---|---|---|
| `qwen2.5-coder:14b` (padrao) | 10500 MB | 3000 MB | denso 14B, ~9 GB no disco |
| `qwen3:30b-a3b` | 18500 MB | 4000 MB | MoE 30B (3B ativos), ~18 GB no disco; pesado, roda sozinho na GPU |

- `dispatch --task ID --mechanical --model qwen3:30b-a3b` escolhe outro coder da allowlist. Modelo local fora dela (inclusive o do gestor), modelo local sem `--mechanical` ou em papel que nao e dev e recusado antes de abrir o Attempt (nenhuma tentativa gasta). Security nunca roda local, com qualquer modelo.
- Para qualquer coder o motor faz o mesmo: confere o bastao da GPU e a reserva, solta so o modelo do gestor (`keep_alive=0`), mede a folga com o perfil do coder escolhido, carrega, e descarrega ao terminar se foi ele que carregou.
- Para por outro modelo na lista: instale-o no Ollama do WSL, meca o uso e acrescente o perfil em `MODEL_PROFILES` e o nome em `CODER_MODELS`.

## Formato do coder local

- `SEARCH/REPLACE`: o motor aplica com casamento exato e unico. Se o exato falhar, tenta sem cercas de crase e numeros de linha copiados e, por ultimo, ignorando espaco no fim das linhas e sequencias de linhas vazias (dos dois lados). So vale casamento UNICO, mapeado de volta ao trecho exato do arquivo; a indentacao do comeco da linha nunca e ignorada. A diferenca tolerada sai no JSON (`tolerated`), e o erro de SEARCH nao encontrado mostra a diferenca real, por exemplo `o arquivo tem 2 linhas vazias entre 21 e 24; o SEARCH tem 1`.
- `APPEND`: acrescenta ao fim de um arquivo rastreado existente, sem copiar nada dele, e acerta o fim de linha. E o jeito preferido de por uma funcao nova no fim do arquivo:

```text
caminho/arquivo.py
<<<<<<< APPEND
def nova():
    return 1
>>>>>>> APPEND
```

- Arquivo novo: SEARCH vazio. SEARCH nao vazio (ou APPEND) num arquivo que nao existe e recusado com `arquivo X nao existe neste worktree; use SEARCH vazio para criar`, e essa mensagem vai para o prompt da proxima tentativa.
- Cada tentativa parte da base. No reparo pelo gate, o prompt mostra a tentativa anterior como `NAO aplicado; este worktree parte da base` e traz o conteudo FINAL de cada arquivo que ela mudou (nunca o diff), marcando os arquivos que so existiam naquele worktree.
- As travas de caminho (`..`, `.git`, ignorados, links, binarios, CRLF) valem igual para SEARCH/REPLACE e APPEND.
- O chamador escolhe so o nome do perfil de teste, nunca o comando.
- Tokens ficam em arquivo; nao os coloque em chat nem em argumentos.
