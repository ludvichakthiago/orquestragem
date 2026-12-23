# Contratos P0.1 — desenho v1

Atualização operacional: ponte ao runtime do painel e armazenamento SQLite transacional implementados. Veja [entrega e limites](entrega-runtime-transacional.md). As descrições abaixo de implementação futura aplicam-se aos mecanismos ainda ausentes: gate final, DAG, leases, reconciliação automática e entrega de eventos; não ao Store e à ponte já entregues.

Estado: validadores executáveis de estrutura e relações e regras puras de transição implementados em dashboard/contracts.py e dashboard/contract_transitions.py. A CLI scripts/validar_contrato.py valida estrutura offline. Não migra bancos nem modifica a API atual. Persistência, integração ao runtime e aplicação transacional das regras continuam para o lote seguinte. Contratos independem do agente/modelo.

## Autoridade e compatibilidade

Orquestragem é autoridade de estado de negócio, requisitos, permissões, orçamento, evidências e aceitação. Orca é autoridade de seus dispatches, sessões e observações de processo. Adaptadores guardam IDs externos e reconciliam observações, sem transformar `done` ou `worker_done` em aprovação automática. O painel exibe projeções do motor. Hermes é executor/interface substituível.

SQLite existente permanece inalterado. Na implementação futura, adicionar armazenamento versionado com migração reversível e cópia de segurança; não assumir equivalência entre `log.status`, estado de sessão e estado de negócio. Checkpoints antigos ficam como anexos importados explicitamente, nunca como execução comprovada. Proibir dois controladores de estado para a mesma tarefa durante transição.

## Envelope e validação

Todos os objetos: `schema_version` (inteiro 1), `id` (UUID), `project_id` (UUID), `created_at` (UTC RFC3339). Objetos mutáveis têm `revision` inteiro crescente a partir de 1. Campos desconhecidos são rejeitados, exceto `extensions` com namespace; versão desconhecida é recusada. Ausência de campo opcional significa não aplicável/não observado, nunca sucesso. Nada de IDs fictícios como `automatic`. Identificadores e referências são validados antes de inserir; bool não é inteiro válido para contadores. Limites de texto/payload devem ser definidos pelo adaptador antes de despacho; erro `payload_too_large` retorna limite e tamanho observado.

| Objeto | Campos específicos obrigatórios | Opcionais e significado |
|---|---|---|
| Task | `kind` (analysis/implementation/maintenance), `requirements` [{id,text}], `acceptance_criteria` [{id,description,required_evidence_kinds}], `dependencies` [{task_id,condition}], `state`, `delivery_decision`, `policy_ref`, `retry_budget` {max_attempts,used_attempts} | `blocked_reason`, `delivery_approval_ref`, `parent_task_id`; ausência não autoriza operação. |
| Attempt | `task_id`, `number`, `executor` {agent,model}, `state`, `fencing_token`, `idempotency_key`, `input_digest`, `provider_refs` | `lease_expires_at`, `heartbeat_at` somente após claim; `checkpoint_ref`, `result_ref`, `failure` {code,message,retryable}; referência externa só após recibo real. |
| Artifact | `task_id`, `attempt_id`, `kind`, `location`, `digest` {algorithm:sha256,value}, `author_id` | `commit` somente se existente; `base_commit`, `worktree_ref`, `size_bytes`; location é referência interna autorizada, não URL arbitrária executável. |
| Evidence | `task_id`, `attempt_id`, `artifact_refs` [{id,digest}], `criterion_ids`, `kind`, `validator` {id,version}, `result` (pass/fail/inconclusive), `checked_at`, `output_ref` | `command` como argv, `exit_code`, `duration_ms` para execução; `reviewer_id` para revisão; segredo não integra output público. |
| Approval | `task_id`, `subject_ref`, `subject_digest`, `operation`, `actor_id`, `decision` (approved/rejected), `policy_revision`, `expires_at` | `revoked_at`, `reason`; aprovação expirada/revogada não autoriza operação. Operação inclui destino e escopo exatos. |
| Event | `type`, `sequence`, `correlation_id`, `causation_id`, `occurred_at`, `recorded_at`, `payload`, `producer_id` | `task_id`, `attempt_id` para evento de projeto sem tarefa; payload tipado por type, sem conversa privada. |

Referências cruzadas só dentro do projeto e a objetos existentes. Digests são 64 caracteres hexadecimais. Eventos/evidências/artefatos são imutáveis; uma correção cria novo objeto referenciando o anterior. Aprovação pode ser revogada por evento, preservando decisão original. Revisão independente exige reviewer_id diferente do autor e política que impeça autoaprovação pelo mesmo executor.

## Estados e transições

Task: `draft → ready → running → validating → completed`. `draft → ready` exige requisitos, critérios, política e DAG válidos. `ready → running` exige dependências satisfeitas e admissão de recursos. `running → validating` exige resultado e artefatos ou relatório. `validating → completed` exige evidências suficientes; implementação exige aprovação de entrega quando política determinar. `validating → ready` representa correção, consumindo orçamento, sem apagar tentativa anterior.

De ready/running/validating pode ir a `blocked`, `failed` ou `cancelled`, com motivo persistido. Blocked retorna a ready apenas após resolver causa e reconciliar tentativas. Failed/cancelled/completed são terminais; reabertura é decisão explícita auditada, sem zerar orçamento. Cancelamento de negócio não prova que processo encerrou.

