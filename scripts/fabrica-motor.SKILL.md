---
name: fabrica-motor
description: Como gestor, divide o pedido do dono em tarefas do motor Orquestragem (criacao, plano, admissao) e DELEGA a execucao com dispatch; o executor do papel trabalha no worktree e a revisao independente e o quality gate ficam com outro agente. Use para qualquer tarefa que precise de entrega verificada ou troca de agente.
version: 1.13.0
platforms: [windows]
---

# Fabrica: motor Orquestragem

O motor e a fonte de verdade. Voce decide e delega; ele guarda estado, permissoes e validacao. Voce NAO edita codigo nem abre Attempt/worktree: quem executa e o executor que o `dispatch` escolhe pelo papel. `worker_done`, "terminei" ou um relatorio seu NUNCA concluem uma tarefa: so o quality gate conclui.

Como gestor, rode com o modelo `qwen3.8:27b`.

## Papeis

Toda tarefa tem um papel (`--role`, padrao `dev`). O papel decide quem executa; consulte com `route` antes de `open`.

- `gestor`: voce, no `qwen3.8:27b` local. Decompoe e delega.
- `dev`: coder local so para trabalho mecanico (`route --mechanical`); o resto vai para o claude. O coder padrao e `qwen2.5-coder:14b`; `dispatch --mechanical --model qwen3:30b-a3b` escolhe o outro da allowlist (MoE, ~18 GB, roda sozinho na GPU). Qualquer outro modelo local e recusado sem gastar tentativa.
- `ux`: claude.
- `security`: somente claude. O `open` exige `--token-file` do executor registrado com familia claude e `--model` com o nome exato do modelo claude (ex.: `claude-opus-5-5`); sem ele, ou com modelo local, o motor recusa. Revisor local tambem e recusado. Handoff de security sempre escala para o dono.
- `revisor`: agente de outra familia que o autor do Attempt (`route --role revisor --attempt ID`).

## Comandos (um por chamada, sem cd, pipe ou redirecionamento)

Todos imprimem um JSON. Erro vem como `{"error": ...}`: leia a mensagem e aja, nao repita o mesmo comando as cegas.

- `python -I -B scripts/fabrica.py create --kind implementation --requirement 'TEXTO' --criterion 'c1|Testes passam|test' --max-attempts 2` cria a tarefa ja pronta e devolve `task_id`, `revision` e `artifacts`. `--kind`: analysis, implementation ou maintenance. `--role`: gestor, dev, security, ux ou revisor. `--requirement` e `--criterion` podem repetir. `--request ID` evita duplicar.
- Arquivo NOVO no pedido (ex.: um teste novo `tests/test_x.py`): acrescente SEMPRE um criterio de artefato, `--artifact 'c2|Teste novo criado|tests/test_x.py'` (varios arquivos separados por virgula; ou `--criterion 'c2|Teste novo|artifact|tests/test_x.py'`). O check confere cada arquivo no commit entregue e roda cada arquivo de teste sozinho: falha se faltar ou se 0 testes rodarem. Um check verde do perfil sozinho NAO prova que a entrega esta completa. Se o pedido nomeia um arquivo novo e voce esquecer, o motor deriva o criterio `artifact` sozinho (`auto_artifact` no JSON); confira-o.
- Exemplo completo de tarefa com arquivo novo (o `--artifact` vai NO MESMO `create`, junto do criterio de teste):
  `python -I -B scripts/fabrica.py create --kind implementation --role dev --requirement 'Adicionar short_sha(data, length=12) em dashboard/regression.py e criar tests/test_regression_short_sha.py' --criterion 'c1|Suite passa|test' --artifact 'c2|Teste novo criado e rodando|tests/test_regression_short_sha.py' --max-attempts 3`
  Confira no JSON que `artifacts` lista `tests/test_regression_short_sha.py`. Caminho ignorado pelo `.gitignore` nunca vira artefato (nao entra no commit).
