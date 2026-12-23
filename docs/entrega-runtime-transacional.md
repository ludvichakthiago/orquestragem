# Integração de contratos e persistência transacional

Atualização: servidor reiniciado e integração HTTP/SQLite verificada em execução real, preservando integralmente tarefas anteriores. Veja [verificação do runtime ativo](verificacao-runtime-ativo.md). O limite histórico abaixo sobre processo ainda não reiniciado foi resolvido nessa verificação; não houve despacho live a agentes.

Data: 21/12/2026. Lote autorizado: integrar contratos ao runtime do painel e persistir transacionalmente, preservando alterações locais.

## Comportamento entregue

dashboard/contract_store.py armazena contratos em tabelas aditivas contract_schema, contract_objects e contract_sequences no mesmo SQLite BOOK do painel. Não remove ou converte log/reviews antigos. Versão própria 1; versão futura é recusada sem downgrade. Transações usam BEGIN IMMEDIATE, sincronização FULL no Store, rollback e fechamento; cada mutador usa savepoint para preservar atomicidade mesmo quando o dono captura erro dentro da transação externa.

Inserções validam estrutura/referências e rejeitam colisão de ID; repetição idêntica é aceita sem novo objeto. Chave idempotente de Attempt não pode ser atribuída a outro objeto no projeto. Eventos de transição e sequência monotônica por projeto são gravados junto ao estado. Atualização usa revisão comparada dentro da transação e protege identidade, referências de provedor já confirmadas, decisão de entrega e limites de orçamento. Artefatos/evidências não são atualizados.

dashboard/contract_runtime.py conecta o runtime legado aos contratos. controle.py integra os seguintes pontos:

1. chat grava log, Task, Attempt e eventos numa transação antes de iniciar monitor. Admissão persistente por projeto recusa outra tentativa preparada, despachada, em execução ou incerta, mesmo sem PENDING na memória.
2. monitor confirma dispatched no banco antes de chamar launch/send no Orca. Attempt inexistente recusa a chamada. Recibo confirmado armazena session ID por CAS e avança running. Nenhum erro pós-envio dispara nova chamada automaticamente.
3. Resposta com sessão e corpo confirmados produz Artifact provider_report com hash da resposta sanitizada e Evidence inconclusive. Corpo de conversa não é persistido pela ponte. Artefato representa resposta do provedor, não código validado ou arquivo de entrega existente.
4. finish grava artefato, evidência, transições e log na mesma transação. Resultado confirmado fica Attempt reported e Task validating/pending. Exceção após possível efeito fica unknown; o histórico também mostra unknown e orienta conferir Orca.
5. history mantém linhas legadas e acrescenta contract_state/delivery_decision nas novas tarefas. done legado significa retorno do turno, não aprovação do produto. Não há migração retrospectiva de tarefas antigas nem dois estados de negócio aprovando entrega.

Solicitações do painel usam implementation/pending conservadoramente; não se infere análise nem permissão de aprovação a partir do texto. Orçamento inicial é uma tentativa por solicitação, preservada no banco; este lote não implementa retentativas automáticas. Sessão do provedor permite localizar contexto; hash não permite reconstruir a solicitação ou resposta, que permanecem dependentes da retenção do provedor.

## Evidências

- `python -I -B -m unittest discover -s tests`: **162 testes, OK**, exit 0. Baseline anterior 141.
- `node tests/vram.cjs`: **7/7**, exit 0.
- ui-check/check.cjs dashboard.html: aprovado offline em 390×844 e 1440×900, sem overflow; autenticação não verificada.
- Testes com bancos temporários: rollback de log/contratos, evento e sequência; exceção capturada dentro da transação; duas atualizações concorrentes com mesma revisão e um vencedor; reabertura; referência entre projetos recusada; imutabilidade; schema aditivo e recusa de versão futura.
- Testes em processo filho com os._exit(17): escrita não confirmada desaparece após morte; dispatched confirmado sobrevive e bloqueia novo envio. São processos e SQLite reais em diretórios temporários, sem matar agentes ou serviços do usuário.
- Integração offline do painel: callback do provedor observa dispatched já confirmado; timeout produz unknown; PENDING apagado não libera reenvio; ausência de Attempt não chama Orca; resposta persiste somente hash/metadados e não aprova produto.

Revisão independente transaction_review identificou despacho sem Attempt e projeção failed de resultado incerto; ambos corrigidos e testados. Implementação de Store, ponte e testes foi dividida em agentes sem edição duplicada. Coordenador revisou código e centralizou a suíte final.

Ollama local qwen3.5:9b-hermes-fast recebeu descrição sintética para crítica adicional. Parecer truncado levantou janela entre commit da intenção e recibo; os testes de crash cobrem a persistência dessa janela. Sugestão do modelo de reverter intenção após possível efeito externo não foi adotada: apagaria a evidência necessária para impedir duplicação. Não houve aprovação automática baseada no parecer.

Acompanhamento Orca: run_53549e2a7c68, task_98fe155c6232.

## Limites operacionais

- Não há garantia de efeito externo exatamente uma vez. Na janela sem recibo, preserva-se intenção e bloqueia-se repetição até reconciliação. Não há reconciliação automática, retomada automática de monitor ou interface de desbloqueio neste lote.
- Depois de morte abrupta o estado persistido pode continuar dispatched/running; isso significa intenção/última observação, não prova de processo vivo. A admissão continua bloqueada e a projeção sem monitor informa unknown. Nenhum processo é encerrado com base apenas em timeout.
- Task completed e Attempt validated permanecem bloqueados sem gate independente específico. Não são fabricadas aprovações. Approval pode ser armazenado como contrato, mas não há política operacional de aprovação/execução automática.
- Eventos são journal transacional, ainda sem entrega outbox para Telegram/consumidores ou deduplicação de notificações. Não há DAG executável, claims/leases/fencing operacional, integração de worktrees ou migração de histórico.
- Testes não enviaram pedidos reais ao Hermes/Orca nem reiniciaram o servidor instalado. O código do painel passa a usar a ponte na próxima inicialização; processo já importado requer reinício normal para carregar arquivos novos. Não houve hot patch de processos ativos ou configuração sensível.
- Nenhuma dependência instalada, publicação ou commit. Alterações anteriores preservadas. Para rollback de código, conservar as tabelas novas; não apagar o banco, os contratos ou o histórico legado.
