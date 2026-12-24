# Roadmap para aprovação

P1.2 (22/12/2026): [memoria e entrega](entrega-p1.2.md) implementada e revisada de forma independente: contexto versionado, integracao com conflitos, pacote reproduzivel com aprovacao ao digest exato e trava de publicacao.

P1.1 (22/12/2026): [quality gate](entrega-quality-gate-p1.1.md) implementado e revisado de forma independente; conclusao so pelo gate, com 339 testes. As 9 tarefas legadas em validating seguem pendentes de decisao do proprietario.

P0.3 avancado em 22/12/2026: [Attempts, fencing, outbox, troca de executor e worktrees](entrega-despacho-p0.3.md) implementados e testados no motor. Falta ligar ao painel/Hermes e a politica global de recursos.

P0.3: [admissao transacional](entrega-admissao-p0.3.md) implementada com reserva e recibo idempotente; despacho externo e isolamento ainda pendentes.

P0.3 iniciado: [consulta de dependencias e capacidade](entrega-scheduler-p0.3.md) implementada, sem despacho automatico. Qwen3 32B registrado em [pendencias](pendencias-modelos-locais.md).

Incremento P0.2: [checkpoints versionados de contexto](entrega-checkpoints-p0.2.md) disponiveis por API e CLI, com 218 testes aprovados. Captura automatica de metadados operacionais integrada ao runtime; ativacao confirmada ao vivo com tres checkpoints. Substituicao de executor e contexto integral independente do provedor permanecem pendentes.

Atualização: [reconciliação segura de tarefas interrompidas](entrega-reconciliacao-segura.md) integrada ao runtime. A consulta é somente leitura e recupera um turno apenas com sessão Orca e hash exatos; entregas ficam pendentes de quality gate. Leases e checkpoints estao ativos; outbox e despacho por DAG continuam pendentes.

Atualização de implementação: validadores executáveis P0.1 e regras puras entregues; [evidências e limites](entrega-contratos-p0.1.md). Integração transacional e migração ainda pendentes.

Atualização 21/12/2026: P0.0 e desenho de P0.1 aprovados e entregues; veja [evidências](entrega-p0.0-p0.1.md) e [contratos](contratos-p0.1.md). A implementação dos contratos e demais etapas permanece proposta.

Referência: [diagnóstico consolidado](diagnostico-fabrica-autonoma.md). Estado: proposto, sem implementação autorizada nesta missão.

A intenção do proprietário vira requisitos e aceitação persistidos; agentes planejam e executam, o motor controla estados e permissões, revisores independentes verificam, e o proprietário aprova entrega e decisões críticas. Reutilizar Orca, Hermes, Ollama e validadores existentes; não criar serviços separados sem necessidade demonstrada.

| Etapa | Entrega proposta | Critérios de aceitação |
|---|---|---|
| P0.0 Baseline | Reparar importação e registrar estado anterior | Descoberta Python completa sem erros; VRAM 7/7; mudanças anteriores preservadas; relatório separado de diagnóstico e aprovação de produto. |
| P0.1 Contratos e autoridade | Definir Task, Attempt, Artifact, Evidence, Approval e Event, versionados; decidir quais estados pertencem ao Orca e quais ao motor | Schema inválido recusado; transição inválida recusada; task/attempt/project correlacionados; worker_done nunca basta para aprovação; persistência antes de confirmar despacho. |
| P0.2 Recuperação | Máquina de estados durável, checkpoints atômicos, idempotência, leases e reconciliação | Reiniciar antes/depois de despacho e validação sem perder artefatos; detectar expiração; distinguir agente ocioso, morto e estado incerto; não repetir efeito externo incerto; substituir executor preservando contexto. |
| P0.3 DAG e isolamento | Dependências, admissão e worktrees para edição concorrente | Ciclo recusado; dependente espera gate; limite de concorrência obedecido; resultado antigo cercado por fencing; conflito preserva ambos os trabalhos; operação não autorizada negada. |
| P1.1 Qualidade e correção | Gates por tipo de tarefa; revisão independente; reparos limitados | Falha de build/teste/aceitação bloqueia entrega; alteração invalida hash; revisor distinto; contagem persiste após reinício; diagnóstico de suíte quebrada pode ser reportado sem aprovar software. |
| P1.2 Memória e entrega | Contexto versionado por projeto; integração e empacotamento reproduzíveis | Retomar sem conversa anterior; artefato ligado a commit/hash; build reproduzível; revisão de conflitos; aprovação vinculada ao artefato exato; publicar somente arquivos autorizados no clone público. |
| P2 Eficiência | Router por capacidade/custo; reservas RAM/VRAM/tokens; métricas | Admitir carga dentro dos limites medidos nos 24 GB VRAM/32 GB RAM; sem sobreposição excessiva de modelos; orçamento explícito; fallback externo somente autorizado; medir latência, falhas e custo por tarefa. |
| P3 Operação contínua | Projetos simultâneos, manutenção e aprendizado verificado | Dois projetos isolados; incidente gera tarefa auditável; rollback preserva dados; aprendizado só com evidência aprovada e avaliação de regressão. |