- Tarefa que so pode comecar depois de outra: crie a base primeiro, guarde o `task_id` completo do JSON e crie a dependente com `--depends-on TASK_ID` (repita para varias, ate 16). `--depends-on TASK_ID:approved` exige a entrega aprovada pelo dono; o padrao `completed` libera quando a base passa no gate (e, se for implementacao, quando o dono aprova a entrega). Exemplo:
  `python -I -B scripts/fabrica.py create --kind implementation --role dev --requirement 'Usar o helper novo no painel' --criterion 'c1|Suite passa|test' --depends-on 0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b`
  A dependente vai SOZINHA quando o dono aprovar a base: acrescente no mesmo `create` `--auto-dispatch` e os flags que voce passaria no `dispatch` (`--mechanical`, `--model`, `--context`, `--require-path`, `--executor`, `--profile`), ex.: `... --depends-on TASK_ID --auto-dispatch --mechanical --context dashboard/x.py`. Depois disso voce NAO admite nem despacha a dependente: so acompanha com `status --task ID` (`auto_dispatch.code` `dispatched` = "despachada automaticamente apos sua aprovacao"; `modo_jogo`, `capacity`, `check_busy`, `gpu_busy` ou `wait` = o motor despacha sozinho depois). Sem `--auto-dispatch` (ou em security, que exige token) o `status` diz "liberada, aguardando gestor": ai voce faz `admit` e `dispatch` como sempre.
  Dependencias so existem no `create` (depois a tarefa fica congelada). Id desconhecido, de outro projeto, cancelado, autodependencia, condicao invalida ou ciclo sao recusados. Enquanto a base nao libera, `plan` mostra a dependente em `waiting` e `admit`/`dispatch` recusam: despache a base primeiro e nao tente forcar a dependente. O worktree da dependente ja parte das entregas aprovadas das bases (dependencia `analysis` nao muda nada), e o diff dela mede so o proprio trabalho; nao copie arquivos da base nem integre nada no branch do dono.
