# Orquestragem

O Hermes coordena tarefas de desenvolvimento pelo Orca no Windows. Ele pesquisa o repositório, consulta um segundo modelo pelo Ollama e confere as alterações e os testes antes de relatar o resultado.

## Componentes

| Arquivo | Função |
| --- | --- |
| [Skill do gestor](orca-gestor/SKILL.md) | Orienta a pesquisa, a delegação e a revisão. As regras dependem do agente que as executa. |
| [Ponte Python](orca-gestor/scripts/ollama_direto.py) | Envia uma pergunta e, opcionalmente, trechos de código ao Gemma local. Salva métricas em SQLite. |
| [Gestão de VRAM](hermes-vram.ps1) | Acompanha a janela do Orca, solicita a pré-carga dos dois modelos e libera os modelos gerenciados quando ela fecha. |
| [Relatório](relatorio.ps1) | Consulta os trabalhadores de uma execução do Orca pelo identificador da execução. |

## Como experimentar a ponte

Use Windows com Python 3.12, Hermes e Ollama. A configuração de referência usa o Ollama no WSL2 com acesso pelo endereço local `127.0.0.1:11434`. Mantenha apenas um servidor nessa porta. Confira os nomes dos modelos no PowerShell.

```powershell
(Invoke-RestMethod http://127.0.0.1:11434/api/tags).models.name
```

Os nomes `qwen3.5:9b-hermes-fast` e `gemma4:12b-worker-local` são perfis locais. Adapte a lista de modelos no PowerShell, a constante MODEL da ponte e as referências na skill aos perfis instalados. Configure o modelo gestor no Hermes. Os pesos e as credenciais ficam fora deste repositório.

Na raiz do clone, prepare o diretório de métricas e teste uma pergunta.

```powershell
New-Item -ItemType Directory -Force "$env:LOCALAPPDATA/hermes/state" | Out-Null
python -I ./orca-gestor/scripts/ollama_direto.py --question "Quanto é 7 vezes 8?"
```

Confira os campos `ok`, `response` e `receipt.id`. Para consultar métricas, use `--receipt ID`. A ponte aceita trechos de fontes sob `C:/Projects` ou na instalação local do Hermes. Revise os trechos antes de enviá-los. Os filtros automáticos podem deixar passar dados privados.

## Integração com o Orca

Copie a pasta `orca-gestor` para o diretório de skills do Hermes, por exemplo `%LOCALAPPDATA%\hermes\skills\devops\`. Preserve personalizações existentes. Com o Hermes integrado ao Orca, peça que localize a implementação de uma função, consulte o Gemma e valide a resposta com um teste local.

O monitor de VRAM pressupõe uma tarefa agendada chamada `HermesLocalWSLKeepAlive` que mantém a distribuição WSL ativa. Revise os caminhos e a tarefa antes de executar o monitor. Para obter um relatório de uma delegação existente, execute `.\relatorio.ps1 -RunId run_EXEMPLO` com o ID real.

## Painéis experimentais

[Desktop](dashboard.html) · [Mobile](dashboard-mobile.html) · [Liquid](src/dashboard_liquid.html)

Os painéis são protótipos. Há estados simulados e botões ilustrativos. O login OAuth não está implementado. Não insira tokens. A consulta local do navegador depende das permissões de origem do Ollama. Alguns recursos usam serviços externos.