`delivery_decision`: `not_applicable` para análise; `pending`, `approved` ou `rejected` para entrega. Uma análise pode concluir com testes do produto falhando se seu critério era diagnosticar e registrar esses testes. Implementação não conclui com aceitação obrigatória falhando. Mudança de digest invalida evidência/aprovação aplicável e exige nova validação.

Attempt: `prepared → dispatched → running → reported → validated`; caminhos terminais `failed` ou `cancelled`. `unknown` conserva resultado incerto a partir de dispatched/running; reconciliação documentada pode recuperar running/reported/failed/cancelled. Expiração/timeout não autoriza concluir morte nem repetir efeitos. Resultado de token antigo pode ser arquivado, mas não altera estado atual.

## Persistência, idempotência e eventos

Preparar Attempt, consumir orçamento e registrar intenção/outbox numa transação antes da chamada externa. Chave idempotente estável identifica operação + destino; payload tem hash. Mesma chave/hash devolve recibo anterior; mesma chave com payload diferente é conflito. Se provedor não suporta deduplicação e a resposta se perder, marcar unknown e reconciliar antes de novo despacho.

Transições usam compare-and-swap por revision. Claim gera fencing_token monotônico; heartbeat renova lease somente com token vigente. Apenas claim válido inicia execução. Checkpoint: arquivo temporário fechado, hash, replace atômico e referência transacional; recuperar arquivo órfão sem tratá-lo como commit confirmado.

Eventos recebem sequência monotônica por projeto na transação de estado; UUID deduplica consumo. Outbox entrega pelo menos uma vez e consumidores são idempotentes. Não presumir ordem pelo relógio. Orca/dashboard/Telegram consomem projeções e eventos; falha de notificação não perde estado nem autoriza repetir ação de negócio.

## Aceitação do próximo lote de implementação

1. Rejeitar schema/versão/tipo inválidos, IDs duplicados, referência inexistente e cruzamento de projeto.
2. Rejeitar ciclos de DAG e transições inválidas; dependência exige completed com critério declarado (aprovação quando necessária).
3. Crash antes/depois de despacho não duplica efeito; recibo ausente produz unknown, sem relato de sucesso fictício.
4. Duas atualizações com mesma revision: apenas uma vence; token vencido não publica resultado atual.
5. Alterar artefato invalida recibo/aprovação; revisor autor é recusado; aprovação expirada/destino divergente é recusada.
6. Análise registra suíte preexistente quebrada e conclui com relatório válido, sem aprovar produto; implementação com os mesmos testes quebrados fica bloqueada.
7. Reinício mantém orçamento; correção excedente escala com motivo; cancelamento não afirma processo morto.
8. Evento duplicado não duplica notificação/execução; migração e rollback preservam bancos anteriores.

Revisão independente do desenho: agente contract_review propôs envelope, campos, autoridade, unknown, fencing e invariantes; incorporados pelo coordenador. Nenhum mecanismo de persistência, claim, outbox ou aprovação operacional descrito aqui é anunciado ao runtime como capacidade implementada.

## Uso da implementação v1

`validate(kind, data, catalog=None)` retorna cópia profunda ou lança `ContractError` (subclasse de ValueError). kind é Task, Attempt, Artifact, Evidence, Approval ou Event. Sem catalog, verifica somente estrutura. Com catalog `{id: {"kind": kind, "data": objeto}}`, verifica referências e relações; o catálogo deve representar snapshot confiável do armazenamento, sem se tornar autorização de execução. Os validadores não executam comandos, leem arquivos de artefatos ou consultam provedores.

`validate_transition(kind, current, target, expected_revision=..., reason=..., reconciliation=...)` verifica aresta e precondições locais sem alterar o objeto. Não aplica CAS: o futuro armazenamento deve comparar revision dentro da transação e conferir admissão, evidências e política. Aprovação estruturalmente válida não implica autorização atual; validade temporal, revogação e operação exata devem ser verificadas pelo futuro Policy Engine. Terminais não reabrem por essa API.

Eventos v1 têm tipos fechados: `task.state_changed` com payload `{task_id,from_state,to_state}`, `attempt.state_changed` com `{attempt_id,from_state,to_state}` e `approval.revoked` com `{approval_id,reason}`. Novos tipos exigem alteração explícita do contrato. policy_ref e identidades de ator/provedor são strings opacas não vazias; referências a objetos são UUIDs canônicos. operation tem `{name,destination,scope}` com strings não vazias. Artefatos usam caminhos relativos internos; isso não substitui resolver caminhos e symlinks dentro da sandbox em execução futura.

CLI: `python -I -B scripts/validar_contrato.py Task` lê o objeto JSON de stdin; stdout contém só resultado JSON, exit 0 válido ou 1 inválido. Limite 1 MiB, chaves duplicadas e números JSON não finitos recusados. CLI não recebe catálogo e informa `scope: structural_only`; não certifica conclusão de tarefa.

Critérios 1 e 2 acima têm cobertura estrutural e de arestas neste lote; DAG global e liberação dependente pertencem ao scheduler. Critérios 3, 4, 7 e 8 exigem armazenamento/runtime transacional futuro. Critérios 5 e 6 têm representações distintas nos contratos, mas validação operacional de conclusão e autorização exige integração futura. Não se declara P0.2 implementado.
