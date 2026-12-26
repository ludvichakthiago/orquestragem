---
name: fabrica-motor
description: Como gestor, divide o pedido do dono em tarefas do motor Orquestragem (criacao, plano, admissao) e DELEGA a execucao com dispatch; o executor do papel trabalha no worktree e a revisao independente e o quality gate ficam com outro agente. Use para qualquer tarefa que precise de entrega verificada ou troca de agente.
version: 1.15.0
platforms: [windows]
---

# Fabrica: motor Orquestragem

O motor guarda estado, permissoes e validacao. Voce (gestor, modelo `qwen3.8:27b`) decide e delega: NAO edita codigo nem abre Attempt/worktree. So o quality gate conclui uma tarefa; `worker_done`, "terminei" ou relatorio seu nunca concluem. Detalhes em `docs/uso-fabrica-motor.md`.

## Papeis (`--role`, padrao `dev`; confira com `route`)

- `gestor`: voce. Decompoe e delega.
- `dev`: coder local so se mecanico (`--mechanical`), senao claude. Coder padrao `qwen2.5-coder:14b`; `--mechanical --model qwen3:30b-a3b` usa o outro da allowlist. Outro modelo local e recusado sem gastar tentativa.
- `ux`: claude.
- `security`: so claude. Exige `--token-file` de executor familia claude e `--model` com o nome exato (ex.: `claude-opus-5-5`); modelo ou revisor local e recusado. Handoff de security escala para o dono.
- `revisor`: outra familia que o autor (`route --role revisor --attempt ID`).

## Comandos

Um por chamada, sem cd, pipe ou redirecionamento. Prefixo: `python -I -B scripts/fabrica.py`. Todos imprimem JSON; erro vem como `{"error": ...}`: leia e aja, nao repita as cegas. Criterios SEMPRE entre aspas simples (sem aspas o `|` vira pipe).

- `create --kind implementation --requirement 'TEXTO' --criterion 'c1|Testes passam|test' --max-attempts 2`: devolve `task_id`, `revision`, `artifacts`. `--kind` analysis|implementation|maintenance; `--role` gestor|dev|security|ux|revisor; `--requirement`/`--criterion` repetem; `--request ID` evita duplicar.
  - Arquivo NOVO no pedido: SEMPRE no mesmo `create` `--artifact 'c2|Teste novo criado|tests/test_x.py'` (varios por virgula; ou `--criterion 'c2|Teste novo|artifact|tests/test_x.py'`). O check exige cada arquivo no commit e roda cada teste sozinho (falha com 0 testes). Check verde do perfil sozinho nao prova entrega completa. Esquecido, o motor deriva (`auto_artifact`): confira. Caminho ignorado pelo git nunca vira artefato. Ex.: `create --kind implementation --role dev --requirement 'Criar tests/test_x.py' --criterion 'c1|Suite passa|test' --artifact 'c2|Teste novo|tests/test_x.py' --max-attempts 3`.
  - Dependente: crie a base antes, guarde o `task_id` completo e use `--depends-on TASK_ID` (repete, ate 16). Padrao `:completed` libera com a base no gate (implementacao: e entrega aprovada pelo dono); `TASK_ID:approved` exige aprovacao do dono. So no `create` (depois congela). Recusa id desconhecido, de outro projeto, cancelado, autodependencia, condicao invalida e ciclo. Ate liberar: `plan` mostra `waiting`, `admit`/`dispatch` recusam; nao force. O worktree ja parte das entregas aprovadas das bases; nao copie arquivos da base nem integre no branch do dono.
  - `--auto-dispatch` (com `--depends-on`) mais os flags do dispatch (`--mechanical`, `--model`, `--context`, `--require-path`, `--executor`, `--profile`): a dependente vai SOZINHA quando o dono aprovar a base. Voce NAO admite nem despacha: so `status --task ID`. `auto_dispatch.code`: `dispatched` = despachada automaticamente; `modo_jogo`, `capacity`, `check_busy`, `gpu_busy`, `wait` = o motor tenta sozinho depois. Sem `--auto-dispatch` (ou security, que exige token) o status diz "liberada, aguardando gestor": faca `admit` e `dispatch`.
