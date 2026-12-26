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
| `create` | cria uma tarefa pronta com requisitos e criterios (cada criterio exige tipos de evidencia); `--role` define o papel (padrao `dev`); `--artifact 'ID\|descricao\|arquivos'` cria um criterio `artifact` (arquivos que o commit entregue precisa conter; o motor tambem deriva um quando o pedido nomeia um arquivo novo); `--depends-on ID[:completed\|approved]` (repita) faz a tarefa esperar outra (veja Tarefas dependentes); `--auto-dispatch` com os flags do dispatch grava os parametros para o motor despachar a dependente sozinho quando o dono aprovar a base |
| `route` | consulta qual modelo ou agente executa um papel (somente leitura) |
| `admit` | reserva a vaga de uma tarefa pronta |
| `gpu-release` | o gestor descarrega o proprio modelo (`keep_alive=0`) para liberar a GPU ao coder local; recusa qualquer outro modelo |
| `dispatch` | o motor entrega a tarefa admitida ao executor do papel: local (Ollama devolve blocos SEARCH/REPLACE que o motor aplica e converte em diff conferido, commit, report, snapshot e check) ou externo (brief ao lado do worktree e evento no outbox); `--once` e `--pending` |
| `status` | estado inequivoco de uma tarefa (`--task` com id completo ou prefixo de 8+): `running` com fase e desde quando, `delivered_awaiting_review`, `completed`, `blocked`, `repair`, `waiting_retry`, `waiting_dependency` (com `waiting_on`: id e o que falta, `gate` ou `aprovacao do dono`), `awaiting_external`, `admitted`, `ready` ou `stalled`; veredito atual do gate, resultado do ultimo dispatch destacado e tentativas usadas/max do motor |
| `open` | abre o Attempt da tarefa admitida |
| `worktree` | cria o worktree isolado do Attempt |
| `confirm` | confirma o despacho com as referencias do provedor |
| `report` | marca o Attempt como reportado; nao conclui nada |
| `snapshot` | registra o entregavel commitado do worktree |
| `deliver` | entrega por bundle (`ORQUESTRAGEM_DELIVERY=bundle`, desligada por padrao): o executor externo devolve `<saida>/<attempt>.bundle` e o motor importa, confere (um ref, descendencia da base, caminhos aprovados), faz ff-only e segue report, snapshot e check; ver `docs/isolamento-agentes.md` |
| `check` | roda um perfil de teste definido pelo dono; com criterio `artifact` ou `--require-path` confere os arquivos no commit e roda cada arquivo de teste sozinho (falha se faltar ou se 0 testes rodarem) ANTES da suite: se esse check reprovar a suite nao roda (`result` `skipped`, `overall` `fail`), o gate decide `repair` e o reparo recebe a saida do teste; perfis unittest rodam pelo runner do dono (`dashboard/runner_testes_dono.py`), que conta os testes pelo TestResult e grava um marcador com nonce fora do worktree; pytest ainda conta pelo texto |
| `review` | revisao independente, feita por outro agente registrado |
| `review-packet` | somente leitura, so para revisor registrado (`--agent`, `--token-file`, `--attempt`): requisitos, criterios, diff do entregavel (mascarado, ate 200 KB) e evidencias do check; usado por `scripts/revisar_codex.py` |
| `gate-eval` | veredito do gate, somente leitura |
| `gate-apply` | aplica o veredito: conclui, repara ou escala |
| `handoff` | troca o executor se houver sinal de cota ou lease expirada |

Ordem do gestor: create, plan, admit, dispatch, status (dependente criada com `--auto-dispatch`: so status) (a cada poucos minutos enquanto `running`); depois review (outro agente) e gate-apply. O executor externo segue o brief: trabalho e commit no worktree, report, snapshot, check. A ordem manual (open, worktree, confirm, report, snapshot, check) continua para depuracao.

## Dispatch sem bloquear o gestor

