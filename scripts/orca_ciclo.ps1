# Guardiao do ciclo de vida da Orquestragem atrelado ao Orca.exe.
#   -Start  sobe painel, monitor de VRAM, gateway Hermes e aquece o WSL, somente com o Orca aberto.
#   -Watch  loop leve: detecta o fechamento do Orca (debounce) e executa -Stop;
#           com o Orca aberto reinicia painel/monitor/keepalive/gateway ausentes (backoff) e o WSL se Stopped.
#   -Stop   encerra SO o que este guardiao iniciou (PIDs em ciclo.json), para o gateway Hermes
#           (gateway stop sem --yes; forca so apos o prazo), descarrega modelos do Ollama
#           e faz wsl.exe -t Ubuntu-24.04.
# Dono unico do gateway Hermes: este guardiao. O monitor de VRAM nao inicia nem para o gateway
# (a deteccao de janela dele trata o Orca minimizado como fechado e brigaria com este ciclo).
#   -ModoJogo     liga o modo jogo: grava modo-jogo.json no EstadoDir e o -Watch trata como Orca
#                 fechado (mesmo debounce, mesma protecao de tarefa do motor; -Forcar ignora a protecao).
#   -SairModoJogo apaga a marca; o -Watch sobe tudo de novo se o Orca estiver aberto.
#                 A marca nao sobrevive a reinicializacao: anterior ao boot atual e descartada.
#   -InstalarAtalhos cria os atalhos "Modo jogo" e "Voltar da fabrica" (padrao: Area de Trabalho).
#   -InstalarTarefa (re)registra a tarefa OrquestragemOrcaCiclo: logon + repeticao a cada 5 min
#                 (idempotente: IgnoreNew + mutex). RestartOnFailure nao cobre saida com codigo
#                 diferente de zero (ex.: 0xC000013A), a repeticao sim.
#   -AgendarReparoHermes [-DryRunReparo] grava reparo-hermes-pendente.json: na proxima vez que o
#                 Orca fechar (Orca de verdade, nao modo jogo) o -Watch para tudo e roda
#                 reparar_hermes.ps1 uma vez, oculto e em BelowNormal (-ExecutarReparoHermes e o
#                 involucro que grava o codigo em reparo-hermes-resultado.json). Sucesso apaga o
#                 pedido; falha vira reparo-hermes-falhou.json e nao repete. Durante o reparo o
#                 gateway nao sobe; o reparo nunca e encerrado pelo guardiao.
#   -InstalarAtalhos -AtalhoReparo inclui o atalho "Reparar Hermes ao fechar o Orca".
#   -DryRun so imprime o que faria. Sem nenhum modo, apenas define funcoes (testes).
# O -Watch registra inicio, fim, excecao e sinal do console em guardiao.log no EstadoDir (rotativo).
# Arquivo ASCII e sem BOM de proposito (PowerShell 5.1 le sem BOM como ANSI).
param(
    [switch] $Start,
    [switch] $Watch,
    [switch] $Stop,
    [switch] $DryRun,
    [switch] $ModoJogo,
    [switch] $SairModoJogo,
    [switch] $Forcar,
    [switch] $Notificar,
    [switch] $InstalarAtalhos,
    [switch] $InstalarTarefa,
    [switch] $AgendarReparoHermes,
    [switch] $DryRunReparo,
    [switch] $ExecutarReparoHermes,
    [switch] $AtalhoReparo,
    [string] $ReparoScript = '',      # so testes: troca o reparar_hermes.ps1 por um stub
    [string] $AtalhosDir = '',
    [int] $DebounceSegundos = 20,
    [int] $IntervaloSegundos = 5,
    [int] $MaxIteracoes = 0,
    [string] $Distro = 'Ubuntu-24.04',
    [string] $EstadoDir = (Join-Path $env:LOCALAPPDATA 'hermes\state\orquestragem')
)

$script:OrcaExe = Join-Path $env:LOCALAPPDATA 'Programs\orca\Orca.exe'
$script:Raiz = Split-Path -Parent $PSScriptRoot
$script:Python = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
$script:MonitorPs1 = Join-Path $env:LOCALAPPDATA 'hermes\tools\gestor-vram\hermes-vram.ps1'
$script:HermesCli = Join-Path $env:LOCALAPPDATA 'hermes\bin\hermes.exe'
$script:HermesHome = Join-Path $env:LOCALAPPDATA 'hermes'
$script:GatewayPrazoSegundos = 60     # prazo do stop gracioso antes de forcar
$script:GatewayEnsure = $null         # processo do ultimo 'gateway ensure' em andamento
$script:MutexNome = 'Local\OrquestragemCiclo'
$script:LogMaxBytes = 262144          # guardiao.log gira para guardiao.log.1 ao passar disso
$script:TarefaNome = 'OrquestragemOrcaCiclo'
$script:TarefaRepeticaoMinutos = 5
$script:ReparoPs1 = Join-Path $PSScriptRoot 'reparar_hermes.ps1'
if ($ReparoScript) { $script:ReparoPs1 = $ReparoScript }
$script:ReparoAvisoHoras = 3          # reparo mais longo que isso: AVISO no log (nunca encerra)

# ---------- Logica pura (sem efeitos colaterais) ----------

# Decide a proxima acao. Retorna @{acao; motivo}.
# acao: Nada | Subir | AguardarDebounce | AdiarTarefaMotor | Parar
function Get-CicloAcao {
    param(
        [bool] $OrcaAberto,
        $FechadoDesde,              # [datetime] ou $null: quando o Orca foi visto fechado
        [datetime] $Agora,
        [int] $DebounceSegundos = 20,
        [int[]] $Pids = @(),        # PIDs registrados em ciclo.json (vivos)
        [bool] $TarefaMotorRodando = $false,
        [bool] $Ativo = $false      # ciclo ja subido (mesmo sem PIDs proprios)
    )
    $temAlgo = (@($Pids).Count -gt 0) -or $Ativo
    if ($OrcaAberto) {
        if ($temAlgo) { return @{ acao = 'Nada'; motivo = 'orca aberto e ciclo ativo' } }
        return @{ acao = 'Subir'; motivo = 'orca aberto e ciclo parado' }
    }
    if (-not $temAlgo) { return @{ acao = 'Nada'; motivo = 'orca fechado e nada registrado' } }
    if ($null -eq $FechadoDesde) { return @{ acao = 'AguardarDebounce'; motivo = 'fechamento recem detectado' } }
    if (($Agora - [datetime]$FechadoDesde).TotalSeconds -lt $DebounceSegundos) {
        return @{ acao = 'AguardarDebounce'; motivo = 'orca pode estar reiniciando' }
    }
    if ($TarefaMotorRodando) { return @{ acao = 'AdiarTarefaMotor'; motivo = 'tarefa do motor em execucao: nao encerrar sem aviso' } }
    return @{ acao = 'Parar'; motivo = 'orca fechado alem do debounce' }
}

# Atualiza o instante de fechamento: $null com Orca aberto; mantem o primeiro instante fechado.
function Get-FechadoDesde {
    param([bool] $OrcaAberto, $FechadoDesdeAtual, [datetime] $Agora)
    if ($OrcaAberto) { return $null }
    if ($null -eq $FechadoDesdeAtual) { return $Agora }
    return $FechadoDesdeAtual
}

# Um PID so e nosso se processo, nome e inicio batem com o registrado.
function Test-PidConfere {
    param($Registro, $Processo)
    if ($null -eq $Registro -or $null -eq $Processo) { return $false }
    if ($Processo.Name -ne $Registro.nome) { return $false }
    if ($Registro.inicio -and $Processo.Inicio -ne $Registro.inicio) { return $false }
    return $true
}

# Decide se um componente deve ser reiniciado: so se nao saudavel, fora do backoff
# e abaixo do limite de tentativas. Retorna @{reiniciar; motivo; novaRodada}.
# Limite atingido nao e para sempre: depois de $ResfriamentoSegundos contados de $LimiteEm
# (instante em que o limite foi visto) abre uma nova rodada (novaRodada=$true: o chamador zera
# as tentativas). Caso real de 24/12/2026: um gateway alheio fez as 10 tentativas falharem e,
# depois que ele saiu, o guardiao nunca mais tentou.
function Get-ReinicioDecisao {
    param(
        [bool] $Saudavel,
        $UltimaTentativa,           # [datetime] ou $null
        [datetime] $Agora,
        [int] $Tentativas = 0,
        [int] $BackoffSegundos = 45,
        [int] $MaxTentativas = 10,
        $LimiteEm = $null,          # [datetime] ou $null: quando o limite foi visto
        [int] $ResfriamentoSegundos = 1800
    )
    if ($Saudavel) { return @{ reiniciar = $false; motivo = 'saudavel'; novaRodada = $false } }
    if ($Tentativas -ge $MaxTentativas) {
        if ($null -ne $LimiteEm -and ($Agora - [datetime]$LimiteEm).TotalSeconds -ge $ResfriamentoSegundos) {
            return @{ reiniciar = $true; motivo = 'nova rodada apos resfriamento'; novaRodada = $true }
        }
        return @{ reiniciar = $false; motivo = 'limite de tentativas atingido'; novaRodada = $false }
    }
    if ($null -ne $UltimaTentativa -and ($Agora - [datetime]$UltimaTentativa).TotalSeconds -lt $BackoffSegundos) {
        return @{ reiniciar = $false; motivo = 'aguardando backoff'; novaRodada = $false }
    }
    return @{ reiniciar = $true; motivo = 'ausente'; novaRodada = $false }
}