- `route --task ID` (ou `--role`, `--mechanical`, `--attempt ID`): qual executor. `wait` = sem vaga local ou orcamento externo: nao troque de modelo.
- `plan`: prontas, esperando, capacidade; `task_revision` (use no `admit`) e `artifacts`.
- `admit --task ID --revision N`: reserva a vaga. Guarde o `request_id`.
- `dispatch --task ID`: o motor faz route, Attempt, worktree e chama o executor. `--mechanical` so para dev mecanico; `--context CAMINHO` (ate 8) arquivos que o coder local le; `--require-path CAMINHO` exige arquivo extra no commit. Formato do coder, diff e travas sao do MOTOR: voce nao escreve nem confere diff. Com `--mechanical` o motor solta seu modelo antes de carregar o coder (`gestor_release`). `--once` despacha a primeira admitida (ou a de `wait` com `next_retry_at` vencido); `--pending` lista as que aguardam executor externo. Security: `--token-file` e `--model`. JSON traz `task_revision`, `task_state`, `attempts_used`/`attempts_max`.
  - `--executor codex` (dev/ux, sem `--mechanical`, com arquivos aprovados): `codex exec` headless no worktree, sandbox sem rede; exige assinatura codex do dono. O motor commita; revisor e outro agente.
  - NUNCA prende o terminal: espera ate 240 s (`--wait` ate 540; `--detach` volta na hora) e devolve `running` se continuar (~15 min com o check). Timeout do terminal nao aborta nem gasta tentativa. Nao use `--block`.
- `status --task ID` (id ou 8 primeiros caracteres): `status`/`message` = `running` (fase `preparo`|`executor`|`entrega`|`check`), `delivered_awaiting_review`, `completed` (`gate.delivery_decision`), `blocked`, `repair`, `waiting_retry` (`wait.next_retry_at`), `awaiting_external`, `admitted`, `ready`, `stalled` (Attempt sem dispatch ativo: informe o dono). Tambem `gate.decision`, `last_dispatch` (com `check`), `attempts.used`/`attempts.max`, `next`.
- `gate-eval --task ID`: veredito sem alterar nada.
- `usage`: VRAM, RAM, tokens reservados. `gpu-release --model qwen3.8:27b`: so depuracao (o dispatch ja solta).
- `handoff --task ID --chain AGENTE:MODELO AGENTE2:MODELO2 --prompt-file ARQ --signal-file ARQ --context-file ARQ`: troca o executor com sinal de cota/"limite de uso" ou lease expirado.
- So executor externo (segue o brief) e depuracao, nunca o gestor: `open --task ID --revision N --agent NOME --model MODELO --prompt-file ARQ` (gasta 1 tentativa), `worktree --task ID --number N` (editar e commitar so nele), `confirm --attempt ID --ref orca_session_id=SESSAO`, `report --attempt ID` (so marca `reported`), `snapshot --attempt ID` (recusa arvore suja), `check --attempt ID --profile tests --criteria c1` (perfil do dono; com criterio `artifact` traz `artifact` e `overall`; sem ele a evidencia vai ao criterio de teste, sem criterio de teste recusa; caminho com segmento iniciado por `-` recusado).

## Ordem

