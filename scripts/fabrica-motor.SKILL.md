---
name: fabrica-motor
description: Como gestor, divide o pedido do dono em tarefas do motor Orquestragem (criacao, plano, admissao) e DELEGA a execucao com dispatch; o executor do papel trabalha no worktree e a revisao independente e o quality gate ficam com outro agente. Use para qualquer tarefa que precise de entrega verificada ou troca de agente.
version: 1.4.0
platforms: [windows]
---

# Fabrica: motor Orquestragem

O motor e a fonte de verdade. Voce decide e delega; ele guarda estado, permissoes e validacao. Voce NAO edita codigo nem abre Attempt/worktree: quem executa e o executor que o `dispatch` escolhe pelo papel. `worker_done`, "terminei" ou um relatorio seu NUNCA concluem uma tarefa: so o quality gate conclui.

Como gestor, rode com o modelo `qwen3.8:27b`.

## Papeis

Toda tarefa tem um papel (`--role`, padrao `dev`). O papel decide quem executa; consulte com `route` antes de `open`.

- `gestor`: voce, no `qwen3.8:27b` local. Decompoe e delega.
- `dev`: `qwen2.5-coder:14b` local so para trabalho mecanico (`route --mechanical`); o resto vai para o claude.
- `ux`: claude.
- `security`: somente claude. O `open` exige `--token-file` do executor registrado com familia claude e `--model` com o nome exato do modelo claude (ex.: `claude-opus-5-5`); sem ele, ou com modelo local, o motor recusa. Revisor local tambem e recusado. Handoff de security sempre escala para o dono.
- `revisor`: agente de outra familia que o autor do Attempt (`route --role revisor --attempt ID`).

## Comandos (um por chamada, sem cd, pipe ou redirecionamento)

Todos imprimem um JSON. Erro vem como `{"error": ...}`: leia a mensagem e aja, nao repita o mesmo comando as cegas.

- `python -I -B scripts/fabrica.py create --kind implementation --requirement 'TEXTO' --criterion 'c1|Testes passam|test' --max-attempts 2` cria a tarefa ja pronta e devolve `task_id` e `revision`. `--kind`: analysis, implementation ou maintenance. `--role`: gestor, dev, security, ux ou revisor. `--requirement` e `--criterion` podem repetir. `--request ID` evita duplicar.
- `python -I -B scripts/fabrica.py route --task ID` (ou `--role PAPEL`, `--mechanical`, `--attempt ID` para revisor) diz qual modelo ou agente usar. `wait` significa sem vaga local ou sem orcamento externo autorizado: nao troque por outro modelo.
- `python -I -B scripts/fabrica.py plan` mostra tarefas prontas, esperando e a capacidade.
- `python -I -B scripts/fabrica.py admit --task ID --revision N` reserva a vaga (use a `revision` atual). Guarde o `request_id`.
- `python -I -B scripts/fabrica.py gpu-release --model qwen3.8:27b` descarrega o SEU modelo (`keep_alive=0`) para o coder local caber na GPU. So aceita o modelo do gestor; nunca descarregue outro modelo.
- `python -I -B scripts/fabrica.py dispatch --task ID` entrega a tarefa admitida ao executor do papel: o motor roda `route`, abre o Attempt e o worktree e chama o adaptador. Acrescente `--mechanical` so quando a tarefa dev for mecanica (vai para o `qwen2.5-coder:14b` local) e `--context CAMINHO` (ate 8) com os arquivos que o executor local precisa ler. `--once` despacha a primeira tarefa admitida; `--pending` lista as que aguardam executor externo. Para security passe `--token-file` e `--model` com o nome exato do modelo claude.
- `python -I -B scripts/fabrica.py open --task ID --revision N --agent NOME --model MODELO --prompt-file ARQ` abre o Attempt (consome 1 tentativa).
- `python -I -B scripts/fabrica.py worktree --task ID --number N` cria o worktree isolado. Edite SO nele e faca `git commit` la.
- `python -I -B scripts/fabrica.py confirm --attempt ID --ref orca_session_id=SESSAO` depois que o provedor aceitou o trabalho.
- `python -I -B scripts/fabrica.py report --attempt ID` avisa que terminou (so marca `reported`; nao conclui nada).
- `python -I -B scripts/fabrica.py snapshot --attempt ID` registra o entregavel commitado (recusa arvore suja).
- `python -I -B scripts/fabrica.py check --attempt ID --profile tests --criteria c1` roda um perfil de teste definido pelo dono. Voce nao escolhe comandos.
- `python -I -B scripts/fabrica.py usage` mostra VRAM, RAM e tokens reservados.
- `python -I -B scripts/fabrica.py handoff --task ID --chain AGENTE:MODELO AGENTE2:MODELO2 --prompt-file ARQ --signal-file ARQ --context-file ARQ` troca o executor se a saida indicar cota esgotada ou o lease expirou.