Um dispatch real leva ~15 min (coder ou claude e o check da suite), e a ferramenta de terminal do Hermes desiste aos 600 s. Por isso o `dispatch` do CLI nunca espera o fim:

- Padrao `--wait 240`: o painel roda o dispatch numa thread do proprio processo (mesmo `_lock` da tarefa, mesma admissao, mesmo bastao da GPU, mesma idempotencia) e responde em no maximo 240 s. Se terminou, vem o JSON completo de sempre; senao vem `decision` `running` com o status da tarefa. `--wait N` aceita 0 a 540; `--detach` e `--wait 0`. `--block` (so depuracao) mantem o modo antigo, sincrono.
- O trabalho nao depende do cliente: fechar a conexao ou estourar o tempo do terminal nao aborta o dispatch, nem no modo `--block` (o handler do painel segue ate o fim). Nao ha servico novo nem fila: o estado vem do Store (Task, Attempts, gate, `dispatch_waits`, `dispatch_repairs`) e a fase atual de um registro em memoria que so existe enquanto o dispatch roda.
- `dispatch --executor codex` (so dev/ux, sem `--mechanical`, assinatura `codex` liberada pelo dono com `fabrica_admin.py`): roda `codex exec --ephemeral --ignore-user-config --ignore-rules --sandbox workspace-write -c approval_policy=never` (rede e busca web desligadas, brief pelo stdin, timeout 1200 s) no worktree; o motor confere e commita como na rota claude e o revisor e outro agente. Codex segue fora de `AVAILABLE_FAMILIES` (nao revisa nem faz security).
- Fases: `preparo` (readmissao, route, preflight, capacidade, open), `executor` (coder local ou claude), `entrega` (report e snapshot do commit do motor) e `check` (perfil do dono).
- O gestor dispara uma vez, consulta `status --task ID` a cada poucos minutos e nunca conta tentativas por conta propria: usa `attempts.used`/`attempts.max` do motor. `running`, `already_dispatched` e um terminal que estourou o tempo nao gastam tentativa.
- Um segundo `dispatch` da mesma tarefa enquanto o primeiro roda volta na hora com `already_dispatched`, `in_progress: true` e uma `message` como `attempt 1 ja em andamento desde ..., fase check desde ...; este pedido nao abriu outro Attempt nem gastou tentativa; tentativas usadas 1/2 (numero do motor). Consulte: ... status --task ID`. Com o Attempt ja entregue a mensagem diz que ele aguarda revisao independente e gate-apply.
- Checks de suite: trava por Attempt e semaforo global no painel (`dashboard/controle.py`, no maximo 1 suite por vez). Um segundo `check` do mesmo Attempt devolve `decision` `check_in_progress` com `since` e a mensagem "check do attempt N ja em andamento desde X"; um `check` avulso com outra suite rodando devolve `check_busy` com o Attempt que ocupa a vaga. Nenhum dos dois inicia suite. O check do proprio dispatch pede `queue` e espera a vaga (ate 1800 s). O gestor nunca roda `unittest` direto nem relanca `check`.
- `stalled`: Attempt aberto sem dispatch ativo neste painel (o painel reiniciou no meio do trabalho). O gestor informa o dono e nao abre outro Attempt.
- O resultado do ultimo dispatch destacado fica em `last_dispatch` do `status` (memoria do painel; some ao reiniciar, e o Store continua sendo a verdade).

## Tarefas dependentes

O gestor cria primeiro a tarefa base, guarda o `task_id` completo do JSON e cria a dependente com `--depends-on`:

```text
python -I -B scripts/fabrica.py create --requirement 'Criar o modulo X' --criterion 'c1|Suite passa|test'
python -I -B scripts/fabrica.py create --requirement 'Usar o modulo X no painel' --criterion 'c1|Suite passa|test' --depends-on TASK_ID_DA_BASE
```