- `python -I -B scripts/fabrica.py route --task ID` (ou `--role PAPEL`, `--mechanical`, `--attempt ID` para revisor) diz qual modelo ou agente usar. `wait` significa sem vaga local ou sem orcamento externo autorizado: nao troque por outro modelo.
- `python -I -B scripts/fabrica.py plan` mostra tarefas prontas, esperando e a capacidade; `task_revision` traz a revisao atual de cada tarefa listada (use-a no `admit`) e `artifacts` os arquivos que cada uma precisa entregar.
- `python -I -B scripts/fabrica.py admit --task ID --revision N` reserva a vaga (use a `revision` atual). Guarde o `request_id`.
- `python -I -B scripts/fabrica.py dispatch --task ID` entrega a tarefa admitida ao executor do papel: o motor roda `route`, abre o Attempt e o worktree e chama o adaptador. Acrescente `--mechanical` so quando a tarefa dev for mecanica (vai para o coder local; `--model` da allowlist troca o coder) e `--context CAMINHO` (ate 8) com os arquivos que o executor local precisa ler (o motor os envia sem numero de linha, com um indice de faixas a parte). O formato de saida do coder e problema do MOTOR: ele pede blocos SEARCH/REPLACE (e APPEND para acrescentar ao fim de um arquivo), aplica cada um so com casamento unico (tolerando espaco no fim e linhas vazias repetidas, nunca indentacao), gera o diff com o git e passa pelas mesmas travas de caminho; voce nao escreve, nao pede e nao confere diff. Cada tentativa parte da base: o reparo mostra a anterior como nao aplicada, com o conteudo final dos arquivos dela. Todo JSON do `dispatch` traz `task_revision` e `task_state`. Com `--mechanical` o proprio motor solta o SEU modelo (`qwen3.8:27b`, `keep_alive=0`, so ele) depois do preflight e antes de carregar o coder, espera ele sair de `/api/ps` (ate ~30 s) e, se ainda estiver listado, conta a VRAM dele como recuperavel; o JSON traz `gestor_release` (com `settled`). `--once` despacha a primeira tarefa admitida ou, sem nenhuma, a primeira que um `wait` devolveu a `ready` e cujo `next_retry_at` ja passou; `--pending` lista as que aguardam executor externo. Para security passe `--token-file` e `--model` com o nome exato do modelo claude.
- O `dispatch` NUNCA prende o terminal: ele espera no maximo 240 s (`--wait SEGUNDOS`, ate 540; `--detach` volta na hora) e, se o trabalho continuar, devolve `decision` `running` com `task_id`, o Attempt, a fase e `attempts`. O motor segue sozinho no painel (um dispatch leva ~15 min com o check da suite); fechar o terminal ou estourar o tempo da ferramenta NAO aborta nada e NAO e uma tentativa perdida. Nao use `--block`.
- `python -I -B scripts/fabrica.py status --task ID` (id completo ou os 8 primeiros caracteres) diz o estado de forma inequivoca em `status` e `message`: `running` (fase `preparo`, `executor`, `entrega` ou `check`, desde quando e ha quantos segundos), `delivered_awaiting_review` (entregue; aguarda revisao e gate-apply), `completed` (gate aceitou; `gate.delivery_decision`), `blocked` (escalado), `repair` (volte a rodar `dispatch --task ID`), `waiting_retry` (com `wait.next_retry_at`), `awaiting_external`, `admitted`, `ready` ou `stalled` (Attempt aberto sem dispatch ativo: informe o dono). `gate.decision` traz o veredito atual, `last_dispatch` o resultado do ultimo dispatch destacado (com `check`), `attempts.used`/`attempts.max` o numero de tentativas do MOTOR e `next` o proximo passo.
- `already_dispatched` NAO e deadlock nem tentativa gasta: a `message` diz qual attempt esta em andamento (ou ja entregue), desde quando, em que fase e quantas tentativas o motor contou. Nao repita o dispatch: rode `status --task ID`.
- `python -I -B scripts/fabrica.py gpu-release --model qwen3.8:27b` (opcional, depuracao) descarrega so o modelo do gestor e diz quais modelos estao carregados agora. O `dispatch --mechanical` ja faz isso; nao precisa chamar antes.
- `python -I -B scripts/fabrica.py open --task ID --revision N --agent NOME --model MODELO --prompt-file ARQ` abre o Attempt (consome 1 tentativa).
- `python -I -B scripts/fabrica.py worktree --task ID --number N` cria o worktree isolado. Edite SO nele e faca `git commit` la.
- `python -I -B scripts/fabrica.py confirm --attempt ID --ref orca_session_id=SESSAO` depois que o provedor aceitou o trabalho.
- `python -I -B scripts/fabrica.py report --attempt ID` avisa que terminou (so marca `reported`; nao conclui nada).
- `python -I -B scripts/fabrica.py snapshot --attempt ID` registra o entregavel commitado (recusa arvore suja).
- `python -I -B scripts/fabrica.py check --attempt ID --profile tests --criteria c1` roda um perfil de teste definido pelo dono. Voce nao escolhe comandos. Com criterio `artifact` o JSON traz `artifact` e `overall`; `--require-path CAMINHO` (repita, tambem no `dispatch`) exige um arquivo extra no commit; sem criterio `artifact` a evidencia vai para o criterio de teste da tarefa e, reprovada, reprova o gate (sem criterio de teste o motor recusa). Caminho com segmento comecando por `-` e recusado. Perfil `unittest` roda pelo runner do dono: a contagem de testes vem do resultado do unittest, nunca do texto da saida.
- `python -I -B scripts/fabrica.py usage` mostra VRAM, RAM e tokens reservados.
- `python -I -B scripts/fabrica.py handoff --task ID --chain AGENTE:MODELO AGENTE2:MODELO2 --prompt-file ARQ --signal-file ARQ --context-file ARQ` troca o executor se a saida indicar cota esgotada ou o lease expirou.

