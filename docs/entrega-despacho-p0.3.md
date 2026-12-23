# Despacho, fencing e isolamento P0.3

## Attempts (`dashboard/attempt_dispatch.py`)

- `open_attempt`: cria um Attempt `prepared` para tarefa admitida (`running`), consome uma tentativa do orcamento e e idempotente por `request_id`. Replay devolve o original sem gastar orcamento; mesma chave com executor ou entrada diferente e recusada. Uma tarefa tem no maximo um Attempt aberto.
- `confirm_dispatch`: grava as referencias do provedor e move `prepared` para `dispatched` na mesma transacao. Queda antes disso deixa `prepared`, nunca um despacho falso.
- `fence` e `report`: so o token de lease atual de um Attempt vivo passa. `report` marca `reported`; nunca conclui nem aprova a tarefa.
- Outbox (`begin_effect`, `finish_effect`, `reconcile_effect`): a intencao e gravada antes do efeito externo. Efeito `pending` num replay significa incerto e nao pode ser repetido; so o motor o resolve, com evidencia.

## Troca de executor (`replace_executor`)

Caso de uso: o agente atual esgotou a cota ou morreu e outro continua a mesma tarefa. Numa transacao: cancela o Attempt aberto, abre o seguinte (numero + 1, consome orcamento) e copia o checkpoint para ele. O executor antigo fica cercado: seu token deixa de passar. Recusas: efeitos externos pendentes, ausencia de checkpoint e de contexto de reserva, ou orcamento esgotado. Falha em qualquer ponto reverte tudo.

## Worktrees (`dashboard/worktrees.py`)

Um worktree e um ramo `fabrica/<task8>-a<n>` por Attempt, fora do repositorio. `conflicts` usa `git merge-tree --write-tree` e nao altera nenhum ramo, entao ambos os trabalhos ficam preservados. `remove` recusa worktree com alteracao nao commitada e mantem o ramo.

## Limites

Estas APIs foram testadas em SQLite e repositorios Git temporarios e agora estao expostas pelo painel (ver secao abaixo), mas nenhum agente real as aciona ainda: o Hermes/Orca precisa chamar as acoes, e o router por capacidade continua pendente (P2).

## Recursos, handoff automatico e ligacao ao painel (22/12/2026)

- `dashboard/resource_policy.py`: reservas transacionais e idempotentes de VRAM, RAM e tokens por Attempt, limites da RTX 3090 (22,5 GB usaveis de VRAM, 28 GB de RAM). O `qwen3.8:27b` (heavy) roda sozinho; modelos locais nao se sobrepoem a ele. `charge_tokens` avisa em 80%.
- `dashboard/handoff_policy.py`: `evaluate` decide `none`, `replace`, `reconcile` ou `escalate` a partir de sinal de cota (EN/PT-BR), lease expirada, efeitos pendentes e orcamento. Executor sem cota entra em cooldown de 1 h e a cadeia ordenada escolhe o proximo. A troca libera a reserva do Attempt antigo.
- Painel (`dashboard/controle.py`): acoes `attempt_open`, `attempt_confirm`, `attempt_replace`, `worktree_create`, `resource_reserve|release|charge|usage` e `handoff_check`. Tentativa de outro projeto e recusada. `qwen3.8:27b` entra como modelo pesado sob demanda e so carrega com os demais liberados; o gerente padrao do Hermes nao foi alterado.
- Verificacao: 297 testes Python e VRAM 7/7. Painel iniciado na porta 8765 apos backup integro do banco; `resource_usage`, `task_plan` e a recusa de tentativa invalida confirmadas ao vivo. Nenhum Attempt ou agente real foi criado.

## Achado operacional

O banco operacional tem 9 tarefas em `validating` com Attempt `reported` (caminho legado de chat). `validating` ocupa vaga, entao `task_plan` retorna capacidade 0 e nenhuma admissao nova passa com limite um. Sao retidas ate existir o quality gate independente (P1.1) ou uma decisao explicita do proprietario de encerra-las. Nao foram alteradas.

## Pendente

Quality gate (P1.1), roteamento por capacidade com a cadeia de executores configurada, e despacho real do Hermes/Orca chamando estas acoes.