Dependências: P0.0 → P0.1 → P0.2/P0.3 → P1.1/P1.2 → P2 → P3. Cada etapa entrega código, testes pertinentes, evidência e documentação; só a etapa aprovada inicia. Telegram entra como adaptador de eventos/aprovações após contrato e política; integração GPT-6.2 exige autorização e disponibilidade verificadas. Nenhuma dependência nova é necessária para fechar o diagnóstico; escolhas de dependências futuras exigem justificativa.

Primeiro lote recomendado: P0.0 e desenho dos contratos P0.1, com revisão antes de migrar estado. Decisões para aprovação: escopo desse lote, autoridade Orca versus motor e política de operações sensíveis. Não é necessário definir orçamento pago para começar esse lote local.

P2 (primeira entrega): `router.py` (modelo por capacidade/custo dentro dos limites de VRAM/RAM), `task_metrics.py` (latencia, falhas, tokens e custo por tarefa), `budget.py` (orcamento externo concedido so pelo dono, com expiracao e trilha); operacoes `route`, `metrics_*` e `budget_*` no painel, sem relogio vindo do chamador.

## Arquitetura de agentes e operacao (decisoes de 23/12/2026)

- **Hermes como gestor:** recebe o pedido do dono, separa em tarefas menores com criterios claros, cria no motor (`fabrica create`), delega ao executor e acompanha. Quem aprova e o motor, nao o Hermes.
- **Camadas:** (1) motor com autoridade e gates; (2) agentes de assinatura, um executa e outro revisa, de familias diferentes quando houver o segundo (Codex previsto); (3) Hermes com modelo local como gestor, triagem e trabalho mecanico; (4) orcamento do P2 decide quando chamar assinatura em vez do local.
- **Modelos locais:** nao sao revisor unico nem executor das tarefas dificeis. Medicao de 23/12: o qwen3.8:27b errou 5 de 6 achados e perdeu os 4 problemas reais numa revisao de seguranca.
- **Regras para o Hermes:** correcao do dono vira regra proposta, aprovada pelo dono e so entao instalada na skill ou nas regras do Hermes. Nada de aprendizado silencioso (P3 exige evidencia e regressao).
- **Ciclo de vida atrelado ao Orca:** painel, monitor de VRAM, gateway e Ollama so rodam com o Orca aberto; ao fechar, tudo que a Orquestragem iniciou e encerrado e o WSL liberado, para a GPU e a RAM ficarem livres para jogos. Desenho e script em `docs/orca-ciclo-de-vida.md`; instalar exige aprovacao do dono.
- **Papeis (23/12/2026):** `dashboard/roles.py` define gestor, dev, security, ux e revisor e a tabela papel -> modelo (dados, nao prompts). Task ganhou `role` opcional (tarefas antigas valem como dev, sem reescrever o banco); `router.route(..., role=, author_family=)` escolhe o modelo do papel sem violar capacidade/orcamento nem devolver familia proibida; security nunca tem autor nem revisor local. Familias: local-qwen, local-gemma, claude, codex (declarado, indisponivel). `CROSS_FAMILY_REQUIRED = False` preserva o comportamento atual (claude pode revisar claude se for outro agente); passa a True quando o Codex chegar e entao a revisao so conta entre familias diferentes.
- **Correcoes da revisao (23/12/2026):** familia declarada por allowlist (marca local como qwen, gemma, llama, gpt-oss, gptq, hf.co ou `:14b` sempre vence; claude e codex so por nome exato; o resto e desconhecido e nunca vale em security). A familia que conta e a registrada pelo dono (`fabrica_admin.py agent-add --family` ou `agent-family`, coluna `family` adicionada sem perda): o revisor a tem gravada em extensao assinada da Evidence, e o executor de security precisa autenticar (`open --token-file`). Codex continua indisponivel e e recusado onde a familia importa. Handoff filtra a cadeia pelo papel e escala se ninguem puder ser autor.
- **Orcamento e assinatura:** `roles.SUBSCRIPTION_FAMILIES = {claude, codex}` dispensam so o limite de tokens no router (cota fixa de assinatura), mas ainda exigem autorizacao do dono (`external_authorized`, isto e, uma concessao ativa em `budget.py` ou a assinatura permanente abaixo); o limite de tokens do P2 vale so para familias de API paga por token.
- **Segunda revisao (23/12/2026):** nomes de modelo/agente normalizados (NFKC, sem caracteres de formatacao nem espacos; fora de `[a-z0-9._:/@-]` a familia e desconhecida); o gate confere a familia ATUAL do revisor no registro (desabilitado, removido ou rebaixado deixa de contar); `route` recusa `attempt_id` de outra `task_id`; com `CROSS_FAMILY_REQUIRED` ligado, claude/codex declarados sem token valem como desconhecidos.
- **Terceira revisao (23/12/2026):** em security o modelo declarado precisa classificar exatamente como a familia registrada do executor autenticado (vazio, `provider-selected`, local ou divergente e recusado); marca local vence mesmo com pontuacao (`qwen3 (local)`). A autorizacao de assinatura so conta concessoes ativas cujo `provider` e a familia do agente escolhido (`claude`/`codex`); concessao `openai-api` nao autoriza claude. Revisoes antigas sem familia em security nunca contam e sao revogadas com o revisor; em dev o legado segue.
- **Assinatura permanente (23/12/2026, pedido do dono):** tabela `subscription_auth` (migracao aditiva) com autorizacao sem expiracao para familias de `SUBSCRIPTION_FAMILIES`, por projeto ou global (`*`). So o dono cria ou revoga, pelo `fabrica_admin.py` (`subscription-allow`, `subscription-revoke`, `subscriptions`); nao existe operacao de escrita no painel. O `route` usa como provedores autorizados as concessoes ativas mais as assinaturas ativas do projeto ou globais; API paga segue so por concessao, e a assinatura nao debita nem libera `budget_call`.
- **Queda da VM do WSL (resolvida em 23/12/2026):** eram duas causas. (1) Esgotamento do commit do Windows durante a carga do modelo, corrigido com arquivo de paginacao de 16-32 GB em C:. (2) A distro desligava por ociosidade depois que a tarefa `HermesLocalWSLKeepAlive` foi desabilitada; corrigido com o guardiao do Orca passando a ser o dono do keepalive.