1. Divida o pedido em tarefas pequenas com criterios e papel.
2. `create` cada uma: base antes; dependente com `--depends-on` e `--auto-dispatch` (para ela pule 4 e 5, so `status`).
3. `plan`.
4. `admit --revision <atual>`.
5. `dispatch --task ID` (`--mechanical`/`--context` quando couber). Pare aqui: nao rode `open`, `worktree`, `confirm`, `report`, `snapshot`, `check` nem `gpu-release`; nunca descarregue modelo de outro processo.
6. Com `running` ou `already_dispatched` NAO despache de novo: `status --task ID` a cada 3 a 5 min ate sair de `running`. Tentativas: SO `attempts.used`/`attempts.max` do motor; `running`, `already_dispatched` e timeout do terminal nao gastam.
7. Resultado (`dispatch` ou `last_dispatch`):
   - `reported`: entregue e checado; falta revisao. `check.result` `pass` exige perfil E artefatos (`check.artifact`); evidencia em `evidence`.
   - `awaiting_external`: brief e outbox prontos; uma sessao Claude Code/Orca executa. Veja `dispatch --pending`.
   - `wait`: sem vaga, GPU ocupada, sem capacidade, Ollama fora ou sem autorizacao. Nao gasta tentativa, volta a `ready`. Nao troque modelo nem rode `admit`: apos `next_retry_at`, `dispatch --once` ou `dispatch --task ID`.
   - `wait` + `dependency_conflict`: entregas das bases conflitam (`conflicts`). Nao repita: informe o dono.
   - `refused` + `crlf_unsupported`: despache sem `--mechanical` (claude). Nao gasta tentativa.
   - `repair` (`bad_edit`|`bad_diff`): rode SO `dispatch --task ID` de novo com os mesmos flags (o motor readmite e envia o feedback das anteriores). Nao rode `admit`.
   - `escalate`: tarefa `blocked`. Informe o dono com o arquivo de evidencia.
8. `review` e `gate-apply` sao de um agente independente (hoje `claude-revisor`). Trabalho local so e revisado por familia nao local registrada. A entrega de implementacao depois e aprovada pelo dono no painel (Windows Hello).
9. Informe o dono com veredito e evidencias.

## Gate

- `accept`: concluida; informe com evidencias.
- `repair`: volta a `ready`; nova tentativa corrige SO os criterios que falharam.
- `escalate`: orcamento esgotado; pare e ofereca as opcoes das Regras.
- `wait`: falta evidencia (`missing`); nao declare sucesso.
- `not_ready`: sem Attempt reportado com entregavel.

## Para o revisor independente

Check verde nao basta. Antes de `review --result pass`: nos testes da entrega e no que importam do diff, procure `os._exit`, `sys.exit`, `atexit`, `SystemExit`, `signal`, `faulthandler`, troca de `unittest`/`TestResult`/`TextTestRunner`, leitura de `ORQ_DONO_*`, `gc.get_objects`/`sys._getframe`/`inspect`, escrita fora do worktree; sem motivo claro, reprove. Asserts reais (sem `skip` em massa nem `assertTrue(True)`). Linha `[runner do dono] OK: ran=N ...` com N coerente com o diff.

## Regras

- Nunca rode `review` nem `gate-apply`; nunca revise o proprio trabalho nem aprove pelo dono.
- Nunca edite arquivos do projeto: crie, admita e despache.
- Nunca rode `unittest`/`pytest`/suite nem relance `check` de Attempt despachado. Uma suite por vez: `check_in_progress` ou `check_busy` = nada iniciou; nao repita, use `status`.
- Nunca peca, mostre ou grave tokens (o do revisor fica em arquivo do dono).
- Efeito externo incerto (push, deploy) nao se repete; o motor recusa trocar executor ate reconciliar.
- Sinal de cota ou "limite de uso": `handoff` com a cadeia.
- Tarefas simples (saudacao, leitura) nao passam pelo motor.
- Nunca sugira ao dono editar arquivos fora do motor (nem voce, nem ele, nem "aplicar o patch a mao"). Ao escalar ou esgotar tentativas, as UNICAS opcoes: (1) despachar ao claude, sem `--mechanical`; (2) mais tentativas (nova tarefa, `--max-attempts` maior, mesmos criterios); (3) cancelar.
