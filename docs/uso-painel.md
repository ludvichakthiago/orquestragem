# Uso do Painel Local

Este documento descreve como usar o painel de orquestragem.

## Iniciar

Execute `iniciar-painel.cmd` na raiz do projeto para abrir o dashboard no navegador padrão em 127.0.0.1:8765.

## Navegação

O painel possui cinco abas:

### Visão geral

Exibe informações de hardware e status do sistema local. As cotas ficam na aba Uso.

### Agentes

Monitora sessões ativas, fila de tarefas pendentes e histórico de repasses entre execuções. Permite acompanhar o fluxo de delegação automática sem criar novas solicitações diretamente nesta aba.

### Modelos

Escolhe estratégia de pré-carga para workers:
- **Qwen quente**: mantém apenas Qwen ativo como worker principal
- **Qwen+Gemma**: mantém Qwen e Gemma pré-carregados
- **Sob demanda**: inicializa modelo no momento da solicitação, sem pré-carga

O gestor seleciona automaticamente o provedor baseado na configuração do perfil e orçamento disponível.

### Projetos

Seleciona o repositório local e exibe comparação com HEAD, incluindo novos arquivos e alterações detectadas por git status. Aprovação registra apenas revisão visual local — não realiza commit nem push ao repositório remoto. Alterações permanecem até novo comando explícito de envio.

### Uso

Compara o uso registrado com a meta de 80% local, 15% externo gratuito e 5% pago. Esses percentuais não acionam serviços. O gestor prioriza o Ollama. O uso externo gratuito exige verificação e autorização, e cada repasse pago exige aprovação explícita.

## Botões

### Conversar

Botão localizado na barra superior abre a interface de conversa com Hermes via Orca. Em Analisar imagem, confira a interpretação do Gemma e envie o texto ao Hermes se quiser continuar.

### GitHub

O botão ao lado do título inicia a autorização do GitHub CLI. Não envie credenciais pelo chat.

## Princípio de Escalonamento

O gestor prioriza análise local e propõe repasse quando duas tentativas falham. A autorização de agentes pagos continua separada. O indicador de uso cobre as execuções registradas pelo gestor e os repasses importados. Não é um extrato da conta.

## Diferenças Fundamentais

- **Login GitHub**: autenticação da conta no repositório remoto
- **Push**: transferência de alterações para upstream
- **Copilot**: revisão inteligente disponível mediante licença ativa

Três mecanismos distintos que podem operar independentemente ou em conjunto conforme configuração e disponibilidade de licenças.