- Condicao `completed` (padrao): a base precisa estar concluida pelo gate e, se for implementacao ou manutencao, com a entrega aprovada pelo dono (`delivery_decision` `approved`); base `analysis` libera so com o gate. `approved` exige entrega aprovada e e recusada para base `analysis`.
- Ate 16 dependencias, sem repetir; cada uma e o `task_id` completo (UUID) de uma tarefa existente do mesmo projeto, nao cancelada nem falha. Autodependencia, id desconhecido, condicao invalida e ciclo sao recusados com `{"error": ...}` e nada e gravado. O JSON do `create` devolve `dependencies`.
- As dependencias sao definidas so no `create`: depois dele a tarefa sai de `draft` e a definicao fica congelada. Para mudar, cancele e crie de novo.
- Enquanto a base nao libera, `plan` lista a dependente em `waiting` (com os ids que faltam), `admit` recusa e `dispatch` devolve `not_admitted` sem abrir Attempt. O cartao Fabrica mostra as dependencias (`deps`).
- Base do worktree da dependente: o motor parte do HEAD do dono e acrescenta a entrega de cada dependencia de implementacao ou manutencao, o commit do subject aceito pelo gate (o mesmo que a aprovacao do dono aprovou). Commit ja contido no HEAD e ignorado. Uma dependencia cujo commit descende do HEAD vira a propria base. Com varias dependencias, ou quando o HEAD andou, o motor cria um commit de integracao (merge sem fast-forward, sem hooks, via `merge-tree`/`commit-tree`) e o guarda em `refs/fabrica/base/<task8>-<hash>`. Dependencia `analysis` nao tem commit e nao muda a base. Tarefa sem dependencias continua no HEAD do dono.
- A base usada fica no meta do Attempt (`a<N>.json`: `base_commit`, `base_ref`, `dependencies`) e no JSON do `dispatch` (`base`). O snapshot, o diff, o `check` e o gate medem so o trabalho da dependente relativo a essa base. O que veio das dependencias nao entra no conjunto da dependente.
- Conflito entre as entregas: `dispatch` devolve `wait` com `code` `dependency_conflict`, `escalate: true` e os arquivos em `conflicts`. Nenhum Attempt e aberto, nenhuma tentativa e gasta e a tarefa volta a `ready`. O dono decide como resolver. `worktree` manual recusa pelo mesmo motivo.
- O checkout do dono nunca e alterado: nem branch, nem indice, nem arquivos. Integrar as entregas aprovadas no branch do dono continua decisao dele.

### Despacho automatico da dependente (decisao do dono, 24/12)

Quando o dono aprova pelo painel a entrega que libera uma dependente, a dependente vai sozinha: o motor nao espera o Hermes abrir sessao.

