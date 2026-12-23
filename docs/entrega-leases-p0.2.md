# P0.2: leases de acompanhamento

O monitor persiste claim antes do efeito externo e renova heartbeat antes de cada consulta Orca. O token de fencing e a revisao sao persistentes; claim usa operacao dedicada do Store, mantendo a identidade protegida na atualizacao generica. TTL do monitor: 120 segundos. Uma tentativa com lease existente nao recebe novo claim, mesmo expirado.

Renovacao exige token correto, tentativa ativa, lease ainda valido e relogio monotono. Expiracao apenas informa incerteza; nao declara morte, nao reenvia, nao retoma e nao altera tarefa. history acrescenta monitor_lease_expired. Tentativas antigas sem lease continuam preservadas. Reconcilia??o existente permanece a autoridade para recuperar relatos.

Verificacao: seis testes de leases e seis de integracao aprovados; VRAM 7/7. Suite completa: 201 testes, cinco falhas em test_saude (modulo de saude alterado concorrentemente, fora deste lote). Nenhuma tarefa operacional foi criada, migrada ou reenviada; runtime nao reiniciado nesta etapa. Ativacao depende de reinicio seguro posterior.

Este incremento nao conclui P0.2: substituicao de executor, checkpoints de contexto portaveis e fencing de efeitos externos ainda precisam ser implementados. Token atual protege a renovacao do acompanhamento; nao e garantia de exclusao de efeitos do provedor.


Ativacao verificada: instancia unica PID 110024, history HTTP 200 com monitor_lease_expired presente, health HTTP 200. Duas instancias anteriores compartilhavam porta no Windows; ExclusiveHTTPServer agora usa SO_EXCLUSIVEADDRUSE. Tentativa de segundo bind recusada. Todas as tabelas comparadas com backup identicas, integrity_check ok. Suite 201 testes OK e VRAM 7/7. Recibo: %LOCALAPPDATA%/hermes/backups/lease-runtime-confirmation/20261221-223120/verification.json. Nenhuma tarefa nova foi criada para esta verificacao de carregamento.


Ensaio ao vivo controlado: tarefa 4dd5b363-d669-4c95-a4bf-8bd7afdf1eff, resposta exata LEASE_OK. Lease inicial 12 s, heartbeat renovado com mesmo token e expiracao prorrogada; pausa de 13 s confirmou expiracao real, consulta sem mutacao, renovacao expirada recusada e HTTP poll 200 com monitor_lease_expired=true. Expiracao manteve Attempt/Task running; somente o teste foi depois marcado unknown para reconciliacao explicita. Reconciliacao HTTP recuperou reported/validating/pending. Contratos anteriores, historico e reviews preservados; SQLite integro. Recibo: %LOCALAPPDATA%/hermes/backups/lease-live/20261221-223257/verification.json. O ensaio usa TTL curto apenas na tarefa isolada; TTL normal do monitor permanece 120 s.