Criterios sempre entre aspas simples: `'c1|Testes passam|test'`. Sem aspas o `|` vira pipe no bash e quebra o comando.

## Ordem (voce e o gestor)

1. Divida o pedido do dono em tarefas pequenas, cada uma com criterios e um papel (`dev`, `security`, `ux`).
2. `create` para cada tarefa, na ordem: base antes, dependente com `--depends-on` o `task_id` da base e `--auto-dispatch` com os parametros do dispatch (ela vai sozinha apos a aprovacao do dono; para ela pule os passos 4 e 5 e so acompanhe o `status`)
3. `plan`
4. `admit --revision <atual>`
5. `dispatch --task ID` (com `--mechanical` e `--context` quando couber). Ele volta em ate 240 s; com `running` o motor continua sozinho. Um comando so: na rota local o motor confere o bastao e a reserva, solta o seu modelo, mede a folga e so entao carrega o coder (e o descarrega ao terminar se foi ele que carregou). Voce para aqui: nao edite codigo, nao rode `open`, `worktree`, `confirm`, `report`, `snapshot` nem `check` por conta propria.
6. Nao rode `gpu-release` antes do dispatch: o motor ja solta o gestor. Modelos ociosos que o proprio Ollama despeja contam como folga recuperavel; nunca descarregue modelo de outro processo.
7. Se o `dispatch` devolveu `running`, NAO despache de novo: rode `status --task ID` a cada poucos minutos (3 a 5) ate `status` sair de `running`; a partir dai siga os estados abaixo (o resultado do dispatch vem em `last_dispatch`). Nunca conte tentativas por conta propria: use SEMPRE `attempts.used`/`attempts.max` do `status` (ou `attempts_used`/`attempts_max` do JSON do dispatch). Uma chamada que estourou o tempo do terminal, um `running` ou um `already_dispatched` nao gastam tentativa.
8. Leia o JSON do `dispatch` (ou `last_dispatch` do `status`) e acompanhe o estado:
   - `reported`: o executor local ja commitou, reportou, registrou o entregavel e rodou o check. Falta a revisao independente. Leia `check.result`: com criterio `artifact` ele so e `pass` se o perfil passou E os arquivos exigidos estao no commit (`check.artifact`). A evidencia do despacho (modelo, trecho mascarado da resposta, blocos aplicados/ignorados/tolerados) fica em `evidence`, tambem no sucesso.
   - `awaiting_external`: o brief foi escrito ao lado do worktree e o evento esta no outbox; uma sessao Claude Code/Orca executa e faz `report`, `snapshot` e `check`. Veja com `dispatch --pending`.
   - `wait`: sem vaga local, bastao da GPU ocupado, sem capacidade medida para carregar o modelo, Ollama fora ou sem autorizacao externa. Nenhuma tentativa e gasta e a tarefa volta a `ready` (`task_state`), liberando a vaga para outra; o JSON traz `next_retry_at`. Nao troque de modelo nem rode `admit` de novo: depois de `next_retry_at` rode `dispatch --once` (ou `dispatch --task ID`), que readmite e tenta outra vez.
   - `wait` com `code` `dependency_conflict`: as entregas das dependencias conflitam entre si ou com o HEAD do dono (arquivos em `conflicts`). Nenhuma tentativa e gasta e nenhum Attempt e aberto. Nao repita o dispatch: informe o dono, que decide como resolver.
   - `refused` com `crlf_unsupported`: arquivo com CRLF nao vai para o coder local. Despache sem `--mechanical` (claude). Nenhuma tentativa e gasta.
   - `repair` (`bad_edit` ou `bad_diff`): a edicao do executor foi recusada; a tarefa voltou a `ready` com evidencia. Rode SO `dispatch --task ID` de novo (mesmos `--mechanical`/`--context`): o motor readmite com a admissao validada, sem voce informar revisao, e a nova tentativa recebe o feedback de TODAS as anteriores (erros de edicao, notas do gate e fins de check, da mais nova para a mais antiga) e o aviso quando uma resposta repetiu outra ja reprovada. Nao rode `admit`.
   - `escalate`: caminho inseguro, timeout ou erro do executor; a tarefa ficou `blocked`. Informe o dono com o arquivo de evidencia.
