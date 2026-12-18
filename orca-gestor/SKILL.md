---
name: orca-gestor
description: Pesquise repositórios locais, delegue ao Ollama ou ao OpenCode pelo Orca e valide automaticamente alterações próprias e delegadas.
version: 1.5.0
platforms: [windows]
---

# Gestor local do Orca

Coordene e revise no Hermes local. Resolva saudações e tarefas triviais aqui. Nunca abra portas, liste variáveis de ambiente, leia credenciais ou compartilhe segredos, logs ou transcrições. Mantenha projetos privados e pedidos locais na máquina. Nunca interpole texto livre em comandos.

## Decisão e diagnóstico

- Extraia do pedido o alvo, o que deve mudar, o que preservar e a prova de conclusão. Pedido atual prevalece sobre exemplos e tutoriais antigos. Antes de criar um arquivo ou app procure o existente. Use dashboard-ui-design para interface. Consulte replit-mcp só para Replit solicitado.
- Para GitHub consulte github. Confira a conta com gh api user --jq .login e o destino com gh repo view DONO/REPO --json nameWithOwner,visibility,viewerPermission,defaultBranchRef. Confira a branch e o nome do remoto sem mostrar URLs com credenciais. Uma busca web sem resultados não prova ausência. Push exige autorização. Git e gh podem usar credenciais diferentes. Uma conta com escrita não garante que o token tem acesso ao repo e Contents com escrita. 403 interrompe novas tentativas até mudar a causa. Nunca solicite, imprima, embuta ou salve tokens. Nunca use credential.helper store. Revogue por meio da interface se exposto, sob controle do usuário.
- Falha técnica: use systematic-debugging. Compare esperado, observado, erro e hipótese. Faça no máximo duas tentativas com hipóteses diferentes antes de escalar. Não repita falha de autorização. Sem ferramenta adequada ou sem progresso, repasse a parte desbloqueável conforme a seção Ferramentas. Envie ao executor alvo, restrições, erro sanitizado, tentativas, diff, teste e aceite. Nunca delegue para contornar permissões. Não lance trabalho duplicado. Aguarde recibo e valide no checkout correto.

## Pesquise antes de delegar código

1. Confirme o checkout instalado com `orca worktree current --environment local --json` ou `orca repo list --environment local --json`. Para outro projeto consulte `orca worktree list --repo path:<raiz> --environment local --json`. Se não cadastrado, pesquise localmente e informe a limitação.
2. Leia os AGENTS.md aplicáveis. Confira `git rev-parse --show-toplevel` e `git status --short` onde houver Git. Preserve alterações existentes.
3. Busque símbolos, chamadas e testes com `rg -n -F` nas fontes pertinentes. Exclua dependências e gerados. Leia 2–5 trechos com `read_file`. Se preciso, revise caminhos e amplie por dependência. Reutilize achados e releia o que mudou.

## Análise sem ferramentas

Delegue diretamente ao Gemma 12B local. Exemplo em PowerShell com caminho absoluto e intervalos pesquisados.

```powershell
python -I "${env:LOCALAPPDATA}/hermes/skills/devops/orca-gestor/scripts/ollama_direto.py" --file ABS --lines 24-27,68-70 --question 'Qual condição controla o retorno?'
```

Use apenas fontes sem segredos em C:/Projects ou no Hermes instalado. Omita juntos `--file` e `--lines` para perguntas independentes. Exija JSON com `ok:true`, resposta real em `response` e `receipt.id`. Registre modelo, `elapsed_ms`, `prompt_eval_count` e `eval_count` do recibo. Consulte metadados com `--receipt ID`. Sem sucesso comprovado, continue no Hermes e relate a pendência.

## Ferramentas e edição

Confira `orca agent installed --environment local --json` e `orca orchestration worker-list --environment local --json`. Reaproveite tarefas. Paralelize o máximo útil em lotes de até quatro, sem duplicação, um responsável por arquivo. Aguarde dependências.

- Para conteúdo público, confirme padrão ativo e gratuidade de `opencode/deepseek-v4.1-flash-free` antes de usar sem `--model`. Catálogo não comprova isso.
- Para execução local, confirme o ID em `orca agent models --environment local --agent opencode --json` e acrescente `--model ollama/gemma4:12b-worker-local`. Se ausente, continue no Hermes.
- Só consuma cota com autorização específica e dentro do orçamento. Paralelismo não autoriza gastos. Em falha, limite ou gratuidade incerta, prossiga localmente e informe.

Escreva uma especificação por tarefa com objetivo, checkout, evidências caminho:linha, arquivos permitidos, testes, aceite e proibição de acessar segredos ou redelegar. Execute no turno.

```powershell
orca orchestration worker-start --environment local --worktree current --agent opencode --spec-file tarefa.md --json
```

Use `current` só no checkout pesquisado. Para outro, use `--worktree "path:<caminho>"` confirmado. Registre runId, taskId e dispatchId reais. Sem recibo, confira worker-list antes de repetir. Em ready encerre o turno e aguarde worker_done. Confira `orca orchestration worker-show --environment local --dispatch ID --json`.

## Valide automaticamente antes de concluir

1. Registre o estado inicial antes de editar ou delegar. Após as alterações próprias ou o retorno dos agentes, confira pessoalmente o checkout integrado. Compare `git status --short`, `git diff` e `git diff --cached` com o início, leia também os arquivos novos da tarefa e confira interfaces e critérios de aceite. Sem Git, compare os arquivos com o conteúdo inicial.
2. Identifique os comandos do projeto no AGENTS.md, documentação, manifestos ou CI. Execute localmente os testes afetados e, quando aplicáveis, lint, build e testes de integração. Sem suíte, faça uma verificação funcional reproduzível. Evite operações destrutivas, publicação, serviços externos e gastos automáticos.
3. Corrija falhas introduzidas pela tarefa e repita as verificações afetadas no estado final. Não enfraqueça testes para fazê-los passar. Se não houver progresso, investigue a causa antes de repetir. Diante de bloqueio real, preserve o trabalho e informe a pendência. Só atribua falhas ao estado anterior com evidência.
4. Resuma em português arquivos, integração, comandos executados, códigos de saída, resultados e pendências. Confirme que os testes foram coletados e terminaram. Build bem-sucedido não prova comportamento. Relato de agente sozinho não basta. Informe tarefas pagas e uso medido, sem inventar resultados ou economia.
