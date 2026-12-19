# Orquestragem

O Hermes coordena tarefas de desenvolvimento pelo Orca no Windows. Ele pesquisa o repositório, consulta um segundo modelo pelo Ollama e confere as alterações e os testes antes de relatar o resultado.

Consulte o [guia do painel](docs/uso-painel.md) para conversar com o Hermes, revisar alterações, acompanhar uso e escolher modelos. As tarefas enviadas pelo chat podem modificar o projeto selecionado antes da revisão.

## Abrir o painel local

Use Windows, Python 3.12 disponível como `python` e um navegador atualizado. O servidor usa apenas a biblioteca padrão do Python. Na raiz do clone, abra [iniciar-painel.cmd](iniciar-painel.cmd) ou execute no PowerShell

```powershell
.\iniciar-painel.cmd
```

O navegador abre [o painel local](http://127.0.0.1:8765/). Mantenha o terminal aberto enquanto usa o painel e pressione **Ctrl+C** nele para encerrar o servidor. Abrir [dashboard.html](dashboard.html) diretamente não inicia as consultas nem o login. O mesmo arquivo atende desktop e celular, mas o servidor só aceita conexões na própria máquina.

| Informação | Requisito e limite |
| --- | --- |
| Memória de vídeo | `nvidia-smi` disponível no terminal. O painel lê a primeira GPU. |
| Modelos carregados | Ollama em `127.0.0.1:11434`. A lista mostra modelos em memória, não todos os instalados. |
| Agentes | Orca CLI e sessões locais. O painel agrupa as sessões por agente e prioriza as que estão em execução. |
| Hermes | O indicador verifica se o processo `hermes.exe` está em execução. |
| Conta e repositório | GitHub CLI (`gh`) e conexão com o GitHub. O painel consulta o acesso da conta a este repositório. |

O painel atualiza os dados a cada 15 segundos por padrão. Use **Preferências** para alternar entre atualização automática e manual ou reduzir a transparência.

## Entrar no GitHub

1. Selecione o botão do GitHub ao lado do título e confira a conta ativa. Se estiver correta, não é preciso autenticar de novo.
2. Para iniciar uma autorização, selecione **Entrar pelo navegador** ou **Reautenticar no navegador**. Essa ação pode trocar a conta ativa do GitHub CLI na máquina.
3. Quando aparecer o código temporário, escolha **Confirmar no GitHub**. Insira o código somente em [github.com/login/device](https://github.com/login/device), revise as permissões e confirme.
4. Volte ao painel e confira a identidade exibida. Se a autorização expirar, inicie outra pelo painel.

Não cole tokens no painel ou em conversas. Uma sessão autenticada não garante que a credencial usada por `git push` tenha permissão de escrita. Copilot e Replit têm autorizações independentes. O painel local funciona sem Replit.

## Testes locais

Na raiz do clone, rode a suíte do servidor com Python e o teste do medidor de VRAM com Node.js.

```powershell
python -I -B -m unittest discover -s tests -v
node tests/vram.cjs
```

Os testes simulam o login e não trocam a conta. A confirmação no GitHub exige interação no navegador.

## Componentes

| Arquivo | Função |
| --- | --- |
| [Skill do gestor](orca-gestor/SKILL.md) | Orienta a pesquisa, a delegação e a revisão. As regras dependem do agente que as executa. |
| [Ponte Python](scripts/ollama_direto.py) | Envia uma pergunta e, opcionalmente, trechos de código ao Gemma local. Salva métricas em SQLite. |
| [Gestão de VRAM](assets/scripts/hermes-vram.ps1) | Acompanha a janela do Orca, mantém por padrão o gestor aquecido e libera os modelos gerenciados quando ela fecha. |
| [Relatório](assets/scripts/relatorio.ps1) | Consulta os trabalhadores de uma execução do Orca pelo identificador da execução. |

## Como experimentar a ponte

Use Windows com Python 3.12, Hermes e Ollama. A configuração de referência usa o Ollama no WSL2 com acesso pelo endereço local `127.0.0.1:11434`. Mantenha apenas um servidor nessa porta. Confira os nomes dos modelos no PowerShell.

```powershell
(Invoke-RestMethod http://127.0.0.1:11434/api/tags).models.name
```

Os nomes `qwen3.5:9b-hermes-fast` e `gemma4:12b-worker-local` são perfis locais. Adapte a lista de modelos no PowerShell, a constante MODEL da ponte e as referências na skill aos perfis instalados. Configure o modelo gestor no Hermes. Os pesos e as credenciais ficam fora deste repositório.

Na raiz do clone, prepare o diretório de métricas e teste uma pergunta.

```powershell
New-Item -ItemType Directory -Force "$env:LOCALAPPDATA/hermes/state" | Out-Null
python -I ./scripts/ollama_direto.py --question "Quanto é 7 vezes 8?"
```

Confira os campos `ok`, `response` e `receipt.id`. Para consultar métricas, use `--receipt ID`. A ponte aceita trechos de fontes sob `C:/Projects` ou na instalação local do Hermes. Revise os trechos antes de enviá-los. Os filtros automáticos podem deixar passar dados privados.

## Integração com o Orca

Para instalar a skill, copie `orca-gestor/SKILL.md` para `%LOCALAPPDATA%/hermes/skills/devops/orca-gestor/`. Na subpasta `scripts` desse destino, coloque os arquivos `gestor.py`, `ollama_direto.py`, `revisao_visual.py` e `revisao_visual.cjs` da pasta [scripts](scripts). Preserve personalizações existentes.

Para análise de imagens, instale Pillow no Python usado pela ponte. A revisão de páginas também usa Edge e Node.js com Playwright Core.

```powershell
python -m pip install Pillow
npm install --prefix "$env:LOCALAPPDATA/hermes/tools/ui-check" playwright-core
```

Com o Hermes integrado ao Orca, peça que localize a implementação de uma função, consulte o Gemma e valide a resposta com um teste local.

O monitor de VRAM pressupõe uma tarefa agendada chamada `HermesLocalWSLKeepAlive` que mantém a distribuição WSL ativa. Revise os caminhos e a tarefa antes de executar o monitor. Para obter um relatório de uma delegação existente, execute `.\assets\scripts\relatorio.ps1 -RunId run_EXEMPLO` com o ID real.

## Protótipos anteriores

[Mobile](dashboard-mobile.html) e [Liquid](src/dashboard_liquid.html) foram mantidos como referências visuais. Têm estados simulados ou botões ilustrativos. Para consultar dados reais e entrar no GitHub, use `iniciar-painel.cmd`.