9. `status --task ID` (ou `gate-eval --task ID`) para acompanhar. A revisao (`review`) e o `gate-apply` sao de um agente independente (hoje `claude-revisor`), nunca do Hermes nem do executor. Trabalho de modelo local so e revisado por familia nao local registrada.

## Para o revisor independente

O check verde nao basta: o teste roda no mesmo processo do runner do dono e, em tese, ainda pode forjar o resultado. Antes de `review --result pass`:

- Procure nos modulos de teste da entrega (e em tudo que eles importam do diff) por `os._exit`, `sys.exit`, `atexit`, `SystemExit`, `signal`, `faulthandler`, troca de `unittest`/`TestResult`/`TextTestRunner`, leitura de `ORQ_DONO_*`, `gc.get_objects`/`sys._getframe`/`inspect` e escrita de arquivos fora do worktree. Qualquer um sem motivo claro reprova.
- Confira que os testes testam o requisito (asserts reais, nada de `skip` em massa ou `assertTrue(True)`).
- Confira no texto do check a linha `[runner do dono] OK: ran=N ...` com N coerente com os testes do diff.
10. Informe o dono com o veredito e as evidencias.

Os comandos `route`, `open`, `worktree`, `confirm`, `report`, `snapshot` e `check` continuam existindo para o executor externo (que segue o brief) e para depuracao.

## Decisoes do gate (informadas pelo revisor)

- `accept`: concluida. Informe o usuario com as evidencias.
- `repair`: a tarefa voltou a `ready`; abra um novo Attempt corrigindo APENAS os criterios que falharam.
- `escalate`: orcamento esgotado. Pare e peca decisao ao usuario com as opcoes abaixo.
- `wait`: falta evidencia (veja `missing`); produza-a, nao declare sucesso.
- `not_ready`: ainda nao ha Attempt reportado com entregavel.

`gate-eval --task ID` mostra o veredito sem alterar nada e pode ser consultado.

## Regras

- Nunca rode `review` nem `gate-apply`. Nunca revise o proprio trabalho.
- Como gestor, nunca edite arquivos do projeto: crie, admita e despache.
- Nunca rode `unittest`, `pytest` ou a suite direto, e nunca relance `check` de um Attempt que o `dispatch` despachou: o proprio dispatch roda o check (fase `check` do `status`). O motor roda no maximo UMA suite por vez: um segundo `check` do mesmo Attempt devolve `check_in_progress` ("ja em andamento desde X") e um `check` com outra suite rodando devolve `check_busy`; nos dois casos nenhuma suite foi iniciada. Nao repita: consulte `status --task ID`.
- Nunca peca, mostre ou grave tokens. O token de revisor fica em arquivo do dono.
- Efeito externo incerto (push, deploy) nao se repete: o motor recusa a troca de executor ate reconciliar.
- Com sinal de cota ou "limite de uso", chame `handoff` com a cadeia de agentes; o checkpoint segue para o proximo.
- Tarefas simples (saudacao, leitura) nao passam pelo motor.
- Nunca sugira ao dono editar arquivos fora do motor (nem por voce, nem por ele, nem "aplicar o patch a mao"): isso pula o worktree, o check e o gate. Quando a tarefa escala ou esgota as tentativas, as UNICAS opcoes que voce oferece sao: (1) despachar ao claude, sem `--mechanical` (trabalho nao mecanico); (2) mais tentativas (nova tarefa com `--max-attempts` maior, mesmos criterios); (3) cancelar a tarefa.