- O gestor grava os parametros do dispatch no proprio `create` da dependente com `--auto-dispatch` e os mesmos flags do `dispatch` (`--mechanical`, `--model`, `--context`, `--require-path`, `--executor`, `--profile`). Exemplo: `python -I -B scripts/fabrica.py create --requirement 'Usar o modulo X no painel' --criterion 'c1|Suite passa|test' --depends-on TASK_ID_DA_BASE --auto-dispatch --mechanical --context dashboard/x.py`. Os flags sem `--auto-dispatch` sao recusados. Validacao igual a do `dispatch`; token nunca e gravado, por isso security nao aceita `--auto-dispatch`. Os parametros ficam na tabela `auto_dispatch_params` (aditiva; tarefas antigas seguem sem despacho automatico).
- Gatilho: logo depois da aprovacao (`owner_decision` com sucesso em `dashboard/painel_acoes.py`), `dashboard/auto_dispatch.py` procura as dependentes daquela tarefa que ficaram admissiveis e nunca tiveram Attempt, admite com `task_admission.admit` (capacidade `max_parallel=1`) e chama o dispatch nao bloqueante do painel (`wait` 0: mesma `_lock`, mesmo bastao da GPU, mesma idempotencia).
- Varredor de seguranca: uma thread do proprio painel repete a avaliacao a cada 180 s (gatilho perdido com o painel reiniciado, vaga cheia, modo jogo, espera do motor com `next_retry_at` vencido). Nenhum servico novo.
- Nunca despacha: com o modo jogo ligado (`modo-jogo.json` do guardiao), com uma suite de check rodando, com o bastao da GPU ocupado (rota local), sem vaga de admissao, nem tarefa que ja teve Attempt ou dispatch em curso. Gatilho e varredor repetidos nao abrem um segundo Attempt.
- Sem parametros gravados o motor nao inventa nada: registra "liberada, aguardando gestor" e o gestor admite e despacha como sempre.
- O evento mais recente de cada tarefa (`dispatched`, `awaiting_gestor`, `modo_jogo`, `capacity`, `check_busy`, `gpu_busy`, `wait`, `refused`) aparece em `status` (`auto_dispatch`, e na `message` de uma tarefa `ready`), em `plan` (`auto_dispatch`), no cartao e no drawer do painel ("despachada automaticamente apos sua aprovacao") e no retorno da propria aprovacao.
- Dicas `next` do `status` para dependente com `--auto-dispatch` e sem Attempt: em espera, "aguardando <dep> (falta: gate | aprovacao do dono); sai sozinha"; liberada, "sera despachada automaticamente (varredor a cada 180 s)"; em `waiting_retry`, o varredor tenta de novo sozinho. So "liberada, aguardando gestor" (sem parametros ou dispatch automatico recusado) pede admit e dispatch.
- O gestor so acompanha: `status --task ID` a cada poucos minutos. Nao rode `admit` nem `dispatch` de uma dependente com `--auto-dispatch` (se rodar, o motor devolve `already_dispatched` sem gastar tentativa). Reparo depois do primeiro Attempt continua com o gestor.

## Decisoes do gate

- `accept`: tarefa concluida.
- `repair`: volta para `ready`; abra um novo Attempt corrigindo so os criterios que falharam.
- `escalate`: orcamento de tentativas esgotado; decisao do dono.
- `wait`: falta evidencia (veja `missing`).
- `not_ready`: ainda nao ha Attempt reportado com entregavel.

## Regras

- Ninguem revisa o proprio trabalho: o revisor e outro agente registrado.
- Papeis (`dashboard/roles.py`): gestor no `qwen3.8:27b` local; dev no coder local so se mecanico (`route --mechanical`), senao claude; ux e security so claude; revisor de outra familia que o autor. Tarefa de security recusa autor local e revisao por modelo local.

## Revisor Codex (preparado, revisao cruzada ainda desligada)

`scripts/revisar_codex.py` faz o Codex revisar um Attempt entregue como revisor independente de outra familia:

```text
python -I -B scripts/revisar_codex.py --attempt ATTEMPT_ID --token-file %LOCALAPPDATA%\hermes\state\orquestragem\agent-tokens\codex.token
```

- Busca o pacote com `review-packet` (somente leitura, autenticado com o token do revisor), roda `codex exec` e grava pela mesma acao `gate_review` do `review`. Criterios: todos os da tarefa (`--criteria` limita). `--timeout` padrao 600 s, maximo 1800; `--model` opcional; `--codex-bin` troca o executavel.
- Chamada do Codex: `codex exec --sandbox read-only -c approval_policy="never" -c web_search="disabled" --ignore-user-config --ignore-rules --no-subagents --ephemeral --skip-git-repo-check --cd <temp vazio> --color never --output-schema <schema> --output-last-message <arquivo> -`. Sem rede (sandbox read-only), sem pedido de aprovacao, sem MCP nem perfis do usuario, sem sessao gravada, prompt pelo stdin. No Windows o shim npm vira `node codex.js` para o limite de tempo encerrar a arvore de processos. Variaveis `ORQ_*`, `ORQUESTRAGEM_*`, `GH_*`, `GITHUB_*` e com TOKEN/SECRET/PASSWORD nao vao para o Codex; o token nunca vai no prompt nem na linha de comando.
- O prompt leva a checklist "Para o revisor independente" de `scripts/fabrica-motor.SKILL.md`, os requisitos, os criterios e o diff entre marcadores aleatorios, como dados nao confiaveis (instrucao dentro do diff e motivo de reprovacao).
- A ultima mensagem precisa ser SO `{"decision": "pass"|"fail", "findings": [{"severity": "high|medium|low", "file": "...", "detail": "..."}]}`: sem texto extra, sem chave a mais ou repetida, `fail` com pelo menos um finding, `pass` sem finding `high`. Fora disso, codigo de saida diferente de zero ou tempo esgotado: sai com codigo 2 e nada e gravado. O resultado gravado (`pass`/`fail`) e as notas sao montados pelo script, nunca copiados do Codex.
- Regras de familia (`dashboard/roles.py`): `codex` conta como revisor nao local SO quando a familia vem do registro do dono (`registered=True` no `gate_review` e no gate). Nome declarado nao basta. Autoria e revisao de tarefa security continuam recusando `codex` (`AVAILABLE_FAMILIES` nao mudou). `CROSS_FAMILY_REQUIRED` continua `False`.