Criterios sempre entre aspas simples: `'c1|Testes passam|test'`. Sem aspas o `|` vira pipe no bash e quebra o comando.

## Ordem (voce e o gestor)

1. Divida o pedido do dono em tarefas pequenas, cada uma com criterios e um papel (`dev`, `security`, `ux`).
2. `create` para cada tarefa
3. `plan`
4. `admit --revision <atual>`
5. Tarefa dev mecanica (vai para o coder local): rode `gpu-release --model qwen3.8:27b` para soltar a GPU antes do dispatch. O motor so carrega o coder com o bastao da GPU e o descarrega ao terminar se foi ele que carregou.
6. `dispatch --task ID` (com `--mechanical` e `--context` quando couber). Voce para aqui: nao edite codigo, nao rode `open`, `worktree`, `confirm`, `report`, `snapshot` nem `check` por conta propria. Depois do admit/dispatch, solte a GPU (`gpu-release`) se ainda estiver com o modelo carregado.
7. Leia o JSON do `dispatch` e acompanhe o estado:
   - `reported`: o executor local ja commitou, reportou, registrou o entregavel e rodou o check. Falta a revisao independente.
   - `awaiting_external`: o brief foi escrito ao lado do worktree e o evento esta no outbox; uma sessao Claude Code/Orca executa e faz `report`, `snapshot` e `check`. Veja com `dispatch --pending`.
   - `wait`: sem vaga local, bastao da GPU ocupado, sem capacidade medida para carregar o modelo, Ollama fora ou sem autorizacao externa. Nenhuma tentativa e gasta. Nao troque de modelo; solte a GPU (`gpu-release`) ou tente depois.
   - `refused` com `crlf_unsupported`: arquivo com CRLF nao vai para o coder local. Despache sem `--mechanical` (claude). Nenhuma tentativa e gasta.
   - `repair`: o diff do executor foi recusado; a tarefa voltou a `ready` com evidencia. Rode `admit` e `dispatch` de novo.
   - `escalate`: caminho inseguro, timeout ou erro do executor; a tarefa ficou `blocked`. Informe o dono com o arquivo de evidencia.
8. `gate-eval --task ID` para acompanhar. A revisao (`review`) e o `gate-apply` sao de um agente independente (hoje `claude-revisor`), nunca do Hermes nem do executor. Trabalho de modelo local so e revisado por familia nao local registrada.
9. Informe o dono com o veredito e as evidencias.

Os comandos `route`, `open`, `worktree`, `confirm`, `report`, `snapshot` e `check` continuam existindo para o executor externo (que segue o brief) e para depuracao.

## Decisoes do gate (informadas pelo revisor)

- `accept`: concluida. Informe o usuario com as evidencias.
- `repair`: a tarefa voltou a `ready`; abra um novo Attempt corrigindo APENAS os criterios que falharam.
- `escalate`: orcamento esgotado. Pare e peca decisao ao usuario.
- `wait`: falta evidencia (veja `missing`); produza-a, nao declare sucesso.
- `not_ready`: ainda nao ha Attempt reportado com entregavel.

`gate-eval --task ID` mostra o veredito sem alterar nada e pode ser consultado.

## Regras

- Nunca rode `review` nem `gate-apply`. Nunca revise o proprio trabalho.
- Como gestor, nunca edite arquivos do projeto: crie, admita e despache.
- Nunca rode a suite completa com timeout curto; use o comando `check`.
- Nunca peca, mostre ou grave tokens. O token de revisor fica em arquivo do dono.
- Efeito externo incerto (push, deploy) nao se repete: o motor recusa a troca de executor ate reconciliar.
- Com sinal de cota ou "limite de uso", chame `handoff` com a cadeia de agentes; o checkpoint segue para o proximo.
- Tarefas simples (saudacao, leitura) nao passam pelo motor.
