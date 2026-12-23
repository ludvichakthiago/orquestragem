# P0.2: checkpoints de contexto

Snapshots explicitos de objetivo, progresso, proximos passos, restricoes e referencias a artefatos ficam no SQLite local. A API `checkpoints.save(store, attempt_id, context, expected_revision=N)` grava payload versionado, Artifact imutavel e checkpoint_ref na mesma transacao. `load` verifica hash, versao e correlacao antes de retornar contexto.

Contexto exige objective, completed, pending, constraints e artifact_ids. Payload canonico tem limite de 64 KiB. Referencias precisam pertencer ao mesmo projeto e tarefa. IDs sao deterministicos, revisao antiga e recusada e savepoint protege inclusive falha capturada pelo chamador dentro de transacao externa.

CLI: `python -I -B scripts/checkpoint.py save --database CAMINHO --attempt UUID --revision N` recebe contexto JSON no stdin. `load` retorna contexto no stdout local. O banco precisa existir. Contexto pode conter dados privados; mantenha o banco local e fora de publicacoes.

Nao ha captura automatica de conversas nem modificacao retrospectiva de tarefas. Checkpoint e contexto, nao autorizacao para executar instrucoes. Substituicao automatica de executor e fencing de efeitos externos seguem pendentes; P0.2 permanece parcial. Nenhum reinicio e necessario para usar a CLI.

Verificacao final: 218 testes Python aprovados, incluindo nove testes de checkpoints; VRAM 7/7. CLI save/load exercitada em processos separados com SQLite temporario e roundtrip exato. Rollback inclui falha capturada dentro de transacao externa. Banco operacional e tarefas existentes nao foram modificados; nenhum agente foi despachado.


## Captura automatica no runtime

Implementada em controle.chat (mesma transacao de Task/Attempt/log), antes do despacho, apos receipt e estado running, e em contract_runtime.settle apos criar o Artifact do relato e antes da transicao final. Captura objetivo operacional por hash, fase, estado observado, sessao Orca, restricoes e referencias a artefatos. Nao captura texto de pedido/resposta. Portanto e contexto operacional minimo: o hash nao reconstroi a intencao, que ainda depende do provedor ou de checkpoint explicito. Repetir a mesma fase sem mudancas e idempotente. Checkpoint final reported nao significa aprovacao; pending orienta validacao independente.

Verificacao desta integracao: 13 testes de checkpoints e seis de integracao aprovados; VRAM 7/7. Suite completa encontrou erro em test_offline_plano porque scripts/offline_plano.py esta ausente (trabalho local concorrente, nao alterado neste lote). Tarefas antigas e banco operacional nao foram modificados. Ativacao no painel em execucao exige reinicio seguro posterior; este lote nao reiniciou servicos.
