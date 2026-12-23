# Entrega dos contratos executáveis P0.1

Data: 21/12/2026. Escopo: implementar os contratos aprovados, preservando alterações locais, sem avançar para o motor persistente P0.2.

## Arquivos

- dashboard/contracts.py: validate/ContractError, validação estrita dos seis contratos, cópia profunda, UUID/UTC/digest, campos aninhados, tipos, eventos fechados e relações com catálogo.
- dashboard/contract_transitions.py: arestas Task/Attempt, revision de preflight, motivos e reconciliação de unknown; sem mutação.
- scripts/validar_contrato.py: adaptador offline de stdin JSON, limite 1 MiB, rejeição de chaves duplicadas e números não finitos, diagnóstico sem conteúdo privado.
- tests/test_contracts.py, test_contract_transitions.py e test_contract_cli.py: testes novos independentes.
- docs/contratos-p0.1.md: API, formatos concretos, fronteiras e critérios pendentes atualizados.

## Evidências verificadas pelo coordenador

`python -I -B -m unittest discover -s tests`: 141 testes, OK, exit 0. Baseline anterior: 123; 18 testes novos, incluindo subcasos.

`node tests/vram.cjs`: VRAM 7/7, exit 0.

Cobertura nova: seis objetos válidos, campos/tipos/versões inválidos, UUID e UTC, orçamento bool/excedido, duplicatas, referências ausentes ou de outro projeto/tipo, catálogo malformado, hash divergente, revisão pelo autor, relação tarefa/tentativa/artefato, critério inexistente, eventos desconhecidos, paths Windows/NUL, argv repetido, motivos, resultado pass contraditório, revisão conflitante, terminal fechado, reconciliação de unknown, cópia sem mutação, JSON inválido e payload excessivo.

Revisão independente por contracts_review apontou problemas de argv, paths, catálogo, motivos, resultados e eventos; corrigidos e cobertos. Qwen local foi consultado pelo revisor com descrição sintética: parecer truncado, usado somente como crítica auxiliar. Verificação determinística centralizada prevalece. Não há recibo de aprovação Hermes.

Acompanhamento Orca: run_7e32d6481f47, task_9dc3d2e8d1f8. Hermes não recebeu novo despacho devido aos bloqueios anteriores; implementação, testes e revisão foram divididos em três agentes com arquivos separados e integrados pelo coordenador.

## Limites e continuidade

Nenhuma API legada ou banco foi migrado; nenhuma dependência nova, configuração sensível, publicação ou commit. As alterações preexistentes foram mantidas. Arquivos novos permanecem no checkout para revisão.

Os contratos podem ser usados por importação ou CLI. Não estão conectados automaticamente ao fluxo legado, evitando duas autoridades de estado. Catálogo é snapshot confiável fornecido pelo chamador. Autorização temporal, resolução de caminhos/symlinks, DAG global, CAS transacional, claims, fencing efetivo, idempotência durável, outbox, crash/recovery e migração/rollback continuam pendentes de implementação e testes do motor. Uma validação estrutural ou aresta permitida não aprova entrega nem executa operação.

Resultado: camada executável de contratos P0.1 entregue e verificada; não se declara o motor P0.2 concluído.