# Interpreta a saida de "wsl.exe -l -v": $true se a distro esta Stopped.
function Test-DistroParadaTexto {
    param([string] $Texto, [string] $Nome)
    foreach ($l in (($Texto -replace "`0", '') -split "`r?`n")) {
        $c = @(($l -replace '^\s*\*?\s*', '') -split '\s+' | Where-Object { $_ })
        if ($c.Count -ge 2 -and $c[0] -eq $Nome) { return ($c[1] -eq 'Stopped') }
    }
    return $false
}

# Linha de comando do cliente que mantem a distro ligada enquanto o Orca esta aberto
# (equivalente a acao da tarefa HermesLocalWSLKeepAlive, que fica desabilitada).
function Get-KeepAliveArgs {
    param([string] $Nome)
    return @('-d', $Nome, '-u', 'root', '--', 'sleep', 'infinity')
}

function Test-KeepAliveLinha {
    param([string] $Linha, [string] $Nome)
    if (-not $Linha) { return $false }
    return ($Linha -match ('(?i)wsl(\.exe)?"?\s+-d\s+' + [regex]::Escape($Nome) + '\s+-u\s+root\s+--\s+sleep\s+infinity\s*$'))
}

# wsl.exe relanca a si mesmo com a mesma linha: conta so as raizes (pai nao e keepalive).
function Select-KeepAliveRaizes {
    param($Processos, [string] $Nome)
    $ka = @($Processos | Where-Object { Test-KeepAliveLinha -Linha $_.CommandLine -Nome $Nome })
    $ids = @($ka | ForEach-Object { [int]$_.ProcessId })
    return @($ka | Where-Object { $ids -notcontains [int]$_.ParentProcessId })
}

