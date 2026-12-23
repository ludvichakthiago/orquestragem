# P1.2 Memoria e entrega

Entregue em 22/12/2026, com revisao independente de cada modulo e correcao dos achados. 441 testes Python e VRAM 7/7.

## Modulos

- `dashboard/project_context.py`: contexto versionado por projeto (append-only, cadeia de hash, ancora do ultimo digest, recusa de segredos) e `briefing`, resumo derivado do estado do motor para retomar sem a conversa anterior. Painel: `context_save`, `context_briefing`.
- `dashboard/integration.py`: integra o entregavel aceito pelo gate num worktree temporario, com revisao de conflitos, intent antes do `update-ref`, idempotencia e recusa de branch protegida ou com checkout. Nunca faz push. Painel: `integrate` (o chamador nao consegue liberar branch protegida).
- `dashboard/release_package.py`: pacote `.tar` reproduzivel do commit aceito e aprovacao (papel `approver`) vinculada ao digest exato; aprovador independente de autor, executor e revisores; alterar o pacote invalida a aprovacao. Painel: `package_build`, `package_approve`.
- `scripts/publicar.py`: publicacao so de arquivos autorizados no clone publico. Allowlist do dono fora do repo, deny vence allow, scan de segredos, commit sem hooks nem identidade global, confirmacao por digest da allowlist e SHA do commit. Nunca faz push; imprime o comando sugerido.
- `task_create` aceita `request_id` e nao duplica tarefa ao repetir.

## Limites conhecidos

- A trilha de integracao usa Artifacts (`integration`, `integration_intent`, `integration_refusal`); o contrato `Event` ainda nao tem tipo para isso.
- `is_approved` devolve booleano; quem consome o arquivo deve verificar o digest ao abrir.
- Falta a allowlist do dono (`publish-allowlist.json`) e o clone `orquestragem-publico` para a primeira publicacao.
- Bancos com contexto salvo antes da ancora seriam recusados (nenhum existe em uso).