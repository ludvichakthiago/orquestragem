# Quality gate P1.1

## Regra central

Uma tarefa so conclui por `quality_gate.apply`, que e o unico chamador de `Store.accept`. `Store.transition` continua recusando `completed` e `validated`. `Store.accept` nao confia no chamador: re-deriva o veredito do catalogo (`quality_gate.decide`) e recusa se a base nao bater com ele. Um Attempt so vira `validated` depois que sua Task foi aceita sobre a mesma base, para um entregavel que pertence a ele. A base fica em `contract_acceptances`.

## Como o veredito e calculado

- Sujeito: o `deliverable` mais recente do Attempt `reported` mais recente. Evidencia que nao referencia exatamente esse artefato e digest fica obsoleta.
- Conta apenas evidencia dos produtores do motor (`gate_checks.run_check`, `gate_checks.record_review`). Cheques precisam de comando, `exit_code` (0 para pass) e um `check_output` real do mesmo Attempt. Evidencia solta e ignorada e listada em `untrusted`.
- Por criterio e tipo exigido, vale a evidencia mais recente (por `created_at` do servidor, nunca por `checked_at` informado). `fail` vence `pass` antigo, `inconclusive` e ausencia viram `missing`.
- Revisao independente obrigatoria em todo tipo de tarefa e cobrindo todos os criterios (ou revisao geral). Revisor igual ao autor do entregavel ou ao agente executor e recusado, ignorando caixa e espacos.
- `implementation` e `maintenance` tambem sao bloqueadas por qualquer `fail` atual nao superado; `analysis` so pelos criterios declarados.
- Decisoes: `accept`, `repair` (falha com orcamento: Attempt `failed`, Task volta a `ready`), `escalate` (sem orcamento: Task `blocked`, decisao humana), `wait`, `not_ready`.
- A definicao da Task (criterios, kind, requisitos, dependencias) fica congelada ao sair de `draft`.

## Produtores de evidencia (`dashboard/gate_checks.py`)

`snapshot_worktree` registra o entregavel (commit + digest do diff) e recusa arvore suja. `run_check` roda sem shell, com ambiente minimo (`HOME` e `USERPROFILE` apontam para TEMP), saida redigida e truncada, timeout como `fail`, so em worktree limpo no commit exato do entregavel, e descarta o resultado se arquivos rastreados mudarem durante a execucao. Codigo inline (`python -c`, `node -e`, `git config`) e recusado por padrao. `record_review` registra revisao, relatorio ou aceitacao independente.

## Limites conhecidos

- Isto nao e sandbox: o cheque executa codigo do proprio entregavel. A defesa e o worktree limpo, o ambiente minimo e a revisao independente.
- Quem tem acesso direto ao arquivo SQLite pode forjar linhas. O gate protege a API do motor, nao um processo hostil com o banco.
- Evidencia e assinada com HMAC (chave fora do banco, ORQUESTRAGEM_GATE_KEY). Quem le a chave consegue assinar; ela fica no perfil do dono.
- Revisor se autentica por token (registro de agentes, scrypt, papel reviewer). Comandos so rodam por perfis do dono (gate-profiles.json); o chamador escolhe so o nome.
- O painel expoe attempt_report, gate_snapshot, gate_check, gate_review, gate_evaluate e gate_apply; o Hermes usa scripts/fabrica.py (skill fabrica-motor).

## Verificacao

370 testes Python e VRAM 7/7, incluindo fluxo completo pelo CLI do Hermes. As 9 tarefas legadas (teste de fumaca do provedor, sem entregavel, evidencia inconclusiva) foram canceladas em 2026-12-22 com motivo registrado, apos backup do banco; o painel voltou a ter 1 slot livre.

## Pendente

Pre-carga de modelos pelo WSL no hermes-vram.ps1 (carga a frio pelo Windows derruba o Ollama 0.40.22), e primeira tarefa real de ponta a ponta no banco ao vivo.
