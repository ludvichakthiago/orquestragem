# Admissao transacional P0.3

API task_admission.admit: project_id, task_id, expected_revision, request_id UUID e max_parallel. BEGIN IMMEDIATE serializa snapshot, validacao de dependencias, capacidade, CAS ready para running, evento e recibo em contract_admissions. Replay exato retorna recibo sem nova transicao; mesmo request_id com argumentos diferentes e recusado. O recibo representa a reserva original, nao autoriza repetir efeitos no provedor.

Controlador: action task_admit com task_id, expected_revision e request_id, limite fixo de uma vaga por projeto. running passa a representar tambem reserva sem executor. Queda apos commit preserva reserva ate tratamento explicito; nao ha liberacao por timeout.

Esta etapa nao cria Attempt, nao despacha agentes e nao substitui o caminho legado de chat. Politica global de recursos, worktrees e fencing de efeitos externos seguem pendentes. Ativacao da nova rota HTTP exige reinicio seguro posterior. Nenhuma tarefa operacional foi admitida pelos testes.

Verificacao final: 251 testes Python aprovados, incluindo sete de admissao; VRAM 7/7. Duas conexoes concorrentes com limite um produzem apenas um vencedor. Reabertura preserva recibo; falha apos transicao reverte reserva e evento. Todos os testes usaram SQLite temporario; banco operacional e tarefas existentes nao foram modificados.

Ativacao HTTP verificada em projeto temporario isolado: admissao 200, replay 200 com recibo identico e sem mutacao, segunda admissao sem vaga 400 mantendo ready, conflito de identidade 400. Duas tarefas de ensaio canceladas explicitamente ao terminar; nenhum Attempt ou agente criado. Pasta temporaria removida. Contratos anteriores, log e reviews preservados; integrity_check ok. Backup/recibo: %LOCALAPPDATA%/hermes/backups/admission-live/20261222-005542/verification.json. Painel reiniciado ocioso, PID 113432.
