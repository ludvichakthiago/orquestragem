# Preservação das integrações do Hermes

O monitor verifica o pacote externo em %LOCALAPPDATA%/hermes/tools/integration-preservation enquanto o Orca está aberto, antes de iniciar o gateway. A checagem normal usa intervalo de 30 segundos.

O pacote inclui o patch completo dos seis arquivos de integração, três módulos locais e manifesto de hashes. Consulta o checkout fonte e o workspace ativo indicado por installs/*/facts.json.

## Recuperação

Durante atualização, o marcador oficial impede reaplicações. Após o término, o restaurador prepara as alterações em cópia temporária, confere o patch e a sintaxe, grava backup dos arquivos existentes e instala as versões reparadas. Uma segunda execução não faz alterações.

O monitor solicita reinício após restauração, sem flags de força ou consentimento automático. Se recusado, mantém o reinício pendente para nova tentativa.

Uma versão incompatível resulta em bloqueio, preservando o código atualizado. Estado e motivo ficam em %LOCALAPPDATA%/hermes/state/integration-preservation.json. Backups ficam em %LOCALAPPDATA%/hermes/backups/integrations.

## Validação em 21 de dezembro de 2026

- Simulada substituição dos seis arquivos pela versão limpa do commit atual, em diretório temporário, incluindo ausência dos três módulos locais.
- Restauração completa aprovada e segunda execução sem alterações.
- Testadas incompatibilidade de código e integridade do pacote.
- 116 testes Python e 7 testes de VRAM aprovados.
- Monitor ativo, estado verified, gateway ready.
- Nenhuma inferência ou delegação paga utilizada.

O teste foi simulado, sem instalar outra atualização real. Mudanças arbitrárias futuras podem exigir adaptação. Configurações e decisões do usuário ficam fora do pacote.

## Reparo após update interrompido (scripts/reparar_hermes.ps1)

O `hermes update` de 21/12 foi interrompido e deixou um registro de pausa (`.hermes-update-paused-gateways.*.claim`, `resume_needed` verdadeiro, PIDs mortos). Por isso todo comando do Hermes tenta retomar gateways. O script resolve isso sem disputar o gateway com o guardião `orca_ciclo.ps1`:

1. Recusa rodar com o Orca aberto, ou se um gateway Hermes continuar vivo após 60 s.
2. Faz backup em `%LOCALAPPDATA%\hermes\backups\reparo-<data-hora>`: `alteracoes.diff` (`git diff --binary HEAD`), `agent/orca_*.py`, arquivos de pausa, `head.txt`, `status-antes.txt` e `manifesto.json`.
3. Roda `hermes update --yes --no-gateway-restart`, com stdin vazio, prazo de 1800 s e log no backup. Se o prazo estourar, o processo não é encerrado.
4. Confere `git status` e os marcadores dos sete arquivos com patch e dos módulos `agent/orca_*.py`. Se faltar algo, restaura os módulos e aplica `git apply --3way`, primeiro com o diff do backup e depois com `scripts/hermes-*.patch`. Em conflito, para e lista os arquivos, sem reset destrutivo.
5. Remove o registro de pausa só quando todos os PIDs estão mortos (conferindo o horário de início) e o update terminou com código 0. Nunca remove o `.lock` nem a lista `.retired`.
6. Se o update deixou um gateway vivo, executa `hermes gateway stop` e, se preciso, `taskkill /T /F`.

Uso, em PowerShell, com o Orca fechado:

```
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Projects\orquestragem\scripts\reparar_hermes.ps1 -DryRun
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Projects\orquestragem\scripts\reparar_hermes.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Projects\orquestragem\scripts\reparar_hermes.ps1 -Restaurar "$env:LOCALAPPDATA\hermes\backups\reparo-<data-hora>"
```

`-Restaurar` guarda o estado atual em `pre-restauro-<data-hora>` e no `git stash`, volta ao HEAD salvo, reaplica o diff e os módulos. As dependências do venv não são revertidas. Códigos de saída: 0 ok, 2 recusado, 3 update falhou ou ainda em andamento, 4 patches ausentes ou em conflito, 5 backup inválido. Teste: `powershell -NoProfile -File tests\test_reparar_hermes.ps1`.

### Sem rodar à mão: o guardião roda o reparo quando o Orca fecha

O chat do assistente vive dentro do Orca, então o dono não consegue rodar o script com o Orca fechado. Em vez disso, agende:

```
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Projects\orquestragem\scripts\orca_ciclo.ps1 -AgendarReparoHermes            # reparo real
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Projects\orquestragem\scripts\orca_ciclo.ps1 -AgendarReparoHermes -DryRunReparo  # só o plano
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Projects\orquestragem\scripts\orca_ciclo.ps1 -InstalarAtalhos -AtalhoReparo      # atalho "Reparar Hermes ao fechar o Orca"
```

Isso grava `%LOCALAPPDATA%\hermes\state\orquestragem\reparo-hermes-pendente.json`. Na próxima vez que o Orca fechar (o Orca de verdade, não o modo jogo), o guardião para tudo e roda o `reparar_hermes.ps1` uma vez, oculto e em prioridade BelowNormal. Ao terminar, mostra uma caixa de aviso. Se der certo, o pedido é apagado. Se falhar, ele vira `reparo-hermes-falhou.json` (com motivo e código) e o guardião não tenta de novo sozinho. Detalhes, arquivos de estado e logs: `docs/orca-ciclo-de-vida.md`, seção "Reparo do Hermes agendado".