# Processo do gateway Hermes: python(w).exe do runtime Hermes rodando 'hermes_cli.main ... gateway run'.
function Test-GatewayLinha {
    param([string] $Linha, [string] $Exe, [string] $HermesHome)
    if (-not $Linha -or -not $Exe) { return $false }
    if ($HermesHome -and -not $Exe.StartsWith($HermesHome.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { return $false }
    return ($Linha -match '(?i)hermes_cli\.main\b.*\bgateway\s+run\b')
}

function Select-GatewayProcessos {
    param($Processos, [string] $HermesHome)
    return @($Processos | Where-Object {
        @('python.exe', 'pythonw.exe') -contains ([string]$_.Name).ToLowerInvariant() -and
        (Test-GatewayLinha -Linha $_.CommandLine -Exe $_.ExecutablePath -HermesHome $HermesHome)
    })
}

# Sinal adicional de gateway vivo para quando a CommandLine e ilegivel (processo iniciado com
# outro token: CIM devolve CommandLine vazia). O proprio gateway grava gateway_state.json no
# HermesHome e regrava updated_at a cada ~60 s (housekeeping; o Hermes trata > 120 s como velho).
# Vivo = kind hermes-gateway, gateway_state running, mesmo hermes_home, heartbeat recente, PID vivo
# com nome python(w) e, quando legivel, inicio igual ao start_time (centissegundos desde 1970,
# tolerancia de 2 s como no Hermes: guarda contra PID reutilizado).
# $Processo: @{ Name; InicioCentis ([long] ou $null) } ou $null. Sem chamar o CLI do Hermes.
function Test-GatewayEstadoValido {
    param($Estado, $Processo, [datetime] $Agora, [string] $HermesHome, [int] $MaxIdadeSegundos = 120)
    if ($null -eq $Estado -or $null -eq $Processo) { return $false }
    if ([string]$Estado.kind -ne 'hermes-gateway' -or [string]$Estado.gateway_state -ne 'running') { return $false }
    if ($HermesHome -and ([string]$Estado.hermes_home).TrimEnd('\') -ne $HermesHome.TrimEnd('\')) { return $false }   # -ne ignora maiusculas
    $nome = ([string]$Processo.Name).ToLowerInvariant() -replace '\.exe$', ''
    if (@('python', 'pythonw') -notcontains $nome) { return $false }
    $quando = [DateTimeOffset]::MinValue
    if (-not [DateTimeOffset]::TryParse([string]$Estado.updated_at, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AssumeUniversal, [ref]$quando)) { return $false }
    $idade = ([DateTimeOffset]$Agora - $quando).TotalSeconds
    if ($idade -gt $MaxIdadeSegundos -or $idade -lt -60) { return $false }
    if ($null -ne $Processo.InicioCentis -and $null -ne $Estado.start_time) {
        if ([Math]::Abs([long]$Processo.InicioCentis - [long]$Estado.start_time) -gt 200) { return $false }
    }
    return $true
}

function ConvertTo-CicloJson {
    param([hashtable] $Estado)
    return ($Estado | ConvertTo-Json -Depth 5)
}

# Modo jogo sobrevive ao reboot (pedido do dono em 26/12/2026): a fabrica so volta quando o dono
# abre o Orca (transicao fechado -> aberto no -Watch) ou usa -SairModoJogo. $Boot fica so por
# compatibilidade de assinatura.
function Test-ModoJogoValido {
    param($Marca, $Boot)
    return ($null -ne $Marca -and [bool]$Marca.ativo)
}

# Entrada efetiva do ciclo: com modo jogo valido, o Orca conta como fechado.
# A protecao de tarefa do motor so cai com -Forcar gravado na marca.
function Get-CicloEntrada {
    param([bool] $OrcaAberto, [bool] $ModoJogo, [bool] $Forcar, [bool] $TarefaMotorRodando)
    $aberto = $OrcaAberto -and -not $ModoJogo
    $motor = $TarefaMotorRodando -and -not ($ModoJogo -and $Forcar)
    return @{ aberto = $aberto; motor = $motor }
}

# Proximo passo do reparo do Hermes agendado. Nada | Aguardar | Concluir | AdiarGateway | Lancar.
# Lanca so com pedido, Orca realmente fechado alem do debounce (modo jogo nao conta: o Orca segue
# aberto e o reparar_hermes.ps1 recusaria), ciclo parado e nenhum gateway vivo.
function Get-ReparoAcao {
    param([bool] $Pendente, [bool] $Andamento, [bool] $AndamentoVivo, [bool] $OrcaFechado,
        [bool] $CicloParado, [bool] $GatewayVivo)
    if ($Andamento) { if ($AndamentoVivo) { return 'Aguardar' } else { return 'Concluir' } }
    if (-not $Pendente -or -not $OrcaFechado -or -not $CicloParado) { return 'Nada' }
    if ($GatewayVivo) { return 'AdiarGateway' }
    return 'Lancar'
}

# Windows 11 com o Windows Terminal como terminal padrao ignora -WindowStyle Hidden: o powershell
# abre uma janela de prompt visivel (comprovado em 26/12/2026, durante jogo). conhost.exe --headless
# cria o console sem janela; o powershell vai como argumento.
function Get-Conhost { return (Join-Path $env:WINDIR 'System32\conhost.exe') }
function Get-ArgsSemJanela {
    param([string] $PowerShell, [string] $Resto)
    return "--headless `"$PowerShell`" $Resto"
}

# Atalhos da Area de Trabalho: powershell oculto chamando este script.
function Get-AtalhosSpec {
    param([string] $Script, [string] $PowerShell = (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'))
    $base = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Script`""
    return @(
        @{ nome = 'Modo jogo'; alvo = (Get-Conhost); args = (Get-ArgsSemJanela $PowerShell "$base -ModoJogo -Notificar"); descricao = 'Pausa a fabrica (painel, gateway, Ollama, WSL) para liberar a GPU; o Orca continua aberto.' },
        @{ nome = 'Voltar da fabrica'; alvo = (Get-Conhost); args = (Get-ArgsSemJanela $PowerShell "$base -SairModoJogo -Notificar"); descricao = 'Sai do modo jogo: o guardiao sobe a fabrica de novo com o Orca aberto.' }
    )
}

# Atalho opcional (-InstalarAtalhos -AtalhoReparo): agenda o reparo para o proximo fechamento do Orca.
function Get-AtalhoReparoSpec {
    param([string] $Script, [string] $PowerShell = (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'))
    $base = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Script`""
    return @{ nome = 'Reparar Hermes ao fechar o Orca'; alvo = (Get-Conhost); args = (Get-ArgsSemJanela $PowerShell "$base -AgendarReparoHermes -Notificar"); descricao = 'Agenda o reparar_hermes.ps1: o guardiao roda sozinho quando o Orca fechar e avisa ao terminar.' }
}

# Texto seguro para o guardiao.log: uma linha, tamanho limitado, sem tokens nem valores de chave.
function Protect-LogTexto {
    param([string] $Texto, [int] $Max = 400)
    if (-not $Texto) { return '' }
    $t = $Texto -replace '[\r\n\t]+', ' '
    $t = $t -replace '(?i)\b(gh[pousr]_|github_pat_|sk-|xox[abpr]-)[A-Za-z0-9_\-]{4,}', '$1***'
    $t = $t -replace '(?i)\bbearer\s+[^\s";,]+', 'Bearer ***'
    $t = $t -replace '(?i)\b(token|senha|password|secret|api[_-]?key|authorization)(\s*[=:]\s*)("?)[^\s";,]+', '$1$2$3***'
    if ($t.Length -gt $Max) { $t = $t.Substring(0, $Max) + '...' }
    return $t
}

# Definicao da tarefa agendada do guardiao (dados puros; Install-TarefaGuardiao registra).
# RestartOnFailure so reage a falha ao iniciar, nao a processo que sai com codigo != 0
# (comprovado em 24/12/2026: saida 0xC000013A com RestartCount=3 nao foi reiniciada).
# Por isso a repeticao: a cada N min o agendador tenta iniciar; IgnoreNew descarta enquanto o
# -Watch vive e o mutex do script cobre uma instancia iniciada fora da tarefa.
function Get-TarefaGuardiaoSpec {
    param([string] $Script, [int] $RepeticaoMinutos = 5,
        [string] $PowerShell = (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'))
    return @{
        nome = 'OrquestragemOrcaCiclo'
        executavel = (Get-Conhost)
        argumentos = (Get-ArgsSemJanela $PowerShell "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Script`" -Watch")
        descricao = 'Guardiao: fabrica so roda com o Orca aberto (scripts/orca_ciclo.ps1 -Watch). Repete a cada ' + $RepeticaoMinutos + ' min para voltar sozinho se sair.'
        repeticaoMinutos = $RepeticaoMinutos
        multiplasInstancias = 'IgnoreNew'
        limiteExecucao = [TimeSpan]::Zero
        reinicioQuantidade = 3
        reinicioIntervaloMinutos = 1
    }
}

# ---------- Efeitos colaterais ----------

function Write-Sem-Bom {
    param([string] $Caminho, [string] $Texto)
    $dir = Split-Path -Parent $Caminho
    if (!(Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    [IO.File]::WriteAllText($Caminho, $Texto, (New-Object Text.UTF8Encoding($false)))
}

function Get-GuardiaoLogCaminho { return (Join-Path $EstadoDir 'guardiao.log') }

# Uma linha por evento; so .NET (funciona no finally de um pipeline sendo parado). Nunca lanca.
function Write-GuardiaoLog {
    param([string] $Evento, [string] $Texto = '')
    if ($DryRun) { return }
    try {
        $f = Get-GuardiaoLogCaminho
        [void][IO.Directory]::CreateDirectory((Split-Path -Parent $f))
        if ([IO.File]::Exists($f) -and (New-Object IO.FileInfo($f)).Length -ge $script:LogMaxBytes) {
            $velho = $f + '.1'
            if ([IO.File]::Exists($velho)) { [IO.File]::Delete($velho) }
            [IO.File]::Move($f, $velho)
        }
        $linha = ('{0} pid={1} {2} {3}' -f (Get-Date).ToString('o'), $PID, $Evento, (Protect-LogTexto $Texto)).TrimEnd()
        [IO.File]::AppendAllText($f, $linha + "`r`n", (New-Object Text.UTF8Encoding($false)))
    } catch { }
}

# Sinais do console (Ctrl+C, Ctrl+Break, fechamento do console, logoff, desligamento) chegam numa
# thread do sistema, fora do runspace: o tratador e C# e so anota no log. Devolve false para manter
# o comportamento padrao (CTRL_CLOSE/LOGOFF/SHUTDOWN encerram com 0xC000013A, sem passar pelo finally).
$script:SinalCs = @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
public static class OrquestragemGuardiaoSinal {
    public delegate bool Tratador(uint tipo);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetConsoleCtrlHandler(Tratador h, bool adicionar);
    static Tratador manter;
    static string caminho;
    static readonly object trava = new object();
    public static string Nome(uint t) {
        switch (t) {
            case 0: return "CTRL_C_EVENT";
            case 1: return "CTRL_BREAK_EVENT";
            case 2: return "CTRL_CLOSE_EVENT";
            case 5: return "CTRL_LOGOFF_EVENT";
            case 6: return "CTRL_SHUTDOWN_EVENT";
            default: return "CTRL_" + t;
        }
    }
    public static bool Registrar(string arquivo) {
        caminho = arquivo;
        if (manter != null) return true;
        manter = new Tratador(Tratar);
        return SetConsoleCtrlHandler(manter, true);
    }
    public static bool Tratar(uint tipo) {
        try {
            lock (trava) {
                File.AppendAllText(caminho, DateTime.Now.ToString("o") + " pid=" + System.Diagnostics.Process.GetCurrentProcess().Id
                    + " sinal " + Nome(tipo) + " (encerramento pelo console; codigo esperado 0xC000013A)\r\n", new UTF8Encoding(false));
            }
        } catch { }
        return false;
    }
}
'@
$script:SaidaEventoRegistrado = $false

function Register-GuardiaoSinais {
    try {
        if (-not ('OrquestragemGuardiaoSinal' -as [type])) { Add-Type -TypeDefinition $script:SinalCs -ErrorAction Stop }
        if (-not [OrquestragemGuardiaoSinal]::Registrar((Get-GuardiaoLogCaminho))) { Write-GuardiaoLog 'aviso' 'SetConsoleCtrlHandler falhou: sinais do console nao serao anotados' }
    } catch { Write-GuardiaoLog 'aviso' "sinais do console nao monitorados: $($_.Exception.Message)" }
    if (-not $script:SaidaEventoRegistrado) {
        try {
            $null = Register-EngineEvent -SourceIdentifier PowerShell.Exiting -MessageData (Get-GuardiaoLogCaminho) -Action {
                try { [IO.File]::AppendAllText([string]$Event.MessageData, ((Get-Date).ToString('o') + " pid=$PID host-saindo PowerShell.Exiting`r`n")) } catch { }
            }
            $script:SaidaEventoRegistrado = $true
        } catch { }
    }
}

function Get-GuardiaoOrigem {
    try {
        $pp = (Get-CimInstance Win32_Process -Filter "ProcessId=$PID" -ErrorAction Stop).ParentProcessId
        $pai = Get-CimInstance Win32_Process -Filter "ProcessId=$pp" -ErrorAction SilentlyContinue
        return "ppid=$pp pai=$(if ($pai) { $pai.Name } else { '?' })"
    } catch { return 'ppid=?' }
}

function Test-OrcaAberto {
    foreach ($p in @(Get-Process -Name Orca -ErrorAction SilentlyContinue)) {
        if ($p.Path -eq $script:OrcaExe) { return $true }
    }
    return $false
}

# Heuristica: processo python do motor da fabrica em execucao.
function Test-TarefaMotorRodando {
    $achou = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'fabrica(-motor|_admin)?\.py' -and $_.CommandLine -match 'orquestragem' }
    return [bool]$achou
}

function Read-Ciclo {
    $f = Join-Path $EstadoDir 'ciclo.json'
    if (!(Test-Path -LiteralPath $f)) { return @{ processos = @() } }
    try { $j = Get-Content -LiteralPath $f -Raw | ConvertFrom-Json } catch { return @{ processos = @() } }
    return @{ processos = @($j.processos); ativo = [bool]$j.ativo }
}

function Get-ProcessoInfo {
    param([int] $ProcessId)
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (!$p) { return $null }
    return @{ Name = $p.Name; Inicio = $p.StartTime.ToUniversalTime().ToString('o') }
}

# PIDs registrados que ainda sao realmente os nossos.
function Get-PidsVivos {
    $vivos = @()
    foreach ($r in (Read-Ciclo).processos) {
        if (Test-PidConfere -Registro $r -Processo (Get-ProcessoInfo -ProcessId ([int]$r.pid))) { $vivos += [int]$r.pid }
    }
    return $vivos
}

function Save-Ciclo {
    param($Processos, [bool] $Ativo = $false)
    $obj = @{ ativo = $Ativo; iniciadoEm = (Get-Date).ToString('o'); orca = $script:OrcaExe; processos = @($Processos) }
    Write-Sem-Bom -Caminho (Join-Path $EstadoDir 'ciclo.json') -Texto (ConvertTo-CicloJson $obj)
}

function Get-ModoJogoCaminho { return (Join-Path $EstadoDir 'modo-jogo.json') }

function Read-ModoJogo {
    $f = Get-ModoJogoCaminho
    if (!(Test-Path -LiteralPath $f)) { return $null }
    try { return (Get-Content -LiteralPath $f -Raw | ConvertFrom-Json) } catch { return @{ ativo = $true; desde = ''; forcar = $false } }
}

$script:BootEm = $null
function Get-BootEm {
    if ($null -eq $script:BootEm) {
        try { $script:BootEm = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop).LastBootUpTime } catch { return $null }
    }
    return $script:BootEm
}

# Marca atual ja validada contra o boot; marca de um boot anterior e apagada.
function Get-ModoJogoAtual {
    $m = Read-ModoJogo
    if ($null -eq $m) { return @{ ativo = $false; forcar = $false } }
    if (-not (Test-ModoJogoValido -Marca $m -Boot (Get-BootEm))) {
        if (-not $DryRun) { Remove-Item -LiteralPath (Get-ModoJogoCaminho) -Force -ErrorAction SilentlyContinue }
        return @{ ativo = $false; forcar = $false }
    }
    return @{ ativo = $true; forcar = [bool]$m.forcar }
}

function Show-Aviso {
    param([string] $Texto)
    Write-Host $Texto
    if (-not $Notificar) { return }
    try { (New-Object -ComObject WScript.Shell).Popup($Texto, 6, 'Orquestragem', 64) | Out-Null } catch { }
}

function Invoke-ModoJogo {
    $obj = @{ ativo = $true; desde = (Get-Date).ToUniversalTime().ToString('o'); forcar = [bool]$Forcar }
    if ($DryRun) { Write-Host "[DryRun] gravaria $(Get-ModoJogoCaminho): $(ConvertTo-CicloJson $obj)"; return }
    Write-Sem-Bom -Caminho (Get-ModoJogoCaminho) -Texto (ConvertTo-CicloJson $obj)
    $msg = "Modo jogo ligado. Em ~$DebounceSegundos s o guardiao para painel, monitor, gateway, keepalive, descarrega o Ollama e desliga o WSL."
    if (-not $Forcar -and (Test-TarefaMotorRodando)) {
        $msg = 'Modo jogo ligado, mas ha tarefa do motor em execucao: o guardiao espera ela terminar. Para encerrar mesmo assim: orca_ciclo.ps1 -ModoJogo -Forcar.'
    }
    Show-Aviso $msg
}

function Invoke-SairModoJogo {
    if ($DryRun) { Write-Host "[DryRun] apagaria $(Get-ModoJogoCaminho)"; return }
    Remove-Item -LiteralPath (Get-ModoJogoCaminho) -Force -ErrorAction SilentlyContinue
    Show-Aviso 'Modo jogo desligado. Com o Orca aberto, o guardiao sobe a fabrica de novo em alguns segundos.'
}

# ---------- Reparo do Hermes agendado ----------
# Arquivos em EstadoDir: reparo-hermes-pendente.json (pedido), -andamento.json (PID do involucro),
# -resultado.json (gravado pelo involucro ao terminar), -falhou.json (pedido que falhou + motivo).
function Get-ReparoCaminho { param([string] $Tipo) return (Join-Path $EstadoDir "reparo-hermes-$Tipo.json") }

function Read-JsonEstado {
    param([string] $Caminho)
    if (!(Test-Path -LiteralPath $Caminho)) { return $null }
    try { return ([IO.File]::ReadAllText($Caminho) | ConvertFrom-Json) } catch { return [pscustomobject]@{ invalido = $true } }
}

function Invoke-AgendarReparo {
    $obj = @{ pedidoEm = (Get-Date).ToUniversalTime().ToString('o'); dryRun = [bool]$DryRunReparo }
    if ($DryRun) { Write-Host "[DryRun] gravaria $(Get-ReparoCaminho 'pendente'): $(ConvertTo-CicloJson $obj)"; return }
    Write-Sem-Bom -Caminho (Get-ReparoCaminho 'pendente') -Texto (ConvertTo-CicloJson $obj)
    if (Test-Path -LiteralPath (Get-ReparoCaminho 'falhou')) { Remove-Item -LiteralPath (Get-ReparoCaminho 'falhou') -Force -ErrorAction SilentlyContinue }
    Write-GuardiaoLog 'reparo' "agendado (dryRun=$([bool]$DryRunReparo))"
    Show-Aviso 'Reparo do Hermes agendado: roda sozinho na proxima vez que o Orca fechar (o guardiao para tudo antes) e avisa ao terminar.'
}

# Caixa que some sozinha, num powershell oculto separado (nao trava o -Watch).
function Show-NotificacaoReparo {
    param([string] $Texto)
    if ($DryRun) { return }
    try {
        $cmd = "(New-Object -ComObject WScript.Shell).Popup('" + ($Texto -replace "'", "''") + "', 20, 'Orquestragem', 64) | Out-Null"
        $b64 = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($cmd))
        Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-EncodedCommand', $b64) -WindowStyle Hidden | Out-Null
    } catch { }
}

# Lanca o involucro (-ExecutarReparoHermes) oculto, em BelowNormal, saida em reparo-hermes.out/err.log.
function Start-ReparoHermes {
    param([bool] $DryRunReparo = $false)
    $a = @('-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass',
        '-File', "`"$(Join-Path $PSScriptRoot 'orca_ciclo.ps1')`"", '-ExecutarReparoHermes', '-EstadoDir', "`"$EstadoDir`"")
    if ($DryRunReparo) { $a += '-DryRunReparo' }
    if ($script:ReparoPs1 -ne (Join-Path $PSScriptRoot 'reparar_hermes.ps1')) { $a += @('-ReparoScript', "`"$script:ReparoPs1`"") }
    $p = Start-Process -FilePath 'powershell.exe' -ArgumentList $a -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $EstadoDir 'reparo-hermes.out.log') -RedirectStandardError (Join-Path $EstadoDir 'reparo-hermes.err.log')
    try { $p.PriorityClass = [Diagnostics.ProcessPriorityClass]::BelowNormal } catch { }
    return @{ nome = $p.Name; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o') }
}

function Test-ReparoVivo {
    $a = Read-JsonEstado (Get-ReparoCaminho 'andamento')
    if ($null -eq $a -or $a.invalido) { return $false }
    return (Test-PidConfere -Registro $a -Processo (Get-ProcessoInfo -ProcessId ([int]$a.pid)))
}

# Reparo em andamento segura o gateway (Start e saude); o resto da fabrica pode subir.
function Test-ReparoEmAndamento { return ((Test-Path -LiteralPath (Get-ReparoCaminho 'andamento')) -and (Test-ReparoVivo)) }

# Involucro: roda o reparar_hermes.ps1 neste processo, grava o codigo e devolve o mesmo codigo.
function Invoke-ExecutarReparo {
    try { (Get-Process -Id $PID).PriorityClass = [Diagnostics.ProcessPriorityClass]::BelowNormal } catch { }
    $inicio = Get-Date
    $codigo = 1; $erro = ''
    try {
        $global:LASTEXITCODE = 0
        if ($DryRunReparo) { & $script:ReparoPs1 -DryRun } else { & $script:ReparoPs1 }
        $codigo = [int]$LASTEXITCODE
    } catch { $codigo = 1; $erro = $_.Exception.Message }
    $backup = ''
    $bkDir = Join-Path $script:HermesHome 'backups'
    if (Test-Path -LiteralPath $bkDir) {
        $b = Get-ChildItem -LiteralPath $bkDir -Directory -Filter 'reparo-*' -ErrorAction SilentlyContinue |
            Where-Object { $_.CreationTime -ge $inicio.AddSeconds(-5) } | Sort-Object CreationTime | Select-Object -Last 1
        if ($b) { $backup = $b.FullName }
    }
    $res = @{ codigo = $codigo; erro = (Protect-LogTexto $erro); fim = (Get-Date).ToUniversalTime().ToString('o'); backup = $backup; dryRun = [bool]$DryRunReparo }
    Write-Sem-Bom -Caminho (Get-ReparoCaminho 'resultado') -Texto (ConvertTo-CicloJson $res)
    return $codigo
}

function Get-ReparoMotivoCodigo {
    param([int] $Codigo)
    switch ($Codigo) {
        0 { return 'sucesso' }
        2 { return 'recusado no preflight (Orca aberto, gateway vivo ou Hermes ausente)' }
        3 { return 'hermes update falhou ou passou do prazo' }
        4 { return 'patches da Orca ausentes ou em conflito' }
        default { return "codigo $Codigo" }
    }
}

# Fecha um reparo terminado: sucesso apaga o pedido; falha vira reparo-hermes-falhou.json.
function Complete-ReparoHermes {
    $res = Read-JsonEstado (Get-ReparoCaminho 'resultado')
    $ped = Read-JsonEstado (Get-ReparoCaminho 'pendente')
    if ($null -eq $res -or $res.invalido) {
        $codigo = $null; $motivo = 'sem resultado: o processo do reparo saiu sem gravar o codigo (encerrado de fora?)'
    } else { $codigo = [int]$res.codigo; $motivo = Get-ReparoMotivoCodigo $codigo; if ($res.erro) { $motivo += ": $($res.erro)" } }
    $bk = if ($res -and $res.backup) { " log/backup: $($res.backup)" } else { '' }
    if ($codigo -eq 0) {
        Remove-Item -LiteralPath (Get-ReparoCaminho 'pendente') -Force -ErrorAction SilentlyContinue
        Write-GuardiaoEvento 'reparo' "concluido com sucesso$(if ($res.dryRun) { ' (dry run)' }).$bk"
        Show-NotificacaoReparo 'Reparo do Hermes concluido com sucesso. Pode abrir o Orca.'
    } else {
        $f = @{ motivo = $motivo; codigo = $codigo; fim = (Get-Date).ToUniversalTime().ToString('o'); backup = $(if ($res) { [string]$res.backup } else { '' }); pedidoEm = $(if ($ped) { [string]$ped.pedidoEm } else { '' }) }
        Write-Sem-Bom -Caminho (Get-ReparoCaminho 'falhou') -Texto (ConvertTo-CicloJson $f)
        Remove-Item -LiteralPath (Get-ReparoCaminho 'pendente') -Force -ErrorAction SilentlyContinue
        Write-GuardiaoEvento 'reparo' "FALHOU ($motivo); pedido movido para reparo-hermes-falhou.json, sem nova tentativa automatica.$bk"
        Show-NotificacaoReparo "Reparo do Hermes falhou: $motivo. Veja reparo-hermes-falhou.json e o guardiao.log."
    }
    Remove-Item -LiteralPath (Get-ReparoCaminho 'andamento'), (Get-ReparoCaminho 'resultado') -Force -ErrorAction SilentlyContinue
}

# Uma volta do reparo agendado (chamada pelo -Watch depois da acao do ciclo).
function Update-ReparoHermes {
    param([hashtable] $Estado, [datetime] $Agora, [bool] $OrcaFechado)
    $temAnd = Test-Path -LiteralPath (Get-ReparoCaminho 'andamento')
    $temPed = Test-Path -LiteralPath (Get-ReparoCaminho 'pendente')
    if (-not $temAnd -and -not $temPed) { return 'Nada' }
    $vivo = $temAnd -and (Test-ReparoVivo)
    $parado = $false; $gw = $false
    if (-not $temAnd -and $temPed -and $OrcaFechado) {
        $parado = (-not [bool](Read-Ciclo).ativo) -and (@(Get-PidsVivos).Count -eq 0)
        if ($parado) { $gw = [bool](Test-GatewayVivo) }
    }
    $acao = Get-ReparoAcao -Pendente $temPed -Andamento $temAnd -AndamentoVivo $vivo -OrcaFechado $OrcaFechado -CicloParado $parado -GatewayVivo $gw
    switch ($acao) {
        'Aguardar' {
            $a = Read-JsonEstado (Get-ReparoCaminho 'andamento')
            $desde = [datetime]::MinValue
            if (-not $Estado.reparoAvisouLongo -and [datetime]::TryParse([string]$a.desde, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::RoundtripKind, [ref]$desde) -and
                ($Agora.ToUniversalTime() - $desde.ToUniversalTime()).TotalHours -ge $script:ReparoAvisoHoras) {
                Write-GuardiaoEvento 'aviso' "AVISO: reparo do Hermes rodando ha mais de $script:ReparoAvisoHoras h (PID $($a.pid)); o guardiao nao o encerra."
                $Estado.reparoAvisouLongo = $true
            }
        }
        'Concluir' { Complete-ReparoHermes; $Estado.reparoAvisouLongo = $false; $Estado.reparoAdiado = $false }
        'AdiarGateway' {
            if (-not $Estado.reparoAdiado) { Write-GuardiaoEvento 'reparo' 'adiado: gateway Hermes ainda vivo depois de parar tudo; tenta de novo na proxima volta.'; $Estado.reparoAdiado = $true }
        }
        'Lancar' {
            $ped = Read-JsonEstado (Get-ReparoCaminho 'pendente')
            $dry = [bool]($ped -and -not $ped.invalido -and $ped.dryRun)
            if ($DryRun) { Write-Host "[DryRun] lancaria reparar_hermes.ps1 (dryRun=$dry) oculto em BelowNormal"; break }
            try {
                $r = Start-ReparoHermes -DryRunReparo $dry
                $r.desde = $Agora.ToUniversalTime().ToString('o')
                Write-Sem-Bom -Caminho (Get-ReparoCaminho 'andamento') -Texto (ConvertTo-CicloJson $r)
                Write-GuardiaoEvento 'reparo' "iniciado: reparar_hermes.ps1 (dryRun=$dry) PID $($r.pid) oculto, BelowNormal; saida em reparo-hermes.out.log e backups\reparo-*"
            } catch {
                Write-Sem-Bom -Caminho (Get-ReparoCaminho 'resultado') -Texto (ConvertTo-CicloJson @{ codigo = 1; erro = (Protect-LogTexto "falha ao lancar: $($_.Exception.Message)"); fim = (Get-Date).ToUniversalTime().ToString('o'); backup = '' })
                Write-Sem-Bom -Caminho (Get-ReparoCaminho 'andamento') -Texto '{"pid":0,"nome":"","inicio":""}'
                Complete-ReparoHermes
            }
            $Estado.reparoAdiado = $false
        }
    }
    return $acao
}

function Install-Atalhos {
    param([string] $Destino = $AtalhosDir, [string] $Script = (Join-Path $PSScriptRoot 'orca_ciclo.ps1'))
    if (-not $Destino) { $Destino = [Environment]::GetFolderPath('Desktop') }
    $alvoScript = $Script
    $sh = New-Object -ComObject WScript.Shell
    $feitos = @()
    $specs = @(Get-AtalhosSpec -Script $alvoScript)
    if ($AtalhoReparo) { $specs += Get-AtalhoReparoSpec -Script $alvoScript }
    foreach ($a in $specs) {
        $lnk = Join-Path $Destino ($a.nome + '.lnk')
        if ($DryRun) { Write-Host "[DryRun] criaria $lnk -> $($a.alvo) $($a.args)"; continue }
        $s = $sh.CreateShortcut($lnk)
        $s.TargetPath = $a.alvo
        $s.Arguments = $a.args
        $s.WorkingDirectory = $script:Raiz
        $s.WindowStyle = 7
        $s.Description = $a.descricao
        $s.Save()
        $feitos += $lnk
    }
    return $feitos
}

# Objeto da tarefa (New-ScheduledTask, sem registrar): logon + repeticao, mais um gatilho de horario
# com a mesma repeticao para valer ja na sessao atual (mesmo padrao de HermesLocalWSLKeepAlive).
function New-TarefaGuardiaoDefinicao {
    param([string] $Script = (Join-Path $PSScriptRoot 'orca_ciclo.ps1'), [datetime] $Inicio = (Get-Date),
        [string] $Usuario = "$env:USERDOMAIN\$env:USERNAME")
    $s = Get-TarefaGuardiaoSpec -Script $Script -RepeticaoMinutos $script:TarefaRepeticaoMinutos
    $intervalo = New-TimeSpan -Minutes $s.repeticaoMinutos
    $periodico = New-ScheduledTaskTrigger -Once -At $Inicio -RepetitionInterval $intervalo
    $logon = New-ScheduledTaskTrigger -AtLogOn -User $Usuario
    $logon.Repetition = $periodico.Repetition
    $acao = New-ScheduledTaskAction -Execute $s.executavel -Argument $s.argumentos
    $cfg = New-ScheduledTaskSettingsSet -MultipleInstances $s.multiplasInstancias -ExecutionTimeLimit $s.limiteExecucao `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -RestartCount $s.reinicioQuantidade -RestartInterval (New-TimeSpan -Minutes $s.reinicioIntervaloMinutos)
    $quem = New-ScheduledTaskPrincipal -UserId $Usuario -LogonType Interactive -RunLevel Limited
    return (New-ScheduledTask -Action $acao -Trigger @($logon, $periodico) -Settings $cfg -Principal $quem -Description $s.descricao)
}

# Registra (ou atualiza) a tarefa. Nao para o -Watch em execucao: Register -Force so troca a definicao.
function Install-TarefaGuardiao {
    $def = New-TarefaGuardiaoDefinicao
    if ($DryRun) {
        Write-Host "[DryRun] registraria $script:TarefaNome : $($def.Actions[0].Execute) $($def.Actions[0].Arguments)"
        Write-Host "[DryRun] gatilhos: logon + horario, repeticao $($def.Triggers[1].Repetition.Interval) sem fim; IgnoreNew; sem limite de execucao"
        return
    }
    Register-ScheduledTask -TaskName $script:TarefaNome -InputObject $def -Force | Out-Null
    Write-Host "Tarefa $script:TarefaNome registrada: logon + a cada $script:TarefaRepeticaoMinutos min (IgnoreNew; o -Watch atual segue rodando)."
}

function Invoke-CicloStart {
    if (-not (Test-OrcaAberto)) { Write-Host 'Orca fechado: nada a subir.'; return }
    if ((Get-ModoJogoAtual).ativo) { Write-Host 'Modo jogo ligado: nada a subir (use -SairModoJogo).'; return }
    $lista = @()
    $painelJa = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'dashboard[\\/]painel_local\.py' }
    $monitorJa = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'hermes-vram\.ps1' }
    if ($painelJa) { Write-Host 'Painel ja rodando: reaproveitado (sera encerrado quando o Orca fechar).' }
    elseif ($DryRun) { Write-Host "[DryRun] iniciaria painel: $script:Python -I -B dashboard/painel_local.py" }
    else {
        $p = Start-Process -FilePath $script:Python -ArgumentList @('-I', '-B', 'dashboard/painel_local.py') -WorkingDirectory $script:Raiz -WindowStyle Hidden -PassThru
        $lista += @{ nome = 'python'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'painel' }
    }
    if ($monitorJa) { Write-Host 'Monitor ja rodando: reaproveitado (sera encerrado quando o Orca fechar).' }
    elseif ($DryRun) { Write-Host "[DryRun] iniciaria monitor: powershell -File $script:MonitorPs1" }
    else {
        $p = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', $script:MonitorPs1) -WindowStyle Hidden -PassThru
        $lista += @{ nome = 'powershell'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'monitor' }
    }
    if ($DryRun) { Write-Host "[DryRun] manteria a distro ligada: wsl.exe $((Get-KeepAliveArgs $Distro) -join ' ')" }
    elseif (@(Get-KeepAliveRaizes).Count -eq 0) { $lista += Start-KeepAlive }
    if ($DryRun) { Write-Host "[DryRun] garantiria o gateway Hermes: hermes.exe gateway ensure --no-replace" }
    elseif (Test-ReparoEmAndamento) { Write-GuardiaoEvento 'reparo' 'gateway Hermes nao sobe: reparo do Hermes em andamento (o resto da fabrica sobe)' }
    elseif (-not (Test-GatewayVivo)) { try { Start-Gateway | Out-Null } catch { Write-GuardiaoEvento 'falha' "Falha ao iniciar gateway Hermes: $($_.Exception.Message)" } }
    if ($DryRun) { Write-Host "[DryRun] aqueceria WSL: wsl.exe -d $Distro -u root -- systemctl start ollama" }
    else { Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wsl.exe') -ArgumentList @('-d', $Distro, '-u', 'root', '--', 'systemctl', 'start', 'ollama') -WindowStyle Hidden | Out-Null }
    # Marca o ciclo como ativo mesmo sem PIDs proprios: evita subir de novo a cada volta
    # e garante o -Stop quando o Orca fechar.
    if (-not $DryRun) {
        $antigos = @((Read-Ciclo).processos)
        Save-Ciclo -Processos ($antigos + $lista) -Ativo $true
    }
}

function Get-ProcessosFabrica {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        ($_.Name -eq 'python.exe' -and $_.CommandLine -match 'dashboard[\\/]painel_local\.py') -or
        ($_.Name -eq 'powershell.exe' -and $_.CommandLine -match 'hermes-vram\.ps1') -or
        ($_.Name -eq 'wsl.exe' -and (Test-KeepAliveLinha -Linha $_.CommandLine -Nome $Distro))
    }
}

function Get-KeepAliveRaizes {
    $todos = @(Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" -ErrorAction SilentlyContinue)
    return @(Select-KeepAliveRaizes -Processos $todos -Nome $Distro)
}

function Start-KeepAlive {
    $p = Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wsl.exe') -ArgumentList (Get-KeepAliveArgs $Distro) -WindowStyle Hidden -PassThru
    return @{ nome = 'wsl'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'keepalive' }
}

# Saudavel com exatamente um cliente; extras (mesma linha de comando) sao encerrados.
function Test-KeepAliveVivo {
    $r = @(Get-KeepAliveRaizes)
    if ($r.Count -gt 1 -and -not $DryRun) {
        $r | Select-Object -Skip 1 | ForEach-Object { Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction SilentlyContinue }
    }
    return ($r.Count -ge 1)
}

function Invoke-CicloStop {
    $regs = @((Read-Ciclo).processos)
    foreach ($r in $regs) {
        $info = Get-ProcessoInfo -ProcessId ([int]$r.pid)
        if (-not (Test-PidConfere -Registro $r -Processo $info)) { Write-Host "PID $($r.pid) ($($r.papel)) ausente ou reutilizado: ignorado."; continue }
        if ($DryRun) { Write-Host "[DryRun] encerraria PID $($r.pid) ($($r.papel))"; continue }
        Stop-Process -Id ([int]$r.pid) -Force -ErrorAction SilentlyContinue
    }
    # Painel e monitor da fabrica iniciados por outro caminho tambem saem.
    foreach ($x in @(Get-ProcessosFabrica)) {
        if ($DryRun) { Write-Host "[DryRun] encerraria PID $($x.ProcessId) (fabrica)"; continue }
        Stop-Process -Id ([int]$x.ProcessId) -Force -ErrorAction SilentlyContinue
    }
    if ($DryRun) {
        Write-Host '[DryRun] pararia o gateway Hermes: hermes.exe gateway stop (sem --yes), forcando apos o prazo'
        Write-Host '[DryRun] descarregaria modelos do Ollama (api/ps + keep_alive=0)'
        Write-Host '[DryRun] encerraria o cliente keepalive do WSL'
        Write-Host "[DryRun] executaria: wsl.exe -t $Distro"
        return
    }
    try { Write-GuardiaoEvento 'gateway' "Gateway Hermes: $(Stop-Gateway)" } catch { Write-GuardiaoEvento 'falha' "Falha ao parar gateway Hermes: $($_.Exception.Message)" }
    try {
        $ps = Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/ps' -TimeoutSec 3
        foreach ($m in @($ps.models)) {
            if ($m.name -notmatch '^[A-Za-z0-9._:-]+$') { continue }
            $corpo = @{ model = $m.name; keep_alive = 0; stream = $false } | ConvertTo-Json -Compress
            Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/generate' -Method Post -Body $corpo -ContentType 'application/json' -TimeoutSec 15 | Out-Null
        }
    } catch { Write-Host "Ollama indisponivel para descarregar modelos: $($_.Exception.Message)" }
    & (Join-Path $env:WINDIR 'System32\wsl.exe') -t $Distro
    Save-Ciclo -Processos @() -Ativo $false
}

function Test-PainelVivo {
    $p = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'dashboard[\\/]painel_local\.py' }
    if ($p) { return $true }
    try {
        $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8765/api/health' -UseBasicParsing -TimeoutSec 3
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Test-MonitorVivo {
    $m = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'hermes-vram\.ps1' }
    return [bool]$m
}

function Test-WslParado {
    $txt = (& (Join-Path $env:WINDIR 'System32\wsl.exe') -l -v 2>$null | Out-String)
    return (Test-DistroParadaTexto -Texto $txt -Nome $Distro)
}

function Start-Painel {
    $p = Start-Process -FilePath $script:Python -ArgumentList @('-I', '-B', 'dashboard/painel_local.py') -WorkingDirectory $script:Raiz -WindowStyle Hidden -PassThru
    return @{ nome = 'python'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'painel' }
}

function Start-Monitor {
    $p = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', $script:MonitorPs1) -WindowStyle Hidden -PassThru
    return @{ nome = 'powershell'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'monitor' }
}

function Start-Wsl {
    Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wsl.exe') -ArgumentList @('-d', $Distro, '-u', 'root', '--', 'systemctl', 'start', 'ollama') -WindowStyle Hidden | Out-Null
}

function Get-GatewayProcessos {
    $todos = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue)
    return @(Select-GatewayProcessos -Processos $todos -HermesHome $script:HermesHome)
}

# PID do gateway_state.json: nome e inicio (Get-Process; CIM CreationDate se o StartTime for negado).
function Get-GatewayEstadoProcesso {
    param([int] $ProcessId)
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (!$p) { return $null }
    $inicio = $null
    try { $inicio = $p.StartTime } catch { }
    if ($null -eq $inicio) {
        try { $inicio = (Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction Stop).CreationDate } catch { }
    }
    $centis = $null
    if ($null -ne $inicio) { $centis = [long][Math]::Floor(([DateTimeOffset]([datetime]$inicio)).ToUnixTimeMilliseconds() / 10) }
    return @{ Name = $p.Name; InicioCentis = $centis }
}

function Test-GatewayEstadoVivo {
    param([datetime] $Agora = (Get-Date))
    $f = Join-Path $script:HermesHome 'gateway_state.json'
    if (!(Test-Path -LiteralPath $f)) { return $false }
    try { $e = [IO.File]::ReadAllText($f) | ConvertFrom-Json } catch { return $false }
    if (-not $e.pid) { return $false }
    return (Test-GatewayEstadoValido -Estado $e -Processo (Get-GatewayEstadoProcesso -ProcessId ([int]$e.pid)) -Agora $Agora -HermesHome $script:HermesHome)
}

# Linha de comando primeiro; sem ela, o gateway_state.json (cobre gateway de outro token).
function Test-GatewayVivo {
    if (@(Get-GatewayProcessos).Count -ge 1) { return $true }
    return (Test-GatewayEstadoVivo)
}

# Roda o CLI do Hermes oculto, com stdin vazio (nunca fica preso no prompt y/N) e saida em arquivo.
# Com -Esperar aguarda ate o prazo e devolve o codigo de saida (-1 se estourou); sem, devolve o processo.
function Invoke-HermesCli {
    param([string[]] $Argumentos, [string] $Rotulo, [switch] $Esperar, [int] $TimeoutSegundos = 30)
    if (!(Test-Path -LiteralPath $script:HermesCli)) { throw "Hermes CLI ausente: $script:HermesCli" }
    if (!(Test-Path -LiteralPath $EstadoDir)) { New-Item -ItemType Directory -Path $EstadoDir -Force | Out-Null }
    $vazio = Join-Path $EstadoDir 'stdin-vazio.txt'
    if (!(Test-Path -LiteralPath $vazio)) { Write-Sem-Bom -Caminho $vazio -Texto '' }
    $p = Start-Process -FilePath $script:HermesCli -ArgumentList $Argumentos -WindowStyle Hidden -PassThru `
        -RedirectStandardInput $vazio -RedirectStandardOutput (Join-Path $EstadoDir "gateway-$Rotulo.out.log") `
        -RedirectStandardError (Join-Path $EstadoDir "gateway-$Rotulo.err.log")
    $null = $p.Handle   # PS 5.1: sem o handle o ExitCode se perde
    if (-not $Esperar) { return $p }
    if (-not $p.WaitForExit($TimeoutSegundos * 1000)) {
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        return -1
    }
    return $p.ExitCode
}

# 'gateway ensure' e o caminho do Hermes para um app que mantem o gateway enquanto vive
# (sem idle-exit, sem servico, sem substituir um dono existente). Nao bloqueia o -Watch:
# a proxima verificacao de saude ve o processo; um ensure em andamento nao e duplicado.
function Start-Gateway {
    $e = $script:GatewayEnsure
    if ($e -and -not $e.HasExited) { Write-GuardiaoEvento 'gateway' 'gateway ensure ainda em andamento: aguardando.'; return $null }
    if ($e -and $e.ExitCode -ne 0) { Write-GuardiaoEvento 'gateway' "gateway ensure anterior saiu com codigo $($e.ExitCode) (detalhe em gateway-ensure.err.log)" }
    $script:GatewayEnsure = Invoke-HermesCli -Argumentos @('gateway', 'ensure', '--no-replace', '--timeout', '60') -Rotulo 'ensure'
    return $null
}

function Stop-GatewayForcado {
    param($Processos)
    foreach ($g in @($Processos)) {
        & (Join-Path $env:WINDIR 'System32\taskkill.exe') /PID ([int]$g.ProcessId) /T /F 2>&1 | Out-Null
    }
}

function Wait-Ciclo { param([int] $Segundos) Start-Sleep -Seconds $Segundos }

# Stop gracioso sem --yes: o CLI recusa interromper turnos/cron/delegacoes ativos sem um
# terminal. Repete ate o prazo (o trabalho ativo pode terminar); so entao encerra a arvore.
# Retorna 'ausente', 'parado' ou 'forcado'.
function Stop-Gateway {
    param([int] $PrazoSegundos = $script:GatewayPrazoSegundos, [int] $PassoSegundos = 5)
    if (@(Get-GatewayProcessos).Count -eq 0) { return 'ausente' }
    $decorrido = 0
    while ($true) {
        $codigo = Invoke-HermesCli -Argumentos @('gateway', 'stop') -Rotulo 'stop' -Esperar -TimeoutSegundos 30
        if ($codigo -ne 0) { Write-GuardiaoEvento 'gateway' "gateway stop recusou ou falhou (codigo $codigo): trabalho ativo ou CLI indisponivel." }
        for ($i = 0; $i -lt 2; $i++) {
            if (@(Get-GatewayProcessos).Count -eq 0) { return 'parado' }
            Wait-Ciclo $PassoSegundos; $decorrido += $PassoSegundos
        }
        if (@(Get-GatewayProcessos).Count -eq 0) { return 'parado' }
        if ($decorrido -ge $PrazoSegundos) { break }
    }
    Write-GuardiaoEvento 'gateway' "gateway nao parou em $PrazoSegundos s: encerrando a arvore do processo."
    Stop-GatewayForcado -Processos @(Get-GatewayProcessos)
    return 'forcado'
}

# Estado de backoff por componente (vive enquanto o -Watch roda).
$script:Saude = @{}
$script:BackoffSegundos = 45
$script:MaxTentativas = 10
$script:ResfriamentoSegundos = 1800   # apos o limite, nova rodada de tentativas depois disso

# Mensagem do -Watch que precisa sobreviver a tarefa oculta: console + guardiao.log (mascarado).
function Write-GuardiaoEvento {
    param([string] $Evento, [string] $Texto)
    Write-Host $Texto
    Write-GuardiaoLog $Evento $Texto
}

# Orca reaberto ou modo jogo desligado: zera tentativas e limites (nova rodada para todos).
function Reset-SaudeTentativas {
    param([string] $Motivo)
    $presos = @($script:Saude.Keys | Where-Object { $script:Saude[$_].tentativas -gt 0 } | Sort-Object)
    if ($presos.Count -gt 0) { Write-GuardiaoEvento 'saude' "nova rodada de tentativas ($Motivo): $($presos -join ',')" }
    $script:Saude = @{}
}

# Com o Orca aberto e o ciclo ativo: reinicia so o que estiver ausente, com backoff.
# Nunca para nada (exceto keepalive duplicado); WSL so e iniciado se a distro estiver Stopped.
function Invoke-CicloSaude {
    param([datetime] $Agora = (Get-Date))
    $novos = @()
    $comps = @(
        @{ nome = 'monitor'; teste = { Test-MonitorVivo }; subir = { Start-Monitor } },
        @{ nome = 'painel'; teste = { Test-PainelVivo }; subir = { Start-Painel } },
        @{ nome = 'keepalive'; teste = { Test-KeepAliveVivo }; subir = { Start-KeepAlive } },
        @{ nome = 'gateway'; teste = { Test-GatewayVivo }; subir = { Start-Gateway } },
        @{ nome = 'wsl'; teste = { -not (Test-WslParado) }; subir = { Start-Wsl; $null } }
    )
    $reparo = Test-ReparoEmAndamento
    foreach ($c in $comps) {
        if ($c.nome -eq 'gateway' -and $reparo) { continue }   # o reparo do Hermes segura o gateway
        $e = $script:Saude[$c.nome]
        if ($null -eq $e) { $e = @{ ultima = $null; tentativas = 0 }; $script:Saude[$c.nome] = $e }
        $ok = [bool](& $c.teste)
        if ($ok) {
            if ($e.tentativas -gt 0) { Write-GuardiaoEvento 'saude' "$($c.nome) saudavel apos $($e.tentativas) tentativa(s)" }
            $e.tentativas = 0; $e.limiteEm = $null; $e.avisou = $false; continue
        }
        $d = Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $e.ultima -Agora $Agora -Tentativas $e.tentativas -BackoffSegundos $script:BackoffSegundos -MaxTentativas $script:MaxTentativas -LimiteEm $e.limiteEm -ResfriamentoSegundos $script:ResfriamentoSegundos
        if (-not $d.reiniciar) {
            if ($d.motivo -eq 'limite de tentativas atingido' -and -not $e.avisou) {
                $e.limiteEm = $Agora; $e.avisou = $true
                Write-GuardiaoEvento 'aviso' "AVISO: $($c.nome) sem reinicio: $($d.motivo) ($($e.tentativas)); nova rodada em $([int]($script:ResfriamentoSegundos / 60)) min ou ao reabrir o Orca/sair do modo jogo"
            }
            continue
        }
        if ($d.novaRodada) {
            Write-GuardiaoEvento 'saude' "$($c.nome): nova rodada de tentativas apos resfriamento de $([int]($script:ResfriamentoSegundos / 60)) min"
            $e.tentativas = 0; $e.limiteEm = $null; $e.avisou = $false
        }
        $e.ultima = $Agora; $e.tentativas++
        Write-GuardiaoEvento 'reinicio' "reiniciando $($c.nome) (tentativa $($e.tentativas)/$script:MaxTentativas)"
        if ($DryRun) { continue }
        try { $r = & $c.subir; if ($r) { $novos += $r } } catch { Write-GuardiaoEvento 'falha' "Falha ao reiniciar $($c.nome): $($_.Exception.Message)" }
    }
    if ($novos.Count -gt 0) {
        $antigos = @((Read-Ciclo).processos | Where-Object { Test-PidConfere -Registro $_ -Processo (Get-ProcessoInfo -ProcessId ([int]$_.pid)) })
        Save-Ciclo -Processos ($antigos + $novos) -Ativo $true
    }
    return $novos
}

# Uma volta do -Watch. $Estado guarda fechadoDesde e avisou entre voltas. Devolve a acao.
function Invoke-CicloPasso {
    param([hashtable] $Estado, [datetime] $Agora = (Get-Date))
    $orca = Test-OrcaAberto
    $jogo = Get-ModoJogoAtual
    # Abrir o Orca (fechado -> aberto) desliga o modo jogo. A primeira volta so registra o estado,
    # entao reiniciar o guardiao com o Orca ja aberto nao desliga nada.
    if ($orca -and $jogo.ativo -and $Estado.ContainsKey('orca') -and -not $Estado.orca) {
        if (-not $DryRun) { Remove-Item -LiteralPath (Get-ModoJogoCaminho) -Force -ErrorAction SilentlyContinue }
        Write-GuardiaoEvento 'modo-jogo' 'modo jogo desligado: Orca aberto'
        $jogo = @{ ativo = $false; forcar = $false }
        $Estado.jogo = $false; $Estado.avisou = $false
    }
    $Estado.orca = $orca
    if ($jogo.ativo -ne [bool]$Estado.jogo) {
        Write-GuardiaoEvento 'modo-jogo' "modo jogo $(if ($jogo.ativo) { 'ligado' } else { 'desligado' })"
        $Estado.jogo = $jogo.ativo; $Estado.avisou = $false
    }
    $aberto = (Get-CicloEntrada -OrcaAberto $orca -ModoJogo $jogo.ativo -Forcar $jogo.forcar -TarefaMotorRodando $false).aberto
    # Fechado -> aberto (Orca reaberto ou modo jogo desligado): tentativas esgotadas ganham nova rodada.
    if ($aberto -and $Estado.ContainsKey('aberto') -and -not $Estado.aberto) { Reset-SaudeTentativas 'orca reaberto ou modo jogo desligado' }
    $Estado.aberto = $aberto
    $Estado.orcaFechadoDesde = Get-FechadoDesde -OrcaAberto $orca -FechadoDesdeAtual $Estado.orcaFechadoDesde -Agora $Agora
    $Estado.fechadoDesde = Get-FechadoDesde -OrcaAberto $aberto -FechadoDesdeAtual $Estado.fechadoDesde -Agora $Agora
    $pids = @(Get-PidsVivos)
    $motor = $false
    if (-not $aberto) {
        $motor = (Get-CicloEntrada -OrcaAberto $orca -ModoJogo $jogo.ativo -Forcar $jogo.forcar -TarefaMotorRodando (Test-TarefaMotorRodando)).motor
    }
    $d = Get-CicloAcao -OrcaAberto $aberto -FechadoDesde $Estado.fechadoDesde -Agora $Agora -DebounceSegundos $DebounceSegundos -Pids $pids -TarefaMotorRodando $motor -Ativo ([bool](Read-Ciclo).ativo)
    switch ($d.acao) {
        'Subir' { Invoke-CicloStart }
        'Nada' { if ($aberto) { Invoke-CicloSaude -Agora $Agora | Out-Null } }
        'Parar' { Invoke-CicloStop; $Estado.fechadoDesde = $null; $Estado.avisou = $false }
        'AdiarTarefaMotor' {
            if (-not $Estado.avisou) {
                $extra = ''
                if ($jogo.ativo) { $extra = ' (modo jogo: use -ModoJogo -Forcar para encerrar mesmo assim)' }
                Write-GuardiaoEvento 'aviso' "AVISO: $($d.motivo)$extra"; $Estado.avisou = $true
            }
        }
    }
    # Reparo agendado: so com o Orca de verdade fechado alem do debounce (modo jogo nao conta).
    $orcaFechado = (-not $orca) -and $null -ne $Estado.orcaFechadoDesde -and ($Agora - [datetime]$Estado.orcaFechadoDesde).TotalSeconds -ge $DebounceSegundos
    try { Update-ReparoHermes -Estado $Estado -Agora $Agora -OrcaFechado $orcaFechado | Out-Null } catch { Write-GuardiaoEvento 'falha' "reparo do Hermes: $($_.Exception.Message)" }
    return $d.acao
}

# guardiao.log: inicio, acoes Subir/Parar, excecao (mensagem + linha), fim com motivo.
# Sem 'fim' depois de um 'inicio' = processo morto de fora (taskkill /F, Stop-Process) ou sinal
# do console (linha 'sinal CTRL_*' quando o tratador chegou a rodar).
function Invoke-CicloWatch {
    $mutex = New-Object Threading.Mutex($false, $script:MutexNome)
    if (-not $mutex.WaitOne(0)) { Write-Host 'Outro -Watch ja esta rodando.'; return }
    $motivo = $null
    try {
        if (-not $DryRun) { Register-GuardiaoSinais }
        Write-GuardiaoLog 'inicio' "$(Get-GuardiaoOrigem) intervalo=${IntervaloSegundos}s debounce=${DebounceSegundos}s maxIteracoes=$MaxIteracoes"
        $estado = @{ fechadoDesde = $null; avisou = $false; jogo = $false }
        $i = 0
        while ($true) {
            $acao = @(Invoke-CicloPasso -Estado $estado -Agora (Get-Date))[-1]
            if (@('Subir', 'Parar') -contains $acao) { Write-GuardiaoLog 'acao' $acao }
            $i++
            if ($MaxIteracoes -gt 0 -and $i -ge $MaxIteracoes) { $motivo = "normal (MaxIteracoes=$MaxIteracoes)"; break }
            Start-Sleep -Seconds $IntervaloSegundos
        }
    } catch {
        $motivo = 'excecao'
        $inv = $_.InvocationInfo
        $onde = if ($inv) { "$(if ($inv.ScriptName) { Split-Path -Leaf $inv.ScriptName } else { '?' }):$($inv.ScriptLineNumber): $(([string]$inv.Line).Trim())" } else { '?' }
        Write-GuardiaoLog 'excecao' "$($_.Exception.GetType().Name): $($_.Exception.Message) | linha $onde"
        throw
    } finally {
        # Sem motivo aqui = o pipeline foi parado (Ctrl+C tratado pelo PowerShell, Stop do host).
        if (-not $motivo) { $motivo = 'interrompido (pipeline parado: Ctrl+C ou parada do host)' }
        Write-GuardiaoLog 'fim' $motivo
        $mutex.ReleaseMutex()
    }
}

if ($Start) { Invoke-CicloStart }
elseif ($Stop) { Invoke-CicloStop }
elseif ($Watch) { Invoke-CicloWatch }
elseif ($ModoJogo) { Invoke-ModoJogo }
elseif ($SairModoJogo) { Invoke-SairModoJogo }
elseif ($InstalarAtalhos) { Install-Atalhos | ForEach-Object { Write-Host "Atalho: $_" } }
elseif ($InstalarTarefa) { Install-TarefaGuardiao }
elseif ($AgendarReparoHermes) { Invoke-AgendarReparo }
elseif ($ExecutarReparoHermes) { $c = @(Invoke-ExecutarReparo)[-1]; exit ([int]$c) }