## Estado em 23/12/2026

- **Entregue:** P0 (baseline, contratos, recuperacao, DAG e isolamento), P1 (quality gate e memoria/entrega), P2 (router, metricas, orcamento) e P3 (operacao continua).
- **Papeis:** gestor, dev, security, ux e revisor em `dashboard/roles.py`, com familia registrada pelo dono e regras de security endurecidas.
- **Assinatura permanente:** `subscription_auth` criada e revogada so pelo dono via `fabrica_admin.py`.
- **Guardiao do Orca:** dono unico do painel, do monitor de VRAM, do keepalive do WSL e do gateway Hermes.
- **Hermes como gestor:** comprovado no modelo local 27b, criando e acompanhando tarefas no motor.
- **Legado:** as 9 tarefas de fumaca do provedor ficaram canceladas em 22/12 com motivo registrado e backup do banco.
- **Proximos:** delegacao real do Hermes ao executor, acoes do painel, chegada do Codex (revisao entre familias) e adaptador do Telegram.
- **Acoes do dono no painel (23/12/2026):** `dashboard/painel_acoes.py` mostra por que o gate decidiu e permite aprovar, reabrir (+1 tentativa) e cancelar. Cada decisao exige Windows Hello (PIN ou biometria) na tela do PC (script embutido em `painel_acoes.py`, via `-EncodedCommand` e `powershell.exe` do diretorio de sistema); o resultado vem so do stdout do processo filho. O prompt mostra a acao, o id completo da tarefa e um codigo curto que a pagina exibe; a sessao da pagina e um cookie HttpOnly SameSite=Strict, com filas, taxas e recusas por sessao. O Approval do dono e assinado com HMAC (`gate_signing`, dominio proprio), exige `actor_id` `dono-painel` (nome reservado no registro de agentes) e destino `painel-local`, e nunca conta como revisao: o quality gate segue soberano. No celular, so leitura.
- **Proximo passo de seguranca:** os agentes ainda rodam na MESMA conta Windows do dono, entao conseguem ler o banco, a chave `gate.key` e os tokens de agente, e poderiam forjar linhas assinadas fora do painel. O Windows Hello protege o caminho do painel, nao o disco. Isolamento real exige rodar Hermes, Codex e executores em outra conta Windows (sem acesso a `%LOCALAPPDATA%` do dono), com o motor acessivel so por uma API local autenticada.
