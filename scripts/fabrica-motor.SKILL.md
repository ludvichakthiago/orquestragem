---
name: fabrica-motor
description: Conduz uma tarefa pelo motor Orquestragem (criacao, admissao, Attempt, worktree, entregavel e testes; a revisao independente e o quality gate ficam com outro agente). Use para qualquer tarefa que precise de entrega verificada ou troca de agente.
version: 1.2.0
platforms: [windows]
---

# Fabrica: motor Orquestragem

O motor e a fonte de verdade. Voce decide e delega; ele guarda estado, permissoes e validacao. `worker_done`, "terminei" ou um relatorio seu NUNCA concluem uma tarefa: so o quality gate conclui.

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
- `python -I -B scripts/fabrica.py open --task ID --revision N --agent NOME --model MODELO --prompt-file ARQ` abre o Attempt (consome 1 tentativa).
- `python -I -B scripts/fabrica.py worktree --task ID --number N` cria o worktree isolado. Edite SO nele e faca `git commit` la.
- `python -I -B scripts/fabrica.py confirm --attempt ID --ref orca_session_id=SESSAO` depois que o provedor aceitou o trabalho.
- `python -I -B scripts/fabrica.py report --attempt ID` avisa que terminou (so marca `reported`; nao conclui nada).
- `python -I -B scripts/fabrica.py snapshot --attempt ID` registra o entregavel commitado (recusa arvore suja).
- `python -I -B scripts/fabrica.py check --attempt ID --profile tests --criteria c1` roda um perfil de teste definido pelo dono. Voce nao escolhe comandos.
- `python -I -B scripts/fabrica.py usage` mostra VRAM, RAM e tokens reservados.
- `python -I -B scripts/fabrica.py handoff --task ID --chain AGENTE:MODELO AGENTE2:MODELO2 --prompt-file ARQ --signal-file ARQ --context-file ARQ` troca o executor se a saida indicar cota esgotada ou o lease expirou.

Criterios sempre entre aspas simples: `'c1|Testes passam|test'`. Sem aspas o `|` vira pipe no bash e quebra o comando.

## Ordem

1. `create`
2. `plan`
3. `admit --revision <atual>`
4. `route --task ID`, depois `open` com o agente e o modelo indicados
5. `worktree`
6. editar apenas no worktree
7. `git commit` no worktree
8. `confirm`
9. `report`
10. `snapshot`
11. `check --profile tests --criteria c1`
12. PARE. A revisao (`review`) e o `gate-apply` sao feitos por um agente independente, nunca pelo Hermes.

## Decisoes do gate (informadas pelo revisor)

- `accept`: concluida. Informe o usuario com as evidencias.
- `repair`: a tarefa voltou a `ready`; abra um novo Attempt corrigindo APENAS os criterios que falharam.
- `escalate`: orcamento esgotado. Pare e peca decisao ao usuario.
- `wait`: falta evidencia (veja `missing`); produza-a, nao declare sucesso.
- `not_ready`: ainda nao ha Attempt reportado com entregavel.

`gate-eval --task ID` mostra o veredito sem alterar nada e pode ser consultado.

## Regras

- Nunca rode `review` nem `gate-apply`. Nunca revise o proprio trabalho.
- Nunca rode a suite completa com timeout curto; use o comando `check`.
- Nunca peca, mostre ou grave tokens. O token de revisor fica em arquivo do dono.
- Efeito externo incerto (push, deploy) nao se repete: o motor recusa a troca de executor ate reconciliar.
- Com sinal de cota ou "limite de uso", chame `handoff` com a cadeia de agentes; o checkpoint segue para o proximo.
- Tarefas simples (saudacao, leitura) nao passam pelo motor.
