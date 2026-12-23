# Reconciliação segura de tarefas interrompidas

## Entrega

O painel agora oferece `Reconciliar interrompidas`. O runtime procura tentativas `unknown`, `dispatched` ou `running` do projeto, lê a sessão Orca persistida em modo somente leitura e compara o identificador da sessão e o SHA-256 da mensagem original. Exige ainda uma transcrição completa, uma única mensagem de usuário correspondente, estado `done` e resposta do agente. A API também aceita um ID de tentativa para limitar uma execução a um único candidato.

Quando tudo corresponde, uma transação grava Artifact e Evidence (`inconclusive`), marca a tentativa como `reported` e leva a tarefa a `validating` com decisão de entrega ainda `pending`. A história legada é atualizada na mesma transação. Repetir a operação é idempotente. Nenhuma chamada de envio, lançamento, retry ou aprovação é feita.

Transcrição ausente, incompleta, ambígua, em execução, falha, sessão divergente ou hash divergente preserva os estados persistidos e retorna `uncertain`. Tentativas sem identificador de sessão continuam bloqueadas para revisão posterior. A recuperação cobre tanto tarefas marcadas `blocked` quanto a janela de crash em que a tarefa ainda estava `running`.

## Teste de recuperação ao vivo

O script [test_reconcile_live.py](../scripts/test_reconcile_live.py) espera uma tentativa real elegível no projeto registrado. Por padrão, apenas observa. Para permitir a reconciliação de exatamente uma tentativa, execute `python -I -B scripts/test_reconcile_live.py --apply --wait-seconds 3600`. O prazo e o intervalo são configuráveis. A opção `--apply` altera o estado da tarefa existente quando o relato Orca é confirmado; sem ela, o script informa a tentativa observada e não chama o endpoint. Se houver mais de uma tentativa elegível, o script aborta. A chamada é limitada ao ID da tentativa e não é repetida após resultado HTTP ambíguo; o estado SQLite durável decide o recibo.

## Evidências

- `python -I -B -m unittest discover -s tests`: 180 testes aprovados.
- `node tests/vram.cjs`: 7/7.
- Verificação UI do painel: aprovada em 390×844 e 1440×900, sem overflow ou falhas de layout.
- O teste unitário do harness cobre seleção correlacionada e as pós-condições. O harness ao vivo é opt-in e não integra a suíte automática, pois pode reconciliar uma tarefa real.
- Runtime local reiniciado com backup prévio e novamente após a última regra de transição. A chamada real de reconciliação retornou `checked: 0`: não havia tentativas contratuais interrompidas no momento. Integridade SQLite `ok`; linhas legadas e revisões preservadas; GET do painel corresponde ao HTML atual. Recibo final: `%LOCALAPPDATA%/hermes/backups/reconciliation-runtime/reload-20261221-195432/verification.json`.

O teste integrado usa sessões sintéticas e confirma que o adaptador só chama `orca agent read`. Não houve tarefa real interrompida correlacionável para demonstrar recuperação ao vivo; nenhuma tarefa existente foi reenviada ou alterada.

## Limites

Esta etapa recupera apenas o relato de execução do agente. `worker_done`/estado Orca não prova aceitação do software. Build, testes, revisão independente, segurança, critérios de aceitação e aprovação de entrega continuam a cargo dos quality gates subsequentes.
