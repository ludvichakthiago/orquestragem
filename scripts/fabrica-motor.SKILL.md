---
name: fabrica-motor
description: Conduz uma tarefa pelo motor Orquestragem (admissao, Attempt, worktree, entregavel, testes, revisao independente e quality gate). Use para qualquer tarefa que precise de entrega verificada ou troca de agente.
version: 1.0.0
platforms: [windows]
---

# Fabrica: motor Orquestragem

O motor e a fonte de verdade. Voce decide e delega; ele guarda estado, permissoes e validacao. `worker_done`, "terminei" ou um relatorio seu NUNCA concluem uma tarefa: so o quality gate conclui.

## Comandos (um por chamada, sem cd, pipe ou redirecionamento)

Todos imprimem um JSON. Erro vem como `{"error": ...}`: leia a mensagem e aja, nao repita o mesmo comando as cegas.

- `python -I -B scripts/fabrica.py plan` mostra tarefas prontas, esperando e a capacidade.
- `python -I -B scripts/fabrica.py create --kind implementation --requirement "TEXTO" --criterion "c1|Descricao|test" --max-attempts 2` cria a tarefa ja pronta e devolve `task_id` e `revision`.
- `python -I -B scripts/fabrica.py admit --task ID --revision N` reserva a vaga. Guarde o `request_id`.
- `python -I -B scripts/fabrica.py open --task ID --revision N --agent NOME --model MODELO --prompt-file ARQ` abre o Attempt (consome 1 tentativa).
- `python -I -B scripts/fabrica.py worktree --task ID --number N` cria o worktree isolado. Trabalhe SO nele e faca `git commit`.
- `python -I -B scripts/fabrica.py confirm --attempt ID --ref orca_session_id=SESSAO` depois que o provedor aceitou o trabalho.
- `python -I -B scripts/fabrica.py report --attempt ID` avisa que terminou (so marca `reported`; nao conclui nada).
- `python -I -B scripts/fabrica.py snapshot --attempt ID` registra o entregavel commitado (recusa arvore suja).
- `python -I -B scripts/fabrica.py check --attempt ID --profile tests --criteria c1` roda um perfil de teste definido pelo dono. Voce nao escolhe comandos.
- `python -I -B scripts/fabrica.py review --agent REVISOR --token-file ARQ --attempt ID --result pass --criteria c1 --notes-file ARQ` e feito por OUTRO agente, nunca por quem executou.
- `python -I -B scripts/fabrica.py gate-eval --task ID` veredito sem alterar nada. `gate-apply --task ID` aplica.
- `python -I -B scripts/fabrica.py handoff --task ID --chain AGENTE:MODELO AGENTE2:MODELO2 --prompt-file ARQ --signal-file ARQ --context-file ARQ` troca o executor se a saida indicar cota esgotada ou o lease expirou.
- `python -I -B scripts/fabrica.py usage` mostra VRAM, RAM e tokens reservados.

## Ordem

create, plan, admit, open, worktree, (trabalho e commit), confirm, report, snapshot, check, review por outro agente, gate-apply.

## Decisoes do gate

- `accept`: concluida. Informe o usuario com as evidencias.
- `repair`: o gate devolveu a tarefa a `ready`; abra um novo Attempt corrigindo APENAS os criterios que falharam.
- `escalate`: orcamento esgotado. Pare e peca decisao ao usuario.
- `wait`: falta evidencia (veja `missing`); produza-a, nao declare sucesso.
- `not_ready`: ainda nao ha Attempt reportado com entregavel.

## Regras

- Nunca revise o proprio trabalho. O revisor deve ser outro agente registrado.
- Nunca peca, mostre ou grave tokens. O token de revisor fica em arquivo do dono.
- Efeito externo incerto (push, deploy) nao se repete: o motor recusa a troca de executor ate reconciliar.
- Com sinal de cota ou "limite de uso", chame `handoff` com a cadeia de agentes; o checkpoint segue para o proximo.
- Tarefas simples (saudacao, leitura) nao passam pelo motor.