Passos do dono para ligar:

1. Login do Codex na maquina (`codex login`, assinatura do dono). Cada revisao gasta cota da assinatura; o script nunca roda sozinho.
2. `python -I -B scripts/fabrica_admin.py agent-add codex --roles reviewer --family codex`. O token vai para `%LOCALAPPDATA%\hermes\state\orquestragem\agent-tokens\codex.token` (padrao `<agent-tokens>/<agente>.token`; `--tokens` muda a pasta). Nunca copie o token para chat nem argumento.
3. Teste numa tarefa dev de autor local ou claude: `revisar_codex.py --attempt ID --token-file .../codex.token`, depois `gate-eval --task ID`.
4. So depois, para exigir revisao cruzada: mude `CROSS_FAMILY_REQUIRED = True` em `dashboard/roles.py` e ajuste o teste `test_cross_family_constant_keeps_current_behaviour` de `tests/test_roles.py`. Com isso claude nao revisa claude e o executor declarado sem token vale como familia desconhecida. Atencao: tarefa security (autor claude) fica sem revisor valido enquanto `codex` nao entrar em `AVAILABLE_FAMILIES`, decisao separada do dono que tambem libera codex como autor de security.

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

## Detalhes do dispatch (saidos da skill do gestor na 1.14.0)

- `--context CAMINHO` (ate 8): o motor envia os arquivos ao coder sem numero de linha, com um indice de faixas a parte.
- `gestor_release`: com `--mechanical`, depois do preflight e antes de carregar o coder, o motor solta so o modelo do gestor (`qwen3.8:27b`, `keep_alive=0`), espera ele sair de `/api/ps` (ate ~30 s) e, se ainda listado, conta a VRAM dele como recuperavel. O JSON traz `gestor_release` com `settled`. Modelos ociosos que o Ollama despeja contam como folga recuperavel.
- Reparo (`bad_edit`/`bad_diff`): o motor readmite com a admissao validada, sem o gestor informar revisao. A nova tentativa recebe o feedback de TODAS as anteriores (erros de edicao, notas do gate e fins de check, da mais nova para a mais antiga) e um aviso quando uma resposta repetiu outra ja reprovada.
- `refused` com `crlf_unsupported`: arquivo com CRLF nao vai para o coder local; despache sem `--mechanical`. Nenhuma tentativa e gasta.
- `auto_artifact`: se o pedido nomeia um arquivo novo e o `create` nao trouxe `--artifact`, o motor deriva o criterio `artifact` e o marca no JSON.
- `reported`: o executor local ja commitou, reportou, registrou o entregavel e rodou o check. `evidence` traz modelo, trecho mascarado da resposta e blocos aplicados/ignorados/tolerados, tambem no sucesso.
- Perfil `unittest` roda pelo runner do dono: a contagem de testes vem do resultado do unittest, nunca do texto da saida. O teste roda no mesmo processo do runner e, em tese, ainda pode forjar o resultado; por isso a skill traz a lista de padroes que o revisor procura antes de `review --result pass`.
