# Entrega P0.0 e desenho P0.1

Data: 21/12/2026. Escopo autorizado: estabilizar baseline e desenhar contratos. Implementação de scheduler, migração de persistência, reparos de handoff e publicação ficam para outro lote.

## Correção

dashboard/controle.py recebeu somente a importação de Path necessária a ROOT/STATE e o reparo da expressão PEM quebrada por nova linha física. A expressão mantém exclusão de CR/LF e captura de blocos completos ou até fim do texto. Demais alterações locais foram preservadas; nenhum reset, stage, commit, instalação ou publicação foi feito.

## Verificação

- Antes: 102 testes contabilizados, três erros de importação.
- Depois: `python -I -B -m unittest discover -s tests`: 123 testes, OK. Os módulos antes não importáveis passaram a ser descobertos integralmente.
- `node tests/vram.cjs`: 7/7, exit 0.
- ui-check/check.cjs dashboard.html: exit 0, layout aprovado em 390×844 e 1440×900, sem overflow. Modo offline, autenticação não verificada.
- Importação real de painel_local e bind de ThreadingHTTPServer em 127.0.0.1, porta efêmera: exit 0; fechado em seguida, sem reiniciar serviço existente. Não substitui teste HTTP ou autenticação.
- Teste existente test_mask_private_lines_and_key_block cobre blocos completos e incompletos; executado na suíte.

Revisão independente: agente contract_review recomendou invariantes incorporados ao desenho. Ollama local qwen3.5:9b-hermes-fast recebeu resumo sintético da correção e respondeu à segunda consulta; a primeira encerrou sem resposta textual. Parecer limitado, sem execução de testes pelo modelo; não substitui verificações determinísticas. Não foi gerado recibo de aprovação Hermes.

## Resultado

P0.0 atendido no escopo aprovado. [Desenho P0.1](contratos-p0.1.md) entregue: seis contratos, autoridade motor/Orca, estados, análise versus aprovação de produto, versionamento, fencing, resultado incerto, idempotência e critérios de implementação. Contratos executáveis, migração, recuperação após reinício e defeitos de handoff continuam pendentes para o próximo lote.
