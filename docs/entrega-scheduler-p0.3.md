# P0.3: consulta de admissao por dependencias

O scheduler le um snapshot do catalogo, valida o grafo do projeto e calcula tarefas prontas, dependencias pendentes e vagas disponiveis. Ciclos e referencias a outro projeto sao recusados. Dependencia completed exige tarefa concluida com decisao approved ou not_applicable; dependencia approved exige approved.

Tarefas running e validating ocupam vaga. Tarefas blocked com tentativa preparada, despachada, running ou unknown tambem ocupam vaga, mesmo com lease expirado. Nenhuma incerteza libera nova execucao. O resultado tem ordem deterministica e lista deferred para candidatas sem vaga.

API task_scheduler.plan(store, project_id, max_parallel=1). O painel oferece action task_plan com limite conservador de uma vaga. A consulta nao muda estados, nao inicia agentes e nao cria worktrees. Sua resposta e uma previa: um futuro dispatcher precisara rever admissao dentro da transacao antes de produzir efeitos externos. Nao ha garantia de exclusao concorrente de despacho nesta etapa.

P0.2 permanece parcial quanto a substituicao de executor e contexto integral independente do provedor. P0.3 permanece parcial quanto a admissao transacional, isolamento de worktrees e integracao concorrente. Avaliacao do Qwen3 32B foi registrada em pendencias-modelos-locais.md para depois.

Verificacao final: 242 testes Python aprovados, incluindo oito de scheduler; VRAM 7/7. action task_plan exercitada pelo controlador sobre o banco operacional e catalogo comparado sem alteracao. Nenhum despacho ou reinicio realizado. A rota no processo HTTP ativo aguarda reinicio seguro; a consulta nao aplica limite a caminhos de despacho antigos.

Ativacao ao vivo confirmada: painel reiniciado ocioso com backup, PID 117024. POST task_plan HTTP 200 e Cache-Control no-store, resposta identica ao calculo sobre catalogo persistido; origem externa 403 e health 200. Resultado ready vazio/capacity zero preserva vagas ocupadas por tarefas em validating; nenhum despacho ocorreu. Todas as tabelas (incluindo checkpoints) e fontes comparadas identicas, integrity_check ok. Recibo: %LOCALAPPDATA%/hermes/backups/scheduler-live/20261222-004938/verification.json.
